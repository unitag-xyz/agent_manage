// One private stdio worker per trusted local runtime. stdout is protocol only.
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import readline from "node:readline";
import { createHash, randomUUID } from "node:crypto";
import * as model from "./model.mjs";
import { questionBroker } from "./questions.mjs";
import { nativeFileRange } from "./resources.mjs";
import { registerSetup } from "./setup.mjs";
import { registerWorkspace } from "./workspace.mjs";
import { installedInstructions, publicOrigin } from "./environment.mjs";
import { registerProjectTools, trustedHttpProxy } from "./project_tools.mjs";
import { registerHostTools } from "./host_tools.mjs";
import { registerShell } from "./project_shell.mjs";
import { registerSessionTools } from "./session_tools.mjs";
import { registerImageTool } from "./image_tool.mjs";

const send = (frame) => process.stdout.write(JSON.stringify(frame) + "\n");
console.log = console.info = (...a) => console.error(...a);
const [deps, root] = process.argv.slice(2);
const resolve = createRequire(path.join(deps, "package.json")).resolve;
const load = (name) => import(pathToFileURL(resolve(name)));
if (
  JSON.parse(fs.readFileSync(resolve("@deepseek-ai/dsh/package.json")))
    .version !== "0.2.2-rc.1"
)
  throw Error("unsupported runtime");
const { runProfile } = await load("@deepseek-ai/dsh/profile-boot");
const { createLaunchEnvironmentSnapshot } = await load(
  "@deepseek-ai/dsh-launch-environment",
);
const { createUserMessage } = await load("@deepseek-ai/dsh-llm");
const { admitEncodedImages } = await load("@deepseek-ai/dsh-attachment");
const sessions = new Map(),
  active = new Map(),
  inputs = new Map();
