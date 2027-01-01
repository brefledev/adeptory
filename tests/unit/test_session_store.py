"""Tests for atomic session persistence, reload re-verification, and receipt pruning."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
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

    def test_readonly_session_store_never_creates_lock_or_allows_writes(self):
        ro_root = self.root / "ro-data"
        ro_root.mkdir()
        ro_store = SessionStore(ro_root, readonly=True)
        self.assertIsNone(ro_store.read_bytes("missing"))
        self.assertEqual(ro_store.load("missing"), {})
        self.assertEqual(ro_store.list_sessions(), [])
        self.assertFalse((ro_root / "sessions").exists())
        with self.assertRaisesRegex(KitError, "read-only"):
            ro_store.save("s1", {"kit_id": "kit-1", "subject": "S"})
        with self.assertRaisesRegex(KitError, "read-only"):
            ro_store.save_if_matching("s1", None, None, {"kit_id": "kit-1", "subject": "S"})
        with self.assertRaisesRegex(KitError, "read-only"):
            ro_store.delete("s1")
        self.assertFalse((ro_root / "sessions").exists())

    def test_save_if_matching_and_cross_process_lock_semantics(self):
        self.store.save("cas-chat", {"kit_id": "kit-a", "subject": "Subject A"})
        saved, raw, persisted = self.store.save_if_matching(
            "cas-chat", "kit-a", "Subject A",
            {"kit_id": "kit-a", "subject": "Subject A", "receipt": {"ok": True}},
        )
        self.assertTrue(saved)
        self.assertIsNotNone(raw)
        self.assertEqual(persisted["receipt"], {"ok": True})

        # Mismatched expectation refuses overwrite and returns current persisted state
        saved_bad, raw_bad, current = self.store.save_if_matching(
            "cas-chat", "kit-stale", "Stale",
            {"kit_id": "kit-stale", "subject": "Stale", "receipt": {"stale": True}},
        )
        self.assertFalse(saved_bad)
        self.assertEqual(raw_bad, raw)
        self.assertEqual(current["kit_id"], "kit-a")
        self.assertEqual(self.store.load("cas-chat")["kit_id"], "kit-a")

        # Holding the cross-process SQLite lock blocks another SessionStore with bounded timeout
        lock_db = self.root / "sessions" / ".adeptory-session-writer.sqlite"
        self.assertTrue(lock_db.is_file())
        holder = sqlite3.connect(lock_db, timeout=0)
        try:
            holder.execute("BEGIN IMMEDIATE")
            contender = SessionStore(self.root, lock_timeout=0.05)
            with self.assertRaisesRegex(KitError, "another writer holds the session store"):
                contender.save("cas-chat", {"kit_id": "kit-b", "subject": "Subject B"})
            with self.assertRaisesRegex(KitError, "another writer holds the session store"):
                contender.save_if_matching(
                    "cas-chat", "kit-a", "Subject A",
                    {"kit_id": "kit-a", "subject": "Subject A"},
                )
        finally:
            holder.close()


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

    def test_stale_runtime_does_not_overwrite_newer_mount_on_receipt_save(self):
        from unittest.mock import patch

        _ready_kit(self.runtime, kit_id="first-kit")
        other = Kit("other-kit", "Audit other records", "Other collection")
        other.sources = [SourceRecord(
            "guide", "https://example.test/other", "Other guide",
            "2026-11-10", "Other values require explicit review.",
            "Section 1", "host-web",
        )]
        other.claims = [Claim(
            "other-values", "Flag other values for review.", ["guide"], "supported",
            {"reviewer": "synthetic-reviewer", "reason": "Source states explicit review.",
             "passage_checks": [{"source_id": "guide", "passage": other.sources[0].excerpt,
                                 "reason": "Direct requirement."}]},
        )]
        other.workflow = [WorkflowStep(
            "other-step", "Audit other values", "Ensure accuracy",
            ["Audit log"], ["Ask when locked"], "first", "Review before write",
            ["other-values"], ["other", "audit"],
        )]
        other.capabilities = [ToolCapability(
            "reader", "available", "Read records", ["record"], ["report"],
            ["read"], [], "Compare output",
        )]
        self.runtime.builder.propose(other.to_dict())
        complete_synthetic_construction(self.runtime.builder, other.id)

        old = Runtime(self.root)
        new = Runtime(self.root)
        ctx = _local_context("shared-chat")

        # 1. old mounts first-kit, then new mounts other-kit on the same session
        self.assertIn("Activated", old.command("activate first-kit", **ctx))
        self.assertIn("Activated", new.command("activate other-kit", **ctx))

        # old running pre_llm_call must sync to other-kit instead of overwriting disk with first-kit
        result = old.pre_llm_call(session_id="shared-chat", user_message="audit other values")
        self.assertIn("other-step", result["context"])
        persisted = SessionStore(self.root).load("shared-chat")
        self.assertEqual(persisted["kit_id"], "other-kit")
        self.assertEqual(persisted["subject"], "Other collection")

        # 2. Simulate mid-flight race: new mounts other-kit after old selects context for first-kit
        #    but before old writes its receipt and saves session state.
        self.assertIn("Activated", old.command("activate first-kit", **ctx))
        import adapter_hermes.runtime as runtime_mod
        orig_select = runtime_mod.select_context

        def race_select(*args, **kwargs):
            selected = orig_select(*args, **kwargs)
            new.command("activate other-kit", **ctx)
            return selected

        receipt_dir = self.root / "receipts"
        before_receipts = list(receipt_dir.rglob("*.json")) if receipt_dir.exists() else []
        with patch.object(runtime_mod, "select_context", side_effect=race_select):
            old.pre_llm_call(session_id="shared-chat", user_message="inspect missing values")

        persisted_after = SessionStore(self.root).load("shared-chat")
        self.assertEqual(persisted_after["kit_id"], "other-kit")
        self.assertEqual(persisted_after["subject"], "Other collection")
        self.assertNotIn("receipt", persisted_after)
        self.assertEqual(old.sessions["shared-chat"]["kit_id"], "other-kit")
        after_receipts = list(receipt_dir.rglob("*.json")) if receipt_dir.exists() else []
        self.assertEqual(len(after_receipts), len(before_receipts))

    def test_cross_process_receipt_race_never_overwrites_newer_runtime_mount(self):
        from unittest.mock import patch

        _ready_kit(self.runtime, kit_id="first-kit")
        other = Kit("other-kit", "Audit other records", "Other collection")
        other.sources = [SourceRecord(
            "guide", "https://example.test/other", "Other guide",
            "2026-11-10", "Other values require explicit review.",
            "Section 1", "host-web",
        )]
        other.claims = [Claim(
            "other-values", "Flag other values for review.", ["guide"], "supported",
            {"reviewer": "synthetic-reviewer", "reason": "Source states explicit review.",
             "passage_checks": [{"source_id": "guide", "passage": other.sources[0].excerpt,
                                 "reason": "Direct requirement."}]},
        )]
        other.workflow = [WorkflowStep(
            "other-step", "Audit other values", "Ensure accuracy",
            ["Audit log"], ["Ask when locked"], "first", "Review before write",
            ["other-values"], ["other", "audit"],
        )]
        other.capabilities = [ToolCapability(
            "reader", "available", "Read records", ["record"], ["report"],
            ["read"], [], "Compare output",
        )]
        self.runtime.builder.propose(other.to_dict())
        complete_synthetic_construction(self.runtime.builder, other.id)

        old = Runtime(self.root)
        ctx = _local_context("proc-race-chat")
        self.assertIn("Activated", old.command("activate first-kit", **ctx))

        repo_root = str(Path(__file__).resolve().parents[2])
        child_code = (
            "import sys; from types import SimpleNamespace; "
            "from adapter_hermes.runtime import Runtime; "
            "rt = Runtime(sys.argv[1]); "
            "src = SimpleNamespace(platform=SimpleNamespace(value='local'), chat_type='dm', "
            "chat_id='proc-race-chat', user_id='operator', is_bot=False, profile=None); "
            "out = rt.command('activate other-kit', session_id='proc-race-chat', "
            "session_key='local:dm:proc-race-chat', platform='local', source=src); "
            "assert 'Activated' in out, out"
        )
        orig_receipt = old._receipt

        def race_during_receipt(session_id, receipt):
            path = orig_receipt(session_id, receipt)
            proc = subprocess.run(
                [sys.executable, "-c", child_code, str(self.root)],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            return path

        receipt_dir = self.root / "receipts"
        before_receipts = list(receipt_dir.rglob("*.json")) if receipt_dir.exists() else []
        with patch.object(old, "_receipt", side_effect=race_during_receipt):
            old.pre_llm_call(session_id="proc-race-chat", user_message="inspect missing values")

        persisted_after = SessionStore(self.root).load("proc-race-chat")
        self.assertEqual(persisted_after["kit_id"], "other-kit")
        self.assertEqual(persisted_after["subject"], "Other collection")
        self.assertNotIn("receipt", persisted_after)
        self.assertEqual(old.sessions["proc-race-chat"]["kit_id"], "other-kit")
        after_receipts = list(receipt_dir.rglob("*.json")) if receipt_dir.exists() else []
        self.assertEqual(len(after_receipts), len(before_receipts))

    def test_cross_process_receipt_race_never_overwrites_newer_cli_activate_mount(self):
        from unittest.mock import patch

        _ready_kit(self.runtime, kit_id="first-kit")
        other = Kit("other-kit", "Audit other records", "Other collection")
        other.sources = [SourceRecord(
            "guide", "https://example.test/other", "Other guide",
            "2026-11-10", "Other values require explicit review.",
            "Section 1", "host-web",
        )]
        other.claims = [Claim(
            "other-values", "Flag other values for review.", ["guide"], "supported",
            {"reviewer": "synthetic-reviewer", "reason": "Source states explicit review.",
             "passage_checks": [{"source_id": "guide", "passage": other.sources[0].excerpt,
                                 "reason": "Direct requirement."}]},
        )]
        other.workflow = [WorkflowStep(
            "other-step", "Audit other values", "Ensure accuracy",
            ["Audit log"], ["Ask when locked"], "first", "Review before write",
            ["other-values"], ["other", "audit"],
        )]
        other.capabilities = [ToolCapability(
            "reader", "available", "Read records", ["record"], ["report"],
            ["read"], [], "Compare output",
        )]
        self.runtime.builder.propose(other.to_dict())
        complete_synthetic_construction(self.runtime.builder, other.id)

        old = Runtime(self.root)
        ctx = _local_context("cli-race-chat")
        self.assertIn("Activated", old.command("activate first-kit", **ctx))

        repo_root = str(Path(__file__).resolve().parents[2])
        orig_receipt = old._receipt

        def race_cli_activate_during_receipt(session_id, receipt):
            path = orig_receipt(session_id, receipt)
            proc = subprocess.run(
                [
                    sys.executable, "-m", "core.cli", "activate", "other-kit",
                    "--root", str(self.root), "--session", "cli-race-chat",
                ],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            return path

        receipt_dir = self.root / "receipts"
        before_receipts = list(receipt_dir.rglob("*.json")) if receipt_dir.exists() else []
        with patch.object(old, "_receipt", side_effect=race_cli_activate_during_receipt):
            old.pre_llm_call(session_id="cli-race-chat", user_message="inspect missing values")

        persisted_after = SessionStore(self.root).load("cli-race-chat")
        self.assertEqual(persisted_after["kit_id"], "other-kit")
        self.assertEqual(persisted_after["subject"], "Other collection")
        self.assertNotIn("receipt", persisted_after)
        self.assertEqual(old.sessions["cli-race-chat"]["kit_id"], "other-kit")
        after_receipts = list(receipt_dir.rglob("*.json")) if receipt_dir.exists() else []
        self.assertEqual(len(after_receipts), len(before_receipts))


if __name__ == "__main__":
    unittest.main()
