import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from agent_manage.adapters.openclaw.local import CommandError, CommandResult, LocalRunner
from agent_manage.models import (
    AddAgentRequest,
    AddAgentsRequest,
    AddFeishuBotRequest,
    AddTelegramBotRequest,
    AddWeixinBotRequest,
    CreateInstanceRequest,
    DeleteFeishuBotRequest,
    DeleteTelegramBotRequest,
    DeleteWeixinBotRequest,
    SetModelRequest,
)
from agent_manage.adapters.openclaw.orchestrator import InstanceManagerV2
from agent_manage.settings import MODEL_GATEWAY_CONFIGS

GLOBAL_GATEWAY_ORIGIN = MODEL_GATEWAY_CONFIGS["global"].origin
TEST_GATEWAY_ORIGIN = MODEL_GATEWAY_CONFIGS["test"].origin
CN_GATEWAY_ORIGIN = MODEL_GATEWAY_CONFIGS["cn"].origin


class FakeRunner:
    def __init__(self, responses=None, dry_run=False):
        self.responses = responses or {}
        self.calls = []
        self.logs = []
        self.dry_run = dry_run
        self.openclaw_bin = "openclaw"

    def run_json(self, args, timeout=None):
        key = tuple(args)
        self.calls.append(list(args))
        return self.responses.get(key, {"ok": True})

    def log(self, message):
        self.logs.append(message)
        return None

    def run(self, args, timeout=None, stream_output=False):
        argv = list(args)
        self.calls.append(argv)
        key = tuple(argv)
        response = self.responses.get(key)
        if isinstance(response, list):
            response = response.pop(0) if response else None
        if isinstance(response, Exception):
            raise response
        if isinstance(response, CommandResult):
            if response.returncode != 0:
                raise CommandError(f"Command failed with exit code {response.returncode}", response)
            return response
        if argv[:2] == ["pgrep", "-f"]:
            result = CommandResult(
                argv=argv,
                command_text=" ".join(argv),
                returncode=1,
                stdout="",
                stderr="",
                skipped=self.dry_run,
            )
            raise CommandError("Command failed with exit code 1", result)
        stdout = ""
        if argv == ["ss", "-ltn"]:
            stdout = "LISTEN 0 511 0.0.0.0:18889 0.0.0.0:*\n"
        return CommandResult(
            argv=argv,
            command_text=" ".join(argv),
            returncode=0,
            stdout=stdout,
            stderr="",
            skipped=self.dry_run,
        )


class WorkspaceCreatingRunner(FakeRunner):
    def run_json(self, args, timeout=None):
        if list(args[:3]) == ["openclaw", "agents", "add"]:
            workspace = Path(args[args.index("--workspace") + 1])
            workspace.mkdir(parents=True, exist_ok=True)
        return super().run_json(args, timeout=timeout)


class ConfigRewritingRunner(FakeRunner):
    """Like the real CLI: adding or deleting an Agent also saves openclaw.json."""

    def __init__(self, config_path, **kwargs):
        super().__init__(**kwargs)
        self.config_path = Path(config_path)

    def _save(self, argv):
        if argv[1:3] not in (["agents", "add"], ["agents", "delete"]):
            return
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        rows = config.setdefault("agents", {}).setdefault("list", [])
        rows[:] = [row for row in rows if row["id"] != argv[3]]
        if argv[2] == "add":
            rows.append({"id": argv[3]})
        config["meta"] = {"saves": config.get("meta", {}).get("saves", 0) + 1}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def run(self, args, timeout=None, stream_output=False):
        self._save(list(args))
        return super().run(args, timeout, stream_output)

    def run_json(self, args, timeout=None):
        self._save(list(args))
        return super().run_json(args, timeout)


class FailingPrepareManager(InstanceManagerV2):
    def _prepare_template_dir(self, archive_path: Path, template_dir: Path):
        template_dir.mkdir(parents=True, exist_ok=True)
        (template_dir / "partial.txt").write_text("partial\n", encoding="utf-8")
        raise RuntimeError("prepare failed")


class FailingPopulateManager(InstanceManagerV2):
    def _populate_workspace(self, template_dir: Path, workspace: Path):
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "partial.txt").write_text("partial\n", encoding="utf-8")
        raise RuntimeError("populate failed")


class FailingWorkspaceDefaultsManager(InstanceManagerV2):
    def _configure_workspace_defaults(self, workspaces, *, quality, base_url=None):
        raise RuntimeError("workspace defaults failed")


