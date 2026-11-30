import unittest
from unittest.mock import patch

from agent_manage.adapters.openclaw.version import (
    FAMILIES, RUNTIME_BOUNDARIES, RuntimeBoundary, implementation, resolve_compatibility,
)
from agent_manage.adapters.versions import select_family


class OpenClawVersionTests(unittest.TestCase):
    def test_compatibility_is_per_capability_and_fail_closed(self):
        for capability in ("runtime", "history", "codex_auth"):
            for version in ("2026.7.1", "2026.7.1-2"):
                self.assertEqual(implementation(version, capability), "v2026_7")
            for version in ("2026.7.0", "2026.7.1-beta.1", "unknown"):
                self.assertIsNone(implementation(version, capability))
            self.assertEqual(implementation("2026.8.1", capability),
                             "v2026_11" if capability == "runtime" else None)
        self.assertEqual(implementation("2026.7.1", "host_reload"), "v2026_7")
        self.assertIsNone(implementation("2026.7.1-2", "host_reload"))

    def test_ambiguous_rules_never_choose_by_order(self):
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            select_family((*FAMILIES, FAMILIES[0]), "2026.7.1", "history")
        with patch("agent_manage.adapters.openclaw.version.FAMILIES", (*FAMILIES, FAMILIES[0])):
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                resolve_compatibility("2026.7.1")
        with patch("agent_manage.adapters.openclaw.version.RUNTIME_BOUNDARIES",
                   (*RUNTIME_BOUNDARIES, RuntimeBoundary("duplicate", RUNTIME_BOUNDARIES[0].since))):
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                resolve_compatibility("2026.7.1")

    def test_single_lookup_reports_folder_capabilities_and_test_coverage(self):
        cases = (
            ("2026.7.1", "v2026_7", {"runtime", "history", "codex_auth", "host_reload", "native_inline_files"}, True),
            ("2026.7.1-1", "v2026_7", {"runtime", "history", "codex_auth", "native_inline_files"}, False),
            ("2026.7.1-2", "v2026_7", {"runtime", "history", "codex_auth", "native_inline_files"}, True),
            ("2026.7.35", "v2026_7", {"runtime", "history", "codex_auth", "revision_pin"}, True),
            ("2026.11.11", "v2026_11", {"runtime", "config", "revision_pin", "history_rpc", "history_rpc_bytes",
                                      "history_rpc_segment_lookup"}, True),
        )
        for version, folder, capabilities, tested in cases:
            with self.subTest(version=version):
                match = resolve_compatibility(version)
                self.assertEqual(match.adapter_folder, folder)
                self.assertEqual(dict(match.implementations), dict.fromkeys(capabilities, folder))
                self.assertEqual(match.native_chat_tested, tested)

    def test_unrecognized_versions_do_not_fall_back(self):
        for version in ("2026.8.1-beta.2", "2026.11.11-beta.1", "2026.7.0",
                        "2026.13.1", "2027.02.1", "v2026.11.11", "unknown"):
            with self.subTest(version=version):
                match = resolve_compatibility(version)
                self.assertIsNone(match.adapter_folder)
                self.assertFalse(match.implementations)
                self.assertFalse(match.native_chat_tested)

    def test_unknown_stable_versions_use_previous_boundary(self):
        for version, expected in (
            ("2026.7.36", "v2026_7"), ("2026.7.99-2", "v2026_7"),
            ("2026.8.1", "v2026_11"), ("2026.8.36", "v2026_11"),
            ("2026.9.38", "v2026_11"), ("2026.10.35", "v2026_11"),
            ("2026.11.12", "v2026_11"), ("2027.1.1-2", "v2026_11"),
        ):
            with self.subTest(version=version):
                result = resolve_compatibility(version)
                self.assertEqual(result.adapter_folder, expected)
                self.assertEqual(result.native_chat_tested, version == "2026.8.1")
                self.assertNotIn("host_reload", result.implementations)
                self.assertEqual(result.implementations["revision_pin"], expected)
                if expected == "v2026_11":
                    self.assertNotIn("history", result.implementations)
                    self.assertNotIn("codex_auth", result.implementations)

    def test_new_boundary_does_not_inherit_previous_family_capabilities(self):
        future = RuntimeBoundary("v2027_2", (2027, 2, 1))
        with patch("agent_manage.adapters.openclaw.version.RUNTIME_BOUNDARIES", (future, *RUNTIME_BOUNDARIES)):
            self.assertEqual(implementation("2027.1.99", "runtime"), "v2026_11")
            for version in ("2027.2.1", "2027.2.1-2", "2027.3.7"):
                self.assertEqual(dict(resolve_compatibility(version).implementations), {"runtime": "v2027_2"})

    def test_intermediate_releases_inherit_only_applicable_capabilities(self):
        for version in ("2026.8.33", "2026.9.1", "2026.9.2", "2026.9.7", "2026.10.4",
                        "2026.10.5", "2026.11.10"):
            with self.subTest(version=version):
                self.assertEqual(resolve_compatibility(version).adapter_folder, "v2026_11")
                self.assertIsNone(implementation(version, "history"))
                self.assertIsNone(implementation(version, "codex_auth"))
        self.assertIsNone(implementation("2026.7.1-2", "revision_pin"))
        self.assertEqual(implementation("2026.7.33", "revision_pin"), "v2026_7")
        self.assertIsNone(implementation("2026.8.35", "history_rpc_bytes"))
        self.assertIsNone(implementation("2026.9.1", "history_rpc_bytes"))
        self.assertEqual(implementation("2026.9.2", "history_rpc_bytes"), "v2026_11")
        self.assertIsNone(implementation("2026.10.4", "history_rpc_segment_lookup"))
        self.assertEqual(implementation("2026.10.5", "history_rpc_segment_lookup"), "v2026_11")
