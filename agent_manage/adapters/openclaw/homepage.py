"""Seed the default portfolio in the managed container's public directory."""

from html import escape
import os
from pathlib import Path

from ...file_io import stage_bytes
from ...path_io import local_path, read_without_links


_TEMPLATE = Path(__file__).resolve().parents[2] / "homepage_template"
_ASSET_DIR = "_homepage"
_ASSETS = (
    "config.js", "cover.js", "profile.js", "site.js", "style.css", "demo.html",
    "assets/avatar.svg", "assets/project.svg", "assets/share.jpg", "examples/project.html",
)


def _publish_new(path: Path, content: bytes) -> bool:
    # Publish only a complete file, without replacing a concurrent or user-authored file.
    draft = stage_bytes(path, content, mode=0o644)
    try:
        os.link(draft, path)
        return True
    except FileExistsError:
        return False
    finally:
        draft.unlink()


def initialize_homepage(public_root: Path, base_url: str | None, *, dry_run: bool) -> dict:
    index = public_root / "index.html"
    if os.path.lexists(index):
        return {"status": "skipped", "reason": "existing_index"}
    if dry_run:
        return {"status": "planned", "path": str(index)}

    # Only publish the shipped public files. Keep dependencies in their own namespace.
    try:
        local_path(public_root).mkdir(mode=0o755, parents=True, exist_ok=True)
        for name in _ASSETS:
            destination = public_root / _ASSET_DIR / name
            data = (_TEMPLATE / name).read_bytes()
            local_path(destination.parent).mkdir(mode=0o755, parents=True, exist_ok=True)
            if not _publish_new(destination, data):
                try:
                    if read_without_links(destination, len(data)) == data:
                        continue
                except (OSError, ValueError):
                    pass
                return {"status": "skipped", "reason": "asset_conflict", "path": str(destination)}

        html = (_TEMPLATE / "index.html").read_text(encoding="utf-8")
        if base_url:
            site = escape(base_url, quote=True)
            poster = site + _ASSET_DIR + "/assets/share.jpg"
            html = html.replace('content="./_homepage/assets/share.jpg"', f'content="{poster}"')
            html = html.replace("</head>", f'  <link rel="canonical" href="{site}">\n</head>', 1)
        if not _publish_new(index, html.encode("utf-8")):
            return {"status": "skipped", "reason": "existing_index"}
    except (OSError, ValueError) as exc:
        return {"status": "failed", "reason": type(exc).__name__, "path": str(index)}
    return {"status": "installed", "path": str(index), "profile_endpoint": "/api/instance-publicinfo"}
