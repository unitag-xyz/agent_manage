import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";

const hash = (b) => createHash("sha256").update(b).digest("hex");
export function workspaceFile(root, relative, write = false, create = false) {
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
  if (!st.isFile() || st.nlink !== 1 || st.size > 262144) {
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
    ["workspace_deliver",{path:text}],
  ]) ctx.tools.register(defineTool({
    name, parameters,
    description: name === "workspace_write" ?
      "Write a project source under projects/. Pass the last read sha256, or absent for a new file. Maximum 256 KiB. No shell or secrets." :
      name === "workspace_read" ? "Read a scoped package Skill or project source in 4096-character pages." :
      "Deliver an existing projects/ source file as an authorized downloadable attachment. Does not publish or run it.",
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
      if (!/^(?:skills\/|docs\/|references\/|projects\/|(?:AGENTS|TOOLS|README|SOUL|IDENTITY)\.md$)/.test(args.path) ||
          /(?:secret|credential|password|auth-profiles|\.env)/i.test(args.path))
        throw Error("Expected template instructions or project source");
      const writable = args.path.startsWith("projects/");
      if (name !== "workspace_read" && !writable) throw Error("Write or deliver only projects/");
      if (name === "workspace_write" && (typeof args.text !== "string" || Buffer.byteLength(args.text)>262144))
        throw Error("Invalid content");
      const create = name === "workspace_write" && args.sha256 === "absent";
      const fd = workspaceFile(root,args.path,name === "workspace_write",create);
      try {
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
        if (name === "workspace_write") {
          if (typeof args.text !== "string" || Buffer.byteLength(args.text)>262144 ||
              args.sha256 !== digest && !create)
            throw Error("File changed or invalid content");
          fs.ftruncateSync(fd,0);
          fs.writeSync(fd,args.text,0,"utf8");
          return {result:JSON.stringify({sha256:hash(Buffer.from(args.text))})};
        }
        const attachment = await ctx.attachments.saveFile({data:bytes,name:path.basename(args.path)});
        return {result:JSON.stringify({fileName:path.basename(args.path),bytes:bytes.length}),attachment};
      } finally { fs.closeSync(fd); }
    },
  }),{when:({agent})=>roots.has(agent.session.id)});
}
