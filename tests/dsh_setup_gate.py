"""Real DSH and instance-local hook; private WSS and a deterministic local model."""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from contextlib import ExitStack
from pathlib import Path


def gate(a):
    repo = Path(__file__).resolve().parents[1]
    ident = "dsh-setup-" + uuid.uuid4().hex[:12]
    def run(*args, check=True):
        return subprocess.run(["docker", *map(str,args)],check=check, text=True, capture_output=True)
    with ExitStack() as stack:
        if a.archive:
            archive, agent = a.archive.resolve(), a.agent
        else:
            archive = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "template.zip"
            agent = "test-website"
            with zipfile.ZipFile(archive,"w") as z:
                z.writestr("template.yaml",json.dumps({"id":agent,"hasWebsite":True}))
                html = '<script src="missing.js"></script>' if a.broken_asset else '<title>DSH delivery</title>'
                hook = f"set -eu\nmkdir -p site\nprintf '{html}' >site/index.html\npython3 -m http.server \"$PORT\" --bind 127.0.0.1 --directory site >/dev/null 2>&1 &\n"
                if a.repair_fixture:
                    z.writestr("install.md","Run the bundled installer. If it exits 23, change the shipped app.json mode from pending to configured and resume. Keep first-attempt data.")
                    z.writestr("app.json",'{"mode":"pending"}')
                    hook = ('set -eu\nif grep -q pending app.json; then echo keep > first-attempt; exit 23; fi\n'
                            'test "$(cat first-attempt)" = keep\n') + hook
                if a.guide_fixture:
                    z.writestr("install.md", "Create install.sh using these commands and start the site:\n" + hook)
                else:
                    z.writestr("install.sh",hook)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        run("network","create","--internal",ident)
        stack.callback(run,"network","rm",ident,check=False)
        init = ("mkdir -p /tmp/unitag-dsh /var/lib/unitag-dsh/managed-sites /var/lib/unitag-dsh/workspace/public/neighbour; "
                "printf neighbour >/var/lib/unitag-dsh/workspace/public/neighbour/index.html; "
                "nginx -p /tmp/unitag-dsh -c /opt/unitag-dsh/nginx.conf; "
                "exec python3 -m unittest discover -s tests -p test_dsh_chat2.py -k bound_setup_wss")
        cache = []
        if a.ziwei:
            cache = ["--mount","type=volume,src=ziwei-018-offline-cache,dst=/seed,readonly"]
            init = "mkdir -p /var/lib/unitag-dsh/.npm && cp -r /seed/_cacache /var/lib/unitag-dsh/.npm/; " + init
        res = run("run","--rm","--pull=never","--network",ident,"--network-alias","site","--user","1000:1000",
                  "--read-only","--cap-drop","ALL","--security-opt","no-new-privileges",
                  "--tmpfs","/tmp:rw,exec,mode=1777","--tmpfs","/var/lib/unitag-dsh:rw,exec,uid=1000,gid=1000,mode=700",
                  "--mount",f"type=bind,source={archive},target=/pkg.zip,readonly",
                  "--mount",f"type=bind,source={repo},target=/repo,readonly","-w","/repo",*cache,
                  "--mount",f"type=volume,source={a.deps_volume},target=/deps,readonly",
                  "-e","PYTHONPATH=/deps:/repo","-e","PYTHONDONTWRITEBYTECODE=1","-e","DSH_TEST_DEPENDENCIES=/opt/dsh",
                  "-e","DSH_SETUP_ARCHIVE=/pkg.zip","-e",f"DSH_SETUP_AGENT={agent}",
                  "-e",f"DSH_SETUP_FLOW={'repair' if a.repair_fixture else 'guide' if a.guide_fixture else 'normal'}",
                  "-e",f"DSH_SETUP_EXPECT={a.expect}","-e",f"DSH_SETUP_ZIWEI={int(a.ziwei)}",
                  "--entrypoint","sh",a.image,"-ec",init,check=False)
        print(res.stdout, res.stderr, flush=True)
        if res.returncode:
            raise RuntimeError("DSH setup gate failed")
        print(f"agent={agent} sha256={digest} phase={a.expect} model=fixture")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--image",default="unitag-local/dsh-host:managed-sites-candidate")
    p.add_argument("--deps-volume",required=True)
    p.add_argument("--archive",type=Path)
    p.add_argument("--agent",default="ziwei-doushu-agent")
    p.add_argument("--expect",choices=["installed","failed","verifying"],default="installed")
    p.add_argument("--ziwei","--ziwei-local",action="store_true",help="Test the original Ziwei ZIP in its normal authenticated mode")
    p.add_argument("--broken-asset",action="store_true",help="Built-in negative fixture; use --expect verifying")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--repair-fixture",action="store_true")
    group.add_argument("--guide-fixture",action="store_true")
    gate(p.parse_args())
