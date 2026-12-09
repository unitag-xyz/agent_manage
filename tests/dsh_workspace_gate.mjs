import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { registerWorkspace, skillIndex } from "../agent_manage/adapters/dsh/v0_2_2_rc1/workspace.mjs";
const root = fs.mkdtempSync(path.join(os.tmpdir(),"dsh-workspace-"));
try {
  fs.mkdirSync(path.join(root,"skills/demo"),{recursive:true});
  fs.writeFileSync(path.join(root,"skills/demo/SKILL.md"),"real skill");
  assert.deepEqual(skillIndex(root),["demo"]);
  const tools = new Map();
  const roots = new Map([["a",root]]);
  const ctx = {tools:{register:(t,filter)=>tools.set(t.name,{t,filter})},
    attachments:{saveFile:async v=>({attachmentId:"fixture",name:v.name,bytes:v.data.length})}};
  registerWorkspace(ctx,x=>x,roots);
  const exec = {agent:{session:{id:"a"}}};
  const call = (n,p,e=exec)=>tools.get(n).t.execute(p,e);
  assert.equal(JSON.parse((await call("workspace_read",{path:"skills/demo/SKILL.md"})).result).text,"real skill");
  const content = "<!doctype html><title>DSH page</title>";
  await call("workspace_write",{path:"projects/site/index.html",sha256:"absent",text:content});
  const delivered = await call("workspace_deliver",{path:"projects/site/index.html"});
  assert.equal(delivered.attachment.name,"index.html");
  assert.equal(delivered.attachment.bytes,Buffer.byteLength(content));
  await assert.rejects(call("workspace_write",{path:"AGENTS.md",text:"bad",sha256:"absent"}));
  await assert.rejects(call("workspace_read",{path:"../other/secret.json"}));
  await assert.rejects(call("workspace_read",{path:"projects/site/index.html"},{agent:{session:{id:"b"}}}));
  fs.symlinkSync("/etc",path.join(root,"projects/escape"));
  await assert.rejects(call("workspace_read",{path:"projects/escape/passwd"}));
  await assert.rejects(call("workspace_write",{path:"projects/site/index.html",sha256:"wrong",text:"bad"}));
  await assert.rejects(call("workspace_write",{path:"projects/site/index.html",sha256:"absent",text:"bad"}));
  assert.equal(fs.readFileSync(path.join(root,"projects/site/index.html"),"utf8"),content);
  console.log("workspace skills/read/write/deliver and scope gates passed");
} finally { fs.rmSync(root,{recursive:true,force:true}); }
