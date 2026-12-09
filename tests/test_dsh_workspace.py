import os
from pathlib import Path
import shutil
import subprocess
import unittest


class WorkspaceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix" and shutil.which("node"), "requires Linux and Node")
    def test_scoped_workspace_tools(self):
        subprocess.run(["node", str(Path(__file__).with_name("dsh_workspace_gate.mjs"))],
                       check=True, timeout=15)
