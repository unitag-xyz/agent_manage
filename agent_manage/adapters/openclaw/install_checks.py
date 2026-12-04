"""Read-only diagnostics in the installation workspace, never a deployment authority."""

import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import subprocess

from ...core.agent_installations import normalize_public_path
from ...path_io import read_without_links


_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}")
_SOURCE = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".py", ".sh", ".html", ".md", ".yaml", ".json"}
_DIRS = {"bin", "scripts", "src", "lib", "web", "public", "app", "server", "client", "docs", "frontend", "backend"}
_SIGNALS = {
    "lifecycle": re.compile(r"\b(?:listen|spawn|healthcheck)\b|/health\b", re.I),
    "proxy": re.compile(r"\b(?:proxy_pass|try_files|nginx)\b", re.I),
    "browserPath": re.compile(r"""(?:fetch\(\s*|(?:href|src)\s*=\s*)['"]/""", re.I),
    "modelSettings": re.compile(r"\b(?:api_key|apiKey|baseUrl|MODEL_BASE_URL|MODEL_API_KEY)\b", re.I),
}


def workspace_file(root, name):
    if not isinstance(name, str) or len(name) > 512 or not all(_NAME.fullmatch(p) for p in name.split("/")):
        raise ValueError("expected workspace-relative file")
    return root / name


def inspect_package(root):
    entrypoints = [s for s in ("install.md", "install.sh", "start.sh", "template.yaml", "package.json")
                   if not (root / s).is_symlink() and (root / s).is_file()]
    hints, dirs, scanned, visited, partial = [], [root], 0, 0, False
    # Bounded breadth first. Never open dependency trees, state, dotfiles or linked files.
    while dirs and scanned < 128 and len(hints) < 60 and visited < 32:
        directory = dirs.pop(0)
        visited += 1
        try:
            with os.scandir(directory) as entries:
                batch = list(islice(entries, 257))
            partial |= len(batch) > 256
            for entry in sorted(batch[:256], key=lambda e: e.name):
                if scanned >= 128 or len(hints) >= 60:
                    partial = True
                    break
                if not _NAME.fullmatch(entry.name):
                    continue
                path = Path(entry.path)
                if entry.name in _DIRS and entry.is_dir(follow_symlinks=False):
                    if len(path.relative_to(root).parts) <= 4 and len(dirs) < 24:
                        dirs.append(path)
                    else:
                        partial = True
                if path.suffix not in _SOURCE or not entry.is_file(follow_symlinks=False):
                    continue
                if path.suffix == ".json" and path.name != "package.json":
                    continue
                scanned += 1
                try:
                    lines = read_without_links(path, 96 * 1024).decode("utf-8").splitlines()
                except (OSError, ValueError):
                    partial = True
                    continue
                for tag, pattern in _SIGNALS.items():
                    line = next((i for i, s in enumerate(lines, 1) if pattern.search(s)), None)
                    if line:
                        hints.append({"kind": tag, "file": path.relative_to(root).as_posix(), "line": line})
        except OSError:
            partial = True
    return {"entrypoints": entrypoints, "hints": hints[:60], "partial": partial or bool(dirs)}


# Keep raw spellings (including quotes/escapes); do not flatten nested blocks.
_TOKEN = re.compile(r"""\s+|\#[^\r\n]*|[{};]|(?:[^\s#{};'"\\]|\\[\s\S]|"(?:[^"\\]|\\[\s\S])*"|'(?:[^'\\]|\\[\s\S])*')+""")


def route_stamp(config, prefix, *, owned_spans=None):
    """Fingerprint everything except literal assigned locations directly in http/server.

    A conservative structural comparison, not an nginx parser or a syntax/security approval.
    Unsupported syntax is rejected instead of reconstructed.
    """
    prefix = normalize_public_path(prefix)
    if len(config) > 256 * 1024 or "${" in config:
        raise ValueError("unsupported config")
    stack, pending, protected, skip_depth, end, servers = [], [], [], 0, 0, 0
    directive_start = owned_start = 0
    for match in _TOKEN.finditer(config):
        if match.start() != end:
            raise ValueError("unsupported config")
        end = match.end()
        token = match.group()
        if token.isspace() or token.startswith("#"):
            continue
        if token == "{":
            if not pending or len(stack) >= 32:
                raise ValueError("invalid block")
            direct = stack == [("http",), ("server",)]
            loc = pending[1:] if pending[0] == "location" else []
            literal = (loc[0] if len(loc) == 1 else loc[1]
                       if len(loc) == 2 and loc[0] in ("=", "^~") else "")
            owned = direct and ((literal.startswith(prefix) and
                                 re.fullmatch(r"/[A-Za-z0-9_./-]+", literal) and ".." not in literal)
                                or loc == ["=", prefix.rstrip("/")])
            if owned:
                skip_depth = len(stack) + 1
                owned_start = directive_start
            if not skip_depth:
                protected.append(["block", *pending])
            if stack == [("http",)] and pending == ["server"]:
                servers += 1
            stack.append(tuple(pending))
            pending = []
        elif token == "}":
            if not stack or pending:
                raise ValueError("unbalanced config")
            if not skip_depth:
                protected.append(["end"])
            if skip_depth == len(stack):
                if owned_spans is not None:
                    owned_spans.append((owned_start, match.end()))
                skip_depth = 0
            stack.pop()
        elif token == ";":
            if not pending:
                raise ValueError("empty directive")
            if not skip_depth:
                protected.append(["directive", *pending])
            pending = []
        else:
            if not pending:
                directive_start = match.start()
            pending.append(token)
    if end != len(config) or pending or stack or servers != 1:
        raise ValueError("unsupported config")
    return hashlib.sha256(json.dumps(protected, separators=(",", ":")).encode()).hexdigest()


def syntax_check(root, name):
    path = workspace_file(root, name)
    data = read_without_links(path, 1024 * 1024)
    if path.suffix == ".sh":
        cmd = ["bash", "-n"]
    elif path.suffix in (".cjs", ".mjs", ".js"):
        cmd = ["node", "--check"]
        mode = {".cjs": "commonjs", ".mjs": "module"}.get(path.suffix)
        if path.suffix == ".js":
            for directory in path.parents:
                try:
                    manifest = json.loads(read_without_links(directory / "package.json", 128 << 10))
                except FileNotFoundError:
                    if directory == root:
                        break
                    continue
                except (OSError, ValueError):
                    return "unknown"
                if not isinstance(manifest, dict):
                    return "unknown"
                mode = manifest.get("type")
                break
        if mode in ("module", "commonjs"):
            cmd.append("--input-type=" + mode)
    else:
        return "unknown"
    try:
        proc = subprocess.run(cmd, input=data, cwd=root, timeout=4, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env={"PATH": os.defpath + ":/usr/local/bin"})
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return "pass" if proc.returncode == 0 else "fail"
