"""Shared code stays engine-neutral, and optional adapter features are declared."""

import ast
import asyncio
import inspect
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import agent_manage
from agent_manage.adapters import base
from agent_manage.adapters.dsh.version import FAMILIES, implementation, load_implementation
from agent_manage.adapters.registry import ENGINES, EngineDriver, host_installation
from agent_manage.core.errors import APIError

PACKAGE = Path(agent_manage.__file__).parent
# Import paths kept for existing images and launchers, plus the OpenClaw-only Fly entry point.
ENGINE_ENTRY_POINTS = {"codex_auth.py", "container_runtime.py", "local.py", "orchestrator.py",
                       "platform_fly.py", "restart_policy.py", "seed.py"}
ROUTING = {"base", "binding", "cli_binding", "execution", "registry", "versions"}


def shared_modules():
    for path in (*PACKAGE.glob("*.py"), *(PACKAGE / "core").glob("*.py")):
        if path.parent == PACKAGE and path.name in ENGINE_ENTRY_POINTS:
            continue
        yield path, ast.parse(path.read_text(encoding="utf-8"))


class BoundaryTests(unittest.TestCase):
    def test_shared_code_reaches_engines_only_through_routing(self):
        for path, tree in shared_modules():
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and "adapters" in (node.module or "").split("."):
                    parts = node.module.split(".")
                    names = parts[parts.index("adapters") + 1:][:1] or [a.name for a in node.names]
                    self.assertLessEqual(set(names), ROUTING, f"{path.name}:{node.lineno}")

    def test_shared_code_does_not_branch_on_an_engine_name(self):
        for path, tree in shared_modules():
            for node in ast.walk(tree):
                if isinstance(node, ast.Compare):
                    for value in (node.left, *node.comparators):
                        if isinstance(value, ast.Constant):
                            self.assertNotIn(value.value, set(ENGINES), f"{path.name}:{node.lineno}")
                if isinstance(node, (ast.Name, ast.arg, ast.Attribute, ast.Constant)):
                    name = next((v for v in (getattr(node, key, None) for key in ("id", "arg", "attr", "value"))
                                 if isinstance(v, str)), "")
                    self.assertNotIn("dsh", name.lower().replace("handshake", ""), f"{path.name}:{node.lineno}")

    def test_probed_optional_features_are_declared(self):
        owners = {"adapter": base.RuntimeAdapter, "existing": base.RuntimeAdapter,
                  "host": base.PlatformHostOptions, "factory": base.PlatformHostOptions}
        probed = set()
        for path, tree in shared_modules():
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
                        and isinstance(node.args[1], ast.Constant)):
                    target = node.args[0]
                    owner = owners.get(getattr(target, "id", None) or getattr(target, "attr", None))
                    if owner:
                        name = node.args[1].value
                        probed.add(name)
                        self.assertTrue(name in owner.__annotations__ or hasattr(owner, name),
                                        f"{path.name}:{node.lineno} probes undeclared {name}")
        self.assertIn("upload_delivery", probed)

    def test_registered_engines_implement_every_required_member(self):
        from agent_manage.adapters.openclaw.v2026_7.adapter import OpenClawAdapter as July
        from agent_manage.adapters.openclaw.v2026_11.adapter import OpenClawAdapter as November

        adapters = [July, November, load_implementation("0.2.2-rc.1", "runtime", "adapter").DshAdapter]
        for adapter in adapters:
            self.assertIn(base.RuntimeAdapter, adapter.__mro__)
        contracts = [(base.RuntimeAdapter, adapter) for adapter in adapters]
        for driver in ENGINES.values():
            contracts += [(base.PlatformHost, driver.platform_host), (base.HostInstallation, driver.host_installation)]
        for contract, implemented in contracts:
            for name, member in vars(contract).items():
                if name.startswith("_") or not (inspect.isfunction(member) or isinstance(member, staticmethod)):
                    continue
                # An inherited Protocol stub would return None, which a caller could read as approval.
                self.assertIsNot(inspect.getattr_static(implemented, name, member), member, (implemented, name))

    def test_unknown_dsh_versions_never_select_an_implementation(self):
        for version in ("0.2.2", "0.2.2-rc.2", "0.3.0", "", None, 1):
            for capability in ("runtime", "relay", "local"):
                self.assertIsNone(implementation(version, capability))
                self.assertIsNone(load_implementation(version, capability, "adapter"))
        for family in FAMILIES:
            for capability in family.capabilities:
                self.assertEqual(implementation("0.2.2-rc.1", capability), family.name)

    def test_engine_without_an_installer_postpones_only_its_own_installation(self):
        with patch.dict(ENGINES, bare=EngineDriver(None, None)):
            for engine in ("bare", "unregistered", None):
                with self.assertRaises(APIError) as failure:
                    host_installation(engine)
                self.assertEqual(failure.exception.code, "UNSUPPORTED")


class ThirdEngineInstallationTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_engine_installs_without_shared_changes(self):
        from agent_manage.core.agent_installations import InstallationStore
        from agent_manage.core.instance_profiles import InstanceProfileStore
        from agent_manage.core.service import Service
        from agent_manage.host_installation_worker import run_installation_batch
        from test_installation_dispatch import NativeFixture

        evidence, contexts = [], []

        class Installer:
            task_record = None

            def __init__(self, job):
                self.job = job

            @staticmethod
            async def bind(pool, target):
                assert target.dispatch["package_sha256"] == "a" * 64
                return base.InstallationSession(await pool.runtime_service(), "agent-1", requires_receipt=True, run_context="opaque-job",
                                                hook_hint=lambda inputs, repair: "Use the fixture installer.")

            async def not_started(self):
                return False

            async def verify(self):
                evidence.append(self.job.row["run_id"])
                await self.job.advance("installed")
                return True

        class Native(NativeFixture):
            async def invoke(self, method, params):
                if method == "runs.create":
                    contexts.append((params.get("_installationRun"), "fixture installer" in params["message"]))
                if method == "runs.get":
                    return {"runId": "run-1", "threadId": "thread-1", "status": "completed", "observation": "known"}
                return await super().invoke(method, params)

        with tempfile.TemporaryDirectory() as folder:
            store = InstallationStore(InstanceProfileStore(Path(folder)))
            generation = "c" * 64
            store.accept("alpha", "job", "agent", "a" * 64, dispatch=(generation, "native", ("install.md",)))
            service = Service(Path(folder) / "chat")
            self.addAsyncCleanup(service.close)
            service.adapters["alpha"] = Native()
            pool = SimpleNamespace(engine="fixture", host=SimpleNamespace(connect=AsyncMock()), acquire=AsyncMock(),
                                   release=AsyncMock(), runtime_service=AsyncMock(return_value=service))
            pools = SimpleNamespace(select=lambda *_: pool, admits=lambda *_: True)
            with patch.dict(ENGINES, fixture=EngineDriver(None, None, host_installation=Installer)):
                for _ in range(20):
                    await run_installation_batch(store, pools, None)
                    if store.get("alpha", "job")["phase"] == "installed":
                        break
                    await asyncio.sleep(.01)
            self.assertEqual(store.get("alpha", "job")["phase"], "installed")
            self.assertEqual((evidence, contexts), (["run-1"], [("opaque-job", True)]))
            self.assertEqual(pool.acquire.await_count, pool.release.await_count)
