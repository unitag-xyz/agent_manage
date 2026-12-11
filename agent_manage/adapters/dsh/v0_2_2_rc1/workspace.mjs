import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
import { promisify } from "node:util";
import { MAX_DELIVERY_BYTES } from "./resources.mjs";
import { platformSkill, platformSkills } from "./shared_skills.mjs";

const hash = (b) => createHash("sha256").update(b).digest("hex");
const read = promisify(fs.read);
async function* fileChunks(fd, size, signal) {
  for (let pos = 0; pos < size;) {
    signal?.throwIfAborted();
    const buf = Buffer.allocUnsafe(Math.min(262144, size - pos));
    const {bytesRead} = await read(fd, buf, 0, buf.length, pos);
    if (!bytesRead) throw Error("File changed during delivery");
    pos += bytesRead;
    yield buf.subarray(0, bytesRead);
  }
}

export function workspaceFile(root, relative, write = false, create = false, limit = 262144) {
  if (typeof relative !== "string" || relative.length > 240 ||
      !relative.split("/").every(p => /^[a-zA-Z0-9_][-a-zA-Z0-9_. ]*$/.test(p)))
    throw Error("Expected a workspace-relative source path");
  let parent = root;
  for (const part of relative.split("/").slice(0,-1)) {
    parent = path.join(parent, part);
    if (write && !fs.existsSync(parent)) fs.mkdirSync(parent, {mode:0o700});
    const st = fs.lstatSync(parent);
    if (!st.isDirectory() || st.isSymbolicLink()) throw Error("Linked directory refused");
  }
  const target = path.join(parent, relative.split("/").at(-1));
  const fd = fs.openSync(target, fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK |
    (write ? fs.constants.O_RDWR : fs.constants.O_RDONLY) |
    (create ? fs.constants.O_CREAT | fs.constants.O_EXCL : 0),0o600);
  const st = fs.fstatSync(fd);
  if (!st.isFile() || st.nlink !== 1 || st.size > limit) {
    fs.closeSync(fd); throw Error("Expected a bounded source file");
  }
  return fd;
}

export function skillIndex(root) {
  const dir = path.join(root,"skills");
  if (!fs.existsSync(dir) || fs.lstatSync(dir).isSymbolicLink()) return [];
  return fs.readdirSync(dir).filter(name => /^[-a-zA-Z0-9_]+$/.test(name)).filter(name => {
    try { const fd = workspaceFile(root,"skills/"+name+"/SKILL.md"); fs.closeSync(fd); return true; }
    catch { return false; }
  });
}

