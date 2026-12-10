import fs from "node:fs";
import path from "node:path";
import {visibleSkills} from "./workspace.mjs";

export function publicOrigin(value) {
  if (typeof value !== "string" || value.length > 1024) return null;
  try {
    const u = new URL(value);
    return ["https:", "http:"].includes(u.protocol) && !u.username && !u.password &&
      u.pathname === "/" && !u.search && !u.hash ? u.origin + "/" : null;
  } catch { return null; }
}

export function installedInstructions(root, site) {
  const docs = ["AGENTS.md","TOOLS.md","USER.md","MEMORY.md"].filter(name => {
    const st = fs.lstatSync(path.join(root,name), {throwIfNoEntry:false});
    return st?.isFile() && st.nlink === 1;
  });
  const skills = visibleSkills(root);
  return [
    "Runtime: DSH. Use only tools present in this turn. An unavailable tool does not mean a program is absent from the image.",
    publicOrigin(site) ? "This instance's public website base URL is " + publicOrigin(site) +
      " (not the Host management address; an actual published page must be verified)." : "No public website URL has been provided.",
    "Use workspace_read for available instructions: " + [...docs, ...skills].join(", ") + ".",
    "Use projects/ for source and workspace_deliver for private attachments. A downloaded file is not a published website.",
    "Use workspace_list for projects/. If exec is offered, Bash starts in this Agent's workspace as the ordinary instance user with the instance network. There is no separate Shell approval step. npm install and builds change real files. For a service use background:true and process to poll or stop it. The website document root is /var/lib/unitag-dsh/workspace/public; a listening port is not a published website.",
    "Use runtime_info for installed software and skills_list for the live Skill list. If web_fetch is present use it for public URLs; it is not a search engine. If browser_preview is present it renders static project HTML offline. Do not infer the container has no Chromium just because a workspace read failed.",
    "To test an interactive site, if exec, playwrightModulePath and chromiumPath are available, use instance Node, require that module and launch headless Chromium with executablePath set to chromiumPath. Inspect a real page or click and check the result; close the browser afterward.",
    "For public static delivery use publish_html with approval and its verified result. Platform Skills describe the desired deliverable, not permission to invoke shell commands or change nginx. If a requirement is unavailable, report it.",
    "Preserve unrelated work, report real progress, and distinguish checks run from results not yet verified.",
  ].join("\n");
}
