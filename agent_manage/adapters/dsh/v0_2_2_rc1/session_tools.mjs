// Optional discovery uses worker-local opaque references, never native user-supplied IDs.
export function registerSessionTools(ctx, defineTool, roots, projectRow, directory) {
  const register = (name, description, parameters, read) => ctx.tools.register(defineTool({
    name, description, parameters,
    output: {schema:{type:"object",properties:{result:{type:"string",required:true}},additionalProperties:false},
      render:(_args, output)=>[{type:"text",text:output.result}]},
    async execute(args, e) {
      if (!roots.has(e.agent?.session.id)) throw Error("Unbound session");
      return {result:JSON.stringify(await read(e.agent,args,e))};
    },
  }),{when:({agent})=>roots.has(agent.session.id)});
  register("session_status","Read this conversation's current native status and recorded context pressure.",{},agent=>{
    const pressure=ctx.get("tokenMeter")?.contextPressure(agent.session);
    return {status:agent.status,...(Number.isFinite(pressure?.pressureTokens)?{contextUsed:pressure.pressureTokens}:{}),
      ...(Number.isFinite(pressure?.contextWindow)?{contextWindow:pressure.contextWindow}:{})};
  });
  if(directory) register("sessions_list","Discover ordinary conversations created and active in this instance worker. Installation sessions are excluded. No messages are returned.",
    {offset:{type:"integer"}},(agent,args)=>{
      const offset=args.offset??0;
      if(!Number.isSafeInteger(offset)||offset<0) throw Error("Invalid session page");
      const rows=directory.list(), end=Math.min(rows.length,offset+32);
      return {scope:"loaded",items:rows.slice(offset,end).map(r=>({sessionRef:r.ref,agent:r.name,
        current:r.agent.session.id===agent.session.id,status:r.agent.status})),nextOffset:end<rows.length?end:null};
    });
  register("sessions_history","Read user and assistant text. A sessionRef from sessions_list requires approval for another conversation. Pass nextBefore to page backwards.",
    {before:{type:"integer"},limit:{type:"integer"},sessionRef:{type:"string"}},async(agent,args,e)=>{
      let s=agent.session;
      if(args.sessionRef!==undefined) {
        const target=directory?.list().find(r=>r.ref===args.sessionRef);
        if(!target) throw Error("Unknown conversation");
        if(target.agent.session.id!==s.id) {
          const decision=await ctx.approval.request({agent,callId:e.callId,signal:e.signal,toolName:"sessions_history",
            reason:"Read up to 16 messages from another conversation of "+target.name+" ("+target.ref+")"});
          if(decision!=="allowed-once"||e.signal?.aborted||!roots.has(s.id)||!directory.list().some(r=>r.agent===target.agent && r.ref===target.ref))
            throw Error("History read not approved");
          s=target.agent.session;
        }
      }
      const limit=args.limit??8;
      let index=args.before??s.seq;
      if (!Number.isSafeInteger(index)||index<0||index>s.seq||!Number.isInteger(limit)||limit<1||limit>16)
        throw Error("Invalid history page");
      const items=[];
      for (let checked=0;index>0 && checked<128 && items.length<limit;checked++) {
        const ev=s.eventAt(--index);
        if (!["assistant/message","user/message"].includes(ev?.type)) continue;
        const row=projectRow(ev,true);
        if (!row) continue;
        const pieces=row.content.filter(b=>b.type==="text");
        if (pieces.length) items.push({role:row.role,text:pieces.map(b=>b.text.slice(0,1024)).join("\n").slice(0,1024)});
      }
      return {items:items.reverse(),nextBefore:index||null};
    });
}
