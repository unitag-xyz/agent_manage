#!/usr/bin/env python3
"""Host-selected entry: old releases lacking DSH must never execute OpenClaw."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["UNITAG_AGENT_MANAGER_ENGINE"] = "dsh"
from agent_manage.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