export function registerWorkspace(ctx, defineTool, roots) {
  const text = {type:"string",required:true};
  for (const [name, parameters] of [
    ["workspace_read",{path:text,offset:{type:"integer"}}],
    ["workspace_write",{path:text,text,sha256:text}],
    ["workspace_edit",{path:text,before:text,after:text,sha256:text}],
    ["workspace_deliver",{path:text}],
  ]) ctx.tools.register(defineTool({
    name, parameters,
    description: name === "workspace_write" ?
      "Write a project source under projects/. Pass the last read sha256, or absent for a new file. Maximum 256 KiB. No shell or secrets." :
      name === "workspace_read" ? "Read a scoped Skill, instructions or project source in 4096-character pages." :
      name === "workspace_edit" ? "Replace one unique exact span of a projects/ file with a matching sha256." :
      "Send an existing projects/ file (including images) up to 64 MiB to this chat. Do not inline base64. Does not publish or run it.",
    output: {
      schema:{type:"object",properties:{result:text,
        attachment:{type:"object",properties:{
          attachmentId:text,name:text,bytes:{type:"integer",required:true}
        },additionalProperties:false}},additionalProperties:false},
      render:(_a,r)=>[{type:"text",text:r.result},...(r.attachment?[{type:"file",attachment:r.attachment}]:[])],
    },
    async execute(args, exec) {
      const root = roots.get(exec.agent?.session.id);
      if (!root) throw Error("No bound workspace");
      const platform = name === "workspace_read" && platformSkill(args.path);
      const common = name === "workspace_read" && instanceSkillRoot(root) &&
        /^instance-skills\/[A-Za-z0-9_-]+\/.+/.test(args.path);
      if ((!platform && !common && !/^(?:skills\/|docs\/|references\/|projects\/|(?:AGENTS|TOOLS|README|SOUL|IDENTITY|USER|MEMORY)\.md$)/.test(args.path)) ||
          /(?:secret|credential|password|auth-profiles|\.env)/i.test(args.path))
        throw Error("Expected template instructions or project source");
      const writable = args.path.startsWith("projects/");
      if (name !== "workspace_read" && !writable) throw Error("Write or deliver only projects/");
      if (name === "workspace_write" && (typeof args.text !== "string" || Buffer.byteLength(args.text)>262144))
        throw Error("Invalid content");
      const create = name === "workspace_write" && args.sha256 === "absent";
      const fd = platform ? workspaceFile(path.dirname(platform),"SKILL.md") : common ?
        workspaceFile(instanceSkillRoot(root),"skills/"+args.path.slice("instance-skills/".length)) :
        workspaceFile(root,args.path,name === "workspace_write" || name === "workspace_edit",create,
          name === "workspace_deliver" ? MAX_DELIVERY_BYTES : undefined);
      try {
        if (name === "workspace_deliver") {
          const before = fs.fstatSync(fd);
          if (before.size > MAX_DELIVERY_BYTES) throw Error("File exceeds 64 MiB");
          const fileName = path.basename(args.path);
          const attachment = await ctx.attachments.saveFileStream({
            data:fileChunks(fd, before.size, exec.signal), name:fileName,
          });
          const after = fs.fstatSync(fd);
          if (before.ctimeMs !== after.ctimeMs || before.size !== after.size || attachment.bytes !== before.size)
            throw Error("File changed during delivery");
          return {result:JSON.stringify({fileName,bytes:attachment.bytes}),attachment};
        }
        const bytes = fs.readFileSync(fd);
        const digest = hash(bytes);
        if (name === "workspace_read") {
          const source = bytes.toString("utf8");
          const offset = args.offset ?? 0;
          if (!Number.isInteger(offset) || offset < 0 || offset > source.length) throw Error("Invalid offset");
          let end = Math.min(offset+4096,source.length);
          if (end < source.length && /[\uD800-\uDBFF]/.test(source[end-1])) end--;
          return {result:JSON.stringify({text:source.slice(offset,end),
            sha256:digest,nextOffset:end<source.length?end:null})};
        }
        if (name === "workspace_write" || name === "workspace_edit") {
          let replacement = args.text;
          if (name === "workspace_edit") {
            const source = new TextDecoder("utf-8",{fatal:true}).decode(bytes);
            const at = typeof args.before === "string" && args.before ? source.indexOf(args.before) : -1;
            if (at < 0 || source.indexOf(args.before,at+1) !== -1 || typeof args.after !== "string")
              throw Error("Expected one exact match");
            replacement = source.slice(0,at) + args.after + source.slice(at+args.before.length);
          }
          if (typeof replacement !== "string" || Buffer.byteLength(replacement)>262144 ||
              args.sha256 !== digest && !create)
            throw Error("File changed or invalid content");
          fs.ftruncateSync(fd,0);
          fs.writeSync(fd,replacement,0,"utf8");
          return {result:JSON.stringify({sha256:hash(Buffer.from(replacement))})};
        }
      } finally { fs.closeSync(fd); }
    },
  }),{when:({agent})=>roots.has(agent.session.id)});
}

function instanceSkillRoot(root) {
  return path.basename(root)==="workspace" && path.basename(path.resolve(root,"../.."))==="agents"
    ? path.resolve(root,"../../..") : null;
}

export function visibleSkills(root) {
  const instance=instanceSkillRoot(root);
  return [...skillIndex(root).map(id=>"skills/"+id+"/SKILL.md"),
    ...(instance ? skillIndex(instance).map(id=>"instance-skills/"+id+"/SKILL.md") : []),
    ...platformSkills.filter(platformSkill)];
}
