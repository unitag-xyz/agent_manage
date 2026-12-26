import fs from "node:fs";
import path from "node:path";
import {randomUUID} from "node:crypto";
import {spawn} from "node:child_process";

const text={type:"string",required:true};
export const shellAvailable=()=>process.platform==="linux" && process.getuid()===1000 &&
  process.geteuid()===1000 && process.getgid()===1000 && process.getegid()===1000 &&
  process.env.UNITAG_DSH_INSTANCE_SHELL==="1";
function installedRoot(root) {
  return typeof root==="string" && /^\/var\/lib\/unitag-dsh\/agents\/[A-Za-z0-9][A-Za-z0-9_-]{0,79}\/workspace$/.test(root) &&
    fs.realpathSync(root)===root && fs.statSync(root).isDirectory();
}
function environment(cwd) {
  const env={PATH:"/usr/local/bin:/usr/bin:/bin",HOME:"/home/node",LANG:"C.UTF-8",
    npm_config_cache:path.join(cwd,".cache","npm"), XDG_CACHE_HOME:path.join(cwd,".cache")};
  for(const key of ["HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","NO_PROXY","http_proxy","https_proxy","all_proxy","no_proxy",
    "NODE_USE_ENV_PROXY","NODE_EXTRA_CA_CERTS","SSL_CERT_FILE","REQUESTS_CA_BUNDLE","PLAYWRIGHT_BROWSERS_PATH","CHROMIUM_PATH"])
    if(process.env[key]) env[key]=process.env[key];
  return env;
}
function output(){
  let bytes=Buffer.alloc(0),truncated=false;
  return {push(chunk){
    const cap=16384;
    if(bytes.length+chunk.length>cap) truncated=true;
    bytes=chunk.length>=cap?Buffer.from(chunk.subarray(-cap)):
      Buffer.concat([bytes.subarray(Math.max(0,bytes.length+chunk.length-cap)),chunk]);
  },get text(){return bytes.toString("utf8");},get truncated(){return truncated;}};
}

export function registerShell(ctx,defineTool,roots,{available=shellAvailable,validRoot=installedRoot}={}) {
  const jobs=new Map();
  const view=j=>({jobId:j.id,status:j.status,...(j.exitCode!==undefined?{exitCode:j.exitCode}:{}),
    stdout:j.out.text,stderr:j.err.text,truncated:j.out.truncated||j.err.truncated});
  function stop(j,status){
    if(j.end || j.stopping) return;
    j.stopping=status;
    if(j.child.pid) try {process.kill(-j.child.pid,"SIGKILL");} catch(e){if(e.code!=="ESRCH") throw e;}
  }
  const add=(name,description,parameters,perform)=>ctx.tools.register(defineTool({name,description,parameters,
    output:{schema:{type:"object",properties:{result:text},additionalProperties:false},render:(_a,r)=>[{type:"text",text:r.result}]},
    async execute(a,e){
      const sid=e.agent?.session.id,root=roots.get(sid);
      if(!available()||!root||!validRoot(root)) throw Error("No bound DSH instance workspace");
      for(const [id,j] of jobs) if(j.end && Date.now()-j.end>300000) jobs.delete(id);
      return {result:JSON.stringify(await perform(a,e,sid,root))};
    }
  }),{when:({agent})=>available()&&roots.has(agent.session.id)});
  add("exec","Run Bash as the instance user, starting in this Agent's workspace and using the instance network. Changes apply directly. Set background:true for a service; poll or stop it with process.",
    {command:text,background:{type:"boolean"},stdin:{type:"boolean"},timeoutMs:{type:"integer"}},async(a,e,session,root)=>{
      const background=a.background===true, timeout=a.timeoutMs??(background?null:120000);
      if(typeof a.command!=="string"||!a.command.trim()||Buffer.byteLength(a.command)>8192||a.command.includes("\0")||
        (a.background!==undefined && typeof a.background!=="boolean")||
        (a.stdin!==undefined && (typeof a.stdin!=="boolean" || (a.stdin&&!background)))||
        (timeout!==null && (!Number.isSafeInteger(timeout)||timeout<100||timeout>3600000))) throw Error("Invalid command or deadline");
      if(e.signal?.aborted) throw Error("Command cancelled");
      const live=[...jobs.values()].filter(j=>!j.end);
      if(live.length>=16||live.filter(j=>j.session===session).length>=4) throw Error("Too many running commands");
      while(jobs.size>=64){const finished=[...jobs.values()].find(j=>j.end);jobs.delete(finished.id);}
      const child=spawn("/bin/bash",["--noprofile","--norc","-c",a.command],{cwd:root,env:environment(root),
        detached:true,stdio:[a.stdin?"pipe":"ignore","pipe","pipe"]});
      // A background job may exit before the next turn writes to its pipe.
      child.stdin?.on("error",()=>{});
      const j={id:randomUUID(),session,root,child,status:"running",out:output(),err:output()};jobs.set(j.id,j);
      child.stdout.on("data",x=>j.out.push(x));child.stderr.on("data",x=>j.err.push(x));
      const timer=timeout===null?null:setTimeout(()=>stop(j,"timed_out"),timeout);
      const cancel=()=>stop(j,"cancelled");
      if(!background) e.signal?.addEventListener("abort",cancel,{once:true});
      const completion=new Promise(resolve=>{
        // Even a spawn error is followed by close; never leave an unhandled error event.
        child.once("error",()=>j.err.push(Buffer.from("Could not execute instance Bash")));
        child.once("close",code=>{
          clearTimeout(timer);e.signal?.removeEventListener("abort",cancel);
          j.end=Date.now();j.exitCode=code;j.status=j.stopping??(code===0?"completed":"failed");
          resolve(view(j));
        });
      });
      return background?view(j):completion;
    });
  add("process","List this conversation's jobs, poll/log/cancel by jobId, or write/submit/eof for a background command started with stdin:true. submit adds a newline.",
    {jobId:{type:"string"},action:{type:"string"},data:{type:"string"}},async(a,_e,session,root)=>{
      if(a.action==="list") return {jobs:[...jobs.values()].filter(j=>j.session===session&&j.root===root)
        .map(j=>({jobId:j.id,status:j.status}))};
      const j=jobs.get(a.jobId);
      if(!j||j.session!==session||j.root!==root) throw Error("Unknown instance job");
      if(a.action==="cancel") stop(j,"cancelled");
      else if(["write","submit","eof"].includes(a.action)){
        const input=j.child.stdin;
        if(j.end||j.stopping||!input?.writable||input.writableEnded) throw Error("No open stdin for this job");
        if(a.action==="eof") input.end();
        else {
          if(typeof a.data!=="string"||Buffer.byteLength(a.data)>8192||input.writableLength>8192)
            throw Error("Invalid or busy stdin");
          if(!input.write(a.data+(a.action==="submit"?"\n":""))) return {...view(j),backpressure:true};
        }
      }else if(a.action!==undefined&&!["poll","log"].includes(a.action)) throw Error("Unknown process action");
      return view(j);
    });
  const close=()=>{for(const j of jobs.values()) stop(j,"cancelled");};
  close.running=()=>[...jobs.values()].some(j=>!j.end);
  return close;
}
