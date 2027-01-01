import copy
from contextlib import redirect_stdout
import io
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.kitstore import KitStore, kit_from_dict, validate_kit
from core.model import Kit, KitError, AdoptionRecord
from tests.unit.test_provenance import researched_kit


def exit_while_locked(root, ready, release):
    with KitStore(root)._lock():
        ready.set()
        if release.wait(15):
            os._exit(19)


class KitStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = KitStore(self.root / "data")
        self.kit = self.store.save(Kit("example", "Research a bounded task", "example.org"))

    def test_round_trip_and_listing(self):
        self.assertEqual(self.store.load("example"), self.kit)
        self.assertEqual([kit.id for kit in self.store.list()], ["example"])

    def test_repeated_loads_share_validation_and_keep_mutable_records_independent(self):
        kit = self.store.save(researched_kit())
        with patch('core.kitstore.validate_kit', wraps=validate_kit) as validate:
            for _ in range(3):
                loaded = self.store.load(kit.id)
                self.assertEqual(loaded, kit)
                loaded.claims[0].review['passage_checks'].clear()
                loaded.adoption.choices['test'] = True
            self.assertEqual(validate.call_count, 1)

    def test_repeated_load_revalidates_replaced_file_with_same_size_and_timestamp(self):
        path = self.store._kit_path(self.kit.id)
        self.store.load(self.kit.id)
        before = path.stat()
        raw = path.read_bytes().replace(b'"schema_version": 1', b'"schema_version": 9')
        path.write_bytes(raw)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        for _ in range(2):
            with self.assertRaisesRegex(KitError, "schema_version"):
                self.store.load(self.kit.id)

    def test_concurrent_loads_share_cache_safely_and_isolate_mutations(self):
        kit = self.store.save(researched_kit())
        errors = []
        barrier = threading.Barrier(8)

        def worker(index):
            try:
                barrier.wait(timeout=5)
                for _ in range(15):
                    loaded = self.store.load(kit.id)
                    if loaded.id != kit.id or len(loaded.claims) != len(kit.claims):
                        raise AssertionError("corrupted kit load")
                    loaded.claims[0].review["passage_checks"].clear()
                    loaded.adoption.choices[f"thread-{index}"] = index
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(self.store.load(kit.id), kit)

    def test_live_writer_excludes_changes_until_abrupt_exit(self):
        context = multiprocessing.get_context("spawn")
        ready, release = context.Event(), context.Event()
        writer = context.Process(target=exit_while_locked, args=(self.store.root, ready, release))
        revision = copy.deepcopy(self.kit)
        revision.goal = "Revised goal"
        writer.start()
        try:
            self.assertTrue(ready.wait(15))
            with self.assertRaisesRegex(KitError, "another writer"):
                self.store.save(revision)
            with self.assertRaisesRegex(KitError, "another writer"):
                self.store.adopt("example", origin="verified-user-command", actor="test-user")
            self.assertEqual(self.store.load("example"), self.kit)
        finally:
            release.set()
            writer.join(15)
            if writer.is_alive():
                writer.terminate()
                writer.join(5)
        self.assertEqual(writer.exitcode, 19)

        reopened = KitStore(self.store.root)
        self.assertEqual(reopened.save(revision).version, 2)
        adopted = reopened.adopt("example", origin="verified-user-command", actor="test-user")
        self.assertEqual(adopted.adoption.version, 2)
        self.assertEqual(reopened.load("example"), adopted)

    def test_unusable_writer_database_returns_a_build_gap_and_preserves_the_kit(self):
        from adapter_hermes.runtime import Runtime

        database = self.store.root / ".adeptory-kit-writer.sqlite"
        database.unlink()
        database.mkdir()
        for problem in ("directory", "corrupt"):
            with self.subTest(problem=problem):
                if problem == "corrupt":
                    database.rmdir()
                    database.write_bytes(b"invalid database")
                with self.assertRaisesRegex(KitError, "kit store writer lock"):
                    self.store.adopt("example", origin="verified-user-command", actor="test-user")
                result = json.loads(Runtime(self.store.root).tool(
                    "adeptory_build", {"operation": "start", "goal": "Review grants",
                                      "subject": "Charity"}, session_id=problem))
                self.assertEqual(result["status"], "gap")
                self.assertIn("kit store writer lock", result["error"])
                self.assertEqual(self.store.list(), [self.kit])
        self.assertEqual(database.read_bytes(), b"invalid database")
        database.unlink()
        self.assertEqual(self.store.save(self.kit), self.kit)

    def test_redirected_lock_paths_are_rejected_even_inside_the_store(self):
        for name, is_directory in ((".adeptory-write.lock", True),
                                   (".adeptory-kit-writer.sqlite", False)):
            with self.subTest(name=name):
                path = self.store.root / name
                target = self.store.root / ("other" + name)
                if is_directory:
                    target.mkdir()
                else:
                    path.rename(target)
                try:
                    path.symlink_to(target, target_is_directory=is_directory)
                except OSError as error:
                    self.skipTest(str(error))
                with self.assertRaisesRegex(KitError, "redirect"):
                    self.store.save(self.kit)
                self.assertTrue(path.is_symlink())
                self.assertTrue(target.exists())
                path.unlink()

    def test_legacy_lock_excludes_writers_in_both_directions(self):
        marker = self.store.root / ".adeptory-write.lock"
        marker.touch(exist_ok=False)
        with self.assertRaisesRegex(KitError, "another writer"):
            self.store.save(self.kit)
        self.assertTrue(marker.is_file())
        marker.unlink()
        with self.store._lock():
            # Windows denies file creation on a directory with PermissionError.
            with self.assertRaises((FileExistsError, PermissionError)):
                marker.touch(exist_ok=False)
        self.assertFalse(marker.exists())

    def test_unexpected_lock_contents_stop_the_write_before_a_revision(self):
        marker = self.store.root / ".adeptory-write.lock"
        marker.mkdir()
        unexpected = marker / "unexpected"
        unexpected.touch()
        revision = copy.deepcopy(self.kit)
        revision.goal = "Revised goal"
        with self.assertRaisesRegex(KitError, "empty lock directory"):
            self.store.save(revision)
        self.assertEqual(self.store.load("example"), self.kit)
        self.assertTrue(unexpected.exists())

    def test_export_validates_directory_yaml_and_json_through_cli(self):
        from core.cli import main
        exported = self.store.export("example", self.root / "exported")
        for path in (exported, exported / "kit.yaml", self.root / "data/kits/example/kit.json"):
            with self.subTest(path=path), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["validate", "--kit", str(path)]), 0)
                self.assertEqual(json.loads(output.getvalue())["kit_id"], "example")

    def test_unknown_fields_and_versions_have_clear_errors(self):
        for field, value, message in (("surprise", True, "unsupported"),
                                       ("schema_version", 8, "schema_version"),
                                       ("version", True, "positive integer")):
            with self.subTest(field=field):
                data = self.kit.to_dict()
                data[field] = value
                with self.assertRaisesRegex(KitError, message):
                    kit_from_dict(data)
        data = self.kit.to_dict()
        del data["goal"]
        with self.assertRaisesRegex(KitError, "missing fields: goal"):
            kit_from_dict(data)

    def test_revisions_preserve_history_and_reopen_adoption(self):
        adopted = self.store.adopt("example", origin="verified-user-command", actor="test-user")
        adopted.goal = "Research a revised bounded task"
        revised = self.store.save(adopted)
        self.assertEqual(revised.version, 2)
        self.assertEqual(revised.adoption.status, "proposed")
        historical = json.loads((self.root / "data/kits/example/history/1.json").read_text())
        self.assertEqual(historical["adoption"]["status"], "adopted")
        self.assertEqual(historical["goal"], self.kit.goal)
        self.assertEqual(self.store.save(revised).version, 2)
        with self.assertRaisesRegex(KitError, "stale"):
            self.store.save(self.kit)

    def test_model_and_fixture_adoption_boundaries(self):
        for origin, harness in (("model-tool", False), ("fixture-harness", False), ("none", False)):
            with self.subTest(origin=origin):
                with self.assertRaises(KitError):
                    self.store.adopt("example", origin=origin, actor="model", fixture_harness=harness)
        with self.assertRaisesRegex(KitError, "fixture:true"):
            self.store.adopt("example", origin="fixture-harness", actor="synthetic", fixture_harness=True)
        fixture = self.store.save(Kit("fixture", "Synthetic test", "synthetic", fixture=True))
        adopted = self.store.adopt(fixture.id, origin="fixture-harness", actor="synthetic-harness", fixture_harness=True)
        self.assertEqual(adopted.adoption.origin, "fixture-harness")
        fixture.fixture = False
        with self.assertRaisesRegex(KitError, "immutable"):
            self.store.save(fixture)

    def test_pending_thresholds_require_explicit_choices(self):
        self.kit.pending_choices = ["review_threshold"]
        self.store.save(self.kit)
        with self.assertRaisesRegex(KitError, "review_threshold"):
            self.store.adopt("example", origin="verified-user-command", actor="user")
        adopted = self.store.adopt("example", origin="verified-user-command", actor="user", choices={"review_threshold": 0})
        self.assertEqual(adopted.adoption.choices["review_threshold"], 0)

    def test_save_cannot_self_adopt(self):
        self.kit.adoption = AdoptionRecord("adopted", "verified-user-command", "forged", "2026-11-10", 1)
        with self.assertRaisesRegex(KitError, "cannot change adoption"):
            self.store.save(self.kit)
        self.assertEqual(self.store.load("example").adoption.status, "proposed")

    def test_ids_and_escape_paths_are_rejected(self):
        for kit_id in ("../outside", "C:/outside", "UPPER", "", "a/b", "a\\b", "a" * 65, "con", "com1"):
            with self.subTest(kit_id=kit_id):
                with self.assertRaises(KitError):
                    self.store.load(kit_id)
        try:
            (self.root / "data/kits/escape").symlink_to(self.root, target_is_directory=True)
        except OSError:
            return
        with self.assertRaisesRegex(KitError, "escapes"):
            self.store.save(Kit("escape", "test", "subject"))

    def test_export_is_portable_and_preserves_history(self):
        import yaml
        self.kit.goal = "Revised research task"
        self.store.save(self.kit)
        path = self.store.export("example", self.root / "export")
        for name in ("kit.yaml", "charter.md", "workflows/records.json", "maps/records.json",
                     "tools/records.json", "sources/records.json", "sources/claims.json",
                     "decisions/records.json", "tests/README.md", "history/1.json"):
            self.assertTrue((path / name).is_file(), name)
        reloaded = kit_from_dict(yaml.safe_load((path / "kit.yaml").read_text()))
        self.assertEqual(reloaded, self.store.load("example"))
        with self.assertRaisesRegex(KitError, "empty"):
            self.store.export("example", path)
        with self.assertRaisesRegex(KitError, "separate"):
            self.store.export("example", self.root / "data/export")

    def test_malformed_nested_records_are_explicit_errors(self):
        for name, value in (("sources", [3]), ("claims", {}), ("adoption", "adopted"),
                            ("scope", []), ("data_map", [{"key": "field"}])):
            data = self.kit.to_dict()
            data[name] = value
            with self.subTest(name=name), self.assertRaises(KitError):
                kit_from_dict(data)

    def test_malformed_disk_state_is_rejected(self):
        path = self.root / "data/kits/example/kit.json"
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(KitError, "cannot load kit"):
            self.store.load("example")


if __name__ == "__main__":
    unittest.main()
