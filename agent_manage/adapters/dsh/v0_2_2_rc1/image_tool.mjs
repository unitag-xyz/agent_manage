import { MAX_DELIVERY_BYTES } from "./resources.mjs";

const maxEncoded = 4 * Math.ceil(MAX_DELIVERY_BYTES / 3);
const pngSignature = Buffer.from("89504e470d0a1a0a", "hex");

// The three URLs are constructed by Manager from its known Dola environment, never tool arguments.
async function json(response, limit) {
  if (!response.ok || !response.body) {
    await response.body?.cancel();
    throw Error("Image provider returned HTTP "+response.status);
  }
  const chunks=[];
  let total=0;
  for await(const chunk of response.body) {
    if ((total+=chunk.length)>limit) throw Error("Image provider response too large");
    chunks.push(chunk);
  }
  try { return JSON.parse(Buffer.concat(chunks).toString("utf8")); }
  catch { throw Error("Invalid image provider response"); }
}

export function registerImageTool(ctx,defineTool,roots,policy,key,active,request=fetch) {
  if (!policy || !key || !["low","medium","high","auto"].includes(policy.quality)) return;
  const failedRuns = new WeakMap();
  let pending=false;
  const string={type:"string",required:true}, integer={type:"integer",required:true};
  ctx.tools.register(defineTool({name:"image_generate",
    description:"Generate and deliver one PNG directly to the current chat. This can incur a charge. Never retry automatically, even after a timeout or error.",
    parameters:{prompt:string},output:{schema:{type:"object",additionalProperties:false,properties:{
      attachment:{type:"object",required:true,additionalProperties:false,properties:{attachmentId:string,name:string,bytes:integer}},
    }},render:(_a,r)=>[{type:"file",attachment:r.attachment}]},
    async execute({prompt},e) {
      const session=e.agent?.session, run=active.get(session?.id);
      if (!run || !roots.has(session.id) || typeof prompt!=="string" || !prompt.trim() || Buffer.byteLength(prompt)>16384)
        throw Error("Expected an image prompt for the current Agent");
      if (failedRuns.get(session)===run) throw Error("Previous image request failed or is unconfirmed; wait for a new user turn");
      if (pending) throw Error("An image request is already pending");
      pending=true;
      try {
        e.signal?.throwIfAborted();
        const deadline=ms=>e.signal?AbortSignal.any([e.signal,AbortSignal.timeout(ms)]):AbortSignal.timeout(ms);
        const catalog=await json(await request(policy.catalog,{redirect:"error",signal:deadline(10000)}),2*1024*1024);
        const providers=catalog?.content?.models?.providers;
        if (!providers || typeof providers!=="object" || Array.isArray(providers)) throw Error("Invalid model catalog");
        const official=providers.openai?.models;
        const shop=Array.isArray(official)&&official.some(m=>m?.id==="gpt-image-2"||m?.id==="openai/gpt-image-2");
        if (active.get(session.id)!==run || !roots.has(session.id)) throw Error("Image request no longer active");
        const data=await json(await request((shop?policy.shop:policy.default)+"/images/generations",{
          method:"POST",redirect:"error",signal:deadline(180000),headers:{Authorization:"Bearer "+key,"Content-Type":"application/json"},
          body:JSON.stringify({model:"gpt-image-2",prompt,n:1,quality:policy.quality,output_format:"png"})}),maxEncoded+1024*1024);
        const encoded=data?.data?.[0]?.b64_json;
        if (data?.data?.length!==1 || typeof encoded!=="string" || !encoded || encoded.length>maxEncoded)
          throw Error("Expected one inline PNG; do not resubmit automatically");
        const bytes=Buffer.from(encoded,"base64");
        if (bytes.length>MAX_DELIVERY_BYTES || !bytes.subarray(0,pngSignature.length).equals(pngSignature))
          throw Error("Invalid or oversized PNG; do not resubmit automatically");
        // DSH's image store resizes model inputs. Keep the exact output in its file store instead.
        e.signal?.throwIfAborted();
        const attachment=await ctx.attachments.saveFile({data:bytes,name:"generated.png"});
        return {attachment};
      } catch (error) {
        // A model may call the tool again after a timeout, even if no client retried the POST.
        failedRuns.set(session,run);
        throw error;
      } finally {pending=false;}
    } }),{when:({agent})=>roots.has(agent.session.id)});
}
