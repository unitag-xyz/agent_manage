import {spawn} from "node:child_process";
import {fileURLToPath} from "node:url";
const helper = fileURLToPath(new URL("./instance_setup.py", import.meta.url));

async function request(key, message) {
  if (!key || !/^[0-9a-f]{32}$/.test(key)) throw Error("No Host installation grant");
  const frame = JSON.stringify(message) + "\n";
  if (Buffer.byteLength(frame) > 65536) throw Error("Setup request is too large");
  return new Promise((resolve, reject) => {
    const proc = spawn("/usr/bin/python3", ["-IB", helper, key], {stdio:["pipe","pipe","ignore"], timeout:7000});
    const chunks = [];
    let size = 0;
    proc.stdout.on("data", b => {
      size += b.length;
      if (size > 65536) proc.kill(); else chunks.push(b);
    });
    proc.on("error", reject);
    proc.stdin.on("error", reject);
    proc.on("close", code => {
      try {
        if (code !== 0 || size > 65536) throw Error("Setup request rejected; check the source, attempt and guide");
        resolve(JSON.parse(Buffer.concat(chunks)));
      } catch (err) { reject(err); }
    });
    proc.stdin.end(frame);
  });
}

export function registerSetup(ctx, defineTool, jobs) {
  const str = {type: "string", required: true};
  const integer = {type: "integer"};
  for (const [name, op, description, parameters] of [
    ["setup_read", "read", "Read shipped package text or your own edit in the bound workspace. Read install.md first if present. Use nextOffset for more.", {path: str, offset: integer}],
    ["setup_edit", "edit", "Replace one exact span in a package source file. Supply its current sha256 and a unique before string. For a guide-only ZIP you can create install.sh with sha256 'absent' and empty before. No secrets.", {path: str, sha256: str, before: str, replacement: str}],
    ["setup_status", "status", "Read the bound install attempt, exit code and sanitized diagnostic. Do not poll a running job.", {}],
    ["install_bound_template", "start", "Run the prepared workspace hook once. On a known failure, edit the cause then supply its attempt number as after. Running is not verification.", {after: integer}],
  ]) {
    ctx.tools.register(defineTool({
      name, description, parameters,
      output: {
        schema: {type: "object", properties: {result: str}, additionalProperties: false},
        render: (_args, value) => [{type: "text", text: value.result}],
      },
      async execute(args, exec) {
        const result = await request(jobs.get(exec.agent?.session.id), {...args, op});
        return {result: JSON.stringify(result)};
      },
    }), {when: ({agent}) => jobs.has(agent.session.id)});
  }
}
