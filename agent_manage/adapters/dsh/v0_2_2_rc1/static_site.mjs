import fs from "node:fs";
import path from "node:path";
import {createHash,randomUUID} from "node:crypto";
import {workspaceFile} from "./workspace.mjs";

function directory(parent,part) {
  const dst=path.join(parent,part);
  try { fs.mkdirSync(dst,{mode:0o755}); } catch(e) { if(e.code!=="EEXIST") throw e; }
  if (!fs.lstatSync(dst).isDirectory()) throw Error("Expected a real public directory");
  return dst;
}

export async function publishHtml(workspace,site,a,approve,verify) {
  if (typeof a.path!=="string" || !/^projects\/.+\.html$/.test(a.path) || typeof a.id!=="string" || !/^[a-z][a-z0-9-]{0,47}$/.test(a.id) ||
      !["widget","page"].includes(a.kind) || !Number.isSafeInteger(a.version) || a.version<1 || a.version>99999)
    throw Error("Expected a versioned public project HTML file");
  const fd=workspaceFile(workspace,a.path);
  let bytes;
  try { bytes=fs.readFileSync(fd); } finally { fs.closeSync(fd); }
  const digest=createHash("sha256").update(bytes).digest("hex");
  if (!bytes.length || digest!==a.sha256) throw Error("Source changed; reread before publishing");
  if (await approve() !== "allowed-once") throw Error("Publication not approved");
  const instance=path.resolve(workspace,"../../..");
  if (fs.realpathSync(workspace)!==workspace || path.basename(workspace)!=="workspace" ||
      path.basename(path.dirname(path.dirname(workspace)))!=="agents") throw Error("Invalid installed workspace");
  const pub=directory(directory(instance,"workspace"),"public");
  const section=a.kind==="widget"?"widget":"pages", dest=directory(pub,section);
  const owner=createHash("sha256").update(path.basename(path.dirname(workspace))).digest("hex").slice(0,20);
  const id=owner+"-"+a.id, name=id+"-v"+a.version+".html", target=path.join(dest,name);
  if (!fs.existsSync(target) && fs.readdirSync(dest).filter(n=>n.startsWith(owner+"-")).length>=256)
    throw Error("Public file count limit reached");
  const tmp=path.join(dest,"."+randomUUID());
  fs.writeFileSync(tmp,bytes,{flag:"wx",mode:0o644});
  try {
    try { fs.linkSync(tmp,target); }
    catch(e) {
      if (e.code!=="EEXIST") throw e;
      const old=workspaceFile(dest,name);
      try { if (!fs.readFileSync(old).equals(bytes)) throw Error("Public version already exists with other content"); }
      finally { fs.closeSync(old); }
    }
  } finally { fs.unlinkSync(tmp); }
  const src="/"+section+"/"+name,url=new URL(src,site).href;
  let verified=false;
  if (verify) { try { verified=(await verify(url)).sha256===digest; } catch {} }
  return {id,version:a.version,src,url,sha256:digest,verified};
}
