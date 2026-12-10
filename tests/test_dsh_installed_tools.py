"""Exercise the pinned SDK worker and inspect the actual first model request, without a real key."""
import http.server
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid


@unittest.skipUnless(Path("/opt/dsh/package.json").is_file() and shutil.which("node"), "needs DSH Host image")
class InstalledTools(unittest.TestCase):
    def test_actual_model_request(self):
        received, replies = queue.Queue(), queue.Queue()

        class Model(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.put(req)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: [DONE]\n\n")

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model) as server, tempfile.TemporaryDirectory() as folder:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            root = Path(folder)
            (root / "agents/alpha/workspace").mkdir(parents=True)
            script = Path(__file__).resolve().parents[1] / "agent_manage/adapters/dsh/v0_2_2_rc1/worker.mjs"
            proc = subprocess.Popen(["node", str(script), "/opt/dsh", folder], cwd=root, text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env={**os.environ, "HOME": folder, "DSH_HOME": folder + "/.dsh",
                                         "DSH_AGENTS_HOME": folder + "/isolated", "NARB_DISABLE_NATIVE_CACHE": "1",
                                         "NODE_USE_ENV_PROXY":"1", "HTTPS_PROXY":"http://127.0.0.1:9",
                                         "NO_PROXY":"127.0.0.1"})
            def reader():
                for line in proc.stdout:
                    replies.put(json.loads(line))

            reader_thread = threading.Thread(target=reader, daemon=True)
            reader_thread.start()

            def rpc(method, params):
                proc.stdin.write(json.dumps({"id":method, "method":method, "params":params}) + "\n")
                proc.stdin.flush()
                while True:
                    result = replies.get(timeout=15)
                    if result.get("id") == method:
                        self.assertNotIn("error", result, method)
                        return result

            try:
                rpc("boot", {"agents":{"alpha":{}}, "installedRoster":True, "key":"local-fixture",
                             "publicBaseUrl":"https://alpha.dola.site/",
                             "imagePolicy":{"catalog":"http://127.0.0.1:9/catalog","shop":"http://127.0.0.1:9/shop/v1",
                                            "default":"http://127.0.0.1:9/v1","quality":"low"},
                             "model":{"id":"fixture", "api":"openai-completions",
                                      "baseUrl":f"http://127.0.0.1:{server.server_port}/v1"}})
                session = {"agent":"alpha","session":str(uuid.uuid4())}
                rpc("open", {**session, "create":True})
                rpc("send", {**session, "message":"Inspect this workspace.", "modelId":"fixture","run":str(uuid.uuid4())})
                request = received.get(timeout=12)
                names = {t["function"]["name"] for t in request["tools"]}
                self.assertTrue({"web_fetch","workspace_edit","memory_get","memory_search","memory_save",
                                 "workspace_write","ask_user_question","session_status","sessions_history","skills_list",
                                 "runtime_info","publish_html","image_generate","workspace_list","agents_list"} <= names, names)
                self.assertTrue(any("todo" in name for name in names), names)
                self.assertTrue(any("goal" in name for name in names), names)
                self.assertFalse({"bash","web_search","install_bound_template"} & names)
                self.assertIn("https://alpha.dola.site/", json.dumps(request["messages"]))
                self.assertIn("platform-skills/dola-widget", json.dumps(request["messages"]))
                self.assertFalse({"exec","process"} & names)  # A standalone worker is not the Host relay.
            finally:
                proc.kill()
                proc.wait(timeout=5)
                reader_thread.join(timeout=2)
                proc.stdout.close()
                proc.stdin.close()
                server.shutdown()
