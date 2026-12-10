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

export function registerImageTool(ctx,defineTool,roots,policy,key,request=fetch) {
  if (!policy || !key || !["low","medium","high","auto"].includes(policy.quality)) return;
  let pending=false;
  const string={type:"string",required:true}, integer={type:"integer",required:true};
  ctx.tools.register(defineTool({name:"image_generate",
    description:"Generate one image using the instance's Dola image model after approval. This can incur a charge. Never retry an unknown outcome automatically.",
    parameters:{prompt:string},output:{schema:{type:"object",additionalProperties:false,properties:{
      attachment:{type:"object",required:true,additionalProperties:false,properties:{attachmentId:string,mediaType:string,width:integer,height:integer,bytes:integer,
        name:{type:"string"},originalDimensions:{type:"object",additionalProperties:false,properties:{width:integer,height:integer}}}},
    }},render:(_a,r)=>[{type:"image",attachment:r.attachment}]},
    async execute({prompt},e) {
      if (!roots.has(e.agent?.session.id) || typeof prompt!=="string" || !prompt.trim() || Buffer.byteLength(prompt)>16384)
        throw Error("Expected an image prompt for the current Agent");
      if (pending) throw Error("An image request is already pending");
      pending=true;
      try {
        if (await ctx.approval.request({agent:e.agent,callId:e.callId,signal:e.signal,toolName:"image_generate",
          reason:"Generate one potentially billable image with gpt-image-2"})!=="allowed-once") throw Error("Image generation not approved");
        const deadline=ms=>e.signal?AbortSignal.any([e.signal,AbortSignal.timeout(ms)]):AbortSignal.timeout(ms);
        const catalog=await json(await request(policy.catalog,{redirect:"error",signal:deadline(10000)}),2*1024*1024);
        const providers=catalog?.content?.models?.providers;
        if (!providers || typeof providers!=="object" || Array.isArray(providers)) throw Error("Invalid model catalog");
        const official=providers.openai?.models;
        const shop=Array.isArray(official)&&official.some(m=>m?.id==="gpt-image-2"||m?.id==="openai/gpt-image-2");
        const data=await json(await request((shop?policy.shop:policy.default)+"/images/generations",{
          method:"POST",redirect:"error",signal:deadline(180000),headers:{Authorization:"Bearer "+key,"Content-Type":"application/json"},
          body:JSON.stringify({model:"gpt-image-2",prompt,n:1,quality:policy.quality,output_format:"png"})}),12*1024*1024);
        const encoded=data?.data?.[0]?.b64_json;
        if (typeof encoded!=="string" || !encoded || encoded.length>11*1024*1024) throw Error("No inline image returned; do not resubmit automatically");
        const attachment=await ctx.attachments.saveImage({data:Buffer.from(encoded,"base64"),mediaType:"image/png",name:"generated.png"});
        return {attachment};
      } finally {pending=false;}
    } }),{when:({agent})=>roots.has(agent.session.id)});
}
