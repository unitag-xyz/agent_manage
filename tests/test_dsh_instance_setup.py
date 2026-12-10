import concurrent.futures
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "posix", "file locks require Linux")
class DshInstanceSetupTests(unittest.TestCase):
    def test_concurrent_claim_and_unknown_outcome_cannot_reexecute(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import instance_setup as s
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key, fields = s.identity("one","a"*64,"order","demo","b"*64)
            ws = root/"agents/demo/workspace"
            ws.mkdir(parents=True)
            hook = ws/"install.sh"
            hook.write_bytes(b"true")
            record = {"workspace":"agents/demo/workspace","sourceSha256":fields[-1],
                      "baseline":{"install.sh":hashlib.sha256(hook.read_bytes()).hexdigest()}}
            with patch.object(s,"ROOT",root), patch.object(s,"tenant"), patch.object(s.subprocess,"Popen") as spawn:
                s.prepare(fields,record,{},root)
                with concurrent.futures.ThreadPoolExecutor(6) as workers:
                    replies=list(workers.map(lambda _:s.request(key,{"op":"start"}),range(12)))
                spawn.assert_called_once()
                self.assertEqual({r["attempt"] for r in replies},{1})
                self.assertEqual({r["status"] for r in replies},{"running"})
                with patch.object(s.subprocess,"run",side_effect=s.subprocess.TimeoutExpired("bash",1800)):
                    s.run(key,1)
                self.assertEqual(s.request(key,{"op":"start"})["status"],"failed")
                spawn.assert_called_once()
                for i,new_value in enumerate(("other","c"*64,"another","other","e"*64)):
                    different = list(fields)
                    different[i] = new_value
                    with self.assertRaises(FileNotFoundError):
                        s.request(s.identity(*different)[0],{"op":"status"})

    def test_root_must_not_execute_a_tenant_tool(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import instance_setup as s
        with patch.object(os,"getuid",return_value=0),self.assertRaises(ValueError):
            s.request("a"*32,{"op":"start"})
