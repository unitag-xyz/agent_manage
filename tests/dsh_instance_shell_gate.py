"""Local Chat2 browser -> shared Manager -> real DSH tenant -> instance shell acceptance.

Run with python tests/dsh_instance_shell_gate.py --frontend <Chat2 connection.ts>.
No production tickets or paid model. The test network has no public egress.
"""
import argparse
import asyncio
import contextlib
import io
import json
from pathlib import Path
import secrets
import shlex
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile


def launch(args):
    docker = ["docker", "--context", "desktop-linux"]
    def call(*cmd):
        return subprocess.check_output([*docker, *cmd], text=True).strip()

    name = "dsh-shell-proof-" + secrets.token_hex(5)
    root = Path(__file__).resolve().parents[1]
    mounts = ["--mount", f"type=bind,src={root},dst=/repo,readonly", "--mount",
              f"type=volume,src={args.dependencies},dst=/deps,readonly", "-e", "PYTHONPATH=/repo:/deps",
              "-e", "PYTHONDONTWRITEBYTECODE=1"]
    with contextlib.ExitStack() as cleanup:
        def remove(*cmd):
            cleanup.callback(subprocess.run, [*docker, *cmd], stdout=subprocess.DEVNULL)
        call("network", "create", "--internal", name)
        remove("network", "rm", name)
        call("volume", "create", name)
        remove("volume", "rm", name)
        link = f"type=volume,src={name},dst=/link"
        call("run", "--rm", "--pull=never", "--network", "none", "--user", "0", "--mount", link,
             "--entrypoint", "sh", args.image, "-ec", "chown 1000:1000 /link && chmod 700 /link")
        ident = call("run", "-d", "--pull=never", "--network", name, "--network-alias", "site",
                     "--read-only", "--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                     "--mount", link, "--tmpfs", "/var/lib/unitag-dsh:uid=1000,gid=1000,mode=700,size=256m",
                     "--tmpfs", "/tmp:rw,exec,mode=1777,size=128m", *mounts, "-e", "UNITAG_AGENT_MANAGER_ENGINE=dsh",
                     "-e", "UNITAG_AGENT_MANAGER_RUNTIME=container","-e","HTTP_PROXY=http://check:18128",
                     "-e","HTTPS_PROXY=http://check:18128","-e","NO_PROXY=localhost,127.0.0.1,site,check",
                     "-e","NODE_USE_ENV_PROXY=1","-e","PYTHONPATH=/opt/unitag-dsh",args.image)
        remove("rm", "-f", ident)
        for _ in range(50):
            if call("inspect","--format","{{.State.Running}}",ident)!="true":
                break
            if subprocess.run([*docker,"exec",ident,"python3","/opt/unitag-dsh/host.py","ready"],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(.2)
        if subprocess.run([*docker,"exec",ident,"python3","/opt/unitag-dsh/host.py","ready"]).returncode:
            subprocess.run([*docker,"logs","--tail","20",ident])
            raise RuntimeError("stock DSH container failed readiness")
        relay = subprocess.Popen([*docker,"exec","-e","PYTHONPATH=/repo:/deps",ident,"python3","/repo/tests/dsh_instance_shell_gate.py","tenant",ident])
        cleanup.callback(relay.terminate)
        for _ in range(60):
            if relay.poll() is not None:
                raise RuntimeError("tenant relay exited")
            if subprocess.run([*docker,"exec",ident,"test","-S","/link/dsh.sock"]).returncode == 0:
                break
            time.sleep(.2)
        else:
            raise RuntimeError("tenant relay not ready")
        subprocess.run([*docker,"run","--rm","--pull=never","--network",name,"--network-alias","check",
            "--user","0:0","--mount",link+",readonly",*mounts,"--mount",
            f"type=bind,src={args.frontend.resolve(strict=True)},dst=/frontend/connection.ts,readonly",
            "--entrypoint","python3",args.image,"/repo/tests/dsh_instance_shell_gate.py","check",ident],check=True)


async def tenant(generation):
    from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
    home = Path("/var/lib/unitag-dsh")
    archive = home / "fixture.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("template.yaml",'{"version":"1"}')
        out.writestr("SOUL.md","Local shell acceptance fixture")
    helper = Path(execution.__file__).with_name("install_host.py")
    result = subprocess.check_output([sys.executable,"-I",str(helper),str(home),"create-instance",
                                      "alpha","alpha",str(archive),"","cmd-alpha"])
    assert "result" in json.loads(result), result
    policy = home / "chat2.json"
    policy.write_text(json.dumps({"dependencies":"/opt/dsh","installedRoster":True,"key":"fixture",
        "model":{"id":"fixture","api":"openai-completions","baseUrl":"http://check:18080/v1"}}))
    policy.chmod(0o600)
    async def docker_stdio(incoming,outgoing):
        # The test socket substitutes only Docker's exec attachment; use the actual release launcher.
        child=await asyncio.create_subprocess_exec(sys.executable,"-IB","/repo/scripts/dsh_chat_link.py","link","one",
            generation,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE)
        async def pump(reader,writer):
            while buf:=await reader.read(65536):
                writer.write(buf)
                await writer.drain()
            writer.close()
        try:
            await asyncio.gather(pump(incoming,child.stdin),pump(child.stdout,outgoing))
        finally:
            child.stdin.close()
            outgoing.close()
            await child.wait()
    async with await asyncio.start_unix_server(docker_stdio,"/link/dsh.sock") as listener:
        await listener.serve_forever()


async def check(generation, root):
    from aiohttp import ClientSession, UnixConnector, web
    from agent_manage.platform_runtime import SharedPlatformRuntimePool
    from agent_manage.server import build_service, create_app

    marker = "site-" + secrets.token_hex(12)
    tgz = io.BytesIO()
    with tarfile.open(fileobj=tgz,mode="w:gz") as tar:
        for name, val in {"package.json":json.dumps({"name":"proof-banner","version":"1.0.0","main":"index.cjs"}),
                          "index.cjs":"module.exports="+json.dumps(marker)}.items():
            buf=val.encode()
            info=tarfile.TarInfo("package/"+name)
            info.size=len(buf)
            tar.addfile(info,io.BytesIO(buf))
    network_hits=[]
    async def package_proxy(reader,writer):
        # npm may tunnel HTTP with CONNECT. Serve only one fixture, never forward arbitrary targets.
        async def request_line():
            headers=await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"),10)
            return headers.split(b"\r\n",1)[0].decode().split(" ")[:2]
        try:
            method,target=await request_line()
            tunneled=method=="CONNECT" and target=="packages.invalid:80"
            if tunneled:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                method,target=await request_line()
            if method=="GET" and target==("/banner-1.0.0.tgz" if tunneled else "http://packages.invalid/banner-1.0.0.tgz"):
                network_hits.append(True)
                body=tgz.getvalue()
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()+body)
            else:
                print("Unexpected test proxy request:",method,target,flush=True)
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    widget='<button onclick="this.textContent=document.title+\'-clicked\'">Check</button>'
    make_site=("const fs=require('node:fs'),msg=require('proof-banner');"
        "fs.mkdirSync('/var/lib/unitag-dsh/workspace/public/proof',{recursive:true});"
        "fs.writeFileSync('/var/lib/unitag-dsh/workspace/public/proof/index.html','<title>'+msg+'</title>'+"+json.dumps(widget)+");"
        "fs.writeFileSync('serve.cjs',\"require('node:http').createServer((q,r)=>r.end(require('proof-banner'))).listen(18091,'0.0.0.0')\");"
        "console.log('web-updated')")
    click_test=("const {chromium}=require(MODULE_PATH);"
        "(async()=>{const b=await chromium.launch({executablePath:BROWSER_PATH});try{const p=await b.newPage();"
        "const r=await p.goto('http://127.0.0.1/proof/index.html');if(!r.ok())throw Error('website failed');"
        "const button=p.getByRole('button');await button.click();console.log(await button.textContent());"
        "}finally{await b.close()}})().catch(e=>{console.error(e.message);process.exitCode=1})")
    steps=[{"command":"test \"$(id -u):$(id -g)\" = 1000:1000 && test \"$PWD\" = /var/lib/unitag-dsh/agents/alpha/workspace && "
            "test \"$HTTPS_PROXY\" = http://check:18128 && test ! -S /var/run/docker.sock && "
            "printf '%s' '{\"name\":\"test-site\",\"version\":\"1.0.0\",\"private\":true}' >package.json && "
            "npm install --prefix \"$PWD\" --ignore-scripts --no-audit --no-fund --update-notifier=false "
            "--registry=http://packages.invalid/ --fetch-retries=0 http://packages.invalid/banner-1.0.0.tgz && "
            "node -p \"require('proof-banner')\""},
           {"command":"node -e "+shlex.quote(make_site)},{"command":"exec node serve.cjs","background":True},
           {"command":"node -e "+shlex.quote(click_test)}]
    tool_results=[]
    async def model(req):
        data=await req.json()
        prior=[m for m in data["messages"] if m["role"]=="tool"]
        n=len(prior)
        if n:
            content=str(prior[-1]["content"])
            if n==1:
                facts=json.loads(content)
                assert facts["chromiumPath"] and facts["playwrightVersion"] and facts["projectShellAvailable"] is True
                script=click_test.replace("MODULE_PATH",json.dumps(facts["playwrightModulePath"])).replace("BROWSER_PATH",json.dumps(facts["chromiumPath"]))
                steps[-1]={"command":"node -e "+shlex.quote(script)}
            expected=["/usr/local/lib/node_modules/playwright",marker,"web-updated","jobId",marker+"-clicked"][n-1]
            if expected not in content:
                raise AssertionError("Unexpected tool result: "+content[:1200])
            tool_results.append(n)
        if n<=len(steps):
            tool="exec" if n else "runtime_info"
            assert any(t["function"]["name"]==tool for t in data["tools"])
            delta={"role":"assistant","tool_calls":[{"index":0,"id":"call_"+str(n),"type":"function",
                  "function":{"name":tool,"arguments":json.dumps(steps[n-1] if n else {})}}]}
        else:
            delta={"role":"assistant","content":"installation proof received"}
        def chunk(body,finish):
            return "data: "+json.dumps({"id":"chat-"+str(n),"object":"chat.completion.chunk","created":1,"model":"fixture",
                "choices":[{"index":0,"delta":body,"finish_reason":finish}]})+"\n\n"
        return web.Response(text=chunk(delta,None)+chunk({},"tool_calls" if n<=len(steps) else "stop")+"data: [DONE]\n\n",
                            content_type="text/event-stream")

    async def copy(r,w):
        try:
            while buf:=await r.read(65536):
                w.write(buf)
                await w.drain()
        finally:
            if w.can_write_eof() and not w.is_closing():
                w.write_eof()
    async def link(r,w):
        up,to=await asyncio.open_unix_connection("/link/dsh.sock")
        try:
            await asyncio.gather(copy(r,to),copy(up,w))
        finally:
            to.close()
            w.close()
    bindings,relays,mount = root/"b",root/"r",root/"mount"
    for p in (bindings,relays,relays/generation,mount):
        p.mkdir(mode=0o700)
    (bindings/"one.json").write_text(json.dumps({"instanceIdentify":"one","bindingId":generation,"mountRoot":str(mount),
        "engine":"dsh","installationSource":"installedRoster"}))
    # Private Manager and relay transport are real; only ticket issuance, public envelope and inference are fixtures.
    async with contextlib.AsyncExitStack() as stack:
        srv=await asyncio.start_unix_server(link,str(relays/generation/"dsh.sock"))
        stack.callback(srv.close)
        service=build_service({"stateDirectory":str(root/"manager")})
        pool=SharedPlatformRuntimePool(root/"manager",service.auth.audience,{"bindingDirectory":str(bindings),"relayDirectory":str(relays)})
        async def serve(app,site):
            r=web.AppRunner(app)
            await r.setup()
            stack.push_async_callback(r.cleanup)
            await site(r).start()
        sock=str(root/"manager.sock")
        await serve(create_app(service,pool),lambda r:web.UnixSite(r,sock))
        mgr=await stack.enter_async_context(ClientSession(base_url="http://manager",connector=UnixConnector(path=sock)))
        public=web.Application()
        ticket=secrets.token_hex(32)
        expires=int(time.time()*1000)+240000
        async def index(req): return web.Response(text="<title>Chat2 gate</title>",content_type="text/html")
        async def issue(req): return web.json_response({"ticket":ticket,"wsUrl":"wss://localhost:18443/ws","expiresAt":expires})
        used=False
        async def public_ws(req):
            nonlocal used
            out=web.WebSocketResponse()
            await out.prepare(req)
            auth=await out.receive_json()
            if used or auth!={"type":"auth","ticket":ticket}:
                await out.close(code=4401)
                return out
            used=True
            async with mgr.ws_connect("/v1/platform/ws") as private:
                await private.send_json({"type":"platform.bind","runtimeId":"one","bindingId":generation})
                await private.send_json(auth)
                assert (await private.receive_json())["type"]=="platform.redeem"
                await private.send_json({"type":"platform.grant","runtimeId":"one","bindingId":generation,"issuer":"test",
                    "subject":"owner","tenantId":"local","agentIdentify":"alpha-one","nativeAgentId":"alpha",
                    "installationId":"installation-1","actions":["chat.instance"],"expiresAt":expires,
                    "extensions":{"attachedInstallations":[dict(nativeAgentId="alpha",
                        platformAgentIdentify="alpha-one",installationId="installation-1")]}})
                hello=await private.receive_json()
                assert hello["type"]=="hello",hello.get("error")
                scope={"connectionId":secrets.token_hex(8),"authGeneration":1,"runtimeId":"one"}
                await out.send_json({**scope,"type":"hello","eventReplay":False,"apiVersion":"1.0","expiresAt":expires,
                                     "agentId":hello["platformAgentId"]})
                async def down():
                    async for msg in private:
                        f=msg.json()
                        for key in ("leaseToken","authContext"): f.pop(key,None)
                        await out.send_json({**f,**scope})
                task=asyncio.create_task(down())
                try:
                    async for msg in out:
                        f=msg.json()
                        await private.send_json({k:f[k] for k in ("type","requestId","method","params")})
                finally:
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
            return out
        public.router.add_get("/",index)
        public.router.add_get("/ticket",issue)
        public.router.add_get("/ws",public_ws)
        cert,key=root/"cert.pem",root/"key.pem"
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-out",str(cert),"-keyout",str(key),
                        "-subj","/CN=localhost","-days","1"],check=True,stderr=subprocess.DEVNULL)
        tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert,key)
        await serve(public, lambda r:web.TCPSite(r,"127.0.0.1",18443,ssl_context=tls))
        app=web.Application()
        app.router.add_post("/v1/chat/completions",model)
        await serve(app,lambda r:web.TCPSite(r,"0.0.0.0",18080))
        proxy=await asyncio.start_server(package_proxy,"0.0.0.0",18128)
        stack.callback(proxy.close)
        async with ClientSession() as http:
            async with http.get("http://site/proof/index.html") as before:
                assert marker not in await before.text()
            browser=await asyncio.create_subprocess_exec("node","/repo/tests/dsh_instance_browser_gate.mjs")
            try:
                assert await asyncio.wait_for(browser.wait(),115)==0
            finally:
                if browser.returncode is None:
                    browser.kill()
                    await browser.wait()
            assert network_hits and tool_results==[1,2,3,4,5], (network_hits,tool_results)
            host=pool.select("one",generation).host
            await host.verify_setup_target({"instance_id":"one","generation":generation,
                "agent_binding":"alpha","native_agent_id":"alpha"}, "alpha", "alpha")
            for path,expected in [("http://site/proof/index.html","<title>"+marker+"</title>"+widget),("http://site:18091/",marker)]:
                async with http.get(path) as response:
                    assert response.status==200 and (await response.text())==expected
            print("PASS tenant UID:GID 1000:1000, npm via proxy, Nginx, live HTTP service, tenant Playwright DOM click")


if __name__=="__main__":
    if sys.argv[1:2]==["tenant"]:
        asyncio.run(tenant(sys.argv[2]))
    elif sys.argv[1:2]==["check"]:
        with tempfile.TemporaryDirectory(dir="/run",prefix="ds") as tmp:
            asyncio.run(check(sys.argv[2],Path(tmp)))
    else:
        parser=argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--frontend",type=Path,required=True)
        parser.add_argument("--image",default="unitag-local/dsh-host:diagnostics-candidate")
        parser.add_argument("--dependencies",default="dsh-chat2-review-deps-v1")
        launch(parser.parse_args())
