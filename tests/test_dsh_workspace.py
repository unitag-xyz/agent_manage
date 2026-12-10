import os
from pathlib import Path
import shutil
import subprocess
import unittest


class WorkspaceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix" and shutil.which("node"), "requires Bash and Node")
    def test_project_shell(self):
        subprocess.run(["node", str(Path(__file__).with_name("dsh_shell_gate.mjs"))], check=True, timeout=20)

    @unittest.skipUnless(os.name == "posix" and shutil.which("node"), "requires Linux and Node")
    def test_scoped_workspace_tools(self):
        subprocess.run(["node", str(Path(__file__).with_name("dsh_workspace_gate.mjs"))],
                       check=True, timeout=15)

    @unittest.skipUnless(os.name == "posix" and shutil.which("node"), "requires Linux and Node")
    def test_installed_agent_parity(self):
        subprocess.run(["node", str(Path(__file__).with_name("dsh_parity_gate.mjs"))],
                       check=True, timeout=20)
