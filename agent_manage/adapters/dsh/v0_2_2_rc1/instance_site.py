"""Mount a tenant-owned service on its assigned prefix, never replace the instance server block."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

from dsh_site import prepare_client
from agent_manage.core.agent_installations import normalize_public_path
from agent_manage.install_http_probe import fetch_url, verify_site

CONFIG = Path("/opt/unitag-dsh/nginx.conf")
SITES = Path("/var/lib/unitag-dsh/managed-sites")
NGINX = ["/usr/sbin/nginx","-p","/tmp/unitag-dsh","-c",str(CONFIG)]


def policy(r):
    p = Path(__file__).resolve().parents[4] / "scripts/dsh-site-profiles" / (r["binding"][-1] + ".json")
    return json.loads(p.read_bytes()) if p.is_file() else {}


def ports(path):
    p = path / "ports"
    if not p.exists():
        with socket.socket() as backend, socket.socket() as front:
            for s in (backend,front):
                s.bind(("127.0.0.1",0))
            p.write_text(json.dumps([backend.getsockname()[1],front.getsockname()[1]]))
    result = json.loads(p.read_bytes())
    if len(result) != 2 or any(type(v) != int or not 1024 <= v <= 65535 for v in result):
        raise ValueError("Invalid private ports")
    return result


def prepare_site(path, ws, r):
    prefix = normalize_public_path(r["prefix"])
    if f"include {SITES}/*.conf;" not in CONFIG.read_text():
        raise ValueError("Image does not support managed routes")
    backend, front = ports(path)
    profile = policy(r)
    env = {"PORT":str(backend),"UNITAG_PUBLIC_PATH":prefix}
    cfg = json.loads((SITES.parent/"chat2.json").read_bytes())
    # The hook runs as the instance user. No provider values enter tool responses or the journal.
    if cfg.get("key") and cfg.get("model",{}).get("baseUrl") and cfg["model"].get("id"):
        env.update(MODEL_NAME=cfg["model"]["id"], MODEL_BASE_URL=cfg["model"]["baseUrl"], MODEL_API_KEY=cfg["key"])
    if profile.get("packageNginx"):
        nginx = path / "package-nginx.conf"
        if not nginx.exists():
            static = path / "public"
            static.mkdir(exist_ok=True)
            prepare_client(ws,prefix,profile.get("clientAssets",{}))
            nginx.write_text(f"""worker_processes 1;
pid {path}/nginx.pid;
error_log {path}/nginx-error.log;
events {{ worker_connections 256; }}
http {{
  include /etc/nginx/mime.types;
  access_log off;
  client_body_temp_path {path}/body;
  proxy_temp_path {path}/proxy;
  fastcgi_temp_path {path}/fastcgi;
  uwsgi_temp_path {path}/uwsgi;
  scgi_temp_path {path}/scgi;
  server {{
    listen 127.0.0.1:{front};
    server_name _;
    absolute_redirect off;
    root {static};
    location / {{ try_files $uri $uri/ =404; }}
  }}
}}
""")
        env["NGINX_CONF"] = str(nginx)
    return env


def verify_and_mount(path, ws, r):
    prefix = normalize_public_path(r["prefix"])
    profile = policy(r)
    app, package = ports(path)
    port = package if profile.get("packageNginx") else app
    agent = r["binding"][3]
    owner = "# manager agent " + agent + "\n"
    SITES.mkdir(exist_ok=True)
    if SITES != SITES.resolve():
        raise ValueError("Unexpected route directory")
    dest = SITES / (hashlib.sha256(prefix.encode()).hexdigest() + ".conf")
    config = owner + f"""location = {prefix[:-1]} {{ absolute_redirect off; return 308 {prefix}$is_args$args; }}
location ^~ {prefix} {{
  proxy_pass http://127.0.0.1:{port}/;
  proxy_set_header Host $http_host;
  proxy_set_header X-Forwarded-Host $http_host;
  proxy_set_header X-Forwarded-Proto https;
  proxy_set_header X-Forwarded-For $remote_addr;
  proxy_cookie_path / {prefix};
  proxy_buffering off;
}}
"""
    def nginx(*args):
        subprocess.run([*NGINX,*args],check=True,timeout=8,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    with (SITES/".lock").open("ab") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        previous = dest.read_text() if dest.exists() else None
        if previous is not None and not previous.startswith(owner):
            raise ValueError("Prefix belongs to another agent")
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(config)
        tmp.replace(dest)
        try:
            nginx("-t")
            nginx("-s","reload")
            for _ in range(12):
                body = None
                def local(url, limit):
                    nonlocal body
                    uri = urlsplit(url)
                    response = fetch_url("http://127.0.0.1" + uri.path + ("?"+uri.query if uri.query else ""),limit)
                    if uri.path == prefix:
                        body = response.body
                    return response
                result = verify_site(r["binding"][0], prefix, fetch=local, protected=profile.get("protectedPath"))
                if (body and result["page"]["state"] == "pass" and all(a["state"] == "pass" for a in result["assets"])
                        and (not profile.get("protectedPath") or result["protected"]["state"] == "pass")
                        and (not profile.get("healthPath") or fetch_url("http://127.0.0.1"+prefix+profile["healthPath"],65536).status == 200)):
                    return {"siteDigest":hashlib.sha256(body).hexdigest(),"sitePrefix":prefix}
                time.sleep(.25)
            raise ValueError("Website probe failed")
        except (OSError, ValueError, subprocess.SubprocessError):
            if previous is None:
                dest.unlink(missing_ok=True)
            else:
                tmp.write_text(previous)
                tmp.replace(dest)
            nginx("-t")
            nginx("-s","reload")
            raise
