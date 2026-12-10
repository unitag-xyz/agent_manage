import fs from "node:fs";
import path from "node:path";
import {fileURLToPath} from "node:url";

const shared = fileURLToPath(new URL("../../../common_skills/", import.meta.url));
export const platformSkills = ["nginx-delivery","dola-widget"].map(id=>"platform-skills/"+id+"/SKILL.md");

export function platformSkill(relative) {
  if (!platformSkills.includes(relative)) return null;
  const file=path.join(shared,relative.slice("platform-skills/".length));
  return fs.existsSync(file) ? file : null;
}
