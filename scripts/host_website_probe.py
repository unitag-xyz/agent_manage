#!/usr/bin/env python3
"""Entrypoint for the systemd socket-activated website probe."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_manage.host_website_probe import serve_probe


if __name__ == "__main__":
    serve_probe(sys.stdin.buffer, sys.stdout.buffer)
