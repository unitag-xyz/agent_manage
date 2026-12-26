"""Opt-in: disposable, offline OpenClaw image with an empty instance volume."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from urllib.request import urlopen


@unittest.skipUnless(os.getenv("UNITAG_DISPOSABLE_MOUNT_TEST") == "1", "requires an empty disposable OpenClaw container")
class NativeMountRenewal(unittest.TestCase):
    def test_two_installations_same_public_bytes_and_scoped_listener(self):
        from agent_manage.adapters.openclaw.agent_hooks import run_hook
        from agent_manage.adapters.openclaw.container_runtime import initialize_nginx_config
        from agent_manage.adapters.openclaw.site_mount import apply_mount, assign, site_source
        from agent_manage.adapters.openclaw.install_checks import route_stamp
        from agent_manage.core.agent_installations import InstallationStore
        from agent_manage.core.instance_profiles import InstanceProfileStore
        from agent_manage.host_installation_worker import run_installation_batch

        root = Path("/home/node/.openclaw")
        self.assertEqual(os.getuid(), 1000)
        self.assertFalse(any(root.iterdir()), "never run against an existing instance")
        ws = root / "data/demo"
        ws.mkdir(parents=True)
        cfg = root / "openclaw.json"
        cfg.write_text(json.dumps({"agents": {"list": [{"id": "demo", "workspace": str(ws)}]}}))
        live = initialize_nginx_config(18080)
        (root / "workspace/public/index.html").write_text("neighbour-root")
        subprocess.run(["nginx", "-p", "/tmp/nginx/", "-c", str(live)], check=True)
        token = ws / "key"
        token.write_text("private-fixture-token-only")
        token.chmod(0o600)
        (ws / "app.js").write_text("""
const fs=require('node:fs');
require('node:http').createServer((req,res)=>{
  if(req.headers['x-app-proxy-token']!==fs.readFileSync('key','utf8')){res.writeHead(403);return res.end();}
  res.writeHead(200,{'content-type':'text/html'});res.end('same HTML');
}).listen(14401,'127.0.0.1',()=>fs.writeFileSync('ready','yes'));
""")
        (ws / "install.sh").write_text("echo install >> calls")
        (ws / "start.sh").write_text("echo start >> calls\nif ! test -f ready; then\n"
            "  nohup node app.js </dev/null >app.log 2>&1 &\n"
            "  for i in $(seq 1 100); do test -f ready && exit 0; sleep .05; done; exit 1\nfi")
        digest, gen, prefix = "a"*64, "b"*64, "/demo/"
        store = InstallationStore(InstanceProfileStore(Path(tempfile.mkdtemp())))
        class Probe:
            async def fingerprint(self, instance, path, *, baseline):
                assert (instance, path) == ("alpha", prefix)
                with urlopen("http://127.0.0.1:18080" + path, timeout=2) as r:
                    assert r.headers.get_content_type() == "text/html"
                    return hashlib.sha256(r.read()).hexdigest()
        def source(agent, path, installation):
            return site_source(cfg, root / "workspace", agent, path, installation, str(ws), include_origin=True)
        host = SimpleNamespace(config_path=lambda: cfg, installation_site_source=source)
        pools = SimpleNamespace(admits=lambda i,g:(i,g)==("alpha",gen), select=lambda *_:SimpleNamespace(engine="openclaw",host=host))
        before = {"outsideRoutes":route_stamp(live.read_text(),prefix)}
        original = None
        for job in ("first","next"):
            repeat = job == "next"
            assign(cfg,"demo",ws,prefix,package_digest=digest,reinstall=repeat)
            if repeat:
                state = root / "agent-manage/agents/demo.json"
                state.parent.mkdir(exist_ok=True)
                state.write_text(json.dumps({"agent_name":"demo","config_path":str(cfg),"workspace":str(ws),"archive_sha256":digest}))
            store.accept("alpha",job,"binding",digest,prefix,dispatch=(gen,"demo",("install.sh",)))
            baseline = asyncio.run(Probe().fingerprint("alpha",prefix,baseline=True)) if repeat else "absent"
            store.record_website_baseline("alpha",job,baseline)
            outcome = run_hook(cfg,"demo",ws,"install",installation_id=job)
            if not repeat:
                args = SimpleNamespace(agent="demo",prefix=prefix,installation=job,port=14401,
                                       token_header="X-App-Proxy-Token",token_file="key")
                old = Path.cwd()
                try:
                    os.chdir(ws)
                    apply_mount(args,before,str(live))
                finally:
                    os.chdir(old)
                original = live.read_bytes()
                for _ in range(40):
                    try:
                        if asyncio.run(Probe().fingerprint("alpha",prefix,baseline=False)):
                            break
                    except OSError:
                        time.sleep(.05)
            else:
                self.assertEqual(outcome["mountRecheck"], {"state":"confirmed","previousInstallation":"first"})
                self.assertEqual(live.read_bytes(),original)
                self.assertEqual(source("demo",prefix,job),"renewed:first")
            for a,b,extra in [("waitingForRuntime","dispatching",{"thread_id":"thread"}),
                              ("dispatching","running",{"run_id":"run"}),("running","verifying",{})]:
                store.advance("alpha",job,a,b,**extra)
            for _ in range(40):
                asyncio.run(run_installation_batch(store,pools,Probe()))
                if store.get("alpha",job)["phase"] != "verifying":
                    break
                time.sleep(.05)
            state = store.get("alpha",job)
            self.assertEqual(state["phase"],"installed",(job,state["verify_wait_gate"],source("demo",prefix,job),
                                                        store.reusable_mount_from("alpha",job)))
            self.assertEqual(store.websites("alpha")[0]["installation_id"],job)
        self.assertEqual((ws/"calls").read_text().splitlines(),["install","start"]*2)
        self.assertEqual(urlopen("http://127.0.0.1:18080/",timeout=2).read(),b"neighbour-root")
