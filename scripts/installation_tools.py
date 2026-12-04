"""Installation observations and a scoped single-service mount for the bound container user."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.installation_env import PERSISTENT, runtime_facts
from agent_manage.adapters.openclaw.install_checks import inspect_package, route_stamp, syntax_check, workspace_file
from agent_manage.adapters.openclaw.site_mount import MountError
from agent_manage.core.agent_installations import normalize_public_path
from agent_manage.core.instance_profiles import _validate_id
from agent_manage.install_http_probe import fetch_url, fingerprint, observation, path_only, verify_site
from agent_manage.path_io import read_without_links


def baseline_path(args):
    identity = [os.geteuid(), args.instance, args.installation, args.agent, args.prefix, str(Path.cwd())]
    tag = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return Path("/tmp") / ("unitag-install-check-" + tag) / "before.json"


def capture(args, facts, path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    st = path.parent.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise ValueError("unsafe snapshot directory")
    try:
        return json.loads(read_without_links(path, 8192))
    except FileNotFoundError:
        pass
    routes = None
    if (facts.get("nginxMaster") or {}).get("config") == PERSISTENT:
        try:
            routes = route_stamp(read_without_links(PERSISTENT, 256 << 10).decode(), args.prefix)
        except (OSError, ValueError):
            pass
    guards = {p: fingerprint(fetch_url(f"https://{args.instance}.dola.site{p}", 4 << 20))
              for p in dict.fromkeys(["/", *args.neighbour])}
    before = {"outsideRoutes": routes, "guards": guards}
    # First complete preflight wins, even when inspect is retried concurrently.
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w") as tmp:
        json.dump(before, tmp)
        tmp.flush()
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            return json.loads(read_without_links(path, 8192))
    return before


def load_before(args):
    try:
        return json.loads(read_without_links(baseline_path(args), 8192))
    except FileNotFoundError:
        return {"outsideRoutes": None, "guards": {"/": None}}


def receipt(args):
    config = Path(os.environ.get("OPENCLAW_CONFIG_PATH", "/home/node/.openclaw/openclaw.json"))
    try:
        row = json.loads(read_without_links(config.parent / "agent-manage/hooks" / (args.agent + ".json"), 256 << 10))
        if row.get("installation_id") == args.installation and row.get("workspace") == str(Path.cwd()):
            status = row.get("setup_status")
            if status in ("complete", "failed", "repairable", "running", "blocked"):
                return {"state": "pass" if status == "complete" else "fail" if status in ("failed", "blocked", "repairable")
                        else "unknown", "hook": status}
    except (ValueError, OSError, AttributeError):
        pass
    return {"state": "unknown"}


def run(args):
    _validate_id(args.instance)
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", s) for s in (args.installation, args.agent)):
        raise ValueError("invalid scope")
    if args.prefix is not None:
        args.prefix = normalize_public_path(args.prefix)
    root = Path.cwd()
    if args.command == "mount":
        from agent_manage.adapters.openclaw.site_mount import apply_mount
        from scripts.installation_env import nginx_master
        if not args.prefix or not 1024 <= args.port <= 65535:
            raise ValueError("invalid service")
        if bool(args.token_header) != bool(args.token_file):
            raise ValueError("proxy authentication needs both a header and a private file")
        if args.replace_route_sha256 is not None and (
                not args.token_file or not re.fullmatch(r"[0-9a-f]{64}", args.replace_route_sha256)):
            raise ValueError("legacy route replacement requires a digest and private proxy authentication")
        if receipt(args).get("hook") != "complete":
            return {"state": "fail", "reason": "no-matching-complete-hook"}
        return apply_mount(args, load_before(args), (nginx_master(Path("/proc")) or {}).get("config"))
    if args.command == "inspect":
        facts = runtime_facts()
        result = {"runtime": facts, "package": inspect_package(root), "receipt": receipt(args),
                  "hookArguments": ["--if-needed", "--installation-id", "--agent", "--local-service"],
                  "repairArguments": ["--resume-after", "--blocked-after"]}
        if (args.neighbour and not args.prefix) or len(args.neighbour) > 3:
            raise ValueError("unexpected neighbours")
        if args.prefix:
            for p in args.neighbour:
                path_only(p, absolute=True)
            result["before"] = load_before(args) if args.existing_only else capture(args, facts, baseline_path(args))
        return result
    if args.command == "check-change":
        if len(args.syntax) > 12 or not (args.candidate or args.syntax):
            raise ValueError("missing or excessive check targets")
        result = {"syntax": [{"file": name, "state": syntax_check(root, name)} for name in args.syntax]}
        if args.candidate:
            if not args.prefix:
                raise ValueError("candidate requires a website")
            candidate = read_without_links(workspace_file(root, args.candidate), 256 << 10).decode()
            expected = load_before(args)["outsideRoutes"]
            try:
                actual = route_stamp(candidate, args.prefix)
                state = ("pass" if actual == expected else "fail") if expected else "unknown"
            except ValueError:
                state = "unknown"
            result["outsideRoutes"] = {"state": state}
            # A candidate matching preflight may still overwrite a more recent neighbouring route.
            try:
                live = route_stamp(read_without_links(PERSISTENT, 256 << 10).decode(), args.prefix)
                live_state = ("pass" if live == expected else "fail") if expected else "unknown"
            except (OSError, ValueError):
                live_state = "unknown"
            result["liveOutsideRoutes"] = {"state": live_state}
            result["nginxSyntax"] = {"state": "unknown", "reason": "nginx-test-not-run"}
        return result
    checks = {"receipt": receipt(args)}
    if bool(args.local_port) != bool(args.health) or (args.local_port is not None and not 1 <= args.local_port <= 65535):
        raise ValueError("local port and health path must be supplied together")
    if args.local_port:
        res = fetch_url(f"http://127.0.0.1:{args.local_port}" + path_only(args.health, absolute=True), 65536)
        checks["localHealthHttp"] = observation(res, res.status == 200 and res.body is not None)
    if args.prefix:
        if args.managed_proxy:
            from agent_manage.adapters.openclaw.site_mount import site_source
            config = Path(os.environ.get("OPENCLAW_CONFIG_PATH", "/home/node/.openclaw/openclaw.json"))
            source = site_source(config, config.parent / "workspace", args.agent, args.prefix,
                                 args.installation, str(root))
            checks["managedProxy"] = ({"state": "pass"} if source == "current-managed-proxy" else
                                      {"state": "fail", "reason": "no-matching-current-mount"})
        guards = load_before(args)["guards"]
        if not isinstance(guards, dict) or len(guards) > 4 or "/" not in guards:
            raise ValueError("invalid snapshot")
        checks.update(verify_site(args.instance, args.prefix, protected=args.protected,
                                  guards=guards.items(), client_base_meta=args.client_base_meta))
    elif args.protected or args.client_base_meta or args.managed_proxy:
        raise ValueError("unexpected website options")
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    for key in ("instance", "installation", "agent"):
        common.add_argument("--" + key, required=True)
    common.add_argument("--prefix")
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect", parents=[common])
    inspect.add_argument("--neighbour", action="append", default=[])
    inspect.add_argument("--existing-only", action="store_true")
    change = sub.add_parser("check-change", parents=[common])
    change.add_argument("--syntax", action="append", default=[])
    change.add_argument("--candidate")
    verify = sub.add_parser("verify", parents=[common])
    verify.add_argument("--protected")
    verify.add_argument("--client-base-meta")
    verify.add_argument("--managed-proxy", action="store_true")
    verify.add_argument("--local-port", type=int)
    verify.add_argument("--health")
    mount = sub.add_parser("mount", parents=[common])
    mount.add_argument("--port", required=True, type=int)
    transport_auth = mount.add_mutually_exclusive_group(required=True)
    transport_auth.add_argument("--no-proxy-token", action="store_true")
    transport_auth.add_argument("--token-header")
    mount.add_argument("--token-file")
    mount.add_argument("--replace-route-sha256")
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except MountError as exc:
        print(json.dumps({"error": exc.code}))
        return 2
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print(json.dumps({"error": "INVALID_OR_UNREADABLE_INPUT"}))
        return 2
    print(json.dumps(result))
    if args.command == "inspect":
        return 0
    def failed(value):
        if isinstance(value, dict):
            return value.get("state") == "fail" or any(failed(v) for v in value.values())
        return isinstance(value, list) and any(failed(v) for v in value)
    if args.command == "check-change" and (any(s["state"] != "pass" for s in result["syntax"]) or
                                           any(result[key]["state"] != "pass" for key in
                                               ("outsideRoutes", "liveOutsideRoutes") if key in result)):
        return 1
    return int(failed(result))


if __name__ == "__main__":
    sys.exit(main())
