"""Mount a job-scoped private listener under one Host-owned public prefix."""
import argparse
import hashlib
import http.client
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_manage.core.agent_installations import normalize_public_path
from agent_manage.install_http_probe import Response, verify_site


SITES = Path("/run/dsh-sites")


def host_location(prefix, job):
    prefix = normalize_public_path(prefix)
    if not re.fullmatch(r"[0-9a-f]{32}", job):
        raise ValueError("Invalid bound job")
    base = SITES / job
    return f"""location = {prefix[:-1]} {{ absolute_redirect off; return 308 {prefix}$is_args$args; }}
location ^~ {prefix} {{
    if (!-f {base}/ready) {{ return 404; }}
    proxy_pass http://unix:{base}/http.sock:/;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_cookie_path / {prefix};
    proxy_buffering off;
    proxy_read_timeout 360s;
}}
"""


def prepare_client(source, prefix, files):
    prefix = normalize_public_path(prefix)
    pending = []
    for name, rule in files.items():
        f = source / name
        if f != f.resolve() or not f.is_relative_to(source) or f.stat().st_size > 2 << 20:
            raise ValueError("Invalid client asset")
        data = f.read_bytes()
        if hashlib.sha256(data).hexdigest() != rule["sha256"]:
            raise ValueError("Client asset does not match release")
        for literal, count in rule["references"].items():
            before = literal.encode()
            if before.count(b"/") < 1 or data.count(before) != count:
                raise ValueError("Client reference does not match release")
            data = data.replace(before, before.replace(b"/", prefix.encode(), 1))
        pending.append((f, data))
    for f, data in pending:
        f.write_bytes(data)


class JobSite:
    def __init__(self, a):
        self.prefix = normalize_public_path(a.public_path)
        self.root = SITES / a.job
        self.uid, self.port = a.uid, a.port
        if not self.port or not 1024 <= self.port <= 65535:
            raise ValueError("Expected a private application port")
        self.root.mkdir(parents=True, mode=0o755, exist_ok=True)
        for folder in (SITES, self.root):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
                raise ValueError("Unsafe private route mount")
        self.private = self.root / "private"
        self.socket = self.private / "backend.sock"
        self.publish_lock = threading.Lock()
        # A policy is trusted release data, not an executable or a ZIP-supplied file.
        policy = Path(__file__).with_name("dsh-site-profiles") / (a.sha256 + ".json")
        self.policy = json.loads(policy.read_bytes()) if policy.exists() else {}

    def prepare(self, workspace, env):
        self.private.mkdir(mode=0o700)
        os.chown(self.private, self.uid, self.uid)
        prepare_client(workspace, self.prefix, self.policy.get("clientAssets", {}))
        env["UNITAG_PUBLIC_PATH"] = self.prefix
        state = Path(tempfile.mkdtemp(prefix="dsh-private-nginx-"))
        os.chown(state, self.uid, self.uid)
        # The package may edit its own private server only. Never let it edit
        # the instance server block that owns root and neighbouring websites.
        if self.policy.get("packageNginx"):
            route = "location / { try_files $uri $uri/ =404; }"
            static = state / "public"
            static.mkdir()
        else:
            route = (f"location / {{ proxy_pass http://127.0.0.1:{self.port}; "
                     "proxy_set_header Host $http_host; proxy_buffering off; }")
            static = state
        config = state / "standalone.conf"
        config.write_text(f"""worker_processes 1;
pid {state}/nginx.pid;
error_log {state}/error.log;
events {{ worker_connections 256; }}
http {{
    include /etc/nginx/mime.types;
    access_log off;
    client_body_temp_path {state}/client;
    proxy_temp_path {state}/proxy;
    fastcgi_temp_path {state}/fastcgi;
    scgi_temp_path {state}/scgi;
    uwsgi_temp_path {state}/uwsgi;
    server {{
        listen unix:{self.socket};
        server_name _;
        absolute_redirect off;
        root {static};
        {route}
    }}
}}
""")
        os.chown(config, self.uid, self.uid)
        if self.policy.get("packageNginx"):
            env["NGINX_CONF"] = str(config)
        self.config = config

    def start_proxy(self):
        if not self.policy.get("packageNginx"):
            subprocess.run(["/usr/sbin/nginx", "-p", str(self.config.parent), "-c", str(self.config)],
                           user=self.uid, group=self.uid, extra_groups=[], check=True, timeout=8,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def get(self, path, limit):
        c = http.client.HTTPConnection("localhost", timeout=2)
        try:
            endpoint = self.root / "http.sock"
            if not stat.S_ISSOCK(endpoint.lstat().st_mode):
                return Response(None, "", None)
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(2)
                s.connect(str(endpoint))
                c.sock = s
                c.request("GET", path, headers={"Host": "localhost", "Accept-Encoding": "identity"})
                res = c.getresponse()
                body = res.read(limit + 1)
                mime = res.getheader("Content-Type", "").split(";")[0].lower()
                return Response(res.status, mime, body if len(body) <= limit else None)
        except (OSError, http.client.HTTPException):
            return Response(None, "", None)
        finally:
            c.close()

    def publish_verified(self):
        with self.publish_lock:
            final = self.root / "http.sock"
            ready = self.root / "ready"
            if not final.exists():
                try:
                    if not stat.S_ISSOCK(self.socket.lstat().st_mode):
                        return None
                    self.socket.replace(final)
                except FileNotFoundError:
                    return None
            # Verify the same endpoint the public nginx will use. Its name is
            # now in a root-owned directory; the package cannot swap it out.
            value = self._verify() if stat.S_ISSOCK(final.lstat().st_mode) else None
            if value is None:
                ready.unlink(missing_ok=True)
            elif not ready.exists():
                ready.touch(mode=0o644)
            return value

    def _verify(self):
        digest = None
        def fetch(url, limit):
            nonlocal digest
            target = urlsplit(url)
            if not target.path.startswith(self.prefix):
                raise ValueError("Probe escaped public prefix")
            path = "/" + target.path[len(self.prefix):] + ("?" + target.query if target.query else "")
            response = self.get(path, min(limit, 1 << 20))
            if path == "/" and response.body:
                digest = hashlib.sha256(response.body).hexdigest()
            return response
        protected = self.policy.get("protectedPath")
        checks = verify_site("setup", self.prefix, fetch=fetch, protected=protected)
        if (checks["page"]["state"] != "pass" or any(c["state"] != "pass" for c in checks["assets"])
                or protected and checks["protected"]["state"] != "pass"):
            return None
        if path := self.policy.get("healthPath"):
            health = self.get("/" + path, 65536)
            if health.status != 200 or health.mime != "application/json":
                return None
        return digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-path", required=True)
    parser.add_argument("--job", required=True)
    args = parser.parse_args()
    print(host_location(args.public_path, args.job), end="")
