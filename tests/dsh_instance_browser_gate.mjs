// Exercise the unchanged Chat2 web client in Chromium, using only local test tickets.
import fs from "node:fs";
import {stripTypeScriptTypes} from "node:module";
import {createRequire} from "node:module";
const require=createRequire(import.meta.url),{chromium}=require("/usr/local/lib/node_modules/playwright");
const browser=await chromium.launch({headless:true});
try {
  const page=await browser.newPage({ignoreHTTPSErrors:true});
  await page.goto("https://localhost:18443/");
  const code=stripTypeScriptTypes(fs.readFileSync("/frontend/connection.ts","utf8"),{mode:"transform"});
  const summary=await page.evaluate(async(code)=>{
    const {ChatConnection}=await import(URL.createObjectURL(new Blob([code],{type:"text/javascript"})));
    const ticket=await(await fetch("/ticket")).json();
    let ready, approvalEvents=0;const connected=new Promise(r=>ready=r);
    const client=new ChatConnection("alpha-one",{ticket:async()=>ticket,socket:url=>new WebSocket(url)},
      {ready,state:s=>{if(["denied","protocol","login"].includes(s)) throw Error(s);},
       event:f=>{if(f.type==="approval.updated") approvalEvents++;}});
    client.start();
    const delay=ms=>new Promise(r=>setTimeout(r,ms));
    async function op(m,params) {
      const a=await client.request(m,{...params,clientRequestId:crypto.randomUUID()});
      for(let i=0;i<300;i++){
        const x=await client.request("operations.get",{operationId:a.operationId});
        if(x.status==="completed")return x.result;
        if(!["accepted","queued","running"].includes(x.status))throw Error(m+": "+JSON.stringify(x));
        await delay(50);
      }throw Error(m+" timed out");
    }
    try {
      await Promise.race([connected,delay(15000).then(()=>{throw Error("No public hello");})]);
      const [group]=(await client.request("chat.sidebar")).items,[thread]=group.items,tid=thread.threadId;
      if(group.canRefresh!==true || group.platformAgentIdentify!=="alpha-one") throw Error("Missing signed refresh target");
      await client.request("events.subscribe",{threadId:tid});
      const run=await op("runs.create",{threadId:tid,expectedCurrentSegmentId:thread.currentSegmentId,
        message:"Install the test dependency, change the website and start its service in this instance."});
      const end=Date.now()+90000;
      while(Date.now()<end) {
        const approvals=await client.request("approvals.list",{threadId:tid});
        if(approvals.items.length||approvalEvents) throw Error("Unexpected Shell approval");
        const current=await client.request("runs.get",{runId:run.runId});
        if(current.status==="completed"){
          const history=await client.request("messages.list",{threadId:tid,segmentId:thread.currentSegmentId});
          const boundary=current.resultBoundary, final=history.items.find(m=>m.id===boundary?.candidateAssistantMessageId);
          if(boundary?.segmentId!==thread.currentSegmentId || final?.role!=="assistant" ||
            !JSON.stringify(final).includes("installation proof received")) throw Error("No current run to final message association");
          if(!JSON.stringify(history.items).includes("installation proof received")||approvalEvents)
            throw Error("Missing final reply or unexpected approval");
          return {approvalEvents,history:true,status:current.status};
        }
        if(["failed","cancelled"].includes(current.status)) throw Error("Run "+current.status);
        await delay(100);
      }throw Error("Chat2 installation timed out");
    } finally {client.stop();}
  },code);
  console.log("PASS Chromium/Chat2 ChatConnection",JSON.stringify(summary));
} finally {await browser.close();}