class CreateInstanceV2Test(unittest.TestCase):
    gateway_service_restart_calls = [
        ["systemctl", "--user", "stop", "openclaw-gateway.service"],
        ["pgrep", "-f", "openclaw-gateway"],
        ["systemctl", "--user", "start", "openclaw-gateway.service"],
        ["ss", "-ltn"],
    ]

    def setUp(self):
        self.sample_supported_models = [
            {
                "id": "deepseek-v4-flash",
                "model_ref": "unipay-fun/deepseek-v4-flash",
                "definition": {
                    "id": "deepseek-v4-flash",
                    "name": "DeepSeek V4 Flash",
                    "contextWindow": 1000000,
                    "maxTokens": 128000,
                    "input": ["text", "image"],
                    "cost": {"input": 0.14, "output": 0.28, "cacheRead": 0.028, "cacheWrite": 0},
                    "reasoning": False,
                },
            },
            {
                "id": "deepseek-v4-pro",
                "model_ref": "unipay-fun/deepseek-v4-pro",
                "definition": {
                    "id": "deepseek-v4-pro",
                    "name": "DeepSeek V4 Pro",
                    "contextWindow": 1000000,
                    "maxTokens": 128000,
                    "input": ["text", "image"],
                    "cost": {"input": 1.74, "output": 3.48, "cacheRead": 0.145, "cacheWrite": 0},
                    "reasoning": False,
                },
            },
            {
                "id": "gpt-5.4",
                "model_ref": "unipay-fun/gpt-5.4",
                "definition": {
                    "id": "gpt-5.4",
                    "name": "GPT-5.4",
                    "contextWindow": 1050000,
                    "maxTokens": 128000,
                    "input": ["text", "image"],
                    "cost": {"input": 2.5, "output": 15.0, "cacheRead": 0.25, "cacheWrite": 0},
                    "reasoning": True,
                },
            },
            {
                "id": "gpt-5.3-codex",
                "model_ref": "unipay-fun/gpt-5.3-codex",
                "definition": {
                    "id": "gpt-5.3-codex",
                    "name": "GPT-5.3 Codex",
                    "contextWindow": 400000,
                    "maxTokens": 128000,
                    "input": ["text", "image"],
                    "cost": {"input": 1.75, "output": 14.0, "cacheRead": 0.175, "cacheWrite": 0},
                    "reasoning": True,
                },
            },
            {
                "id": "gpt-5.4-nano",
                "model_ref": "unipay-fun/gpt-5.4-nano",
                "definition": {
                    "id": "gpt-5.4-nano",
                    "name": "GPT-5.4 nano",
                    "contextWindow": 400000,
                    "maxTokens": 128000,
                    "input": ["text", "image"],
                    "cost": {"input": 0.2, "output": 1.25, "cacheRead": 0.02, "cacheWrite": 0},
                    "reasoning": True,
                },
            },
            {
                "id": "claude-sonnet-4-6",
                "model_ref": "unipay-fun/claude-sonnet-4-6",
                "definition": {
                    "id": "claude-sonnet-4-6",
                    "name": "Claude Sonnet 4.6",
                    "contextWindow": 1000000,
                    "maxTokens": 128000,
                    "input": ["text", "image"],
                    "cost": {"input": 3.0, "output": 15.0, "cacheRead": 0.3, "cacheWrite": 0},
                    "reasoning": False,
                },
            },
        ]
        self.fetch_models_patcher = patch.object(
            InstanceManagerV2,
            "_fetch_supported_gateway_models",
            return_value={
                "source_url": InstanceManagerV2.MODEL_CATALOG_URL,
                "model_count": len(self.sample_supported_models),
                "models": self.sample_supported_models,
                "primary_model": "unipay-fun/deepseek-v4-flash",
            },
        )
        self.fetch_models_mock = self.fetch_models_patcher.start()
        self.addCleanup(self.fetch_models_patcher.stop)

    def _write_host_config(self, config_path: Path, payload=None):
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(payload or {}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def test_provider_catalog_models_maps_openclaw_config_shape(self):
        manager = InstanceManagerV2(FakeRunner())
        models_config = {
            "mode": "merge",
            "providers": {
                "dolaio": {
                    "displayName": "Dola.io",
                    "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/dolaio/v1",
                    "api": "openai-completions",
                    "apiKey": "",
                    "models": [
                        {
                            "id": "gpt-5.4",
                            "name": "GPT-5.4",
                            "contextWindow": 1050000,
                            "maxTokens": 128000,
                            "input": ["text", "image"],
                            "cost": {"input": 0.34, "output": 2.04, "cacheRead": 0.034, "cacheWrite": 0.42},
                            "reasoning": True,
                            "discount": 0.9,
                        }
                    ],
                },
                "official": {
                    "displayName": "Official",
                    "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/v1",
                    "api": "openai-completions",
                    "apiKey": "",
                    "models": [
                        {
                            "id": "deepseek-v4-flash",
                            "name": "DeepSeek V4 Flash",
                            "contextWindow": 1000000,
                            "maxTokens": 128000,
                            "input": ["text", "image", "audio", "video", "pdf"],
                            "cost": {"input": 0.14, "output": 0.28, "cacheRead": 0.028, "cacheWrite": 0},
                            "reasoning": True,
                            "discount": 1,
                        }
                    ],
                },
            },
        }

        result = manager._normalize_provider_catalog_models(
            models_config=models_config,
            source_url=f"{TEST_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider",
        )

        self.assertEqual(result["source_url"], f"{TEST_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider")
        self.assertEqual(result["model_count"], 2)
        self.assertEqual(
            result["models"],
            [
                {
                    "id": "deepseek-v4-flash",
                    "provider": "official",
                    "model_ref": "official/deepseek-v4-flash",
                    "definition": {
                        "id": "deepseek-v4-flash",
                        "name": "DeepSeek V4 Flash",
                        "contextWindow": 1000000,
                        "maxTokens": 128000,
                        "input": ["text", "image"],
                        "cost": {"input": 0.14, "output": 0.28, "cacheRead": 0.028, "cacheWrite": 0},
                        "reasoning": True,
                    },
                },
                {
                    "id": "gpt-5.4",
                    "provider": "dolaio",
                    "model_ref": "dolaio/gpt-5.4",
                    "definition": {
                        "id": "gpt-5.4",
                        "name": "GPT-5.4",
                        "contextWindow": 1050000,
                        "maxTokens": 128000,
                        "input": ["text", "image"],
                        "cost": {"input": 0.34, "output": 2.04, "cacheRead": 0.034, "cacheWrite": 0.42},
                        "reasoning": True,
                    },
                },
            ],
        )
        self.assertEqual(result["primary_model"], "official/deepseek-v4-flash")
        self.assertNotIn("displayName", result["models_config"]["providers"]["official"])
        self.assertNotIn("discount", result["models_config"]["providers"]["official"]["models"][0])
        self.assertEqual(
            result["models_config"]["providers"]["official"]["models"][0]["input"],
            ["text", "image"],
        )

    def test_primary_model_prefers_bare_catalog_id_before_qualified_fallback(self):
        manager = InstanceManagerV2(FakeRunner())
        supported_models = [
            {
                "id": "deepseek/deepseek-v4-flash",
                "model_ref": "fallback/deepseek/deepseek-v4-flash",
            },
            {
                "id": "deepseek-v4-flash",
                "model_ref": "deepseek/deepseek-v4-flash",
            },
        ]

        self.assertEqual(
            manager._select_primary_model_ref(supported_models),
            "deepseek/deepseek-v4-flash",
        )

    def test_primary_model_uses_qualified_catalog_id_as_fallback(self):
        manager = InstanceManagerV2(FakeRunner())
        supported_models = [
            {
                "id": "deepseek/deepseek-v4-flash",
                "model_ref": "fallback/deepseek/deepseek-v4-flash",
            }
        ]

        self.assertEqual(
            manager._select_primary_model_ref(supported_models),
            "fallback/deepseek/deepseek-v4-flash",
        )

    def test_provider_catalog_removes_image_video_and_audio_models(self):
        manager = InstanceManagerV2(FakeRunner())
        result = manager._normalize_provider_catalog_models(
            models_config={
                "mode": "merge",
                "providers": {
                    "dolaio": {
                        "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/v1",
                        "api": "openai-completions",
                        "models": [
                            {"id": "gpt-5.6-sol", "modelCategory": "chat", "input": ["text", "image"]},
                            {"id": "gpt-realtime", "modelCategory": "chat-audio", "input": ["audio"]},
                            {"id": "seedance", "modelCategory": "video", "input": ["text", "video"]},
                        ],
                    },
                    "openai": {
                        "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/v1",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "gpt-image-2",
                                "name": "GPT Image 2",
                                "input": ["text", "image"],
                            }
                        ],
                    },
                },
            },
            source_url=InstanceManagerV2.MODEL_CATALOG_URL,
        )

        self.assertEqual(result["model_count"], 1)
        self.assertEqual(result["models"][0]["model_ref"], "dolaio/gpt-5.6-sol")
        self.assertEqual(list(result["models_config"]["providers"]), ["dolaio"])
        self.assertTrue(result["official_image_model_available"])
        selected_base_url = f"{TEST_GATEWAY_ORIGIN}/aigateway/shop/v1"
        self.assertEqual(manager._image_model_base_url(
            selected_base_url=selected_base_url,
            official_image_model_available=True,
        ), selected_base_url)
        self.assertEqual(manager._image_model_base_url(
            selected_base_url=selected_base_url,
            official_image_model_available=False,
        ), f"{TEST_GATEWAY_ORIGIN}/aigateway/v1")
        self.assertTrue(manager._catalog_has_official_openai_image_model({
            "providers": {"openai": {"models": [{"id": "gpt-image-2"}]}},
        }))

    def test_provider_prefixed_model_id_is_preserved_from_catalog(self):
        manager = InstanceManagerV2(FakeRunner())

        result = manager._normalize_provider_catalog_models(
            models_config={
                "providers": {
                    "dolaio": {
                        "models": [
                            {
                                "id": "dolaio/gpt-5.4",
                                "modelCategory": "chat",
                                "input": ["text"],
                            }
                        ]
                    }
                }
            },
            source_url=InstanceManagerV2.MODEL_CATALOG_URL,
        )

        self.assertEqual(result["models"][0]["id"], "dolaio/gpt-5.4")
        self.assertEqual(result["models"][0]["model_ref"], "dolaio/gpt-5.4")
        self.assertEqual(
            result["models_config"]["providers"]["dolaio"]["models"][0]["id"],
            "dolaio/gpt-5.4",
        )

    def test_model_input_sanitizer_rejects_unknown_and_malformed_values(self):
        manager = InstanceManagerV2(FakeRunner())

        cases = [
            (["pdf"], ["text"]),
            (["pdf", "image", "document", "audio"], ["image"]),
            ([], ["text"]),
            ("pdf", ["text"]),
            ({"type": "pdf"}, ["text"]),
            (None, ["text"]),
        ]
        for raw_input, expected in cases:
            with self.subTest(raw_input=raw_input):
                result = manager._sanitize_openclaw_model_definition(
                    {"id": "model", "name": "Model", "input": raw_input}
                )
                self.assertEqual(result["input"], expected)

        without_input = manager._sanitize_openclaw_model_definition(
            {"id": "model", "name": "Model"}
        )
        self.assertNotIn("input", without_input)

    def test_configure_models_sanitizes_input_at_final_write_boundary(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"defaults": {}}}), encoding="utf-8")
            manager = InstanceManagerV2(FakeRunner(), config_path=str(config_path))
            raw_models_config = {
                "providers": {
                    "google": {
                        "baseUrl": "https://example.com/v1",
                        "api": "openai-completions",
                        "models": [
                            {"id": "pdf-only", "name": "PDF only", "input": ["pdf"]},
                            {"id": "malformed", "name": "Malformed", "input": "pdf"},
                        ],
                    }
                }
            }

            manager._configure_config_models(
                model_key="test-key",
                supported_models=[
                    {
                        "id": "pdf-only",
                        "model_ref": "google/pdf-only",
                        "definition": raw_models_config["providers"]["google"]["models"][0],
                    },
                    {
                        "id": "malformed",
                        "model_ref": "google/malformed",
                        "definition": raw_models_config["providers"]["google"]["models"][1],
                    },
                ],
                models_config=raw_models_config,
            )

            saved = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(
            [model["input"] for model in saved["models"]["providers"]["google"]["models"]],
            [["text"], ["text"]],
        )

    def test_models_config_fallback_sanitizes_model_input(self):
        manager = InstanceManagerV2(FakeRunner())

        result = manager._models_config_with_api_key(
            model_key="test-key",
            models_config=None,
            fallback_base_url="https://example.com/v1",
            supported_models=[
                {
                    "definition": {
                        "id": "pdf-only",
                        "name": "PDF only",
                        "input": ["pdf"],
                    }
                }
            ],
        )

        self.assertEqual(
            result["providers"][manager.MANAGED_MODEL_PROVIDER]["models"][0]["input"],
            ["text"],
        )
        self.assertEqual(
            result["providers"][manager.IMAGE_MODEL_PROVIDER]["api"],
            "openai-responses",
        )

    def test_models_config_uses_responses_api_only_for_openai_provider(self):
        manager = InstanceManagerV2(FakeRunner())

        result = manager._models_config_with_api_key(
            model_key="test-key",
            models_config={
                "mode": "merge",
                "providers": {
                    "openai": {
                        "api": "openai-completions",
                        "models": [{"id": "gpt-5.6-luna", "reasoning": True}],
                    },
                    "dolaio": {
                        "api": "openai-completions",
                        "models": [{"id": "deepseek-v4-flash", "reasoning": True}],
                    },
                },
            },
            fallback_base_url="https://example.com/v1",
            supported_models=[],
        )

        self.assertEqual(result["providers"]["openai"]["api"], "openai-responses")
        self.assertEqual(result["providers"]["dolaio"]["api"], "openai-completions")

    def test_generated_model_config_validates_with_installed_openclaw(self):
        openclaw_bin = os.environ.get("AGENT_MANAGE_TEST_OPENCLAW_BIN") or shutil.which("openclaw")
        homebrew_openclaw = Path("/opt/homebrew/bin/openclaw")
        if openclaw_bin is None and homebrew_openclaw.is_file():
            openclaw_bin = str(homebrew_openclaw)
        if openclaw_bin is None:
            self.skipTest("openclaw is not installed")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"defaults": {}}}), encoding="utf-8")
            manager = InstanceManagerV2(FakeRunner(), config_path=str(config_path))
            raw_models_config = {
                "mode": "merge",
                "providers": {
                    "google": {
                        "baseUrl": "https://example.com/v1",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "gemini-test",
                                "name": "Gemini Test",
                                "input": ["text", "image", "audio", "video", "pdf"],
                            }
                        ],
                    }
                },
            }
            manager._configure_config_models(
                model_key="test-key",
                supported_models=[
                    {
                        "id": "gemini-test",
                        "model_ref": "google/gemini-test",
                        "definition": raw_models_config["providers"]["google"]["models"][0],
                    }
                ],
                models_config=raw_models_config,
            )

            env = os.environ.copy()
            env["OPENCLAW_CONFIG_PATH"] = str(config_path)
            completed = subprocess.run(
                [openclaw_bin, "config", "validate"],
                cwd=tmpdir,
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )

        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )

    def test_configure_models_writes_provider_catalog_and_overrides_api_keys(self):
        runner = FakeRunner()
        models_config = {
            "mode": "merge",
            "providers": {
                "dolaio": {
                    "displayName": "Dola.io",
                    "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/dolaio/v1",
                    "api": "openai-completions",
                    "apiKey": "",
                    "models": [
                        {
                            "id": "gpt-5.4",
                            "name": "GPT-5.4",
                            "contextWindow": 1050000,
                            "maxTokens": 128000,
                            "input": ["text", "image"],
                            "cost": {"input": 0.34, "output": 2.04, "cacheRead": 0.034, "cacheWrite": 0.42},
                            "reasoning": True,
                            "discount": 0.9,
                        }
                    ],
                },
                "official": {
                    "displayName": "Official",
                    "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/v1",
                    "api": "openai-completions",
                    "apiKey": "",
                    "models": [
                        {
                            "id": "deepseek-v4-flash",
                            "name": "DeepSeek V4 Flash",
                            "contextWindow": 1000000,
                            "maxTokens": 128000,
                            "input": ["text", "image"],
                            "cost": {"input": 0.14, "output": 0.28, "cacheRead": 0.028, "cacheWrite": 0},
                            "reasoning": True,
                            "discount": 1,
                        }
                    ],
                },
            },
        }
        catalog_result = InstanceManagerV2(FakeRunner())._normalize_provider_catalog_models(
            models_config=models_config,
            source_url=f"{TEST_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps({"agents": {"defaults": {}}}),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager._configure_config_models(
                model_key="shared-key",
                supported_models=catalog_result["models"],
                models_config=catalog_result["models_config"],
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(result["providers"], ["dolaio", "official", "openai"])
        self.assertEqual(result["primary_model"], "official/deepseek-v4-flash")
        self.assertEqual(
            saved_config["agents"]["defaults"]["models"],
            {
                "official/deepseek-v4-flash": {},
                "dolaio/gpt-5.4": {},
            },
        )
        self.assertEqual(saved_config["agents"]["defaults"]["model"]["primary"], "official/deepseek-v4-flash")
        self.assertEqual(saved_config["models"]["providers"]["dolaio"]["apiKey"], "shared-key")
        self.assertEqual(saved_config["models"]["providers"]["official"]["apiKey"], "shared-key")
        self.assertEqual(
            saved_config["models"]["providers"]["dolaio"]["baseUrl"],
            f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["official"]["baseUrl"],
            f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["official"]["models"][0]["id"],
            "deepseek-v4-flash",
        )
        self.assertNotIn("displayName", saved_config["models"]["providers"]["dolaio"])
        self.assertNotIn("discount", saved_config["models"]["providers"]["dolaio"]["models"][0])

    def test_configure_models_installs_openai_image_model_outside_chat_model_list(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "defaults": {
                                "mediaModels": {
                                    "image": {"primary": "openai/old-image-model"},
                                    "video": {"primary": "video/old-video-model"},
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager._configure_config_models(
                model_key="shared-key",
                supported_models=self.sample_supported_models,
                base_url=InstanceManagerV2.MODEL_GATEWAYS["test"]["base_url"],
                ai_shop="shop",
            )
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))

            listed = manager.get_supported_models()

        self.assertEqual(result["image_model"], "openai/gpt-image-2")
        self.assertEqual(
            saved_config["agents"]["defaults"]["imageGenerationModel"],
            {"primary": "openai/gpt-image-2", "timeoutMs": 180000},
        )
        self.assertNotIn("mediaModels", saved_config["agents"]["defaults"])
        self.assertNotIn(
            "openai/gpt-image-2",
            saved_config["agents"]["defaults"]["models"],
        )
        self.assertEqual(
            saved_config["models"]["providers"]["openai"]["baseUrl"],
            f"{TEST_GATEWAY_ORIGIN}/aigateway/v1",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["openai"]["api"],
            "openai-responses",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["openai"]["models"][0]["id"],
            "gpt-image-2",
        )
        self.assertNotIn("openai/gpt-image-2", listed["supported_model_refs"])

    def test_image_generation_policy_defaults_to_low_and_preserves_existing_agents_file(self):
        runner = FakeRunner()
        manager = InstanceManagerV2(runner)

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            agents_path = workspace / "AGENTS.md"
            agents_path.write_text(
                "# Existing instructions\n\n"
                f"{manager.IMAGE_GENERATION_POLICY_START}\n"
                "old image rule\n"
                f"{manager.IMAGE_GENERATION_POLICY_END}\n",
                encoding="utf-8",
            )

            first = manager._configure_runtime_policy([workspace], quality="low")
            manager._configure_runtime_policy([workspace], quality="medium")
            written = agents_path.read_text(encoding="utf-8")

        self.assertEqual(first["quality"], "low")
        self.assertIn("# Existing instructions", written)
        self.assertIn('quality: "medium"', written)
        self.assertNotIn('quality: "low"', written)
        self.assertNotIn(manager.IMAGE_GENERATION_POLICY_START, written)
        self.assertEqual(written.count(manager.RUNTIME_POLICY_START), 1)
        self.assertIn("`nginx-delivery` Skill", written)
        self.assertIn("reachable over IPv4", written)
        self.assertIn("All delivered files and `MEDIA:` attachments", written)
        self.assertIn("Public file, web, and static deliverables", written)

    def test_runtime_policy_adds_public_base_url_rules_only_when_provided(self):
        runner = FakeRunner()
        manager = InstanceManagerV2(runner)

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()

            without_base_url = manager._configure_runtime_policy(
                [workspace],
                quality="low",
            )
            old_policy = (workspace / "AGENTS.md").read_text(encoding="utf-8")

            with_base_url = manager._configure_runtime_policy(
                [workspace],
                quality="low",
                base_url="https://server-001.web.dolaio.cn/",
            )
            new_policy = (workspace / "AGENTS.md").read_text(encoding="utf-8")

        self.assertIsNone(without_base_url["base_url"])
        self.assertNotIn("public file base URL", old_policy)
        self.assertIn("public file root is `/var/www/html/`", old_policy)
        self.assertEqual(
            with_base_url["base_url"],
            "https://server-001.web.dolaio.cn/",
        )
        self.assertIn(
            "This host's public file base URL is "
            "`https://server-001.web.dolaio.cn/`.",
            new_policy,
        )
        self.assertIn(
            "`MEDIA:https://server-001.web.dolaio.cn/<relative-path>`",
            new_policy,
        )
        self.assertLess(
            new_policy.index("This host's public file base URL"),
            new_policy.index("Preserve existing and unrelated changes"),
        )

    def test_container_runtime_policy_uses_container_public_root(self):
        runner = FakeRunner()
        with patch.dict(os.environ, {"UNITAG_AGENT_MANAGER_RUNTIME": "container"}):
            manager = InstanceManagerV2(runner)

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace = Path(tmpdir) / "workspace"
            workspace.mkdir()
            manager._configure_runtime_policy(
                [workspace],
                quality="low",
                base_url="https://server-001.web.dolaio.cn/",
            )
            policy = (workspace / "AGENTS.md").read_text(encoding="utf-8")

        self.assertIn(
            "public file root is `/home/node/.openclaw/workspace/public/`",
            policy,
        )
        self.assertNotIn("`/var/www/html/`", policy)

    def test_nginx_delivery_skill_documents_both_runtime_roots(self):
        skill_path = (
            Path(__file__).resolve().parents[1]
            / "agent_manage"
            / "common_skills"
            / "nginx-delivery"
            / "SKILL.md"
        )
        skill = skill_path.read_text(encoding="utf-8")

        self.assertIn("/home/node/.openclaw/workspace/public/", skill)
        self.assertIn("/var/www/html/", skill)

    def test_create_instance_populates_workspace_and_overlays_template(self):
        runner = FakeRunner(
            responses={
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                    "--model",
                    "openai/gpt-5",
                ): {"ok": True},
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            workspace_root = tmp_path / "data"
            template_dir = tmp_path / "template" / "base"
            archive_path = tmp_path / "template" / "base.zip"
            workspace = workspace_root / "base"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            archive_path.parent.mkdir(parents=True, exist_ok=True)

            self._write_archive(
                archive_path,
                {
                    "base/app/main.py": "print('hello')\n",
                    "base/SOUL.md": "old soul\n",
                    "base/skills/weather/SKILL.md": "old weather\n",
                },
            )
            self._write_host_config(
                config_path,
                {
                    "agents": {
                        "list": [],
                        "defaults": {
                            "workspace": "/home/ubuntu/.openclaw/workspace",
                            "models": {"vllm/gpt-4.1-mini": {}},
                            "model": {"primary": "vllm/gpt-4.1-mini"},
                        }
                    },
                    "tools": {
                        "exec": {
                            "timeout": 30,
                        },
                        "web": {
                            "search": {
                                "region": "us",
                            },
                            "fetch": {
                                "maxBytes": 1024,
                            },
                        },
                    },
                    "models": {
                        "providers": {
                            "legacy": {
                                "apiKey": "old-key",
                            }
                        }
                    },
                },
            )

            runner.responses[
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    str(workspace),
                    "--non-interactive",
                    "--json",
                    "--model",
                    "openai/gpt-5",
                )
            ] = runner.responses.pop(
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                    "--model",
                    "openai/gpt-5",
                )
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(tmp_path / "template"),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    model="openai/gpt-5",
                    base_url="https://server-001.web.dolaio.cn/",
                    workspace_root=str(workspace_root),
                )
            )

            self.assertTrue(result["ok"])
            self.assertTrue(result["restart_required"])
            self.assertEqual(result["base_url"], "https://server-001.web.dolaio.cn/")
            self.assertEqual(result["additional_agents"], [])
            self.assertIsInstance(result["gateway_token"], str)
            self.assertGreaterEqual(len(result["gateway_token"]), 40)
            self.assertEqual(runner.calls[0][:4], ["openclaw", "agents", "add", "base"])
            self.assertEqual((workspace / "app" / "main.py").read_text(encoding="utf-8"), "print('hello')\n")
            self.assertEqual((workspace / "SOUL.md").read_text(encoding="utf-8"), "old soul\n")
            self.assertEqual((template_dir / "SOUL.md").read_text(encoding="utf-8"), "old soul\n")
            self.assertEqual(
                (workspace / "skills" / "weather" / "SKILL.md").read_text(encoding="utf-8"),
                "old weather\n",
            )
            global_skill = config_path.parent / "skills" / "nginx-delivery" / "SKILL.md"
            self.assertTrue(global_skill.is_file())
            self.assertIn("every delivered file", global_skill.read_text(encoding="utf-8"))
            runtime_policy = (workspace / "AGENTS.md").read_text(encoding="utf-8")
            self.assertEqual(runtime_policy.count(manager.RUNTIME_POLICY_START), 1)
            self.assertIn(
                "`MEDIA:https://server-001.web.dolaio.cn/<relative-path>`",
                runtime_policy,
            )
            for expected_rule in [
                "Preserve existing and unrelated changes",
                "after two failures for the same reason",
                "Never claim unperformed verification",
                "/usr/local/sbin:/usr/sbin:/sbin",
                "Do not run long-lived services in the foreground",
                "All delivered files and `MEDIA:` attachments",
                "Public file, web, and static deliverables",
                'quality: "low"',
            ]:
                self.assertIn(expected_rule, runtime_policy)
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_config["agents"]["defaults"]["model"]["primary"],
                "unipay-fun/deepseek-v4-flash",
            )
            self.assertEqual(
                saved_config["agents"]["defaults"]["workspace"],
                "/home/ubuntu/.openclaw/workspace",
            )
            self.assertEqual(
                list(saved_config["agents"]["defaults"]["models"].keys()),
                [
                    "unipay-fun/deepseek-v4-flash",
                    "unipay-fun/deepseek-v4-pro",
                    "unipay-fun/gpt-5.4",
                    "unipay-fun/gpt-5.3-codex",
                    "unipay-fun/gpt-5.4-nano",
                    "unipay-fun/claude-sonnet-4-6",
                ],
            )
            self.assertNotIn("vllm/gpt-4.1-mini", saved_config["agents"]["defaults"]["models"])
            self.assertEqual(
                saved_config["models"]["providers"]["unipay-fun"]["apiKey"],
                "test-key",
            )
            self.assertEqual(
                saved_config["models"]["providers"]["unipay-fun"]["baseUrl"],
                f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1",
            )
            self.assertEqual(
                saved_config["models"]["providers"]["unipay-fun"]["models"],
                [item["definition"] for item in self.sample_supported_models],
            )
            self.assertEqual(saved_config["gateway"]["auth"]["mode"], "token")
            self.assertEqual(saved_config["gateway"]["auth"]["token"], result["gateway_token"])
            self.assertEqual(saved_config["tools"]["profile"], "coding")
            self.assertEqual(saved_config["tools"]["exec"]["security"], "full")
            self.assertEqual(saved_config["tools"]["exec"]["timeout"], 30)
            self.assertEqual(saved_config["tools"]["web"]["search"], {"enabled": False})
            self.assertEqual(
                saved_config["tools"]["web"]["fetch"],
                {"enabled": True, "useTrustedEnvProxy": True, "maxBytes": 1024},
            )
            self.assertEqual(
                saved_config["tools"]["agentToAgent"],
                {
                    "enabled": True,
                    "allow": ["main", "base"],
                },
            )
            self.assertEqual(saved_config["tools"]["sessions"]["visibility"], "all")
            self.assertNotIn("legacy", saved_config["models"]["providers"])
            self.assertEqual(result["template_dir"], str(template_dir.resolve()))
            self.assertIsInstance(result["total_elapsed_ms"], float)
            self.assertEqual(result["steps"][0]["step"], "request.prepare")
            self.assertTrue(all("elapsed_ms" in step for step in result["steps"]))
            archive_step = next(
                step for step in result["steps"] if step["step"] == "template.archive.inspect"
            )
            self.assertEqual(archive_step["result"]["archive_source"], "local")
            self.assertEqual(archive_step["result"]["archive_bytes"], archive_path.stat().st_size)
            self.assertIsNone(archive_step["result"]["future_network_download_elapsed_ms"])
            prepare_step = next(
                step for step in result["steps"] if step["step"] == "template.prepare"
            )
            self.assertIn("zip_extract_elapsed_ms", prepare_step["result"])
            self.assertIn("template_copy_elapsed_ms", prepare_step["result"])
            self.assertIn("template.manifest.parse", [step["step"] for step in result["steps"]])
            self.assertEqual(
                next(step for step in result["steps"] if step["step"] == "agents.add")["result"]["command"],
                f"openclaw agents add base --workspace {workspace.resolve()} --non-interactive --json --model openai/gpt-5",
            )
            self.assertIn("agents.resolve_additional", [step["step"] for step in result["steps"]])
            self.assertEqual(next(step for step in result["steps"] if step["step"] == "models.fetch_catalog")["step"], "models.fetch_catalog")
            self.assertEqual(next(step for step in result["steps"] if step["step"] == "config.configure_models")["step"], "config.configure_models")
            self.assertEqual(result["steps"][-1]["step"], "workspace.configure_image_generation")
            self.assertEqual(result["steps"][-2]["step"], "config.configure_tools")
            self.assertEqual(result["steps"][-3]["step"], "config.configure_gateway_auth")

    def test_create_instance_uses_default_shop_for_catalog_and_model_base_url(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            workspace_root = tmp_path / "data"
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"defaults": {}}}), encoding="utf-8")
            self._write_archive(template_root / "base.zip", {"SOUL.md": "base\n"})

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            self.fetch_models_mock.reset_mock()
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    workspace_root=str(workspace_root),
                )
            )
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertTrue(result["ok"])
        self.fetch_models_mock.assert_called_once_with(
            f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider/shop"
        )
        self.assertEqual(result["ai_shop"], "shop")
        self.assertEqual(
            saved_config["models"]["providers"]["unipay-fun"]["baseUrl"],
            f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )

    def test_configure_models_overrides_provider_catalog_base_urls_with_shop_base_url(self):
        runner = FakeRunner()
        catalog_result = InstanceManagerV2(FakeRunner())._normalize_provider_catalog_models(
            models_config={
                "mode": "merge",
                "providers": {
                    "dolaio": {
                        "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/dolaio/v1",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "gpt-5.4",
                                "name": "GPT-5.4",
                                "contextWindow": 1050000,
                                "maxTokens": 128000,
                                "input": ["text", "image"],
                                "cost": {"input": 0.34, "output": 2.04, "cacheRead": 0.034, "cacheWrite": 0.42},
                                "reasoning": True,
                            }
                        ],
                    },
                    "official": {
                        "baseUrl": f"{TEST_GATEWAY_ORIGIN}/aigateway/v1",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "deepseek-v4-flash",
                                "name": "DeepSeek V4 Flash",
                                "contextWindow": 1000000,
                                "maxTokens": 128000,
                                "input": ["text"],
                                "cost": {"input": 0.14, "output": 0.28, "cacheRead": 0.028, "cacheWrite": 0},
                                "reasoning": True,
                            }
                        ],
                    },
                },
            },
            source_url=f"{TEST_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider/shop",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"defaults": {}}}), encoding="utf-8")

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager._configure_config_models(
                model_key="shared-key",
                supported_models=catalog_result["models"],
                models_config=catalog_result["models_config"],
                ai_shop="shop",
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(result["base_url"], f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1")
        self.assertEqual(
            saved_config["models"]["providers"]["dolaio"]["baseUrl"],
            f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["official"]["baseUrl"],
            f"{GLOBAL_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )
        self.assertIn("dolaio/gpt-5.4", saved_config["agents"]["defaults"]["models"])

    def test_local_create_instance_installs_agent_zip_without_resetting_gateway_auth(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / ".openclaw" / "templates"
            workspace_root = tmp_path / ".openclaw" / "data"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            agent_zip = tmp_path / "incoming" / "legal-team.zip"
            agent_zip.parent.mkdir(parents=True)
            self._write_archive(agent_zip, {"SOUL.md": "local soul\n"})
            self._write_host_config(
                config_path,
                {
                    "agents": {"list": [], "defaults": {}},
                    "gateway": {"auth": {"mode": "token", "token": "existing-gateway-token"}},
                },
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    agent_zip=str(agent_zip),
                    model_key="local-model-token",
                    model="unipay-fun/gpt-5.4",
                    workspace_root=str(workspace_root),
                    local=True,
                )
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "local")
        self.assertEqual(result["agent_name"], "legal-team")
        self.assertEqual(result["workspace"], str((workspace_root / "legal-team").resolve()))
        self.assertEqual(result["template_dir"], str((template_root / "legal-team").resolve()))
        self.assertNotIn("gateway_token", result)
        self.assertEqual(
            saved_config["gateway"]["auth"],
            {"mode": "token", "token": "existing-gateway-token"},
        )
        self.assertEqual(
            saved_config["agents"]["defaults"]["model"]["primary"],
            "unipay-fun/gpt-5.4",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["unipay-fun"]["apiKey"],
            "local-model-token",
        )
        self.assertEqual(
            runner.calls,
            [
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-team",
                    "--workspace",
                    str((workspace_root / "legal-team").resolve()),
                    "--non-interactive",
                    "--json",
                    "--model",
                    "unipay-fun/gpt-5.4",
                ],
            ],
        )
        self.assertEqual(
            [item["step"] for item in result["steps"]],
            [
                "request.prepare",
                "template.archive.inspect",
                "template.prepare",
                "template.manifest.parse",
                "agents.add",
                "workspace.populate",
                "agents.resolve_additional",
                "models.fetch_catalog",
                "config.configure_models",
                "config.preserve_gateway_auth",
                "config.configure_tools",
                "workspace.configure_image_generation",
            ],
        )

    def test_cn_model_env_uses_by_provider_catalog_url_with_ai_shop(self):
        manager = InstanceManagerV2(FakeRunner())
        catalog_url = manager._catalog_url_for_ai_shop(
            InstanceManagerV2.MODEL_GATEWAYS["cn"]["catalog_url"],
            "shop",
        )

        self.assertEqual(
            catalog_url,
            f"{CN_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider/shop",
        )
        self.assertEqual(
            manager._model_base_url_for_ai_shop(
                InstanceManagerV2.MODEL_GATEWAYS["cn"]["base_url"],
                "shop",
            ),
            f"{CN_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )

    def test_create_instance_installs_multi_agent_template_members_from_agents_folder(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            workspace_root = tmp_path / "data"
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(
                json.dumps({"agents": {"list": [], "defaults": {}}}),
                encoding="utf-8",
            )
            self._write_archive(
                template_root / "legal-team.zip",
                {
                    "template.yaml": "\n".join(
                        [
                            "copyMode: multi_agent_template",
                            "agents:",
                            "  - name: legal-team",
                            "    source: .",
                            "    workspace: legal-team",
                            "  - name: legal-contract-reader",
                            "    source: agents/legal-contract-reader",
                            "    workspace: legal-contract-reader",
                            "  - name: legal-risk-reviewer",
                            "    source: agents/legal-risk-reviewer",
                            "    workspace: legal-risk-reviewer",
                        ]
                    ),
                    "SOUL.md": "coordinator\n",
                    "agents/legal-contract-reader/SOUL.md": "reader\n",
                    "agents/legal-risk-reviewer/SOUL.md": "risk\n",
                },
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="legal-team",
                    model_key="test-key",
                    workspace_root=str(workspace_root),
                )
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            coordinator_soul = (workspace_root / "legal-team" / "SOUL.md").read_text(encoding="utf-8")
            reader_soul = (workspace_root / "legal-contract-reader" / "SOUL.md").read_text(encoding="utf-8")
            risk_soul = (workspace_root / "legal-risk-reviewer" / "SOUL.md").read_text(encoding="utf-8")

        self.assertTrue(result["ok"])
        self.assertEqual(
            [item["agent_name"] for item in result["additional_agents"]],
            ["legal-contract-reader", "legal-risk-reviewer"],
        )
        self.assertEqual(
            runner.calls,
            [
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-team",
                    "--workspace",
                    str((workspace_root / "legal-team").resolve()),
                    "--non-interactive",
                    "--json",
                ],
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-contract-reader",
                    "--workspace",
                    str((workspace_root / "legal-contract-reader").resolve()),
                    "--non-interactive",
                    "--json",
                ],
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-risk-reviewer",
                    "--workspace",
                    str((workspace_root / "legal-risk-reviewer").resolve()),
                    "--non-interactive",
                    "--json",
                ],
            ],
        )
        self.assertEqual(coordinator_soul, "coordinator\n")
        self.assertEqual(reader_soul, "reader\n")
        self.assertEqual(risk_soul, "risk\n")
        self.assertEqual(
            saved_config["tools"]["agentToAgent"],
            {
                "enabled": True,
                "allow": ["main", "legal-team", "legal-contract-reader", "legal-risk-reviewer"],
            },
        )
        self.assertEqual(saved_config["tools"]["sessions"]["visibility"], "all")
        self.assertEqual(result["steps"][0]["step"], "request.prepare")
        step_names = [step["step"] for step in result["steps"]]
        for expected in [
            "template.archive.inspect",
            "template.prepare",
            "template.manifest.parse",
            "agents.resolve_additional",
            "template.manifest.parse[legal-contract-reader]",
            "agents.add[legal-contract-reader]",
            "workspace.populate[legal-contract-reader]",
            "template.manifest.parse[legal-risk-reviewer]",
            "agents.add[legal-risk-reviewer]",
            "workspace.populate[legal-risk-reviewer]",
            "models.fetch_catalog",
        ]:
            self.assertIn(expected, step_names)

    def test_configure_models_can_write_cn_gateway_base_url(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps({"agents": {"defaults": {}}}),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager._configure_config_models(
                model_key="cn-key",
                supported_models=self.sample_supported_models,
                base_url=InstanceManagerV2.MODEL_GATEWAYS["cn"]["base_url"],
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))

        self.assertEqual(result["base_url"], f"{CN_GATEWAY_ORIGIN}/aigateway/shop/v1")
        self.assertEqual(
            saved_config["models"]["providers"]["unipay-fun"]["baseUrl"],
            f"{CN_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )
        self.assertEqual(saved_config["models"]["providers"]["unipay-fun"]["apiKey"], "cn-key")

    def test_create_instance_installs_declared_common_skills_and_checks_libraries(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            workspace_root = tmp_path / "data"
            workspace = workspace_root / "unipay-lark-cli"
            archive_path = template_root / "unipay-lark-cli.zip"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(
                archive_path,
                {
                    "template.yaml": "\n".join(
                        [
                            "id: unipay-lark-cli",
                            "commonSkillFolders:",
                            "  - path: common-skills/feishu-delegate-to-unipay-lark-cli",
                            "    installScope: all_agents",
                            "requiredLibraries:",
                            "  - name: lark-cli",
                            "    required: true",
                            "    bin: lark-cli",
                            "    installCommand: \"npm install -g @larksuite/cli\"",
                            "    verifyCommand: \"lark-cli --version\"",
                            "",
                        ]
                    ),
                    "SOUL.md": "lark soul\n",
                    "common-skills/feishu-delegate-to-unipay-lark-cli/SKILL.md": "delegate\n",
                },
            )
            self._write_host_config(config_path, {"agents": {"list": []}})

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="unipay-lark-cli",
                    model_key="test-key",
                    workspace_root=str(workspace_root),
                )
            )

            self.assertTrue(result["ok"])
            libraries_step = next(step for step in result["steps"] if step["step"] == "libraries.ensure")
            self.assertEqual(libraries_step["result"]["libraries"][0]["action"], "continue")
            self.assertIn("elapsed_ms", libraries_step["result"]["libraries"][0])
            self.assertIn("verify_before_elapsed_ms", libraries_step["result"]["libraries"][0])
            self.assertIn("common_skills.install", [step["step"] for step in result["steps"]])
            self.assertEqual(
                (
                    config_path.parent
                    / "skills"
                    / "feishu-delegate-to-unipay-lark-cli"
                    / "SKILL.md"
                ).read_text(encoding="utf-8"),
                "delegate\n",
            )
            self.assertEqual((workspace / "SOUL.md").read_text(encoding="utf-8"), "lark soul\n")
            self.assertEqual(
                runner.calls[:2],
                [
                    ["/bin/sh", "-lc", "lark-cli --version"],
                    [
                        "openclaw",
                        "agents",
                        "add",
                        "unipay-lark-cli",
                        "--workspace",
                        str(workspace.resolve()),
                        "--non-interactive",
                        "--json",
                    ],
                ],
            )

    def test_create_instance_unzips_to_same_named_template_dir_then_copies_to_workspace(self):
        runner = WorkspaceCreatingRunner(
            responses={
                ("openclaw", "agents", "list", "--bindings", "--json"): {"agents": []},
                (
                    "openclaw",
                    "agents",
                    "add",
                    "unipay-claw-base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                ): {"ok": True},
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            workspace_root = tmp_path / "data"
            workspace = workspace_root / "unipay-claw-base"
            archive_path = tmp_path / "template" / "unipay-claw-base.zip"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(
                archive_path,
                {
                    "app/main.py": "print('hello')\n",
                    "SOUL.md": "zip soul\n",
                    "skills/weather/SKILL.md": "zip weather\n",
                },
            )
            self._write_host_config(config_path)

            runner.responses[
                (
                    "openclaw",
                    "agents",
                    "add",
                    "unipay-claw-base",
                    "--workspace",
                    str(workspace),
                    "--non-interactive",
                    "--json",
                )
            ] = runner.responses.pop(
                (
                    "openclaw",
                    "agents",
                    "add",
                    "unipay-claw-base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                )
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(tmp_path / "template"),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="unipay-claw-base",
                    model_key="test-key",
                    workspace_root=str(workspace_root),
                )
            )

            self.assertTrue(result["ok"])
            self.assertIsInstance(result["gateway_token"], str)
            self.assertEqual(result["agent_name"], "unipay-claw-base")
            self.assertEqual(result["template_dir"], str((tmp_path / "template" / "unipay-claw-base").resolve()))
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_config["gateway"]["auth"]["token"], result["gateway_token"])
            self.assertEqual(
                ((tmp_path / "template" / "unipay-claw-base" / "SOUL.md").read_text(encoding="utf-8")),
                "zip soul\n",
            )
            self.assertEqual((workspace / "SOUL.md").read_text(encoding="utf-8"), "zip soul\n")
            self.assertEqual(
                (workspace / "skills" / "weather" / "SKILL.md").read_text(encoding="utf-8"),
                "zip weather\n",
            )
            self.assertIn("template.prepare", result["steps"][2]["step"])
            self.assertEqual(result["steps"][-1]["step"], "workspace.configure_image_generation")
            self.assertEqual(result["steps"][-2]["step"], "config.configure_tools")

    def test_create_instance_skips_add_when_agent_exists(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            archive_path = tmp_path / "template" / "base.zip"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(archive_path, {"main.py": "print('x')\n"})
            self._write_host_config(
                config_path,
                {
                    "agents": {
                        "list": [{"id": "base"}],
                        "defaults": {
                            "model": {
                                "primary": "unipay-fun/claude-sonnet-4-6",
                            }
                        },
                    },
                    "gateway": {
                        "auth": {
                            "mode": "token",
                            "token": "existing-gateway-token",
                        }
                    },
                },
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(tmp_path / "template"),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    workspace_root=str(tmp_path / "data"),
                )
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "reconciled")
            self.assertEqual(result["gateway_token"], "existing-gateway-token")
            self.assertTrue(result["gateway_token_preserved"])
            self.assertEqual(result["steps"][4]["step"], "agents.add")
            self.assertEqual(
                result["steps"][4]["result"],
                {
                    "skipped": True,
                    "reason": "agent_exists",
                    "agent_name": "base",
                },
            )
            self.assertEqual(
                next(step for step in result["steps"] if step["step"] == "config.preserve_gateway_auth")["step"],
                "config.preserve_gateway_auth",
            )
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_config["agents"]["defaults"]["model"]["primary"],
                "unipay-fun/claude-sonnet-4-6",
            )
            self.assertEqual(
                saved_config["gateway"]["auth"]["token"],
                "existing-gateway-token",
            )
            self.assertEqual(runner.calls, [])
            self.assertIn("agent exists, skip add: base", runner.logs)

    def test_create_instance_reuses_precreated_empty_workspace_directory(self):
        runner = WorkspaceCreatingRunner(
            responses={
                ("openclaw", "agents", "list", "--bindings", "--json"): {"agents": []},
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                ): {"ok": True},
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            workspace_root = tmp_path / "data"
            workspace = workspace_root / "base"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            workspace.mkdir(parents=True)
            archive_path = tmp_path / "template" / "base.zip"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(archive_path, {"main.py": "print('x')\n"})
            self._write_host_config(config_path)

            runner.responses[
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    str(workspace),
                    "--non-interactive",
                    "--json",
                )
            ] = runner.responses.pop(
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                )
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(tmp_path / "template"),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    workspace_root=str(workspace_root),
                )
            )

            self.assertTrue(result["ok"])
            self.assertIsInstance(result["gateway_token"], str)
            self.assertEqual((workspace / "main.py").read_text(encoding="utf-8"), "print('x')\n")
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_config["gateway"]["auth"]["token"], result["gateway_token"])

    def test_create_instance_skips_populate_when_workspace_is_non_empty(self):
        runner = FakeRunner(
            responses={
                ("openclaw", "agents", "list", "--bindings", "--json"): {"agents": []},
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                ): {"ok": True},
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            workspace_root = tmp_path / "data"
            workspace = workspace_root / "base"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            workspace.mkdir(parents=True)
            (workspace / "old.txt").write_text("keep\n", encoding="utf-8")
            archive_path = tmp_path / "template" / "base.zip"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(archive_path, {"main.py": "print('x')\n"})
            self._write_host_config(config_path)

            runner.responses[
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    str(workspace),
                    "--non-interactive",
                    "--json",
                )
            ] = runner.responses.pop(
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                )
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(tmp_path / "template"),
                config_path=str(config_path),
            )
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    workspace_root=str(workspace_root),
                )
            )

            self.assertTrue(result["ok"])
            self.assertIsInstance(result["gateway_token"], str)
            self.assertEqual(result["steps"][5]["step"], "workspace.populate")
            self.assertEqual(
                result["steps"][5]["result"],
                {
                    "skipped": True,
                    "reason": "workspace_not_empty",
                    "workspace": str(workspace.resolve()),
                },
            )
            self.assertEqual((workspace / "old.txt").read_text(encoding="utf-8"), "keep\n")
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_config["agents"]["defaults"]["model"]["primary"], "unipay-fun/deepseek-v4-flash")
            self.assertEqual(saved_config["gateway"]["auth"]["token"], result["gateway_token"])
            self.assertIn(f"workspace not empty, skip populate: {workspace.resolve()}", runner.logs)

    def test_prepare_failure_rolls_back_partial_template_dir(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            archive_path = template_root / "base.zip"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(archive_path, {"main.py": "print('x')\n"})
            self._write_host_config(config_path, {"agents": {"list": []}})

            manager = FailingPrepareManager(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            with self.assertRaises(RuntimeError) as raised:
                manager.create_instance(
                    CreateInstanceRequest(
                        template_name="base",
                        model_key="test-key",
                        workspace_root=str(tmp_path / "data"),
                    )
                )

            self.assertFalse((template_root / "base").exists())

    def test_populate_failure_rolls_back_workspace_and_agent(self):
        runner = WorkspaceCreatingRunner(
            responses={
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                ): {"ok": True},
                ("openclaw", "agents", "delete", "base", "--force", "--json"): {"ok": True},
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            workspace_root = tmp_path / "data"
            workspace = workspace_root / "base"
            archive_path = template_root / "base.zip"
            config_path = tmp_path / ".openclaw" / "openclaw.json"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(archive_path, {"main.py": "print('x')\n"})
            self._write_host_config(config_path, {"agents": {"list": []}})

            runner.responses[
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    str(workspace),
                    "--non-interactive",
                    "--json",
                )
            ] = runner.responses.pop(
                (
                    "openclaw",
                    "agents",
                    "add",
                    "base",
                    "--workspace",
                    "__WORKSPACE__",
                    "--non-interactive",
                    "--json",
                )
            )

            manager = FailingPopulateManager(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            with self.assertRaises(RuntimeError) as raised:
                manager.create_instance(
                    CreateInstanceRequest(
                        template_name="base",
                        model_key="test-key",
                        workspace_root=str(workspace_root),
                    )
                )

            self.assertFalse(workspace.exists())
            failure = json.loads(str(raised.exception))
            self.assertIsInstance(failure["total_elapsed_ms"], float)
            self.assertTrue(failure["rollback"])
            self.assertTrue(all("elapsed_ms" in item for item in failure["rollback"]))

    def test_create_instance_dry_run_keeps_workspace_unmodified(self):
        runner = FakeRunner(dry_run=True)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            archive_path = tmp_path / "template" / "base.zip"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(archive_path, {"main.py": "print('x')\n"})

            manager = InstanceManagerV2(runner, template_root=str(tmp_path / "template"))
            result = manager.create_instance(
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    workspace_root=str(tmp_path / "data"),
                )
            )

            self.assertTrue(result["ok"])
            self.assertIsInstance(result["gateway_token"], str)
            self.assertFalse((tmp_path / "data" / "base").exists())
            self.assertFalse((tmp_path / "template" / "base").exists())
            self.assertEqual(runner.calls[0][:4], ["openclaw", "agents", "add", "base"])
            self.assertEqual(result["steps"][-3]["step"], "config.configure_gateway_auth")

    def test_invalid_shop_or_image_quality_fails_before_instance_mutation(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir()
            self._write_archive(template_root / "base.zip", {"SOUL.md": "base\n"})
            config_path = tmp_path / "openclaw.json"
            self._write_host_config(config_path, {"agents": {"list": []}})
            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )

            invalid_requests = [
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    ai_shop="../other",
                    workspace_root=str(tmp_path / "data"),
                ),
                CreateInstanceRequest(
                    template_name="base",
                    model_key="test-key",
                    image_quality="ultra",
                    workspace_root=str(tmp_path / "data"),
                ),
            ]
            for request in invalid_requests:
                with self.subTest(request=request):
                    with self.assertRaises(ValueError):
                        manager.create_instance(request)

            self.assertEqual(runner.calls, [])
            self.assertFalse((template_root / "base").exists())
            self.assertFalse((tmp_path / "data").exists())

    def test_add_tg_bot_generates_name_and_writes_public_binding(self):
        runner = FakeRunner(
            responses={
                ("openclaw", "agents", "list", "--bindings", "--json"): {
                    "agents": [{"id": "base"}]
                }
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "base"}]},
                        "bindings": [],
                        "channels": {"telegram": {"accounts": {}}},
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_tg_bot(
                AddTelegramBotRequest(
                    agent_name="base",
                    bot_token="123:abc",
                )
            )

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertTrue(result["bot_name"].startswith("tgbot-"))
            self.assertEqual(runner.calls, self.gateway_service_restart_calls)
            self.assertEqual(
                saved["channels"]["telegram"]["accounts"][result["bot_name"]],
                {
                    "botToken": "123:abc",
                    "dmPolicy": "open",
                    "allowFrom": ["*"],
                },
            )
            self.assertEqual(
                saved["bindings"],
                [
                    {
                        "agentId": "base",
                        "match": {
                            "channel": "telegram",
                            "accountId": result["bot_name"],
                        },
                    }
                ],
            )

    def test_add_feishu_bot_writes_public_binding(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "base"}]},
                        "bindings": [],
                        "channels": {},
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_feishu_bot(
                AddFeishuBotRequest(
                    agent_name="base",
                    domain="lark",
                    account_id="Main Bot",
                    app_id="cli_1234567890",
                    app_secret="secret",
                    bot_name="Lark Bot",
                )
            )

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["account_id"], "main-bot")
            self.assertEqual(runner.calls, self.gateway_service_restart_calls)
            self.assertEqual(saved["channels"]["feishu"]["domain"], "lark")
            self.assertEqual(saved["channels"]["feishu"]["dmPolicy"], "open")
            self.assertEqual(saved["channels"]["feishu"]["allowFrom"], ["*"])
            self.assertEqual(saved["channels"]["feishu"]["defaultAccount"], "main-bot")
            self.assertEqual(
                saved["channels"]["feishu"]["accounts"]["main-bot"],
                {
                    "domain": "lark",
                    "appId": "cli_1234567890",
                    "appSecret": "secret",
                    "enabled": True,
                    "name": "Lark Bot",
                },
            )
            self.assertEqual(
                saved["bindings"],
                [
                    {
                        "agentId": "base",
                        "match": {
                            "channel": "feishu",
                            "accountId": "main-bot",
                        },
                    }
                ],
            )

    def test_add_feishu_bot_can_bind_lark_cli(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "base"}]},
                        "bindings": [],
                        "channels": {},
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_feishu_bot(
                AddFeishuBotRequest(
                    agent_name="base",
                    app_id="cli_123",
                    app_secret="secret",
                    bind_lark_cli=True,
                )
            )

            self.assertEqual(
                runner.calls[0],
                [
                    "lark-cli",
                    "config",
                    "bind",
                    "--source",
                    "openclaw",
                    "--app-id",
                    "cli_123",
                    "--identity",
                    "bot-only",
                ],
            )
            self.assertEqual(result["lark_cli_bind"]["step"], "lark-cli.config.bind")
            self.assertEqual(runner.calls[1:], self.gateway_service_restart_calls)

    def test_add_agents_runs_non_interactive_add_for_each_requested_agent(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            self._write_archive(template_root / "base.zip", {"base/SOUL.md": "base soul\n"})
            self._write_archive(
                template_root / "demo-template.zip",
                {"demo-template/app/main.py": "print('demo')\n"},
            )
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"list": []}}), encoding="utf-8")

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.add_agents(
                AddAgentsRequest(
                    agents=[
                        AddAgentRequest(agent_name="base"),
                        AddAgentRequest(
                            agent_name="demo",
                            template_name="demo-template",
                            workspace=str(tmp_path / "custom-demo"),
                            model="openai/gpt-5",
                        ),
                    ],
                    workspace_root=str(tmp_path / "data"),
                    base_url="https://server-001.web.dolaio.cn/",
                )
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["added_count"], 2)
            self.assertEqual(result["skipped_count"], 0)
            self.assertTrue(result["restart_required"])
            self.assertEqual(result["post_batch_actions"], [])
            self.assertEqual(result["base_url"], "https://server-001.web.dolaio.cn/")
            self.assertEqual(
                (tmp_path / "data" / "base" / "SOUL.md").read_text(encoding="utf-8"),
                "base soul\n",
            )
            self.assertEqual(
                (tmp_path / "custom-demo" / "app" / "main.py").read_text(encoding="utf-8"),
                "print('demo')\n",
            )
            self.assertEqual(
                runner.calls,
                [
                    [
                        "openclaw",
                        "agents",
                        "add",
                        "base",
                        "--workspace",
                        str((tmp_path / "data" / "base").resolve()),
                        "--non-interactive",
                        "--json",
                    ],
                    [
                        "openclaw",
                        "agents",
                        "add",
                        "demo",
                        "--workspace",
                        str((tmp_path / "custom-demo").resolve()),
                        "--non-interactive",
                        "--json",
                        "--model",
                        "openai/gpt-5",
                    ],
                ],
            )
            step_names = [step["step"] for step in result["steps"]]
            for expected in [
                "template.archive.inspect[base]", "template.prepare[base]",
                "template.manifest.parse[base]", "agents.add[base]",
                "workspace.populate[base]", "template.archive.inspect[demo]",
                "template.prepare[demo]", "template.manifest.parse[demo]", "agents.add[demo]",
            ]:
                self.assertIn(expected, step_names)
            self.assertIn("workspace.populate[demo]", step_names)
            self.assertIn("config.configure_tools", step_names)
            self.assertIn("workspace.configure_image_generation", step_names)
            for policy_path in [
                tmp_path / "data" / "base" / "AGENTS.md",
                tmp_path / "custom-demo" / "AGENTS.md",
            ]:
                policy = policy_path.read_text(encoding="utf-8")
                self.assertIn("`nginx-delivery` Skill", policy)
                self.assertIn('quality: "low"', policy)
                self.assertIn(
                    "`MEDIA:https://server-001.web.dolaio.cn/<relative-path>`",
                    policy,
                )
            self.assertTrue((tmp_path / "skills" / "nginx-delivery" / "SKILL.md").is_file())
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_config["tools"]["agentToAgent"],
                {
                    "enabled": True,
                    "allow": ["main", "base", "demo"],
                },
            )
            self.assertEqual(saved_config["tools"]["sessions"]["visibility"], "all")
            self.assertEqual(
                result["tools_config"]["agent_to_agent_allow"],
                ["main", "base", "demo"],
            )
            self.assertEqual(result["agents"][1]["template_name"], "demo-template")
            self.assertEqual(
                result["agents"][0]["result"]["template_prepare"]["archive_path"],
                str((template_root / "base.zip").resolve()),
            )

    def test_add_agents_expands_multi_agent_template_members(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            workspace_root = tmp_path / "data"
            self._write_archive(
                template_root / "legal-team.zip",
                {
                    "template.yaml": "\n".join(
                        [
                            "copyMode: multi_agent_template",
                            "agents:",
                            "  - name: legal-team",
                            "    source: .",
                            "    workspace: legal-team",
                            "  - name: legal-contract-reader",
                            "    source: agents/legal-contract-reader",
                            "    workspace: legal-contract-reader",
                            "  - name: legal-risk-reviewer",
                            "    source: agents/legal-risk-reviewer",
                            "    workspace: legal-risk-reviewer",
                        ]
                    ),
                    "SOUL.md": "coordinator\n",
                    "agents/legal-contract-reader/SOUL.md": "reader\n",
                    "agents/legal-risk-reviewer/SOUL.md": "risk\n",
                },
            )
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"list": []}}), encoding="utf-8")

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.add_agents(
                AddAgentsRequest(
                    agents=[AddAgentRequest(agent_name="legal-team")],
                    workspace_root=str(workspace_root),
                )
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            coordinator_soul = (workspace_root / "legal-team" / "SOUL.md").read_text(encoding="utf-8")
            reader_soul = (workspace_root / "legal-contract-reader" / "SOUL.md").read_text(encoding="utf-8")
            risk_soul = (workspace_root / "legal-risk-reviewer" / "SOUL.md").read_text(encoding="utf-8")

        self.assertTrue(result["ok"])
        self.assertEqual(result["requested_count"], 1)
        self.assertEqual(result["added_count"], 3)
        self.assertEqual(result["skipped_count"], 0)
        self.assertEqual(
            [item["agent_name"] for item in result["agents"]],
            ["legal-team", "legal-contract-reader", "legal-risk-reviewer"],
        )
        self.assertEqual(
            runner.calls,
            [
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-team",
                    "--workspace",
                    str((workspace_root / "legal-team").resolve()),
                    "--non-interactive",
                    "--json",
                ],
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-contract-reader",
                    "--workspace",
                    str((workspace_root / "legal-contract-reader").resolve()),
                    "--non-interactive",
                    "--json",
                ],
                [
                    "openclaw",
                    "agents",
                    "add",
                    "legal-risk-reviewer",
                    "--workspace",
                    str((workspace_root / "legal-risk-reviewer").resolve()),
                    "--non-interactive",
                    "--json",
                ],
            ],
        )
        self.assertEqual(coordinator_soul, "coordinator\n")
        self.assertEqual(reader_soul, "reader\n")
        self.assertEqual(risk_soul, "risk\n")
        self.assertEqual(
            saved_config["tools"]["agentToAgent"],
            {
                "enabled": True,
                "allow": ["main", "legal-team", "legal-contract-reader", "legal-risk-reviewer"],
            },
        )
        step_names = [step["step"] for step in result["steps"]]
        for expected in [
            "template.archive.inspect[legal-team]", "template.prepare[legal-team]",
            "template.manifest.parse[legal-team]", "agents.add[legal-team]",
            "workspace.populate[legal-team]", "template.manifest.parse[legal-contract-reader]",
            "agents.add[legal-contract-reader]", "workspace.populate[legal-contract-reader]",
        ]:
            self.assertIn(expected, step_names)
        self.assertIn("agents.add[legal-risk-reviewer]", step_names)
        self.assertIn("workspace.populate[legal-risk-reviewer]", step_names)
        self.assertIn("config.configure_tools", step_names)

    def test_add_agents_skips_existing_agent_and_keeps_running(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            self._write_archive(template_root / "base.zip", {"SOUL.md": "base soul\n"})
            self._write_archive(template_root / "demo.zip", {"SOUL.md": "demo soul\n"})
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(
                json.dumps({"agents": {"list": [{"id": "base"}]}}),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.add_agents(
                AddAgentsRequest(
                    agents=[
                        AddAgentRequest(agent_name="base"),
                        AddAgentRequest(agent_name="demo"),
                    ],
                    workspace_root=str(tmp_path / "data"),
                )
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["added_count"], 1)
            self.assertEqual(result["skipped_count"], 1)
            self.assertTrue(result["restart_required"])
            self.assertEqual(
                (tmp_path / "data" / "base" / "SOUL.md").read_text(encoding="utf-8"),
                "base soul\n",
            )
            self.assertEqual(
                result["agents"][0]["result"]["agents_add"],
                {
                    "skipped": True,
                    "reason": "agent_exists",
                    "agent_name": "base",
                },
            )
            self.assertEqual(
                runner.calls,
                [
                    [
                        "openclaw",
                        "agents",
                        "add",
                        "demo",
                        "--workspace",
                        str((tmp_path / "data" / "demo").resolve()),
                        "--non-interactive",
                        "--json",
                    ]
                ],
            )
            step_names = [step["step"] for step in result["steps"]]
            self.assertIn("template.archive.inspect[base]", step_names)
            self.assertIn("template.prepare[base]", step_names)
            self.assertIn("agents.add[base]", step_names)
            self.assertIn("workspace.populate[base]", step_names)
            self.assertIn("agent exists, skip add: base", runner.logs)

    def test_add_agents_pure_skip_does_not_require_restart(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            self._write_archive(template_root / "base.zip", {"SOUL.md": "base soul\n"})
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(
                json.dumps({"agents": {"list": [{"id": "base"}]}}),
                encoding="utf-8",
            )
            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )

            result = manager.add_agents(
                AddAgentsRequest(
                    agents=[AddAgentRequest(agent_name="base")],
                    workspace_root=str(tmp_path / "data"),
                )
            )

            self.assertEqual(result["added_count"], 0)
            self.assertEqual(result["skipped_count"], 1)
            self.assertFalse(result["restart_required"])

    def test_add_agents_restores_existing_template_directory_after_failure(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            existing_template = template_root / "base"
            existing_template.mkdir(parents=True)
            (existing_template / "old.txt").write_text("old", encoding="utf-8")
            self._write_archive(template_root / "base.zip", {"new.txt": "new"})
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(json.dumps({"agents": {"list": []}}), encoding="utf-8")
            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )

            with patch.object(
                manager,
                "_load_template_manifest_for_timed_step",
                side_effect=RuntimeError("manifest failed"),
            ), self.assertRaises(RuntimeError):
                manager.add_agents(
                    AddAgentsRequest(
                        agents=[AddAgentRequest(agent_name="base")],
                        workspace_root=str(tmp_path / "data"),
                    )
                )

            self.assertEqual((existing_template / "old.txt").read_text(encoding="utf-8"), "old")
            self.assertFalse((existing_template / "new.txt").exists())

    def test_add_agents_rolls_back_batch_when_late_configuration_fails(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            existing_template = template_root / "base"
            existing_template.mkdir(parents=True)
            (existing_template / "old-template.txt").write_text("old", encoding="utf-8")
            archive_path = template_root / "base.zip"
            self._write_archive(archive_path, {"old-archive.txt": "old archive"})
            replacement_archive = tmp_path / "downloaded.zip"
            self._write_archive(replacement_archive, {"new-template.txt": "new"})
            config_path = tmp_path / "openclaw.json"
            original_config = json.dumps({"agents": {"list": []}}, indent=2)
            config_path.write_text(original_config, encoding="utf-8")
            workspace = tmp_path / "data" / "base"
            manager = FailingWorkspaceDefaultsManager(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )

            with patch(
                "agent_manage.template_download.download_template_archive",
                return_value=replacement_archive,
            ), self.assertRaises(RuntimeError):
                manager.add_agents(
                    AddAgentsRequest(
                        agents=[
                            AddAgentRequest(
                                agent_name="base",
                                template_zip_url="https://example.test/base.zip",
                            )
                        ],
                        workspace_root=str(tmp_path / "data"),
                    )
                )

            with zipfile.ZipFile(archive_path) as archive:
                self.assertEqual(archive.namelist(), ["old-archive.txt"])
                self.assertEqual(archive.read("old-archive.txt"), b"old archive")
            self.assertEqual(
                (existing_template / "old-template.txt").read_text(encoding="utf-8"),
                "old",
            )
            self.assertFalse((existing_template / "new-template.txt").exists())
            self.assertFalse(workspace.exists())
            self.assertEqual(config_path.read_text(encoding="utf-8"), original_config)
            self.assertIn(
                ["openclaw", "agents", "delete", "base", "--force", "--json"],
                runner.calls,
            )

    def test_add_agents_appends_agent_to_existing_agent_to_agent_allow(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir(parents=True)
            self._write_archive(template_root / "demo.zip", {"SOUL.md": "demo soul\n"})
            config_path = tmp_path / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": []},
                        "tools": {
                            "agentToAgent": {
                                "enabled": False,
                                "allow": ["main", "support"],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.add_agents(
                AddAgentsRequest(
                    agents=[AddAgentRequest(agent_name="demo")],
                    workspace_root=str(tmp_path / "data"),
                )
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(
                saved_config["tools"]["agentToAgent"],
                {
                    "enabled": True,
                    "allow": ["main", "support", "demo"],
                },
            )
            self.assertEqual(saved_config["tools"]["sessions"]["visibility"], "all")

    def test_add_agents_installs_missing_required_library_before_add(self):
        verify_command = ("/bin/sh", "-lc", "lark-cli --version")
        install_command = ("/bin/sh", "-lc", "npm install -g @larksuite/cli")
        runner = FakeRunner(
            responses={
                verify_command: [
                    CommandResult(
                        argv=list(verify_command),
                        command_text="lark-cli --version",
                        returncode=127,
                        stdout="",
                        stderr="not found",
                    ),
                    CommandResult(
                        argv=list(verify_command),
                        command_text="lark-cli --version",
                        returncode=0,
                        stdout="1.0.0\n",
                        stderr="",
                    ),
                ],
                install_command: CommandResult(
                    argv=list(install_command),
                    command_text="npm install -g @larksuite/cli",
                    returncode=0,
                    stdout="installed\n",
                    stderr="",
                ),
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            archive_path = template_root / "lark-template.zip"
            config_path = tmp_path / "openclaw.json"
            archive_path.parent.mkdir(parents=True)
            self._write_archive(
                archive_path,
                {
                    "template.yaml": "\n".join(
                        [
                            "requiredLibraries:",
                            "  - name: lark-cli",
                            "    required: true",
                            "    bin: lark-cli",
                            "    installCommand: \"npm install -g @larksuite/cli\"",
                            "    verifyCommand: \"lark-cli --version\"",
                            "",
                        ]
                    ),
                    "common-skills/delegate/SKILL.md": "delegate\n",
                    "SOUL.md": "demo soul\n",
                },
            )
            config_path.write_text(json.dumps({"agents": {"list": []}}), encoding="utf-8")

            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            result = manager.add_agents(
                AddAgentsRequest(
                    agents=[AddAgentRequest(agent_name="demo", template_name="lark-template")],
                    workspace_root=str(tmp_path / "data"),
                )
            )

            self.assertTrue(result["ok"])
            self.assertEqual(
                runner.calls,
                [
                    list(verify_command),
                    list(install_command),
                    list(verify_command),
                    [
                        "openclaw",
                        "agents",
                        "add",
                        "demo",
                        "--workspace",
                        str((tmp_path / "data" / "demo").resolve()),
                        "--non-interactive",
                        "--json",
                    ],
                ],
            )
            libraries_step = next(step for step in result["steps"] if step["step"] == "libraries.ensure[demo]")
            self.assertEqual(
                libraries_step["result"]["libraries"][0]["action"],
                "installed",
            )
            self.assertIn(
                "install_elapsed_ms",
                libraries_step["result"]["libraries"][0],
            )
            self.assertIn(
                "verify_after_elapsed_ms",
                libraries_step["result"]["libraries"][0],
            )
            self.assertIn(
                "common_skills.install[demo]",
                [step["step"] for step in result["steps"]],
            )
            self.assertEqual(
                result["agents"][0]["result"]["libraries_ensure"]["libraries"][0]["installed_after"],
                True,
            )
            self.assertEqual(
                (config_path.parent / "skills" / "delegate" / "SKILL.md").read_text(encoding="utf-8"),
                "delegate\n",
            )

    def test_add_tg_bot_replaces_existing_binding_for_same_bot_name(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "base"}]},
                        "bindings": [
                            {
                                "agentId": "old-agent",
                                "match": {
                                    "channel": "telegram",
                                    "accountId": "publicbot",
                                },
                            },
                            {
                                "agentId": "other",
                                "match": {
                                    "channel": "telegram",
                                    "accountId": "otherbot",
                                },
                            },
                        ],
                        "channels": {
                            "telegram": {
                                "accounts": {
                                    "publicbot": {
                                        "botToken": "old",
                                        "dmPolicy": "allowlist",
                                        "allowFrom": ["1"],
                                    }
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_tg_bot(
                AddTelegramBotRequest(
                    agent_name="base",
                    bot_token="123:new",
                    bot_name="publicbot",
                )
            )

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(result["bot_name"], "publicbot")
            self.assertEqual(
                saved["channels"]["telegram"]["accounts"]["publicbot"],
                {
                    "botToken": "123:new",
                    "dmPolicy": "open",
                    "allowFrom": ["*"],
                },
            )
            self.assertEqual(
                saved["bindings"],
                [
                    {
                        "agentId": "other",
                        "match": {
                            "channel": "telegram",
                            "accountId": "otherbot",
                        },
                    },
                    {
                        "agentId": "base",
                        "match": {
                            "channel": "telegram",
                            "accountId": "publicbot",
                        },
                    },
                ],
            )
            self.assertEqual(runner.calls, self.gateway_service_restart_calls)

    def test_add_tg_bot_requires_existing_agent(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(json.dumps({"bindings": [], "agents": {"list": []}}), encoding="utf-8")

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            with self.assertRaises(FileNotFoundError):
                manager.add_tg_bot(
                    AddTelegramBotRequest(
                        agent_name="missing",
                        bot_token="123:abc",
                    )
                )

    def test_check_server_status_uses_gateway_status_and_embeds_tg_status(self):
        runner = FakeRunner(
            responses={
                ("openclaw", "gateway", "status", "--require-rpc", "--json"): {
                    "ok": True,
                    "service": {"status": "running"},
                    "runtime": {"status": "running"},
                    "rpc": {"ok": True},
                }
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [],
                        "agents": {
                            "defaults": {
                                "model": {
                                    "primary": "unipay-fun/gpt-5.4-nano",
                                }
                            }
                        },
                        "channels": {
                            "telegram": {
                                "enabled": True,
                                "accounts": {
                                    "publicbot": {"dmPolicy": "open"},
                                }
                            },
                            "openclaw-weixin": {
                                "accounts": {
                                    "bot-a-im-bot": {
                                        "enabled": True,
                                        "name": "客服A",
                                    }
                                }
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            accounts_dir = Path(tmpdir) / "openclaw-weixin" / "accounts"
            accounts_dir.mkdir(parents=True)
            (accounts_dir / "bot-a-im-bot.json").write_text(
                json.dumps(
                    {
                        "baseUrl": "https://ilinkai.weixin.qq.com",
                        "userId": "wx-user-1",
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.check_server_status()

            self.assertTrue(result["ok"])
            self.assertEqual(result["gateway_status"]["rpc"]["ok"], True)
            self.assertEqual(result["tg_bot_status"]["tg_bot_count"], 1)
            self.assertEqual(result["weixin_bot_status"]["weixin_bot_count"], 1)
            self.assertEqual(
                result["current_model_status"]["current_model"],
                "unipay-fun/gpt-5.4-nano",
            )
            self.assertEqual(result["timeout_seconds"], 10)
            self.assertEqual(
                runner.calls[0],
                ["openclaw", "gateway", "status", "--require-rpc", "--json"],
            )

    def test_gateway_port_check_does_not_match_longer_port_number(self):
        runner = FakeRunner()
        manager = InstanceManagerV2(runner)
        longer_port_result = CommandResult(
            argv=["ss", "-ltn"],
            command_text="ss -ltn",
            returncode=0,
            stdout="LISTEN 0 511 0.0.0.0:188890 0.0.0.0:*\n",
            stderr="",
        )

        with patch.object(runner, "run", return_value=longer_port_result):
            self.assertFalse(manager._gateway_port_listening())

    def test_get_tg_bot_status_returns_bound_bot_count(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "agentId": "base",
                                "match": {"channel": "telegram", "accountId": "publicbot"},
                            },
                            {
                                "agentId": "demo",
                                "match": {"channel": "telegram", "accountId": "publicbot"},
                            },
                            {
                                "agentId": "other",
                                "match": {"channel": "telegram", "accountId": "otherbot"},
                            },
                        ],
                        "channels": {
                            "telegram": {
                                "enabled": True,
                                "accounts": {
                                    "publicbot": {"dmPolicy": "open"},
                                    "otherbot": {"dmPolicy": "open"},
                                    "idlebot": {"dmPolicy": "open"},
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.get_tg_bot_status()

            self.assertTrue(result["ok"])
            self.assertEqual(result["tg_bot_count"], 3)
            self.assertEqual(result["bound_tg_bot_count"], 2)
            self.assertEqual(result["total_binding_count"], 3)
            self.assertEqual(
                [item["bot_name"] for item in result["bots"]],
                ["idlebot", "otherbot", "publicbot"],
            )

    def test_get_feishu_bot_status_returns_bound_bot_count_without_secret(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "agentId": "base",
                                "match": {"channel": "feishu", "accountId": "main"},
                            },
                            {
                                "agentId": "demo",
                                "match": {"channel": "feishu", "accountId": "main"},
                            },
                        ],
                        "channels": {
                            "feishu": {
                                "enabled": True,
                                "dmPolicy": "open",
                                "allowFrom": ["*"],
                                "accounts": {
                                    "main": {
                                        "domain": "feishu",
                                        "appId": "cli_1234567890",
                                        "appSecret": "secret",
                                        "name": "客服飞书",
                                    },
                                    "idle": {
                                        "domain": "lark",
                                        "appId": "cli_idle",
                                    },
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.get_feishu_bot_status()

            self.assertTrue(result["ok"])
            self.assertEqual(result["feishu_bot_count"], 2)
            self.assertEqual(result["bound_feishu_bot_count"], 1)
            self.assertEqual(result["total_binding_count"], 2)
            self.assertEqual(result["bots"][1]["account_id"], "main")
            self.assertEqual(result["bots"][1]["binding_count"], 2)
            self.assertTrue(result["bots"][1]["has_app_secret"])
            self.assertNotIn("app_secret", result["bots"][1])
            self.assertEqual(result["bots"][1]["app_id_masked"], "cli_123****7890")

    def test_add_weixin_bot_writes_state_config_and_binding(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            config_path = state_dir / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "unipay-claw-base"}]},
                        "plugins": {"entries": {"openclaw-weixin": {"enabled": True}}},
                        "bindings": [],
                        "channels": {},
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_weixin_bot(
                AddWeixinBotRequest(
                    agent_name="unipay-claw-base",
                    ilink_bot_id="B0F5860FDECB@im.bot",
                    bot_token="wx-token",
                    baseurl="https://ilinkai.weixin.qq.com",
                    ilink_user_id="wx-user-1",
                    bot_name="客服微信",
                    route_tag="route-a",
                )
            )

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            account_id = "b0f5860fdecb-im-bot"
            account_path = state_dir / "openclaw-weixin" / "accounts" / f"{account_id}.json"
            index_path = state_dir / "openclaw-weixin" / "accounts.json"

            self.assertTrue(result["ok"])
            self.assertEqual(result["account_id"], account_id)
            self.assertTrue(result["plugin_prepare"]["install_check_skipped"])
            self.assertTrue(result["plugin_prepare"]["restart_required"])
            self.assertEqual(runner.calls, self.gateway_service_restart_calls)
            self.assertTrue(account_path.exists())
            self.assertTrue(index_path.exists())
            self.assertEqual(
                json.loads(account_path.read_text(encoding="utf-8"))["token"],
                "wx-token",
            )
            self.assertEqual(
                saved_config["channels"]["openclaw-weixin"]["accounts"][account_id]["name"],
                "客服微信",
            )
            self.assertEqual(
                saved_config["channels"]["openclaw-weixin"]["accounts"][account_id]["routeTag"],
                "route-a",
            )
            self.assertEqual(
                saved_config["bindings"],
                [
                    {
                        "agentId": "unipay-claw-base",
                        "match": {
                            "channel": "openclaw-weixin",
                            "accountId": account_id,
                        },
                    }
                ],
            )

    def test_add_weixin_bot_enables_plugin_and_always_restarts_gateway(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "unipay-claw-base"}]},
                        "plugins": {"entries": {}},
                        "bindings": [],
                        "channels": {},
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_weixin_bot(
                AddWeixinBotRequest(
                    agent_name="unipay-claw-base",
                    ilink_bot_id="wx@im.bot",
                    bot_token="wx-token",
                )
            )

            self.assertTrue(result["ok"])
            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(saved_config["plugins"]["entries"]["openclaw-weixin"]["enabled"])
            self.assertEqual(runner.calls, self.gateway_service_restart_calls)

    def test_add_weixin_bot_ignores_sync_sidecar_files_when_clearing_stale_accounts(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            config_path = state_dir / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {"list": [{"id": "unipay-claw-base"}]},
                        "plugins": {"entries": {"openclaw-weixin": {"enabled": True}}},
                        "bindings": [],
                        "channels": {},
                    }
                ),
                encoding="utf-8",
            )
            state_root = state_dir / "openclaw-weixin"
            accounts_dir = state_root / "accounts"
            accounts_dir.mkdir(parents=True)
            (accounts_dir / "old-bot-im-bot.json").write_text(
                json.dumps({"userId": "wx-user-1", "token": "old-token"}),
                encoding="utf-8",
            )
            (accounts_dir / "old-bot-im-bot.sync.json").write_text(
                json.dumps({"synced": True}),
                encoding="utf-8",
            )
            (state_root / "accounts.json").write_text(
                json.dumps(["old-bot-im-bot"]) + "\n",
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.add_weixin_bot(
                AddWeixinBotRequest(
                    agent_name="unipay-claw-base",
                    ilink_bot_id="new-bot@im.bot",
                    bot_token="wx-token",
                    ilink_user_id="wx-user-1",
                )
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["stale_accounts_cleared"], ["old-bot-im-bot"])
            self.assertFalse((accounts_dir / "old-bot-im-bot.json").exists())
            self.assertFalse((accounts_dir / "old-bot-im-bot.sync.json").exists())
            self.assertTrue((accounts_dir / "new-bot-im-bot.json").exists())

    def test_get_weixin_bot_status_returns_bound_bot_count(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            config_path = state_dir / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "agentId": "unipay-claw-base",
                                "match": {
                                    "channel": "openclaw-weixin",
                                    "accountId": "bot-a-im-bot",
                                },
                            },
                            {
                                "agentId": "demo",
                                "match": {
                                    "channel": "openclaw-weixin",
                                    "accountId": "bot-a-im-bot",
                                },
                            },
                        ],
                        "channels": {
                            "openclaw-weixin": {
                                "accounts": {
                                    "bot-a-im-bot": {
                                        "enabled": True,
                                        "name": "客服A",
                                        "routeTag": "route-a",
                                    },
                                    "bot-b-im-bot": {
                                        "enabled": True,
                                    },
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            accounts_dir = state_dir / "openclaw-weixin" / "accounts"
            accounts_dir.mkdir(parents=True)
            (accounts_dir / "bot-a-im-bot.json").write_text(
                json.dumps(
                    {
                        "baseUrl": "https://ilinkai.weixin.qq.com",
                        "userId": "wx-user-1",
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.get_weixin_bot_status()

            self.assertTrue(result["ok"])
            self.assertEqual(result["weixin_bot_count"], 2)
            self.assertEqual(result["bound_weixin_bot_count"], 1)
            self.assertEqual(result["total_binding_count"], 2)
            self.assertEqual(
                [item["account_id"] for item in result["bots"]],
                ["bot-a-im-bot", "bot-b-im-bot"],
            )
            self.assertEqual(result["bots"][0]["bot_name"], "客服A")
            self.assertEqual(result["bots"][0]["has_state_file"], True)
            self.assertEqual(result["bots"][1]["has_state_file"], False)

    def test_delete_weixin_bot_removes_account_binding_and_state(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            config_path = state_dir / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "agentId": "unipay-claw-base",
                                "match": {
                                    "channel": "openclaw-weixin",
                                    "accountId": "bot-a-im-bot",
                                },
                            },
                            {
                                "agentId": "demo",
                                "match": {
                                    "channel": "telegram",
                                    "accountId": "tg-a",
                                },
                            },
                        ],
                        "channels": {
                            "openclaw-weixin": {
                                "accounts": {
                                    "bot-a-im-bot": {
                                        "enabled": True,
                                        "name": "客服A",
                                    },
                                    "bot-b-im-bot": {
                                        "enabled": True,
                                    },
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            state_root = state_dir / "openclaw-weixin"
            accounts_dir = state_root / "accounts"
            accounts_dir.mkdir(parents=True)
            (accounts_dir / "bot-a-im-bot.json").write_text("{}", encoding="utf-8")
            (accounts_dir / "bot-a-im-bot.sync.json").write_text("{}", encoding="utf-8")
            (state_root / "accounts.json").write_text(
                json.dumps(["bot-a-im-bot", "bot-b-im-bot"]) + "\n",
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.delete_weixin_bot(
                DeleteWeixinBotRequest(ilink_bot_id="bot-a@im.bot")
            )

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["deleted_account_id"], "bot-a-im-bot")
            self.assertEqual(result["removed_bindings"], 1)
            self.assertEqual(result["remaining_weixin_bot_count"], 1)
            self.assertNotIn(
                "bot-a-im-bot",
                saved["channels"]["openclaw-weixin"]["accounts"],
            )
            self.assertFalse((accounts_dir / "bot-a-im-bot.json").exists())
            self.assertFalse((accounts_dir / "bot-a-im-bot.sync.json").exists())
            self.assertEqual(
                json.loads((state_root / "accounts.json").read_text(encoding="utf-8")),
                ["bot-b-im-bot"],
            )

    def test_weixin_dry_run_reports_the_plan_without_touching_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "openclaw.json"
            self._write_host_config(config_path, {
                "agents": {"list": [{"id": "demo"}]},
                "plugins": {"entries": {"openclaw-weixin": {"enabled": True}}},
                "channels": {"openclaw-weixin": {"accounts": {"old-im-bot": {"enabled": True}}}},
            })
            manager = InstanceManagerV2(FakeRunner(dry_run=True), config_path=str(config_path))
            add = AddWeixinBotRequest(agent_name="demo", ilink_bot_id="new@im.bot", bot_token="wx-token",
                                      ilink_user_id="wx-user-1")

            def files():
                return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}

            # A first bot must not even create the plugin's directories.
            before = files()
            self.assertTrue(manager.add_weixin_bot(add)["ok"])
            self.assertEqual(files(), before)

            accounts = root / "openclaw-weixin" / "accounts"
            accounts.mkdir(parents=True)
            (accounts / "old-im-bot.json").write_text(json.dumps({"token": "keep", "userId": "wx-user-1"}))
            (accounts / "old-im-bot.sync.json").write_text("{}")
            (accounts.parent / "accounts.json").write_text(json.dumps(["old-im-bot"]))
            before = files()
            added = manager.add_weixin_bot(add)
            deleted = manager.delete_weixin_bot(DeleteWeixinBotRequest(ilink_bot_id="old@im.bot"))
            self.assertEqual(files(), before)
            self.assertIn("old-im-bot", json.dumps(added))
            self.assertNotIn("wx-token", json.dumps(added))
            self.assertEqual({Path(p).name for p in deleted["state_delete"]["deleted_files"]},
                             {"old-im-bot.json", "old-im-bot.sync.json"})
            self.assertEqual(deleted["state_delete"]["remaining_index_count"], 0)
            self.assertTrue(deleted["state_delete"]["skipped"])

    def test_delete_weixin_bot_requires_existing_account(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps({"channels": {"openclaw-weixin": {"accounts": {}}}}),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            with self.assertRaises(FileNotFoundError):
                manager.delete_weixin_bot(
                    DeleteWeixinBotRequest(ilink_bot_id="missing@im.bot")
                )

    def test_delete_tg_bot_removes_account_and_bindings(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "agentId": "base",
                                "match": {"channel": "telegram", "accountId": "publicbot"},
                            },
                            {
                                "agentId": "other",
                                "match": {"channel": "telegram", "accountId": "otherbot"},
                            },
                        ],
                        "channels": {
                            "telegram": {
                                "enabled": True,
                                "accounts": {
                                    "publicbot": {"botToken": "123:abc"},
                                    "otherbot": {"botToken": "456:def"},
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.delete_tg_bot(DeleteTelegramBotRequest(bot_name="publicbot"))

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["removed_bindings"], 1)
            self.assertEqual(result["remaining_tg_bot_count"], 1)
            self.assertNotIn("publicbot", saved["channels"]["telegram"]["accounts"])
            self.assertEqual(
                saved["bindings"],
                [
                    {
                        "agentId": "other",
                        "match": {
                            "channel": "telegram",
                            "accountId": "otherbot",
                        },
                    }
                ],
            )

    def test_delete_feishu_bot_removes_account_and_bindings(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "agentId": "base",
                                "match": {"channel": "feishu", "accountId": "main"},
                            },
                            {
                                "agentId": "other",
                                "match": {"channel": "feishu", "accountId": "other"},
                            },
                        ],
                        "channels": {
                            "feishu": {
                                "enabled": True,
                                "accounts": {
                                    "main": {"appId": "cli_main", "appSecret": "secret"},
                                    "other": {"appId": "cli_other", "appSecret": "secret"},
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.delete_feishu_bot(DeleteFeishuBotRequest(account_id="main"))

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["removed_bindings"], 1)
            self.assertEqual(result["remaining_feishu_bot_count"], 1)
            self.assertNotIn("main", saved["channels"]["feishu"]["accounts"])
            self.assertEqual(
                saved["bindings"],
                [
                    {
                        "agentId": "other",
                        "match": {
                            "channel": "feishu",
                            "accountId": "other",
                        },
                    }
                ],
            )
            self.assertEqual(runner.calls, self.gateway_service_restart_calls)

    def test_delete_tg_bot_requires_existing_bot(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps({"channels": {"telegram": {"accounts": {}}}}),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            with self.assertRaises(FileNotFoundError):
                manager.delete_tg_bot(DeleteTelegramBotRequest(bot_name="missingbot"))

    def test_set_model_restarts_gateway_after_models_set(self):
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "models": {
                            "providers": {
                                "unipay-fun": {
                                    "models": [item["definition"] for item in self.sample_supported_models]
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            manager = InstanceManagerV2(runner, config_path=str(config_path))

            result = manager.set_model(SetModelRequest(model_ref="unipay-fun/gpt-5.4"))

            self.assertTrue(result["ok"])
            self.assertEqual(result["model_ref"], "unipay-fun/gpt-5.4")
            self.assertEqual(
                runner.calls,
                [
                    ["openclaw", "models", "set", "unipay-fun/gpt-5.4"],
                    *self.gateway_service_restart_calls,
                ],
            )
            self.assertEqual(result["gateway_restart"]["step"], "gateway.restart")
            self.assertEqual(
                result["gateway_restart"]["result"]["method"],
                "systemctl_user_stop_start",
            )

    def test_set_model_rejects_unsupported_model(self):
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "models": {
                            "providers": {
                                "unipay-fun": {
                                    "models": [item["definition"] for item in self.sample_supported_models]
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            manager = InstanceManagerV2(runner, config_path=str(config_path))

            with self.assertRaises(ValueError):
                manager.set_model(SetModelRequest(model_ref="gpt-4o"))

    def test_get_supported_models_reads_config_only(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "defaults": {
                                "model": {
                                    "primary": "unipay-fun/gpt-5.4-nano",
                                }
                            }
                        },
                        "models": {
                            "providers": {
                                "unipay-fun": {
                                    "models": [item["definition"] for item in self.sample_supported_models]
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.get_supported_models()

        self.assertTrue(result["ok"])
        self.assertEqual(result["current_model"], "unipay-fun/gpt-5.4-nano")
        self.assertEqual(
            result["supported_model_refs"],
            [
                "unipay-fun/deepseek-v4-flash",
                "unipay-fun/deepseek-v4-pro",
                "unipay-fun/gpt-5.4",
                "unipay-fun/gpt-5.3-codex",
                "unipay-fun/gpt-5.4-nano",
                "unipay-fun/claude-sonnet-4-6",
            ],
        )
        self.assertEqual(runner.calls, [])

    def test_update_model_catalog_preserves_current_model_when_still_supported(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "defaults": {
                                "model": {
                                    "primary": "unipay-fun/claude-sonnet-4-6",
                                }
                            }
                        },
                        "models": {
                            "providers": {
                                "openai": {
                                    "baseUrl": f"{CN_GATEWAY_ORIGIN}/aigateway/test/v1",
                                    "apiKey": "test-key",
                                    "models": [{"id": "gpt-image-2"}],
                                },
                                "unipay-fun": {
                                    "baseUrl": f"{CN_GATEWAY_ORIGIN}/aigateway/shop/v1",
                                    "apiKey": "test-key",
                                    "models": [],
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.update_model_catalog()

            saved_config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["current_model_before"], "unipay-fun/claude-sonnet-4-6")
        self.assertEqual(result["current_model_after"], "unipay-fun/claude-sonnet-4-6")
        self.assertEqual(
            saved_config["agents"]["defaults"]["model"]["primary"],
            "unipay-fun/claude-sonnet-4-6",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["unipay-fun"]["models"],
            [item["definition"] for item in self.sample_supported_models],
        )
        self.assertEqual(
            saved_config["models"]["providers"]["unipay-fun"]["baseUrl"],
            f"{CN_GATEWAY_ORIGIN}/aigateway/shop/v1",
        )
        self.assertEqual(
            saved_config["models"]["providers"]["openai"]["baseUrl"],
            f"{CN_GATEWAY_ORIGIN}/aigateway/v1",
        )
        self.fetch_models_mock.assert_called_once_with(
            f"{CN_GATEWAY_ORIGIN}/aigateway/api/frontend/aimodels/byProvider/shop"
        )
        self.assertEqual(result["steps"][0]["step"], "models.fetch_catalog")
        self.assertEqual(result["steps"][1]["step"], "config.configure_models")

    def test_update_model_catalog_falls_back_when_current_model_no_longer_supported(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "defaults": {
                                "model": {
                                    "primary": "unipay-fun/removed-model",
                                }
                            }
                        },
                        "models": {
                            "providers": {
                                "unipay-fun": {
                                    "apiKey": "test-key",
                                    "models": [],
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.update_model_catalog()

        self.assertTrue(result["ok"])
        self.assertEqual(result["current_model_before"], "unipay-fun/removed-model")
        self.assertEqual(result["current_model_after"], "unipay-fun/deepseek-v4-flash")

    def test_list_agents_excludes_main(self):
        runner = FakeRunner(
            responses={
                ("openclaw", "agents", "list", "--bindings", "--json"): {
                    "agents": [
                        {"id": "main", "name": "main"},
                        {"id": "unipay-claw-base", "name": "unipay-claw-base"},
                    ]
                }
            }
        )
        manager = InstanceManagerV2(runner)

        result = manager.list_agents()

        self.assertTrue(result["ok"])
        self.assertEqual(result["agent_count"], 1)
        self.assertEqual(
            result["agents"],
            [{"id": "unipay-claw-base", "name": "unipay-claw-base"}],
        )
        self.assertEqual(runner.calls, [["openclaw", "agents", "list", "--bindings", "--json"]])

    def test_get_current_model_reads_config_only(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "agents": {
                            "defaults": {
                                "model": {
                                    "primary": "unipay-fun/gpt-5.4-nano",
                                }
                            },
                            "list": [
                                {"id": "main"},
                                {
                                    "id": "unipay-claw-base",
                                    "model": {
                                        "primary": "unipay-fun/gpt-5.4-mini",
                                    },
                                },
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.get_current_model()

        self.assertTrue(result["ok"])
        self.assertEqual(result["current_model"], "unipay-fun/gpt-5.4-nano")
        self.assertEqual(
            result["agent_overrides"],
            [{"agent_id": "unipay-claw-base", "model": "unipay-fun/gpt-5.4-mini"}],
        )
        self.assertEqual(runner.calls, [])

    def test_get_current_gateway_token_reads_config_only(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "openclaw.json"
            config_path.write_text(
                json.dumps(
                    {
                        "gateway": {
                            "auth": {
                                "mode": "token",
                                "token": "gateway-token-123",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            manager = InstanceManagerV2(runner, config_path=str(config_path))
            result = manager.get_current_gateway_token()

        self.assertTrue(result["ok"])
        self.assertEqual(result["gateway_auth_mode"], "token")
        self.assertEqual(result["gateway_token"], "gateway-token-123")
        self.assertEqual(result["config_path"], str(config_path.resolve()))
        self.assertEqual(result["config_exists"], True)
        self.assertEqual(runner.calls, [])

    def test_template_and_agent_names_cannot_escape_managed_roots(self):
        manager = InstanceManagerV2(FakeRunner())

        for unsafe_name in ("../outside", "nested/agent", "nested\\agent", ".", ".."):
            with self.subTest(unsafe_name=unsafe_name):
                with self.assertRaisesRegex(ValueError, "path-safe"):
                    manager.resolve_agent_name(
                        CreateInstanceRequest(template_name=unsafe_name)
                    )
                with self.assertRaisesRegex(ValueError, "path-safe"):
                    manager.resolve_add_agent_workspace(
                        AddAgentRequest(agent_name=unsafe_name),
                        "~/data",
                    )

    def test_unsafe_archive_member_is_rejected_before_existing_template_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            archive_path = tmp_path / "base.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../escaped.txt", "unsafe\n")
            template_dir = tmp_path / "template" / "base"
            template_dir.mkdir(parents=True)
            original = template_dir / "original.txt"
            original.write_text("keep\n", encoding="utf-8")

            manager = InstanceManagerV2(FakeRunner())
            with self.assertRaisesRegex(ValueError, "Unsafe template archive member"):
                manager._prepare_template_dir(archive_path, template_dir)

            self.assertEqual(original.read_text(encoding="utf-8"), "keep\n")
            self.assertFalse((tmp_path / "escaped.txt").exists())

    def test_manifest_paths_cannot_escape_template_or_workspace_roots(self):
        manager = InstanceManagerV2(FakeRunner())

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_dir = tmp_path / "template"
            template_dir.mkdir()

            with self.assertRaisesRegex(ValueError, "escapes template root"):
                manager._common_skill_sources_from_manifest(
                    template_dir,
                    {"commonSkillFolders": ["../outside"]},
                )

            with self.assertRaisesRegex(ValueError, "escapes template root"):
                manager._multi_agent_specs_from_template(
                    template_dir=template_dir,
                    manifest={
                        "agents": [
                            {
                                "name": "helper",
                                "source": "../outside",
                            }
                        ]
                    },
                    primary_agent_name="base",
                    workspace_root=str(tmp_path / "workspaces"),
                    fallback_model=None,
                )

            agent_dir = template_dir / "agents" / "helper"
            agent_dir.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "escapes workspace_root"):
                manager._multi_agent_specs_from_template(
                    template_dir=template_dir,
                    manifest={
                        "agents": [
                            {
                                "name": "helper",
                                "source": "agents/helper",
                                "workspace": "../../outside",
                            }
                        ]
                    },
                    primary_agent_name="base",
                    workspace_root=str(tmp_path / "workspaces"),
                    fallback_model=None,
                )

    def test_yaml_fallback_parser_supports_string_skill_lists(self):
        manager = InstanceManagerV2(FakeRunner())

        manifest = manager._parse_template_manifest_yaml_subset(
            "\n".join(
                [
                    "id: demo",
                    "commonSkillFolders:",
                    "  - common-skills/first",
                    "  - path: common-skills/second",
                    "    installScope: all_agents",
                ]
            )
        )

        self.assertEqual(
            manifest["commonSkillFolders"],
            [
                "common-skills/first",
                {
                    "path": "common-skills/second",
                    "installScope": "all_agents",
                },
            ],
        )

    def test_rollback_preserves_preexisting_nonempty_workspace(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir()
            self._write_archive(template_root / "base.zip", {"SOUL.md": "new\n"})
            cached_template = template_root / "base"
            cached_template.mkdir()
            (cached_template / "SOUL.md").write_text("old\n", encoding="utf-8")
            workspace = tmp_path / "data" / "base"
            workspace.mkdir(parents=True)
            existing_file = workspace / "MEMORY.md"
            existing_file.write_text("user memory\n", encoding="utf-8")
            config_path = tmp_path / "openclaw.json"
            self._write_host_config(config_path, {"agents": {"list": []}})
            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )
            self.fetch_models_mock.side_effect = RuntimeError("catalog unavailable")

            with self.assertRaises(RuntimeError):
                manager.create_instance(
                    CreateInstanceRequest(
                        template_name="base",
                        model_key="test-key",
                        workspace_root=str(tmp_path / "data"),
                    )
                )

            self.assertEqual(existing_file.read_text(encoding="utf-8"), "user memory\n")
            self.assertTrue(workspace.is_dir())
            self.assertEqual(
                (cached_template / "SOUL.md").read_text(encoding="utf-8"),
                "new\n",
            )

    def test_late_create_failure_restores_original_config_snapshot(self):
        runner = FakeRunner()

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            template_root = tmp_path / "template"
            template_root.mkdir()
            self._write_archive(template_root / "base.zip", {"SOUL.md": "base\n"})
            config_path = tmp_path / "openclaw.json"
            self._write_host_config(
                config_path,
                {
                    "agents": {"list": []},
                    "gateway": {
                        "auth": {
                            "mode": "token",
                            "token": "original-token",
                        }
                    },
                    "channels": {"telegram": {"enabled": True}},
                },
            )
            original_config = config_path.read_bytes()
            manager = FailingWorkspaceDefaultsManager(
                runner,
                template_root=str(template_root),
                config_path=str(config_path),
            )

            with self.assertRaises(RuntimeError) as raised:
                manager.create_instance(
                    CreateInstanceRequest(
                        template_name="base",
                        model_key="new-model-key",
                        workspace_root=str(tmp_path / "data"),
                    )
                )

            payload = json.loads(str(raised.exception))
            self.assertEqual(config_path.read_bytes(), original_config)
            self.assertEqual(
                payload["rollback"][-1]["step"],
                "rollback.config.restore",
            )
            self.assertTrue(payload["rollback"][-1]["result"]["restored"])

    def _fail_create_late(self, root, runner):
        (root / "template").mkdir()
        self._write_archive(root / "template" / "base.zip", {"SOUL.md": "base\n"})
        config_path = root / "openclaw.json"
        self._write_host_config(config_path, {"agents": {"list": []}, "gateway": {
            "mode": "local", "auth": {"mode": "token", "token": "original-token"}}})
        original = config_path.read_bytes()
        manager = FailingWorkspaceDefaultsManager(
            runner, template_root=str(root / "template"), config_path=str(config_path))
        with self.assertRaises(RuntimeError) as raised:
            manager.create_instance(CreateInstanceRequest(
                template_name="base", model_key="new-model-key", workspace_root=str(root / "data")))
        rollback = json.loads(str(raised.exception))["rollback"]
        self.assertIn("rollback.agents.delete", [step["step"] for step in rollback])
        return config_path, original, rollback[-1]

    def test_late_create_failure_restores_config_after_openclaw_deletes_the_agent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path, original, last = self._fail_create_late(root, ConfigRewritingRunner(root / "openclaw.json"))
            self.assertTrue(last.get("result", {}).get("restored"), last)
            self.assertEqual(config_path.read_bytes(), original)

    def test_rollback_keeps_a_config_changed_by_someone_else_before_the_delete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runner = ConfigRewritingRunner(root / "openclaw.json")

            def edit(manager, workspace):
                config = json.loads(runner.config_path.read_text(encoding="utf-8"))
                config["external"] = True
                runner.config_path.write_text(json.dumps(config), encoding="utf-8")
                return {"step": "rollback.workspace.purge", "result": {"deleted": False}}

            with patch.object(InstanceManagerV2, "_safe_purge_workspace", edit):
                config_path, _, last = self._fail_create_late(root, runner)
            self.assertIn("changed independently", last["error"])
            self.assertTrue(json.loads(config_path.read_text(encoding="utf-8"))["external"])

    @unittest.skipUnless(os.environ.get("AGENT_MANAGE_TEST_OPENCLAW_BIN"), "requires an installed OpenClaw")
    def test_late_create_failure_restores_config_with_installed_openclaw(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = {"HOME": tmpdir, "OPENCLAW_STATE_DIR": tmpdir, "OPENCLAW_CONFIG_PATH": str(root / "openclaw.json")}
            with patch.dict(os.environ, env):
                runner = LocalRunner(openclaw_bin=os.environ["AGENT_MANAGE_TEST_OPENCLAW_BIN"])
                config_path, original, last = self._fail_create_late(root, runner)
            self.assertTrue(last.get("result", {}).get("restored"), last)
            self.assertEqual(config_path.read_bytes(), original)

    def test_add_agent_registers_primary_and_manifest_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            template_root = root / "templates"
            template_root.mkdir()
            self._write_archive(
                template_root / "team.zip",
                {
                    "template.yaml": "copyMode: multi_agent_template\n",
                    "AGENTS.md": "primary\n",
                    "agents/reviewer/AGENTS.md": "reviewer\n",
                },
            )
            runner = FakeRunner()
            self._write_host_config(root / "openclaw.json")
            manager = InstanceManagerV2(
                runner,
                template_root=str(template_root),
                config_path=str(root / "openclaw.json"),
            )

            result = manager.add_agent(
                template_name="team",
                workspace_root=str(root / "data"),
            )

            add_calls = [call for call in runner.calls if call[:3] == ["openclaw", "agents", "add"]]
            self.assertEqual([call[3] for call in add_calls], ["team", "reviewer"])
            self.assertEqual(result["added_count"], 2)

    def test_configure_instance_rejects_missing_prebuilt_agent_without_using_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = FakeRunner()
            self._write_host_config(root / "openclaw.json")
            manager = InstanceManagerV2(
                runner,
                config_path=str(root / "openclaw.json"),
            )

            with patch.object(manager, "_prepare_template_dir") as prepare, self.assertRaises(
                ValueError
            ) as raised:
                manager.configure_instance(
                    CreateInstanceRequest(
                        model_key="runtime-secret",
                        agent_zip=str(root / "missing.zip"),
                    )
                )

            self.assertIn("No prebuilt agents are configured", str(raised.exception))
            prepare.assert_not_called()
            self.assertFalse(
                any(call[:3] == ["openclaw", "agents", "add"] for call in runner.calls)
            )

    def test_configure_instance_uses_prebuilt_multi_agent_seed_without_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            self._write_host_config(
                config_path,
                {
                    "agents": {
                        "list": [
                            {"id": "team", "workspace": str(root / "data" / "team")},
                            {"id": "reviewer", "workspace": str(root / "data" / "reviewer")},
                        ]
                    }
                },
            )
            runner = FakeRunner()
            for agent_name in ("team", "reviewer"):
                workspace = root / "data" / agent_name
                workspace.mkdir(parents=True)
                (workspace / "AGENTS.md").write_text("prebuilt\n", encoding="utf-8")
            manager = InstanceManagerV2(
                runner,
                config_path=str(config_path),
            )

            result = manager.configure_instance(
                CreateInstanceRequest(
                    model_key="runtime-secret",
                    base_url="https://server-001.web.dolaio.cn",
                    agent_zip=str(root / "missing.zip"),
                )
            )

            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "configured")
            self.assertTrue(result["restart_required"])
            self.assertEqual(result["agent_names"], ["team", "reviewer"])
            self.assertNotIn("archive_path", result)
            self.assertEqual(result["base_url"], "https://server-001.web.dolaio.cn/")
            self.assertEqual(
                json.loads(config_path.read_text(encoding="utf-8"))["tools"]["agentToAgent"]["allow"],
                ["main", "team", "reviewer"],
            )
            for agent_name in ("team", "reviewer"):
                policy = (root / "data" / agent_name / "AGENTS.md").read_text(encoding="utf-8")
                self.assertIn("`https://server-001.web.dolaio.cn/`", policy)
                self.assertIn("prebuilt", policy)
            self.assertFalse(
                any(call[:3] == ["openclaw", "agents", "add"] for call in runner.calls)
            )
            serialized_result = json.dumps(result, ensure_ascii=False)
            self.assertNotIn("runtime-secret", serialized_result)
            self.assertLess(len(serialized_result.encode("utf-8")), 512 * 1024)
            self.assertTrue(all("elapsed_ms" in step for step in result["steps"]))

    def test_configure_instance_preserves_gateway_token_on_retry_without_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            self._write_host_config(config_path, {
                "agents": {"list": [{"id": "base", "workspace": str(root / "data" / "base")}]},
                "gateway": {"auth": {"mode": "token", "token": "existing-token"}},
            })
            workspace = root / "data" / "base"
            workspace.mkdir(parents=True)
            manager = InstanceManagerV2(FakeRunner(), config_path=str(config_path))

            request = CreateInstanceRequest(
                template_name="unrelated-template",
                model_key="runtime-secret",
                agent_zip=str(root / "missing.zip"),
            )
            first = manager.configure_instance(request)
            second = manager.configure_instance(request)

            self.assertEqual(first["gateway_token"], "existing-token")
            self.assertEqual(second["gateway_token"], "existing-token")
            self.assertTrue(second["gateway_token_preserved"])
            self.assertFalse(any("template." in step["step"] for step in second["steps"]))

    def test_configure_instance_rolls_back_config_when_workspace_policy_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            self._write_host_config(config_path, {
                "agents": {"list": [{"id": "base", "workspace": str(root / "missing-workspace")}]},
            })
            original_config = config_path.read_bytes()
            manager = InstanceManagerV2(FakeRunner(), config_path=str(config_path))

            with self.assertRaises(RuntimeError) as raised:
                manager.configure_instance(CreateInstanceRequest(model_key="runtime-secret"))

            self.assertIn("Workspace not found", str(raised.exception))
            self.assertEqual(config_path.read_bytes(), original_config)

    def _write_archive(self, archive_path: Path, files):
        with zipfile.ZipFile(archive_path, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)


if __name__ == "__main__":
    unittest.main()
