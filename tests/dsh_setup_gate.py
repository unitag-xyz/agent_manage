"""Real DSH, isolated script sandbox, private WSS and deterministic local model. No deployed services."""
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
                hook = f"set -eu\nmkdir -p site\nprintf '{html}' >site/index.html\npython3 -m http.server 18080 --bind 127.0.0.1 --directory site >/dev/null 2>&1 &\n"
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
        key = hashlib.sha256(json.dumps(["one","a"*64,"local-setup",agent,digest],
                             separators=(",",":")).encode()).hexdigest()[:32]
        run("network","create","--internal",ident)
        stack.callback(run,"network","rm",ident,check=False)
        run("volume","create",ident)
        stack.callback(run,"volume","rm",ident,check=False)
        sites = ident + "-site"
        run("volume","create",sites)
        stack.callback(run,"volume","rm",sites,check=False)
        rendered = run("run","--rm","--network","none","--mount",f"type=bind,source={repo},target=/repo,readonly",
                       "-e","PYTHONDONTWRITEBYTECODE=1","--entrypoint","python3",a.image,
                       "/repo/scripts/dsh_site.py","--public-path",f"/{agent}/","--job",key).stdout
        default = run("run","--rm","--network","none","--entrypoint","cat",a.image,"/opt/unitag-dsh/nginx.conf").stdout
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        cfg = tmp / "nginx.conf"
        anchor = "location / { try_files $uri $uri/ =404; }"
        assert default.count(anchor) == 1
        cfg.write_text(default.replace(anchor, rendered +
                       '\nlocation = /neighbour/ { return 200 "neighbour"; }\n' + anchor),encoding="utf-8")
        edge = run("run","-d","--network",ident,"--network-alias","site","--user","1000:1000",
                   "--cap-drop","ALL","--security-opt","no-new-privileges",
                   "--mount",f"type=volume,source={sites},target=/run/dsh-sites/{key},readonly",
                   "--mount",f"type=bind,source={cfg},target=/tmp/site.conf,readonly","--entrypoint","sh",a.image,
                   "-ec","mkdir -p /tmp/unitag-dsh && exec nginx -c /tmp/site.conf -g 'daemon off;'").stdout.strip()
        stack.callback(run,"rm","-f",edge,check=False)
        common = ["--network",ident,"--cap-drop","ALL","--security-opt","no-new-privileges",
                  "-e","PYTHONDONTWRITEBYTECODE=1","--mount",f"type=bind,source={archive},target=/tmp/pkg.zip,readonly"]
        env, hook = [], []
        if a.ziwei:
            # Prepare the unchanged package's pinned npm dependencies. No model
            # calls, package lifecycle scripts or private instance configuration.
            cache = ident+"-npm"
            run("volume","create",cache)
            stack.callback(run,"volume","rm",cache,check=False)
            run("run","--rm","--user","0:0","--mount",f"type=volume,source={cache},target=/cache",
                "--mount",f"type=bind,source={archive},target=/tmp/pkg.zip,readonly","--entrypoint","sh",a.image,
                "-ec","cd /tmp && python3 -m zipfile -e pkg.zip ziwei && cd ziwei && npm ci --cache=/cache --ignore-scripts --no-audit --no-fund && chown -R 65534:65534 /cache")
            env = ["--mount",f"type=volume,source={cache},target=/cache","-e","npm_config_cache=/cache",
                   "-e","npm_config_offline=true","-e","MODEL_NAME=fixture","-e","MODEL_API_KEY=fixture-local-only",
                   "-e","MODEL_BASE_URL=https://model.invalid/v1","-e","PORT=18080"]
            for var in ("npm_config_cache","npm_config_offline","MODEL_NAME","MODEL_API_KEY","MODEL_BASE_URL","PORT"):
                hook += ["--env",var]
        # No Manager state, provider key or Docker API in the package sandbox.
        box = run("run","-d",*common,*env,"--network-alias","sandbox","--user","0:0","--cap-add","SETUID",
                  "--cap-add","SETGID","--cap-add","CHOWN","--cap-add","DAC_OVERRIDE",
                  "--mount",f"type=volume,source={ident},target=/run/unitag-setup",
                  "--mount",f"type=volume,source={sites},target=/run/dsh-sites/{key}",
                  "--mount",f"type=bind,source={repo / 'agent_manage'},target=/release/agent_manage,readonly",
                  "--mount",f"type=bind,source={repo / 'scripts'},target=/release/scripts,readonly",
                  "--entrypoint","python3",a.image,"/release/scripts/dsh-setup-job.py",*hook,"--job",key,"--sha256",digest,"--archive","/tmp/pkg.zip",
                  "--port","18080","--public-path",f"/{agent}/").stdout.strip()
        stack.callback(run,"rm","-f",box,check=False)
        for _ in range(40):
            if run("exec",box,"test","-S",f"/run/unitag-setup/{key}.sock",check=False).returncode == 0:
                break
            time.sleep(.1)
        else:
            raise RuntimeError(run("logs",box).stderr)
        res = run("run","--rm",*common,"--user","1000:1000",
                  "--mount",f"type=bind,source={repo},target=/repo,readonly","-w","/repo","--entrypoint","python3",
                  "--mount",f"type=volume,source={ident},target=/run/unitag-setup,readonly",
                  "--mount",f"type=volume,source={a.deps_volume},target=/deps,readonly",
                  "-e","PYTHONPATH=/deps:/repo","-e","DSH_TEST_DEPENDENCIES=/opt/dsh",
                  "-e","DSH_SETUP_ARCHIVE=/tmp/pkg.zip","-e",f"DSH_SETUP_AGENT={agent}",
                  "-e",f"DSH_SETUP_FLOW={'repair' if a.repair_fixture else 'guide' if a.guide_fixture else 'normal'}",
                  "-e",f"DSH_SETUP_EXPECT={a.expect}","-e",f"DSH_SETUP_ZIWEI={int(a.ziwei)}",a.image,"-m","unittest","discover",
                  "-s","tests","-p","test_dsh_chat2.py","-k","bound_setup_wss",check=False)
        print(res.stdout, res.stderr, flush=True)
        if res.returncode:
            raise RuntimeError("DSH setup gate failed")
        print(f"agent={agent} sha256={digest} phase={a.expect} model=fixture")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--image",default="unitag-local/dsh-host:0.2.2-rc.1")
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
