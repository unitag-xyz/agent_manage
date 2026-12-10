// Run inside a client container sharing only the private renderer socket; no model or network needed.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {registerHostTools} from "../agent_manage/adapters/dsh/v0_2_2_rc1/host_tools.mjs";

const root=fs.mkdtempSync(path.join(os.tmpdir(),"preview-result-"));
const tools=new Map(), agent={session:{id:"one"}};
try {
  fs.mkdirSync(path.join(root,"projects"));
  fs.writeFileSync(path.join(root,"projects","local.html"),"<title>preview gate</title><h1>Local</h1>");
  const images=[];
  const ctx={tools:{register:(tool,options)=>tools.set(tool.name,{tool,options})},
    attachments:{saveFile:async({data,name})=>{
      assert.ok(data.length>100 && data.length<=480*1024);
      assert.ok(data.subarray(0,2).equals(Buffer.from([255,216])));
      images.push(data.length);
      return {name,bytes:data.length,attachmentId:"test-attachment"};
    }}};
  registerHostTools(ctx,t=>t,new Map([["one",root]]));
  const {tool,options}=tools.get("browser_preview");
  assert.ok(options.when({agent}));
  assert.ok(!options.when({agent:{session:{id:"other"}}}));
  for(const viewport of ["desktop","mobile"]) {
    const r=await tool.execute({viewport,path:"projects/local.html"},{agent});
    assert.equal(JSON.parse(r.result).title,"preview gate");
    assert.equal(r.attachment.name,"preview-"+viewport+".jpg");
  }
  assert.equal(images.length,2);
  console.log("Manager-to-renderer: real desktop and mobile JPEG returned",images);
} finally {fs.rmSync(root,{recursive:true,force:true});}
