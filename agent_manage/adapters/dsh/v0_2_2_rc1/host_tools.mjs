import fs from "node:fs";
import http from "node:http";
import {workspaceFile} from "./workspace.mjs";

const previewSocket="/run/preview/preview.sock";
const profileSocket="/run/unitag-instance-profile/profile.sock";
const str={type:"string",required:true};
const activeSocket=p=>fs.lstatSync(p,{throwIfNoEntry:false})?.isSocket()===true;

function request(socketPath,path,method,body,limit,signal) {
  return new Promise((resolve,reject)=>{
    const req=http.request({socketPath,path,method,agent:false,signal,
      headers:body?{"Content-Type":"application/json"}:{}},res=>{
      let size=0;
      const chunks=[];
      res.on("error",reject);
      res.on("data",chunk=>{
        if ((size+=chunk.length)>limit) req.destroy(Error("Service response too large"));
        else chunks.push(chunk);
      });
      res.on("end",()=>{
        if (res.statusCode!==200) return reject(Error("Instance service returned HTTP "+res.statusCode));
        try {resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));} catch {reject(Error("Invalid instance service response"));}
      });
    });
    req.on("error",reject);
    const timer=setTimeout(()=>req.destroy(Error("Instance service deadline exceeded")),15000);
    req.once("close",()=>clearTimeout(timer));
    req.end(body?JSON.stringify(body):undefined);
  });
}

export function registerHostTools(ctx,defineTool,roots,{preview=previewSocket,profile=profileSocket}={}) {
  const add=(tool,socket)=>ctx.tools.register(defineTool(tool),{when:({agent})=>roots.has(agent.session.id)&&activeSocket(socket)});
  const output={schema:{type:"object",properties:{result:str},additionalProperties:false},
    render:(_a,r)=>[{type:"text",text:r.result}]};
  for (const update of [false,true]) {
    const name=update?"instance_profile_update":"instance_profile_get";
    add({name,description:update?"Edit the public profile of this instance after one-time approval.":"Read this instance's public profile.",
      parameters:update?Object.fromEntries(["friendlyName","description","iconUrl"].map(k=>[k,{type:"string"}])):{}, output,
      async execute(a,e) {
        if (!roots.has(e.agent?.session.id)||!activeSocket(profile)) throw Error("Instance profile unavailable");
        const fields=Object.fromEntries(Object.entries(a).filter(([k,v])=>["friendlyName","description","iconUrl"].includes(k)&&typeof v==="string"));
        if (update && (!Object.keys(fields).length || await ctx.approval.request({agent:e.agent,callId:e.callId,
          signal:e.signal,toolName:name,reason:"Change this instance's public profile"})!=="allowed-once")) throw Error("Update not approved");
        const reply=await request(profile,"/v1/instance-profile",update?"PATCH":"GET",update?fields:null,32768,e.signal);
        if (reply?.ok!==true || !Object.hasOwn(reply,"result")) throw Error("Invalid instance profile");
        return {result:JSON.stringify(reply.result)};
      }},profile);
  }
  add({name:"browser_preview",description:"Render a single project HTML file in an isolated offline Chromium and return a JPEG. JavaScript and external resources are disabled. This is not a live website test.",
    parameters:{path:str,viewport:{type:"string"}},output:{
      schema:{type:"object",properties:{result:str,attachment:{type:"object",properties:{
        attachmentId:str,name:str,bytes:{type:"integer",required:true}},additionalProperties:false}},additionalProperties:false},
      render:(_a,r)=>[{type:"text",text:r.result},{type:"file",attachment:r.attachment}]},
    async execute(a,e) {
      const root=roots.get(e.agent?.session.id),viewport=a.viewport??"desktop";
      if (!root || !activeSocket(preview) || !/^projects\/.+\.html$/.test(a.path) || !["desktop","mobile"].includes(viewport))
        throw Error("Expected a bound project HTML file and preview service");
      const fd=workspaceFile(root,a.path);
      let html;
      try {html=fs.readFileSync(fd,"utf8");} finally {fs.closeSync(fd);}
      const reply=await request(preview,"/v1/preview","POST",{html,viewport},700*1024,e.signal);
      if (typeof reply.title!=="string" || typeof reply.jpegBase64!=="string" || reply.jpegBase64.length>655360)
        throw Error("Invalid preview");
      const data=Buffer.from(reply.jpegBase64,"base64");
      if (data.length<4 || data.length>480*1024 || data[0]!==255 || data[1]!==216 || data.at(-2)!==255 || data.at(-1)!==217)
        throw Error("Invalid preview image");
      const saved=await ctx.attachments.saveFile({data,name:"preview-"+viewport+".jpg"});
      return {result:JSON.stringify({title:reply.title.slice(0,512),viewport,bytes:data.length}),attachment:saved};
    }},preview);
}
