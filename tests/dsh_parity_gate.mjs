import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import http from "node:http";
import { registerWorkspace } from "../agent_manage/adapters/dsh/v0_2_2_rc1/workspace.mjs";
import { installedInstructions } from "../agent_manage/adapters/dsh/v0_2_2_rc1/environment.mjs";
import { registerProjectTools, fetchPublic } from "../agent_manage/adapters/dsh/v0_2_2_rc1/project_tools.mjs";
import { publishHtml } from "../agent_manage/adapters/dsh/v0_2_2_rc1/static_site.mjs";
import { createHash } from "node:crypto";
import { registerHostTools } from "../agent_manage/adapters/dsh/v0_2_2_rc1/host_tools.mjs";
import { registerSessionTools } from "../agent_manage/adapters/dsh/v0_2_2_rc1/session_tools.mjs";
import { registerImageTool } from "../agent_manage/adapters/dsh/v0_2_2_rc1/image_tool.mjs";

const root = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-parity-"));
try {
  const tools = new Map();
  const ctx = {tools: {register: (t, options) => tools.set(t.name, [t, options])}};
  registerWorkspace(ctx, t => t, new Map([["session", root]]));
  const call = async (name, args) => JSON.parse((await tools.get(name)[0].execute(args, {agent:{session:{id:"session"}}})).result);
  const other=path.join(root,"second-agent");
  fs.mkdirSync(other);
  registerProjectTools(ctx,t=>t,new Map([["session",root],["second",other]]),null);
  assert.deepEqual((await call("workspace_list",{})).items,[]);
  fs.mkdirSync(path.join(root,"projects"));fs.writeFileSync(path.join(root,"projects","a.txt"),"listed");
  fs.symlinkSync(other,path.join(root,"projects","other"));
  assert.deepEqual((await call("workspace_list",{})).items,[{name:"a.txt",type:"file"}]);
  await assert.rejects(call("workspace_list",{path:"projects/other"}));
  await call("memory_save",{note:"remember the green kettle"});
  const hit=(await call("memory_search",{query:"GREEN KETTLE"})).items[0];
  assert.match((await call("memory_get",{path:hit.path})).text,/green kettle/);
  const isolated=await tools.get("memory_search")[0].execute({query:"kettle"},{agent:{session:{id:"second"}}});
  assert.deepEqual(JSON.parse(isolated.result).items,[]);
  assert.ok(!tools.has("web_fetch"));
  assert.equal((await call("runtime_info",{})).unrestrictedShell,false);
  const journal=[{type:"user/message",role:"user",text:"first"},{type:"tool/result"},
    {type:"assistant/message",role:"assistant",text:"last"}];
  registerSessionTools({...ctx,get:()=>undefined},t=>t,new Map([["session",root]]),
    e=>({role:e.role,content:[{type:"text",text:e.text}]}));
  const native={status:"running",session:{id:"session",seq:journal.length,eventAt:i=>journal[i]}};
  const history=args=>tools.get("sessions_history")[0].execute(args,{agent:native}).then(x=>JSON.parse(x.result));
  const latest=await history({limit:1});
  assert.deepEqual(latest.items,[{role:"assistant",text:"last"}]);
  assert.deepEqual((await history({before:latest.nextBefore})).items,[{role:"user",text:"first"}]);
  assert.equal(JSON.parse((await tools.get("session_status")[0].execute({},{agent:native})).result).status,"running");
  const elsewhere={status:"idle",session:{id:"other",seq:1,eventAt:()=>({type:"user/message",role:"user",text:"private target"})}};
  let roster=[{ref:"opaque",agent:elsewhere,name:"beta"}],permit=false;
  registerSessionTools({...ctx,approval:{request:async()=>permit?"allowed-once":"denied"}},t=>t,new Map([["session",root]]),
    e=>({role:e.role,content:[{type:"text",text:e.text}]}),{list:()=>roster});
  const visible=JSON.parse((await tools.get("sessions_list")[0].execute({},{agent:native})).result);
  assert.equal(visible.items[0].agent,"beta");assert.ok(!JSON.stringify(visible).includes("private target"));
  await assert.rejects(history({sessionRef:"opaque"}));permit=true;
  assert.equal((await history({sessionRef:"opaque"})).items[0].text,"private target");
  roster=[];await assert.rejects(history({sessionRef:"opaque"}));await assert.rejects(history({sessionRef:"other"}));
  await assert.rejects(tools.get("sessions_history")[0].execute({}, {agent:{session:{id:"other"}}}));
  const policy={catalog:"https://catalog.invalid/",shop:"https://shop.invalid/v1",default:"https://default.invalid/v1",quality:"low"};
  let shopModel=true, imageCalls=0, failProvider=false;
  const png=Buffer.concat([Buffer.from("89504e470d0a1a0a","hex"),Buffer.alloc(9*1024*1024)]);
  const imageContext={...ctx,approval:{request:async()=>assert.fail("unexpected image approval")},
    attachments:{saveFile:async x=>{
      assert.equal(x.name,"generated.png");
      assert.deepEqual(Buffer.from(x.data),png);
      return {attachmentId:"fixture",name:x.name,bytes:x.data.length};
    }}};
  const active = new Map([["session","run1"],["other","outside"]]);
  registerImageTool(imageContext,t=>t,new Map([["session",root]]),policy,"fixture",active,async(url,opts)=>{
    assert.equal(opts.redirect,"error");
    if(url===policy.catalog) {
      assert.ok(!opts.headers);return Response.json({content:{models:{providers:{openai:{models:shopModel?[{id:"gpt-image-2"}]:[]}}}}});
    }
    assert.equal(url,(shopModel?policy.shop:policy.default)+"/images/generations");
    assert.equal(opts.headers.Authorization,"Bearer fixture");
    assert.deepEqual(JSON.parse(opts.body),{model:"gpt-image-2",prompt:"test",n:1,quality:"low",output_format:"png"});
    imageCalls++;
    if(failProvider) return new Response(null,{status:503});
    return Response.json({data:[{b64_json:png.toString("base64")}]});
  });
  const generate=()=>tools.get("image_generate")[0].execute({prompt:"test"},{agent:native});
  await assert.rejects(tools.get("image_generate")[0].execute({prompt:"test"},{agent:{session:{id:"other"}}}));
  assert.equal(imageCalls,0);
  const generated=await generate();
  assert.equal(generated.attachment.bytes,png.length);
  assert.equal(tools.get("image_generate")[0].output.render({},generated)[0].type,"file");
  shopModel=false;await generate();assert.equal(imageCalls,2);
  failProvider=true;
  await assert.rejects(generate(),/HTTP 503/);
  await assert.rejects(generate(),/new user turn/);
  assert.equal(imageCalls,3);
  active.set("session","run2");
  failProvider=false;
  await generate();
  assert.equal(imageCalls,4);
  active.delete("session");
  await assert.rejects(generate());
  assert.equal(imageCalls,4);
  const proxyServer=http.createServer((req,res)=>{
    if(req.url.endsWith("/old") || req.url.endsWith("/loop") || req.url.endsWith("/private")){
      res.writeHead(302,{Location:req.url.endsWith("/old")?"/page":req.url.endsWith("/loop")?"/loop":"http://localhost/"});res.end();return;
    }
    assert.equal(req.url,"http://public.example.org/page");
    res.writeHead(200,{"Content-Type":"text/plain"});res.end("from test proxy");
  });
  await new Promise(r=>proxyServer.listen(0,"127.0.0.1",r));
  try {
    const proxy="http://127.0.0.1:"+proxyServer.address().port;
    const doc=await fetchPublic("http://public.example.org/page",proxy);
    assert.equal(doc.text,"from test proxy");
    assert.equal((await fetchPublic("http://public.example.org/old",proxy,undefined,true)).source,"http://public.example.org/page");
    for(const suffix of ["loop","private"]) await assert.rejects(fetchPublic("http://public.example.org/"+suffix,proxy,undefined,true));
    await assert.rejects(fetchPublic("http://public.example.org/old",proxy));
    for(const url of ["http://127.0.0.1/","http://localhost/","file:///etc/passwd","https://user:pass@example.org"])
      await assert.rejects(fetchPublic(url,proxy));
  } finally { await new Promise(r=>proxyServer.close(r)); }
  const note = installedInstructions(root, "https://example.dola.site/");
  assert.match(note, /https:\/\/example\.dola\.site\//);
  assert.doesNotMatch(note, /TOOLS\.md/);
  assert.doesNotMatch(installedInstructions(root, "https://user:secret@example.org/?key=private"), /secret|private@example|key=private/);
  assert.match(note, /platform-skills\/nginx-delivery/);
  assert.match((await call("workspace_read", {path:"platform-skills/dola-widget/SKILL.md"})).text, /dola-widget/);
  const made = await call("workspace_write",{path:"projects/example.txt",text:"abc def",sha256:"absent"});
  await call("workspace_edit",{path:"projects/example.txt",before:"abc",after:"hello",sha256:made.sha256});
  assert.equal((await call("workspace_read",{path:"projects/example.txt"})).text,"hello def");
  await assert.rejects(call("workspace_edit",{path:"projects/example.txt",before:"def",after:"bye",sha256:made.sha256}));
  await assert.rejects(call("workspace_write",{path:"platform-skills/dola-widget/SKILL.md",text:"bad",sha256:"absent"}));
  await assert.rejects(call("workspace_read",{path:"platform-skills/../chat2.json"}));
  const ws=path.join(root,"agents","alpha","workspace");
  fs.mkdirSync(path.join(ws,"projects"),{recursive:true});
  fs.mkdirSync(path.join(root,"skills","local"),{recursive:true});
  fs.writeFileSync(path.join(root,"skills","local","SKILL.md"),"shared skill");
  registerProjectTools(ctx,t=>t,new Map([["session",ws]]),null);
  registerWorkspace(ctx,t=>t,new Map([["session",ws]]));
  assert.ok((await call("skills_list",{})).paths.includes("instance-skills/local/SKILL.md"));
  assert.equal((await call("workspace_read",{path:"instance-skills/local/SKILL.md"})).text,"shared skill");
  await assert.rejects(call("workspace_read",{path:"instance-skills/local/../../chat2.json"}));
  const html="<title>demo</title>";
  fs.writeFileSync(path.join(ws,"projects","page.html"),html);
  const a={path:"projects/page.html",sha256:createHash("sha256").update(html).digest("hex"),id:"demo",version:1,kind:"widget"};
  const publish=(approval,verify)=>publishHtml(ws,"https://alpha.dola.site/",a,async()=>approval,verify);
  await assert.rejects(publish("rejected",null));
  assert.ok(!fs.existsSync(path.join(root,"workspace/public")));
  const result=await publish("allowed-once",null);
  assert.equal(result.verified,false);
  assert.equal(fs.readFileSync(path.join(root,"workspace/public",result.src),"utf8"),html);
  assert.equal((await publish("allowed-once",async()=>({sha256:a.sha256}))).verified,true);
  fs.writeFileSync(path.join(ws,a.path),"changed");
  await assert.rejects(publish("allowed-once",null));
  const sock=path.join(root,"test.sock"), missing=path.join(root,"absent.sock");
  let decision="rejected", mutations=0;
  const server=http.createServer(async(req,res)=>{
    assert.equal(req.url,"/v1/instance-profile");
    if(req.method==="PATCH"){
      const chunks=[];for await(const chunk of req) chunks.push(chunk);
      assert.deepEqual(JSON.parse(Buffer.concat(chunks)),{friendlyName:"new"});
      mutations++;
    }
    res.end(JSON.stringify({ok:true,result:{friendlyName:mutations?"new":"old"}}));
  });
  await new Promise(r=>server.listen(sock,r));
  try {
    registerHostTools({...ctx,approval:{request:async()=>decision}},t=>t,new Map([["session",root]]),{profile:sock,preview:missing});
    assert.ok(!tools.get("browser_preview")[1].when({agent:{session:{id:"session"}}}));
    assert.equal((await call("instance_profile_get",{})).friendlyName,"old");
    await assert.rejects(call("instance_profile_update",{friendlyName:"new"}));
    assert.equal(mutations,0);
    decision="allowed-once";
    assert.equal((await call("instance_profile_update",{friendlyName:"new"})).friendlyName,"new");
  } finally {await new Promise(r=>server.close(r));}
  a.sha256=createHash("sha256").update("changed").digest("hex");
  await assert.rejects(publish("allowed-once",null));
  console.log("platform context, read-only shared skills, scoped editing passed");
} finally { fs.rmSync(root,{recursive:true,force:true}); }
