import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { registerWorkspace, skillIndex } from "../agent_manage/adapters/dsh/v0_2_2_rc1/workspace.mjs";
import { deliveryRow } from "../agent_manage/adapters/dsh/v0_2_2_rc1/resources.mjs";
const root = fs.mkdtempSync(path.join(os.tmpdir(),"dsh-workspace-"));
try {
  fs.mkdirSync(path.join(root,"skills/demo"),{recursive:true});
  fs.writeFileSync(path.join(root,"skills/demo/SKILL.md"),"real skill");
  assert.deepEqual(skillIndex(root),["demo"]);
  const tools = new Map();
  const roots = new Map([["a",root]]);
  const ctx = {tools:{register:(t,filter)=>tools.set(t.name,{t,filter})},
    attachments:{saveFileStream:async v=>{
      let bytes=0;
      for await(const part of v.data) { assert.ok(part.length<=262144); bytes+=part.length; }
      return {attachmentId:"fixture",name:v.name,bytes};
    }}};
  registerWorkspace(ctx,x=>x,roots);
  const exec = {agent:{session:{id:"a"}}};
  const call = (n,p,e=exec)=>tools.get(n).t.execute(p,e);
  assert.equal(JSON.parse((await call("workspace_read",{path:"skills/demo/SKILL.md"})).result).text,"real skill");
  const content = "<!doctype html><title>DSH page</title>";
  await call("workspace_write",{path:"projects/site/index.html",sha256:"absent",text:content});
  const delivered = await call("workspace_deliver",{path:"projects/site/index.html"});
  assert.equal(delivered.attachment.name,"index.html");
  assert.equal(delivered.attachment.bytes,Buffer.byteLength(content));
  const events=[{type:"tool/call",data:{name:"workspace_deliver",callId:"c1"}}];
  const session={eventAt:i=>events[i]};
  const message={toolCallId:"c1",isError:false,content:[{type:"text"},{type:"file",attachment:delivered.attachment}]};
  const result={type:"tool/result",seq:1,time:456,data:{message}};
  assert.deepEqual(deliveryRow(session,result).content,[{type:"fileRef",index:1,fileName:"index.html",
    mimeType:"text/html",sizeBytes:Buffer.byteLength(content)}]);
  message.isError=true;
  assert.equal(deliveryRow(session,result),undefined);
  message.isError=false;
  events[0].data.name="workspace_read";
  assert.equal(deliveryRow(session,result),undefined);
  events[0].data.name="image_generate";
  message.content=[{type:"image",attachment:{name:"generated.png",mediaType:"image/png",bytes:42}}];
  assert.equal(deliveryRow(session,result).content[0].type,"imageRef");
  events.push({type:"turn/end"});
  assert.equal(deliveryRow(session,{...result,seq:2}),undefined);
  message.toolCallId="other";
  assert.equal(deliveryRow(session,result),undefined);
  const large="projects/site/large.png";
  fs.writeFileSync(path.join(root,large),"");
  fs.truncateSync(path.join(root,large),64*1024*1024);
  assert.equal((await call("workspace_deliver",{path:large})).attachment.bytes,64*1024*1024);
  await assert.rejects(call("workspace_read",{path:large}));
  fs.truncateSync(path.join(root,large),64*1024*1024+1);
  await assert.rejects(call("workspace_deliver",{path:large}));
  await assert.rejects(call("workspace_deliver",{path:"skills/demo/SKILL.md"}));
  fs.symlinkSync(path.join(root,large),path.join(root,"projects/sym.png"));
  await assert.rejects(call("workspace_deliver",{path:"projects/sym.png"}));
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
