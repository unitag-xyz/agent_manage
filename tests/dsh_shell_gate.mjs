import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {registerShell,shellAvailable} from "../agent_manage/adapters/dsh/v0_2_2_rc1/project_shell.mjs";
const root=fs.mkdtempSync(path.join(os.tmpdir(),"shell-case-")),tools=new Map(),gates=new Map();
const roots=new Map([["a",root],["b",root]]);
const ctx={tools:{register:(t,g)=>{tools.set(t.name,t);gates.set(t.name,g);}},
  approval:{request:()=>assert.fail("Ordinary instance Shell must not request approval")}};
const close=registerShell(ctx,t=>t,roots,{available:()=>true,validRoot:r=>fs.realpathSync(r)===r});
const run=async(name,args,id="a",signal)=>JSON.parse((await tools.get(name).execute(args,{agent:{session:{id}},callId:"t",signal})).result);
try {
  assert.equal(shellAvailable(),false);
  assert.equal(gates.get("exec").when({agent:{session:{id:"unknown"}}}),false);
  const r=await run("exec",{command:"printf 'hello' > marker; pwd -P"});
  assert.equal(r.status,"completed");assert.equal(r.stdout.trim(),root);assert.equal(fs.readFileSync(path.join(root,"marker"),"utf8"),"hello");
  await assert.rejects(run("exec",{command:"touch forbidden"},"unknown"),/No bound/);
  await assert.rejects(run("exec",{command:"touch forbidden"},"a",AbortSignal.abort()),/cancel/i);
  assert.ok(!fs.existsSync(path.join(root,"forbidden")));
  const j=await run("exec",{command:"exec sleep 30",background:true});assert.equal(j.status,"running");
  await assert.rejects(run("process",{jobId:j.jobId},"b"));
  assert.deepEqual((await run("process",{action:"list"},"b")).jobs,[]);
  assert.ok((await run("process",{action:"list"})).jobs.some(x=>x.jobId===j.jobId));
  await assert.rejects(run("process",{jobId:j.jobId,action:"write",data:"x"}),/stdin/i);
  const reader=await run("exec",{command:"cat",background:true,stdin:true});
  await assert.rejects(run("process",{jobId:reader.jobId,action:"submit",data:"wrong"},"b"));
  await run("process",{jobId:reader.jobId,action:"submit",data:"from-chat"});
  await run("process",{jobId:reader.jobId,action:"eof"});
  let readback;
  for(let i=0;i<100;i++){readback=await run("process",{jobId:reader.jobId,action:"log"});
    if(readback.status!=="running")break;await new Promise(r=>setTimeout(r,10));}
  assert.equal(readback.status,"completed");assert.equal(readback.stdout,"from-chat\n");
  assert.equal(close.running(),true);
  await run("process",{jobId:j.jobId,action:"cancel"});
  const slow=await run("exec",{command:"sleep 30",timeoutMs:150});
  assert.equal(slow.status,"timed_out");assert.equal((await run("process",{jobId:j.jobId})).status,"cancelled");
  assert.equal((await run("exec",{command:"exit 17"})).exitCode,17);
  assert.equal((await run("exec",{command:"yes x | head -c 25000"})).truncated,true);
} finally {close();fs.rmSync(root,{recursive:true,force:true});}
