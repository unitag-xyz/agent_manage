import asyncio
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_manage.adapters.openclaw.v2026_7 import host_pairing
from agent_manage.core.errors import APIError


spec = importlib.util.spec_from_file_location("pair_broker", Path(__file__).resolve().parents[1] /
                                             "tools/shared-host-pairing/broker.py")
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)
GEN = "a" * 64
KEY = "A" * 43
REQ = "b1601c53-2578-482d-9ff6-8f9154efd070"
SCOPES = ["operator.read", "operator.write", "operator.admin"]
DEVICE = {"publicKey": KEY, "id": "c" * 64}


class EnrollmentTests(unittest.IsolatedAsyncioTestCase):
    def error(self, **changes):
        return {"code": "NOT_PAIRED", "details": {"code": "PAIRING_REQUIRED", "reason": "not-paired",
                "requestedRole": "operator", "requestedScopes": SCOPES, "deviceId": DEVICE["id"],
                "requestId": REQ, **changes}}

    async def test_only_exact_first_pair_can_contact_broker(self):
        with patch.object(asyncio, "open_unix_connection", new_callable=AsyncMock) as dial:
            for changes in ({"reason": "scope-upgrade"}, {"reason": "role-upgrade"}, {"reason": "metadata-upgrade"},
                            {"deviceId": "wrong"}, {"approvedScopes": ["operator.read"]},
                            {"requestedRole": "node"}, {"requestedScopes": ["operator.read"]}, {"requestId": "latest"}):
                self.assertFalse(await host_pairing.enroll("instance", GEN, DEVICE, SCOPES, self.error(**changes)))
            dial.assert_not_called()
            dial.side_effect = FileNotFoundError
            with self.assertRaises(APIError) as failure:
                await host_pairing.enroll("instance", GEN, DEVICE, SCOPES, self.error())
            self.assertEqual("NOT_READY", failure.exception.code)

    @unittest.skipUnless(hasattr(broker.socket, "SO_PEERCRED"), "Linux peer credentials")
    def test_foreign_process_cannot_nominate_even_as_service_uid(self):
        fake = Mock()
        fake.getsockopt.return_value = broker.struct.pack("3i", 777, 1000, 999)
        with patch.object(broker, "read_command", return_value="888"), patch.object(broker, "provision") as provision:
            self.assertFalse(broker.serve(fake))
            provision.assert_not_called()

    @unittest.skipUnless(hasattr(broker.os, "O_DIRECTORY"), "Linux broker")
    def test_broker_enrolls_only_the_bound_candidate(self):
        import io
        peer = Mock()
        peer.getsockopt.return_value = broker.struct.pack("3i", 777, 1000, 999)
        peer.makefile.return_value = io.BytesIO(broker.json.dumps(["instance", GEN, REQ, KEY]).encode() + b"\n")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as records:
            catalog = Path(td)
            (catalog / "instance.json").write_text(broker.json.dumps(
                {"instanceIdentify": "instance", "bindingId": GEN, "nativeVersion": "2026.7.36"}))
            live = f"{GEN} true true instance"
            with (patch.object(broker, "CATALOG", catalog), patch.object(broker, "RECEIPTS", Path(records)),
                  patch.object(broker, "read_command", side_effect=["777", live, live]),
                  patch.object(broker.subprocess, "run", return_value=Mock(returncode=0)) as execute):
                self.assertTrue(broker.serve(peer))
                self.assertEqual([GEN, "/usr/local/bin/node", "--input-type=module", "-", REQ, KEY, "2026.7.36"],
                                 execute.call_args.args[0][-7:])
                self.assertTrue((Path(records) / GEN).is_file())

    def test_stale_generation_never_executes(self):
        with tempfile.TemporaryDirectory() as td, patch.object(broker, "CATALOG", Path(td)), patch.object(broker, "reserve") as reserve:
            (Path(td) / "instance.json").write_text('{"instanceIdentify":"instance","bindingId":"different"}')
            self.assertFalse(broker.provision(["instance", GEN, REQ, KEY]))
            reserve.assert_not_called()

    def test_current_catalog_still_requires_matching_live_container(self):
        with tempfile.TemporaryDirectory() as td, patch.object(broker, "CATALOG", Path(td)), patch.object(broker, "reserve") as reserve:
            (Path(td) / "instance.json").write_text(broker.json.dumps(
                {"instanceIdentify": "instance", "bindingId": GEN, "nativeVersion": "2026.7.1"}))
            with patch.object(broker, "read_command", return_value=f"{GEN} true false instance"):
                self.assertFalse(broker.provision(["instance", GEN, REQ, KEY]))
                reserve.assert_not_called()
            # Even after exec, don't acknowledge a replaced container.
            with (patch.object(broker, "read_command", side_effect=[f"{GEN} true true instance", "replaced"]),
                  patch.object(broker.subprocess, "run", return_value=Mock(returncode=0)) as execute):
                self.assertFalse(broker.provision(["instance", GEN, REQ, KEY]))
                argv = execute.call_args.args[0]
                self.assertIn(GEN, argv)
                self.assertIn("1000:1000", argv)
                self.assertEqual([REQ, KEY, "2026.7.1"], argv[-3:])

    @unittest.skipUnless(hasattr(broker.os, "O_DIRECTORY"), "Linux receipt directory fsync")
    def test_enrollment_receipt_survives_restart_and_denies_new_request(self):
        with tempfile.TemporaryDirectory() as td:
            args = (Path(td), GEN, REQ, KEY)
            self.assertTrue(broker.reserve(*args))
            self.assertTrue(broker.reserve(*args))
            self.assertFalse(broker.reserve(Path(td), GEN, "new", KEY))
            self.assertFalse(broker.reserve(Path(td), GEN, REQ, "new"))
