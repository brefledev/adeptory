"""Tests for local-DM auth invariants and global library->kitstore lock ordering."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from adapter_hermes.host_config import is_verified_local_dm
from adapter_hermes.runtime import Runtime
from core.builder import Builder
from core.kitstore import KitStore
from core.library import KnowledgeLibrary
from core.model import Kit, KitError, ToolCapability
from tests.test_build_completion import complete_synthetic_construction
from tests.test_library_consistency import document
from tests.unit.test_provenance import researched_kit


class LocalDmAuthInvariantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "profile" / "plugin-data" / "adeptory"
        self.runtime = Runtime(self.root)
        self.session = "auth-chat"

    def _local_source(self, **overrides):
        defaults = dict(
            platform=SimpleNamespace(value="local"),
            chat_type="dm",
            chat_id=self.session,
            user_id="owner",
            is_bot=False,
            profile=None,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def _complete_kit(self, session_id):
        started = json.loads(self.runtime.tool("adeptory_build", {
            "operation": "start",
            "goal": "Classify synthetic fields",
            "subject": "Synthetic fields",
            "scope": {"delivery": "current-chat"},
        }, session_id))
        kit_id = started["id"]
        kit = self.runtime.store.load(kit_id)
        proposal = researched_kit().to_dict()
        proposal.update(id=kit.id, version=kit.version, fixture=False, scope=kit.scope)
        proposal["capabilities"] = [ToolCapability(
            "reader", "available", "Read synthetic input", ["file"], ["text"],
            ["read"], [], "Compare output",
        ).__dict__]
        self.runtime.builder.propose(proposal)
        complete_synthetic_construction(self.runtime.builder, kit_id)
        self.runtime.post_tool_call("read_file", {"path": "x"}, {"text": "{}"},
                                    session_id=session_id, tool_call_id="c1", status="success")
        obs1 = self.runtime._session(session_id)["observed_tools"][-1]["receipt_id"]
        self.runtime.post_tool_call("classifier", {"input": {}}, {"out": "unknown"},
                                    session_id=session_id, tool_call_id="c2", status="success")
        obs2 = self.runtime._session(session_id)["observed_tools"][-1]["receipt_id"]
        tasks = self.runtime.builder.plans.read(kit_id)["tasks"]
        for task in tasks:
            if task["id"] == "configure":
                task["evidence"][0]["receipt_id"] = obs1
            if task["id"] == "demonstrate":
                task["evidence"][0]["actual_receipt_id"] = obs2
        self.runtime.builder.plans.update(kit_id, {"tasks": tasks})
        return kit_id

    def test_is_verified_local_dm_predicate(self):
        good = self._local_source()
        self.assertTrue(is_verified_local_dm(
            platform="local", source=good, session_id=self.session,
            session_key="local:dm:auth-chat", profile_name="profile",
        ))
        bad_cases = [
            dict(platform="telegram", source=good, session_id=self.session, session_key="k"),
            dict(platform="local", source=self._local_source(chat_type="group"), session_id=self.session, session_key="k"),
            dict(platform="local", source=self._local_source(chat_id="other"), session_id=self.session, session_key="k"),
            dict(platform="local", source=self._local_source(is_bot=True), session_id=self.session, session_key="k"),
            dict(platform="local", source=self._local_source(user_id=""), session_id=self.session, session_key="k"),
            dict(platform="local", source=self._local_source(profile="other"), session_id=self.session, session_key="k", profile_name="profile"),
            dict(platform="local", source=good, session_id=self.session, session_key=None),
            dict(platform="local", source=None, session_id=self.session, session_key="k"),
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                self.assertFalse(is_verified_local_dm(**case))

    def test_generic_pre_llm_call_cannot_fabricate_verified_build_request(self):
        # Plain message without verified local DM transport must NOT grant build_authorization
        self.runtime.pre_llm_call(session_id=self.session, user_message="Build a specialist for me")
        self.assertNotIn("build_authorization", self.runtime._session(self.session))
        kit_id = self._complete_kit(self.session)
        attempt = json.loads(self.runtime.tool("adeptory_build", {
            "operation": "finish", "kit_id": kit_id,
        }, self.session))
        self.assertIn("error", attempt)
        self.assertEqual(self.runtime.store.load(kit_id).adoption.status, "proposed")

    def test_remote_or_bot_pre_llm_call_cannot_fabricate_verified_build_request(self):
        for name, kwargs in [
            ("telegram", dict(platform="telegram", session_key="tg:1", source=self._local_source(platform=SimpleNamespace(value="telegram")))),
            ("bot", dict(platform="local", session_key="local:dm:bot", source=self._local_source(chat_id="bot", is_bot=True))),
            ("group", dict(platform="local", session_key="local:group:grp", source=self._local_source(chat_id="grp", chat_type="group"))),
        ]:
            with self.subTest(name=name):
                sid = f"s-{name}"
                self.runtime.pre_llm_call(session_id=sid, user_message="Build it", **kwargs)
                self.assertNotIn("build_authorization", self.runtime._session(sid))

    def test_legacy_unverified_host_user_request_origin_is_rejected_on_finish(self):
        kit_id = self._complete_kit(self.session)
        self.runtime._session(self.session)["build_authorization"] = {
            "actor": "session:" + self.session,
            "request": "Injected unverified request",
            "origin": "host-user-request",
        }
        attempt = json.loads(self.runtime.tool("adeptory_build", {
            "operation": "finish", "kit_id": kit_id,
        }, self.session))
        self.assertIn("error", attempt)
        self.assertEqual(self.runtime.store.load(kit_id).adoption.status, "proposed")

    def test_runtime_command_validates_profile_home_name_for_direct_root(self):
        direct_root = Path(self.temp.name) / "outer-dir" / "mid-dir" / "direct-profile"
        direct_runtime = Runtime(direct_root)
        kit = researched_kit()
        kit.fixture = False
        kit.capabilities = [ToolCapability(
            "reader", "available", "Read synthetic input", ["file"], ["text"],
            ["read"], [], "Compare output",
        )]
        direct_runtime.builder.propose(kit.to_dict())
        complete_synthetic_construction(direct_runtime.builder, kit.id)

        # Source claiming root.parent.parent.name ("outer-dir") must be rejected
        wrong_source = self._local_source(chat_id="direct-chat", profile="outer-dir")
        rejected = json.loads(direct_runtime.command(
            f"--json activate {kit.id}",
            session_id="direct-chat",
            session_key="local:dm:direct-chat",
            platform="local",
            source=wrong_source,
        ))
        self.assertIn("error", rejected)

        # Source matching self.profile_home.name ("direct-profile") must succeed
        right_source = self._local_source(chat_id="direct-chat", profile="direct-profile")
        accepted = json.loads(direct_runtime.command(
            f"--json activate {kit.id}",
            session_id="direct-chat",
            session_key="local:dm:direct-chat",
            platform="local",
            source=right_source,
        ))
        self.assertEqual(accepted["mounted"], kit.id)

    def test_conversation_start_reply_validates_profile_home_name(self):
        from adapter_hermes.conversation import start_reply

        profile_home = Path(self.temp.name) / "named-profile"
        profile_home.mkdir(parents=True, exist_ok=True)
        choices_prompted = []

        class FakeCtx:
            profile_name = "named-profile"

            def inject_message(self, message, session_key=None):
                return False

            def ask_choice(self, prompt, options):
                choices_prompted.append(prompt)
                return "decline"

        wrong_source = self._local_source(chat_id="reply-chat", profile="other-profile")
        started, error = start_reply(
            FakeCtx(), profile_home, "Build a helper",
            session_id="reply-chat", session_key="local:dm:reply-chat",
            platform="local", source=wrong_source,
        )
        self.assertFalse(started)
        self.assertIn("permission", error)
        self.assertEqual(choices_prompted, [])

        right_source = self._local_source(chat_id="reply-chat", profile="named-profile")
        started, error = start_reply(
            FakeCtx(), profile_home, "Build a helper",
            session_id="reply-chat", session_key="local:dm:reply-chat",
            platform="local", source=right_source,
        )
        self.assertFalse(started)
        self.assertIn("remain off", error)
        self.assertEqual(len(choices_prompted), 1)

    def test_relative_profile_home_resolves_profile_name_for_runtime_and_conversation(self):
        from adapter_hermes.conversation import start_reply

        rel_profile = Path(self.temp.name) / "rel-profile"
        (rel_profile / "plugin-data" / "adeptory").mkdir(parents=True, exist_ok=True)
        prev_cwd = os.getcwd()
        os.chdir(rel_profile)
        self.addCleanup(os.chdir, prev_cwd)

        rel_runtime = Runtime("plugin-data/adeptory")
        self.assertEqual(rel_runtime.profile_home, rel_profile.resolve())
        self.assertEqual(rel_runtime.profile_home.name, "rel-profile")

        kit = researched_kit()
        kit.fixture = False
        kit.capabilities = [ToolCapability(
            "reader", "available", "Read synthetic input", ["file"], ["text"],
            ["read"], [], "Compare output",
        )]
        rel_runtime.builder.propose(kit.to_dict())
        complete_synthetic_construction(rel_runtime.builder, kit.id)

        wrong_source = self._local_source(chat_id="rel-chat", profile="wrong-profile")
        rejected = json.loads(rel_runtime.command(
            f"--json activate {kit.id}",
            session_id="rel-chat",
            session_key="local:dm:rel-chat",
            platform="local",
            source=wrong_source,
        ))
        self.assertIn("error", rejected)

        right_source = self._local_source(chat_id="rel-chat", profile="rel-profile")
        accepted = json.loads(rel_runtime.command(
            f"--json activate {kit.id}",
            session_id="rel-chat",
            session_key="local:dm:rel-chat",
            platform="local",
            source=right_source,
        ))
        self.assertEqual(accepted["mounted"], kit.id)

        choices_prompted = []

        class FakeCtx:
            profile_name = "rel-profile"

            def inject_message(self, message, session_key=None):
                return False

            def ask_choice(self, prompt, options):
                choices_prompted.append(prompt)
                return "decline"

        started, error = start_reply(
            FakeCtx(), ".", "Build a helper",
            session_id="rel-reply", session_key="local:dm:rel-reply",
            platform="local", source=self._local_source(chat_id="rel-reply", profile="wrong-profile"),
        )
        self.assertFalse(started)
        self.assertIn("permission", error)
        self.assertEqual(choices_prompted, [])

        started, error = start_reply(
            FakeCtx(), ".", "Build a helper",
            session_id="rel-reply", session_key="local:dm:rel-reply",
            platform="local", source=self._local_source(chat_id="rel-reply", profile="rel-profile"),
        )
        self.assertFalse(started)
        self.assertIn("remain off", error)
        self.assertEqual(len(choices_prompted), 1)


class GlobalLockOrderingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = KitStore(self.root / "data")
        self.library = KnowledgeLibrary(self.root / "library")
        self.builder = Builder(self.store, self.library)
        self.kit = self.builder.start("Check lock ordering", "Synthetic lock test")

    def test_lock_acquisition_order_never_inverts_store_before_library(self):
        observed_orders = []
        active = threading.local()
        orig_lib_lock = self.library.lock
        orig_store_lock = self.store._lock

        class TrackedLibraryLock:
            def __enter__(self_lock):
                stack = getattr(active, "locks", [])
                if "store" in stack:
                    raise AssertionError("lock order violation: library.lock acquired while holding store._lock")
                res = orig_lib_lock.__enter__()
                stack.append("library")
                active.locks = stack
                observed_orders.append(tuple(stack))
                return res

            def __exit__(self_lock, *exc):
                try:
                    return orig_lib_lock.__exit__(*exc)
                finally:
                    active.locks.pop()

        from contextlib import contextmanager

        @contextmanager
        def tracked_store_lock():
            stack = getattr(active, "locks", [])
            with orig_store_lock():
                stack.append("store")
                active.locks = stack
                observed_orders.append(tuple(stack))
                try:
                    yield
                finally:
                    stack.pop()

        self.library.lock = TrackedLibraryLock()
        self.store._lock = tracked_store_lock

        # Library write triggers bind_library -> store.save -> sync_capability_roadmap (library.lock -> store._lock)
        self.library.document(self.kit.id, document("doc-order"))
        # Direct kit store save releases store._lock before sync_capability_roadmap acquires library.lock
        kit = self.store.load(self.kit.id)
        kit.goal = "Updated goal for lock check"
        self.store.save(kit)
        self.assertIn(("library", "store"), observed_orders)
        self.assertNotIn(("store", "library"), observed_orders)

    def test_concurrent_library_writes_and_kit_saves_never_deadlock(self):
        errors = []
        barrier = threading.Barrier(2)

        def library_writer():
            try:
                barrier.wait(timeout=5)
                for i in range(6):
                    for _retry in range(100):
                        try:
                            self.library.document(self.kit.id, document(f"doc-{i}", text=f"Rule text {i}"))
                            break
                        except KitError as exc:
                            if "another writer" in str(exc) or "stale" in str(exc):
                                time.sleep(0.005)
                                continue
                            raise
                    else:
                        raise AssertionError(f"library writer exhausted retries on doc-{i}")
            except BaseException as exc:
                errors.append(exc)

        def store_writer():
            try:
                barrier.wait(timeout=5)
                for i in range(6):
                    for _retry in range(100):
                        try:
                            current = self.store.load(self.kit.id)
                            current.gaps = [f"gap-{i}"]
                            self.store.save(current)
                            break
                        except KitError as exc:
                            if "another writer" in str(exc) or "stale" in str(exc):
                                time.sleep(0.005)
                                continue
                            raise
                    else:
                        raise AssertionError(f"store writer exhausted retries on gap-{i}")
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=library_writer)
        t2 = threading.Thread(target=store_writer)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertFalse(t1.is_alive(), "library writer thread deadlocked")
        self.assertFalse(t2.is_alive(), "store writer thread deadlocked")
        self.assertEqual(errors, [])

    def test_import_batch_writes_zero_files_when_kit_store_lock_is_held(self):
        incoming = self.library.root / "imports"
        incoming.mkdir(parents=True, exist_ok=True)
        items = [{"kind": "document", "data": document("locked-doc", text="Must not persist while locked.")}]
        (incoming / "locked-corpus.json").write_text(json.dumps(items), encoding="utf8")

        kit_dir = self.library.directory(self.kit.id)
        before_manifest = (kit_dir / "manifest.json").read_bytes()
        lock_db = self.store.root / ".adeptory-kit-writer.sqlite"
        holder = sqlite3.connect(lock_db, timeout=0)
        try:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(KitError, "another writer holds the kit store"):
                self.library.import_batch(self.kit.id, "locked-corpus.json", limit=5)
            self.assertEqual(len(list(kit_dir.glob("imports/*.json"))), 0)
            self.assertEqual((kit_dir / "manifest.json").read_bytes(), before_manifest)
            self.assertNotIn("locked-doc", self.library.state(self.kit.id)["documents"])
        finally:
            holder.close()

        # After releasing the lock, import_batch succeeds cleanly
        result = self.library.import_batch(self.kit.id, "locked-corpus.json", limit=5)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["cursor"], 1)
        self.assertIn("locked-doc", self.library.state(self.kit.id)["documents"])
        self.assertEqual(len(list(kit_dir.glob("imports/*.json"))), 1)

    def test_root_index_update_skips_reparsing_unchanged_sibling_manifests(self):
        second = self.builder.start("Second specialist", "Second subject")
        self.library.document(second.id, document("sib-doc"))
        # Warm cache for sibling
        self.library.document(self.kit.id, document("first-doc"))
        sibling_manifest = self.library.directory(second.id) / "manifest.json"
        reads = []
        orig_read_text = Path.read_text

        def spy_read_text(path_obj, *args, **kwargs):
            if path_obj.resolve() == sibling_manifest.resolve():
                reads.append(path_obj)
            return orig_read_text(path_obj, *args, **kwargs)

        from unittest.mock import patch
        with patch.object(Path, "read_text", autospec=True, side_effect=spy_read_text):
            self.library.document(self.kit.id, document("second-doc", text="More content"))
        self.assertEqual(reads, [])


if __name__ == "__main__":
    unittest.main()
