"""Tests for atomic session persistence, reload re-verification, and receipt pruning."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from adapter_hermes.runtime import Runtime
from core.model import Claim, Kit, KitError, SourceRecord, ToolCapability, WorkflowStep
from core.session_store import SessionStore
from tests.test_build_completion import complete_synthetic_construction


def _local_context(session_id="chat", user_id="operator"):
    source = SimpleNamespace(
        platform=SimpleNamespace(value="local"),
        chat_type="dm",
        chat_id=session_id,
        user_id=user_id,
        is_bot=False,
        profile=None,
    )
    return dict(session_id=session_id, session_key="local:dm:" + session_id,
                platform="local", source=source)


def _ready_kit(runtime, kit_id="persist-kit", pending_choices=None):
    kit = Kit(kit_id, "Inspect synthetic records", "Synthetic collection")
    kit.sources = [SourceRecord(
        "guide", "https://example.test/guide", "Collection guide",
        "2026-11-10", "Missing values require explicit review.",
        "Section 1", "host-web",
    )]
    kit.claims = [Claim(
        "missing-values", "Flag missing values for review.", ["guide"], "supported",
        {"reviewer": "synthetic-reviewer", "reason": "Source states explicit review.",
         "passage_checks": [{"source_id": "guide", "passage": kit.sources[0].excerpt,
                             "reason": "Direct requirement."}]},
    )]
    kit.workflow = [WorkflowStep(
        "inspect-step", "Inspect missing values", "Ensure completeness",
        ["Inspection log"], ["Ask when locked"], "first", "Review before write",
        ["missing-values"], ["missing", "inspect"],
    )]
    kit.capabilities = [ToolCapability(
        "reader", "available", "Read records", ["record"], ["report"],
        ["read"], [], "Compare output",
    )]
    if pending_choices:
        kit.pending_choices = list(pending_choices)
    runtime.builder.propose(kit.to_dict())
    complete_synthetic_construction(runtime.builder, kit.id)
    return runtime.store.load(kit.id)


class SessionStoreUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = SessionStore(self.root)

    def test_round_trip_filters_non_persisted_fields_and_lists_sessions(self):
        saved = self.store.save("session-alpha", {
            "kit_id": "kit-1",
            "subject": "Alpha subject",
            "reviewed": ["kit-1", 2],
            "decisions": {"threshold": 5},
            "receipt": {"reason": "matched"},
            "ephemeral": "ignored",
        })
        self.assertNotIn("ephemeral", saved)
        loaded = self.store.load("session-alpha")
        self.assertEqual(loaded, saved)
        listed = self.store.list_sessions()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["session_id"], "session-alpha")
        self.assertEqual(listed[0]["kit_id"], "kit-1")

    def test_empty_save_deletes_session_file_and_delete_returns_status(self):
        self.store.save("session-beta", {"kit_id": "kit-1", "subject": "Beta"})
        self.assertTrue(self.store.load("session-beta"))
        self.store.save("session-beta", {"ephemeral_only": True})
        self.assertEqual(self.store.load("session-beta"), {})
        self.assertFalse(self.store.delete("session-beta"))

    def test_corrupt_session_and_symlink_redirects_fail_loudly(self):
        self.store.save("session-gamma", {"kit_id": "kit-1", "subject": "Gamma"})
        path = next((self.root / "sessions").glob("*.json"))
        path.write_text("{corrupt", encoding="utf-8")
        with self.assertRaisesRegex(KitError, "cannot load session"):
            self.store.load("session-gamma")

        outside = self.root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        path.unlink()
        try:
            path.symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaisesRegex(KitError, "redirect"):
            self.store.load("session-gamma")

    def test_traversal_session_id_is_hashed_inside_sessions_directory(self):
        self.store.save("../../escape", {"kit_id": "kit-1", "subject": "Safe"})
        files = list((self.root / "sessions").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].resolve().is_relative_to((self.root / "sessions").resolve()))
        self.assertEqual(self.store.load("../../escape")["kit_id"], "kit-1")


class RuntimeSessionPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = Runtime(self.root)

    def test_reviewed_choices_mount_and_receipt_survive_runtime_restart(self):
        _ready_kit(self.runtime, pending_choices=["Retention days"])
        ctx = _local_context("persisted-chat")
        self.runtime.command("review persist-kit", **ctx)
        self.runtime.command("choose persist-kit 1 30", **ctx)

        mid_restart = Runtime(self.root)
        self.assertEqual(mid_restart._session("persisted-chat")["decisions"], {"Retention days": 30})
        self.assertIn("Activated", mid_restart.command("activate persist-kit", **ctx))
        result = mid_restart.pre_llm_call(session_id="persisted-chat", user_message="inspect missing values")
        self.assertIn("inspect-step", result["context"])

        restarted = Runtime(self.root)
        self.assertEqual(restarted._session("persisted-chat")["kit_id"], "persist-kit")
        self.assertEqual(restarted.sessions["persisted-chat"]["subject"], "Synthetic collection")
        why = json.loads(restarted.command("--json why", **ctx))
        self.assertEqual(why["kit_id"], "persist-kit")
        self.assertEqual(why["selected"][0]["id"], "inspect-step")
        self.assertIn("inspect-step", restarted.pre_llm_call(
            session_id="persisted-chat", user_message="inspect missing")["context"])

    def test_reloaded_mount_re_verifies_adoption_and_library_fingerprint(self):
        _ready_kit(self.runtime)
        ctx = _local_context("verify-chat")
        self.runtime.command("activate persist-kit", **ctx)

        # Case 1: kit content modified -> adoption reopened -> reloaded runtime must reject mount
        kit = self.runtime.store.load("persist-kit")
        kit.goal = "Changed mission requiring fresh approval"
        self.runtime.store.save(kit)
        restarted = Runtime(self.root)
        self.assertIn("renewed adoption", restarted.pre_llm_call(
            session_id="verify-chat", user_message="inspect missing")["context"])
        blocked = restarted.pre_tool_call("read_file", {"path": "file.txt"}, session_id="verify-chat")
        self.assertEqual(blocked["action"], "block")
        self.assertIn("renewed adoption", blocked["message"])

        # Re-adopt and mutate library manifest on disk without re-adopting
        restarted.command("activate persist-kit", **ctx)
        manifest = restarted.library.directory("persist-kit") / "manifest.json"
        raw = manifest.read_bytes()
        manifest.write_bytes(raw.replace(b"Classify a synthetic missing field", b"Altered procedure title"))
        restarted_again = Runtime(self.root)
        blocked_lib = restarted_again.pre_tool_call("read_file", {"path": "file.txt"}, session_id="verify-chat")
        self.assertEqual(blocked_lib["action"], "block")
        self.assertIn("library changed", blocked_lib["message"])
        self.assertIn("needs your review", restarted_again.command("", **ctx))

    def test_per_turn_receipts_prune_to_bounded_recent_window(self):
        _ready_kit(self.runtime)
        ctx = _local_context("receipt-chat")
        self.runtime.command("activate persist-kit", **ctx)
        self.runtime.max_receipts_per_session = 5
        for index in range(12):
            self.runtime.pre_llm_call(session_id="receipt-chat", user_message=f"inspect missing record {index}")
        receipt_dirs = list((self.root / "receipts").iterdir())
        self.assertEqual(len(receipt_dirs), 1)
        files = sorted(receipt_dirs[0].glob("*.json"))
        self.assertEqual(len(files), 5)


if __name__ == "__main__":
    unittest.main()