const fail = (code) => {
  throw Object.assign(Error(code), { code });
};
let ctx, shutdown, installedRoster, website, closeShell;
let installedNames = new Set();
const presets = new Map();
async function registerPresets(agents) {
  for (const [name, info] of Object.entries(agents)) {
    const workspace = path.join(root,"agents",name,"workspace");
    const toolsHint = installedRoster ? "\n" + installedInstructions(workspace, website) : "";
    if (presets.has(name)) await presets.get(name)();
    presets.set(name, await ctx.agentPresets.register({
      id: "unitag-" + name,
      plugins: [{id: "persona", name: new URL("./persona.mjs", import.meta.url).href,
                 config: {prefix: (info.instructions || "") + toolsHint}}],
    }));
  }
  // roster.update contains only additions/changes; removed Agents are rejected by the relay.
  installedNames = new Set(presets.keys());
}
const approvals = new Map();
const setupJobs = new Map();
const workspaceRoots = new Map();
const ordinarySessions = new Map();
const commandStops = new Map();
const questions = questionBroker(send, active);
const jobEpoch = randomUUID();
function tasks(method, p) {
  const rows = [];
  for (const owner of p.ownedSegments) {
    for (const job of ctx.jobs.list(owner)) {
      // The native list intentionally includes unowned jobs. Never export those.
      if (job.owner !== owner) continue;
      const taskId = createHash("sha256")
        .update(JSON.stringify([jobEpoch, owner, job.id]))
        .digest("hex");
      const status =
        { stopping: "running", killed: "cancelled" }[job.status] ?? job.status;
      const dto = {
        taskId,
        status,
        startedAt: job.startedAt,
        ...(job.finishedAt == null ? {} : { endedAt: job.finishedAt }),
      };
      if (method === "tasks.list") {
        if (!p.status || p.status.includes(status)) rows.push(dto);
      } else if (taskId === p.taskId) {
        if (method === "tasks.get") return { task: dto };
        const requested = ctx.jobs.kill(job.id, owner) === "requested";
        return {
          cancelRequested: requested,
          cancelled: ctx.jobs.get(job.id, owner).status === "killed",
        };
      }
    }
  }
  if (method !== "tasks.list") fail("NOT_FOUND");
  rows.sort(
    (a, b) => b.startedAt - a.startedAt || a.taskId.localeCompare(b.taskId),
  );
  const offset = Number(p.cursor ?? 0),
    end = offset + (p.limit ?? 50);
  return {
    tasks: rows.slice(offset, end),
    ...(end < rows.length ? { nextCursor: String(end) } : {}),
  };
}
function withdraw(run) {
  questions.withdraw(run);
  for (const item of approvals.values())
    if (item.view.runId === run) item.finish("cancelled");
}
async function boot(p) {
  if (ctx) fail("CONFLICT");
  const disabled = [
    "sdk-app-startup",
    "sdk-jsonrpc-server",
    "persistent-bash",
    "persistent-pwsh",
    "tool-fs",
    "tool-working-directory",
    "terminal-bash",
    "terminal-pwsh",
    "llm-deepseek",
  ];
  const patch = path.join(root, "runtime-patch.json");
  fs.writeFileSync(
    patch,
    JSON.stringify([
      ...disabled.map((id) => ({ id, disabled: true })),
      {
        insert: [
          ...(p.installedRoster === true ? [
            {id:"unitag-goals", name:"@deepseek-ai/dsh-goal"},
            {id:"unitag-goal-tools", name:"@deepseek-ai/dsh-tool-goal"},
            {id:"unitag-todo", name:"@deepseek-ai/dsh-tool-todo", config:{allowParallelInProgress:false}},
          ] : []),
          {
            id: "unitag-delivery",
            name: new URL("./deliver.mjs", import.meta.url).href,
            config: { dependencies: deps },
          },
          { id: "unitag-commands", name: "@deepseek-ai/dsh-commands" },
          { id: "unitag-questions", name: "@deepseek-ai/dsh-user-questions" },
          { id: "unitag-ask", name: "@deepseek-ai/dsh-tool-ask-user" },
          {
            id: "unitag-command-compact",
            name: "@deepseek-ai/dsh-command-compact",
          },
          {
            id: "unitag-approval",
            name: "@deepseek-ai/dsh-user-approval",
            config: { policy: "ask" },
          },
          {
            id: "unitag-presets",
            name: "@deepseek-ai/dsh-agent-preset-registry",
            config: { default: "unitag-unselected" },
          },
          {
            id: "unitag-model",
            name: new URL("./model.mjs", import.meta.url).href,
            config: { dependencies: deps },
          },
        ],
      },
    ]),
    { mode: 0o600 },
  );
  ({ ctx, shutdown } = await runProfile({
    profile: "sdk-minimal",
    args: [],
    patchFiles: [patch],
    environment: createLaunchEnvironmentSnapshot([]),
  }));
  model.configureModel(p.model);
  registerSetup(ctx, (await load("@deepseek-ai/dsh-tools")).defineTool, setupJobs);
  registerWorkspace(ctx, (await load("@deepseek-ai/dsh-tools")).defineTool, workspaceRoots);
  if (p.installedRoster === true) {
    const eligible=id=>!setupJobs.has(id) && workspaceRoots.has(id) &&
      installedNames.has(path.basename(path.dirname(workspaceRoots.get(id))));
    const ordinary = {has:eligible,get:id=>eligible(id)?workspaceRoots.get(id):undefined};
    const {defineTool} = await load("@deepseek-ai/dsh-tools");
    registerProjectTools(ctx, defineTool, ordinary, trustedHttpProxy(), publicOrigin(p.publicBaseUrl));
    registerHostTools(ctx, defineTool, ordinary);
    closeShell=registerShell(ctx, defineTool, ordinary);
    registerSessionTools(ctx, defineTool, ordinary, row, {list:()=>[...ordinarySessions]
      .filter(([id])=>eligible(id)&&sessions.has(id))
      .map(([id,ref])=>({ref,agent:sessions.get(id).handle.agent,name:path.basename(path.dirname(workspaceRoots.get(id)))}))});
    ctx.tools.register(defineTool({name:"agents_list",description:"List the installed Agent names supplied by this instance's current roster. No user history, credentials, or state-changing action.",
      parameters:{},output:{schema:{type:"object",properties:{result:{type:"string",required:true}},additionalProperties:false},
        render:(_a,r)=>[{type:"text",text:r.result}]},
      execute:(_a,e)=>{
        if(!ordinary.has(e.agent?.session.id)) throw Error("Unknown Agent");
        return {result:JSON.stringify({agents:[...installedNames].sort()})};
      }}),{when:({agent})=>ordinary.has(agent.session.id)});
    registerImageTool(ctx, defineTool, ordinary, p.imagePolicy, p.key);
  }
  model.setTurnKey(p.key);
  installedRoster = p.installedRoster === true;
  website = publicOrigin(p.publicBaseUrl);
  await registerPresets(p.agents);
  questions.attach(ctx);
  ctx.on("approval/request", (req, next) => {
    const session = req.agent.session.id,
      run = active.get(session);
    if (!run || !sessions.has(session)) return next();
    if (req.signal?.aborted || approvals.size >= 128) return "unavailable";
    const approvalId = randomUUID(),
      expiresAt = Date.now() + 120_000;
    const view = {
      approvalId,
      runId: run,
      toolName: String(req.toolName).slice(0, 128),
      expiresAt,
    };
    if (typeof req.callId === "string")
      view.toolCallId = req.callId.slice(0, 128);
    if (["exec","sessions_history"].includes(req.toolName) && typeof req.reason === "string")
      view.reason = req.reason.slice(0, 20000);
    return new Promise((resolve) => {
      const onAbort = () => finish("cancelled");
      const finish = (outcome) => {
        if (!approvals.delete(approvalId)) return;
        clearTimeout(timer);
        req.signal?.removeEventListener("abort", onAbort);
        resolve(outcome);
        send({
          event: "approval",
          run,
          approval: { ...view, status: outcome },
        });
      };
      const timer = setTimeout(() => finish("unavailable"), 120_000);
      approvals.set(approvalId, { session, view, finish });
      req.signal?.addEventListener("abort", onAbort, { once: true });
      send({
        event: "approval",
        run,
        approval: { ...view, status: "pending" },
      });
    });
  });
  ctx.on("agent/assistant-stream", ({ agent, frame }) => {
    const run = active.get(agent.session.id);
    if (!run || frame.type !== "chunk") return;
    const chunk = frame.chunk;
    if (
      ["text-delta", "reasoning-delta"].includes(chunk.type) &&
      typeof chunk.text === "string"
    )
      send({
        event: chunk.type === "text-delta" ? "text" : "reasoning",
        run,
        delta: chunk.text,
      });
  });
  ctx.on("session/event", (s, e) => {
    const run = active.get(s.id);
    if (!run) return;
    if (e.type === "command/run") send({ event: "trigger", run, seq: e.seq });
    if (e.type === "user/message" && e.data.id === inputs.get(run))
      send({ event: "trigger", run, seq: e.seq });
    if (e.type === "tool/call" || e.type === "tool/result")
      send({
        event: "tool",
        run,
        name: e.data.name,
        callId: e.data.callId ?? e.data.message?.toolCallId,
        phase: e.type,
      });
  });
  return {};
}
async function open(p) {
  const preset = "unitag-" + p.agent,
    id = p.session;
  if (sessions.has(id)) {
    const cached = sessions.get(id);
    if (cached.preset !== preset) fail("FORBIDDEN");
    if (p.initial === true && !(await ctx.sessions.flush(cached.handle.agent.session)))
      fail("DISPATCH_UNKNOWN");
    return cached.handle.agent;
  }
  // A previous initial open may have flushed before the Manager acknowledged it.
  const create = p.create && (p.initial !== true || !(await ctx.sessionPersistence.stat(id)));
  const cwd = installedRoster ? path.join(root, "agents", p.agent, "workspace") : path.join(root, "workspaces", p.agent);
  if (installedRoster) workspaceRoots.set(id, cwd);
  if (!installedRoster) fs.mkdirSync(cwd, { recursive: true, mode: 0o700 });
  else if (fs.realpathSync(cwd) !== cwd) fail("FORBIDDEN");
  const setup = async (context, agent) => {
    if (
      !create &&
      (ctx.agentPresets.presetForSession(agent.session) !== preset ||
        agent.session.header.cwd !== cwd)
    )
      fail("FORBIDDEN");
    await ctx.agentPresets.mount(context, preset);
  };
  const handle = create
    ? await ctx.agents.create({
        sessionId: id,
        meta: { cwd, agentPreset: preset },
        setup,
        agentOptions: model.agentOptions(),
      })
    : await ctx.agents.resume({
        resumeSessionId: id,
        setup,
        agentOptions: model.agentOptions(),
      });
  sessions.set(id, { handle, preset, newHere:create });
  if (!(await ctx.sessions.flush(handle.agent.session)))
    fail("DISPATCH_UNKNOWN");
  return handle.agent;
}
function row(e, omit) {
  if (e?.type === "tool/call" || e?.type === "tool/result") {
    const call = e.type === "tool/call",
      m = e.data.message;
    const files = call
      ? []
      : m.content.flatMap((b, index) =>
          ["image", "file"].includes(b.type) && b.attachment
            ? [
                {
                  type: b.type === "image" ? "imageRef" : "fileRef",
                  index,
                  fileName: b.attachment.name,
                  mimeType:
                    b.attachment.mediaType ?? "application/octet-stream",
                  sizeBytes: b.attachment.bytes,
                },
              ]
            : [],
        );
    return {
      seq: e.seq,
      timestamp: e.time,
      role: call ? "assistant" : "tool",
      statistics: null,
      content: [
        {
          type: call ? "tool_call" : "tool_result",
          toolCallId: call ? e.data.callId : m.toolCallId,
          ...(call ? { name: e.data.name } : {}),
          status: call ? "unknown" : m.isError ? "failed" : "completed",
        },
        ...files,
      ],
    };
  }
  if (e?.type === "command/run" || e?.type === "command/done") {
    const start = e.type === "command/run";
    return {
      seq: e.seq,
      timestamp: e.time,
      role: start ? "user" : "assistant",
      statistics: null,
      content: [
        {
          type: "text",
          text: start ? "/" + e.data.name : (e.data.text ?? e.data.kind),
        },
      ],
    };
  }
  const m = e?.type === "user/message" ? e.data : e?.data?.message;
  if (!m || !["assistant/message", "user/message"].includes(e.type))
    return null;
  if (e.type === "user/message" && m.source?.kind !== "user") return null;
  const content = m.content.flatMap((b, index) =>
    b.type === "text"
      ? [{ type: "text", text: b.text }]
      : ["image", "file"].includes(b.type) && b.attachment
        ? [
            {
              type: b.type === "file" ? "fileRef" : "imageRef",
              index,
              fileName: b.attachment.name,
              mimeType: b.attachment.mediaType ?? "application/octet-stream",
              sizeBytes: b.attachment.bytes,
            },
          ]
        : !omit && b.type === "reasoning" && typeof b.text === "string"
          ? [{ type: "reasoning", text: b.text }]
          : [],
  );
  const u = e.data.usage;
  const usage = u
    ? Object.fromEntries(
        Object.entries({
          input: u.inputTokens,
          output: u.outputTokens,
          cacheRead: u.cacheReadTokens,
          cacheWrite: u.cacheWriteTokens,
        }).filter(([, v]) => Number.isFinite(v)),
      )
    : null;
  const source = m.source;
  return {
    seq: e.seq,
    role: e.type.split("/")[0],
    timestamp: e.time,
    content,
    statistics: usage
      ? {
          usage,
          ...(typeof source?.model === "string" ? { model: source.model } : {}),
          ...(typeof source?.provider === "string"
            ? { provider: source.provider }
            : {}),
        }
      : null,
  };
}
async function dispatch(method, p) {
  if (method === "boot") return boot(p);
  if (method === "roster.update" && installedRoster) {
    await registerPresets(p.agents);
    return {};
  }
  const a = await open(p),
    s = a.session;
  if (method === "open") return {};
  if (method === "questions.list" || method === "questions.answer")
    return questions.handle(method, p);
  if (method === "commands")
    return {
      commands: ctx.commands
        .list(a)
        .filter((c) => c.name === "compact")
        .map((c) => ({
          name: c.name,
          textAliases: ["/" + c.name],
          description: c.description,
        })),
    };
  if (method === "usage") {
    const days = {};
    for (let i = 0; i < s.seq; i++) {
      const e = s.eventAt(i),
        u = e.data.usage;
      if (e.type !== "assistant/message" || !u || e.time < p.since) continue;
      const day = Math.floor(e.time / 86400000) * 86400000,
        counts = (days[day] ??= {});
      for (const [k, v] of Object.entries({
        input: u.inputTokens,
        output: u.outputTokens,
        cacheRead: u.cacheReadTokens,
        cacheWrite: u.cacheWriteTokens,
        totalTokens: u.totalTokens,
      })) {
        if (Number.isSafeInteger(v) && v >= 0) counts[k] = (counts[k] ?? 0) + v;
      }
    }
    return { days };
  }
  if (method === "pressure") {
    const v = ctx.get("tokenMeter")?.contextPressure(s) ?? {};
    return {
      ...(Number.isFinite(v.pressureTokens)
        ? { totalTokens: v.pressureTokens, totalTokensFresh: false }
        : {}),
      ...(Number.isFinite(v.contextWindow)
        ? { contextTokens: v.contextWindow }
        : {}),
    };
  }
  if (method === "image") {
    const e = s.eventAt(p.seq),
      m =
        e?.type === "user/message" && e.data.source?.kind === "user"
          ? e.data
          : e?.type === "assistant/message" || e?.type === "tool/result"
            ? e.data.message
            : null;
    const b = m?.content[p.index];
    if (b?.type === "file" && b.attachment)
      return nativeFileRange(ctx.attachments, b.attachment, p.offset, p.length);
    if (b?.type !== "image" || !b.attachment) fail("NOT_FOUND");
    const stored = await ctx.attachments.readImage(b.attachment);
    const buf = Buffer.from(stored.data);
    if (p.offset >= buf.length) fail("NOT_FOUND");
    return {
      contentType: stored.ref.mediaType,
      totalBytes: buf.length,
      offset: p.offset,
      encoding: "base64",
      sha256: createHash("sha256").update(buf).digest("hex"),
      data: buf.subarray(p.offset, p.offset + p.length).toString("base64"),
    };
  }
  if (method === "select" || method === "send") {
    if (active.has(s.id) || a.status !== "idle") fail("BUSY");
    const policy = model.modelPolicy(),
      id = p.modelId ?? policy.id;
    const entry = policy.catalog.find((x) => x.id === id);
    if (
      !entry ||
      (p.effort != null &&
        !Object.hasOwn(entry.reasoningEfforts || {}, p.effort))
    )
      fail("UNSUPPORTED");
    const selection = {
      provider: "unitag-model",
      model: id,
      ...(p.effort == null ? {} : { reasoningEffort: p.effort }),
    };
    await ctx.llm.resolveCallConfig(selection);
    a.model.select(selection);
    if (method === "select") {
      if (!(await ctx.sessions.flush(s))) fail("DISPATCH_UNKNOWN");
      return {};
    }
  }
  if (method === "stats") {
    const logs = [];
    for (let i = s.seq - 1; i >= 0 && logs.length < p.limit; i--) {
      const e = s.eventAt(i);
      if (e.type !== "assistant/message" || !e.data.usage) continue;
      const m = row(e, true);
      logs.push({
        seq: i,
        timestamp: e.time,
        role: "assistant",
        usage: m.statistics.usage,
        ...(m.statistics.model ? { model: m.statistics.model } : {}),
        ...(m.statistics.provider ? { provider: m.statistics.provider } : {}),
      });
    }
    return { logs: logs.reverse() };
  }
  if (method === "page") {
    const out = [];
    let i = p.offset ?? (p.back ? s.seq - 1 : 0);
    const step = p.back ? -1 : 1;
    let bytes = 0;
    for (; i >= 0 && i < s.seq; i += step) {
      const m = row(s.eventAt(i), p.omit);
      if (!m) continue;
      let remaining = 4096;
      for (const b of m.content) {
        if (typeof b.text !== "string") continue;
        if (b.text.length > remaining) {
          b.text = b.text.slice(0, remaining).replace(/[\uD800-\uDBFF]$/u, "");
          m.truncated = true;
        }
        remaining -= b.text.length;
      }
      if (out.length >= p.limit || bytes > 512000) break;
      bytes += Buffer.byteLength(JSON.stringify(m));
      out.push(m);
    }
    return { rows: p.back ? out.reverse() : out, more: i >= 0 && i < s.seq };
  }
  if (method === "message") {
    const m =
      p.offset >= 0 && p.offset < s.seq
        ? row(s.eventAt(p.offset), p.omit)
        : null;
    if (!m) fail("NOT_FOUND");
    return m;
  }
  if (["tasks.list", "tasks.get", "tasks.cancel"].includes(method))
    return tasks(method, p);
  if (method === "approvals")
    return {
      items: [...approvals.values()]
        .filter((i) => i.session === s.id)
        .map((i) => ({ ...i.view, status: "pending" })),
    };
  if (method === "decide") {
    const item = approvals.get(p.approvalId);
    if (
      !item ||
      item.session !== s.id ||
      active.get(s.id) !== item.view.runId ||
      Date.now() >= item.view.expiresAt
    )
      fail("NOT_FOUND");
    if (!["allowed-once", "rejected"].includes(p.decision))
      fail("INVALID_ARGUMENT");
    item.finish(p.decision);
    return { ...item.view, status: p.decision };
  }
  if (method === "cancel") {
    if (active.get(s.id) !== p.run) fail("NOT_ACTIVE");
    if (commandStops.has(p.run)) {
      commandStops.get(p.run).abort();
      return {};
    }
    a.cancel({ kind: "user" }, { keepInbox: true });
    return {};
  }
  if (method !== "send") fail("UNSUPPORTED");
  if (active.has(s.id) || a.status !== "idle") fail("BUSY");
  const from = s.seq;
  if (/^\/compact(?:\s|$)/.test(p.message.trim())) {
    if (
      p.message.trim() !== "/compact" ||
      p.images?.length ||
      p.offered?.length
    )
      fail("INVALID_ARGUMENT");
    const abort = new AbortController();
    active.set(s.id, p.run);
    commandStops.set(p.run, abort);
    void (async () => {
      let status = "unknown";
      try {
        const op = await ctx.commands.execute(a, "/compact", [], abort.signal);
        if (op && (await ctx.sessions.flush(s)))
          status =
            op.result.kind === "success"
              ? "completed"
              : abort.signal.aborted
                ? "cancelled"
                : "failed";
      } finally {
        commandStops.delete(p.run);
        active.delete(s.id);
        send({ event: "end", run: p.run, status });
      }
    })().catch(() => {});
    return {};
  }
  active.set(s.id, p.run);
  if (p.setupJob && /^[0-9a-f]{32}$/.test(p.setupJob)) {
    setupJobs.set(s.id,p.setupJob);
    sessions.get(s.id).newHere=false;
    ordinarySessions.delete(s.id);
  } else if(installedRoster && sessions.get(s.id)?.newHere && !ordinarySessions.has(s.id)) {
    // Do not classify older/resumed sessions whose installation history we cannot prove.
    ordinarySessions.set(s.id,randomUUID());
  }
  try {
    const content = [{ type: "text", text: p.message }];
    for (const file of p.offered ?? []) {
      if (!/^[a-f0-9]{32}$/.test(file.token)) fail("INVALID_ARGUMENT");
      const fd = await fs.promises.open(
        path.join(root, ".unitag-upload-" + file.token),
        fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW,
      );
      try {
        const st = await fd.stat();
        if (
          !st.isFile() ||
          st.size !== file.size ||
          (st.mode & 0o077) !== 0 ||
          st.uid !== process.getuid()
        )
          fail("FORBIDDEN");
        const name = path.posix.basename(file.relativePath);
        async function* chunks() {
          let pos = 0;
          while (pos < st.size) {
            const chunk = Buffer.allocUnsafe(Math.min(262144, st.size - pos));
            const { bytesRead } = await fd.read(chunk, 0, chunk.length, pos);
            if (!bytesRead) fail("NOT_FOUND");
            pos += bytesRead;
            yield chunk.subarray(0, bytesRead);
          }
        }
        const ref = await ctx.attachments.saveFileStream({
          data: chunks(),
          name,
        });
        content.push(
          { type: "file", attachment: ref },
          { type: "text", text: "Attached file: " + file.relativePath },
        );
        if (
          /\.(txt|md|csv|json)$/i.test(name) &&
          st.size > 0 &&
          st.size <= 65536
        ) {
          const buf = Buffer.alloc(st.size);
          const { bytesRead } = await fd.read(buf, 0, buf.length, 0);
          if (bytesRead === buf.length) {
            let text;
            try {
              text = new TextDecoder("utf-8", { fatal: true }).decode(buf);
            } catch {}
            if (text)
              content.push({
                type: "text",
                text: "Attached document (" + name + "):\n" + text,
              });
          }
        }
      } finally {
        await fd.close();
      }
    }
    const images = (p.images ?? []).filter((i) => i.type === "image");
    for (const file of (p.images ?? []).filter((i) => i.type === "file")) {
      const ref = await ctx.attachments.admitEncodedFile({
        data: file.content,
        name: file.fileName,
      });
      content.push({ type: "file", attachment: ref });
      if (
        [
          "text/plain",
          "text/markdown",
          "text/csv",
          "application/json",
        ].includes(file.mimeType) &&
        ref.bytes <= 65536
      ) {
        try {
          const value = new TextDecoder("utf-8", { fatal: true }).decode(
            Buffer.from(file.content, "base64"),
          );
          content.push({
            type: "text",
            text: "Attached document (" + ref.name + "):\n" + value,
          });
        } catch {
          /* A binary document still has a durable file receipt. */
        }
      }
    }
    if (images.length) {
      let refs;
      try {
        refs = await admitEncodedImages(
          ctx.attachments,
          images.map((i) => ({
            data: i.content,
            mediaType: i.mimeType,
            name: i.fileName,
          })),
        );
      } catch {
        fail("INVALID_ARGUMENT");
      }
      content.push(
        ...refs.map((attachment) => ({ type: "image", attachment })),
      );
    }
    const message = createUserMessage({ source: { kind: "user" }, content });
    inputs.set(p.run, message.id);
    a.followup(message);
  } catch (e) {
    inputs.delete(p.run);
    setupJobs.delete(s.id);
    active.delete(s.id);
    throw e;
  }
  // Keep the execution owned by the runtime rather than by a browser request.
  void (async () => {
    let status = "unknown";
    let assistantSeq;
    try {
      await a.whenIdle();
      if (await ctx.sessions.flush(s)) {
        for (let i = s.seq - 1; i >= from; i--) {
          const e = s.eventAt(i);
          if (e.type === "turn/end") {
            status =
              { completed: "completed", aborted: "cancelled" }[
                e.data.reason?.kind
              ] ?? "failed";
            if (status === "completed" && Number.isSafeInteger(e.data.turn)) {
              for (let j=i-1;j>=from;j--) {
                const row=s.eventAt(j);
                if (row.type==="turn/start" || row.type==="turn/end") break;
                if (row.type!=="assistant/message" || row.data.turn!==e.data.turn) continue;
                const blocks=row.data.message?.content;
                if (Array.isArray(blocks) && !blocks.some(b=>b.type==="tool-call") &&
                    blocks.some(b=>b.type==="text" && b.text)) assistantSeq=row.seq;
                break;
              }
            }
            break;
          }
        }
      }
    } finally {
      withdraw(p.run);
      setupJobs.delete(s.id);
      inputs.delete(p.run);
      active.delete(s.id);
      send({ event: "end", run: p.run, status, assistantSeq });
    }
  })().catch(() => {});
  return {};
}
try {
  for await (const line of readline.createInterface({ input: process.stdin })) {
    let q;
    try {
      q = JSON.parse(line);
      send({ id: q.id, result: await dispatch(q.method, q.params) });
    } catch (e) {
      send({
        id: q?.id,
        error: [
          "INVALID_ARGUMENT",
          "FORBIDDEN",
          "NOT_FOUND",
          "BUSY",
          "NOT_ACTIVE",
          "UNSUPPORTED",
          "CONFLICT",
        ].includes(e.code)
          ? e.code
          : "DISPATCH_UNKNOWN",
      });
    }
  }
} finally {
  closeShell?.();
  for (const item of approvals.values()) item.finish("unavailable");
  questions.withdraw();
  model.setTurnKey(undefined);
  await shutdown?.shutdown(0);
}
