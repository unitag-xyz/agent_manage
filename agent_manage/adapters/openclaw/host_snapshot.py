"""Produce a trusted binding from one container, independently of the relay being checked."""
import base64
import hashlib
import hmac
import json
import sqlite3
import subprocess
from contextlib import closing

from ...path_io import local_path, read_without_links
from .version import implementation


def _existing_key(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute("SELECT hmac_key FROM config_revision_keys WHERE id=1").fetchone()


def initialize_native_projection():
    # A virgin Gateway creates its own revision key on its first config.get.
    # Discard the response: no pin is ever learned from that connection.
    subprocess.run(["/usr/local/bin/node", "--input-type=module", "-"], cwd="/app",
        env={"HOME": "/home/node", "PATH": "/usr/local/bin:/usr/bin:/bin"}, input=b"""
import fs from 'node:fs';
import {callGatewayFromCli} from 'openclaw/plugin-sdk/gateway-runtime';
const cfg = JSON.parse(fs.readFileSync('/home/node/.openclaw/openclaw.json','utf8'));
const token = cfg.gateway?.auth?.token, port = cfg.gateway?.port ?? 18789;
if (typeof token !== 'string' || !token || !Number.isInteger(port) || port < 1 || port > 65535) process.exit(1);
await callGatewayFromCli('config.get',{url:'ws://127.0.0.1:'+port, token, timeout:'2500',json:true},{},
                         {scopes:['operator.admin'], progress:false});
""", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=7, check=True)


def capture(package, state, *, initialize=None):
    info = json.loads(read_without_links(package, 1024 * 1024))
    version = info.get("version")
    if (info.get("name") != "openclaw" or not isinstance(version, str)
            or implementation(version, "runtime") != "v2026_7"):
        raise ValueError("Unsupported Host snapshot layout")
    result = {"nativeVersion": version}
    if implementation(version, "revision_pin") is None:
        return result
    cfg = state / "openclaw.json"
    digest = hashlib.sha256(read_without_links(cfg, 8 << 20)).hexdigest()
    # Match July's native projectRawHash using only this installation's existing
    # key. Neither config bytes nor key leave the target container; never mint a key.
    database = local_path(state / "state/openclaw.sqlite")
    row = _existing_key(database)
    if row is None and initialize is not None:
        initialize()
        row = _existing_key(database)
    if not row or not isinstance(row[0], bytes) or len(row[0]) != 32:
        raise ValueError("Native revision state unavailable")
    message = json.dumps(["openclaw.gateway.config-revision.raw.v1", digest], separators=(",", ":")).encode()
    revision = base64.urlsafe_b64encode(hmac.digest(row[0], message, "sha256")).rstrip(b"=").decode()
    if hashlib.sha256(read_without_links(cfg, 8 << 20)).hexdigest() != digest:
        raise ValueError("Configuration changed during capture")
    result["configRevisionPin"] = {"rawSha256": digest, "gatewayRevision": "hmac-sha256:v1:" + revision}
    return result
