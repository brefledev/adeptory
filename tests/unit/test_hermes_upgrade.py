"""Tests for dynamic plugin versioning and safe plugin-only profile upgrades."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from adapter_hermes.profile_bundle import plugin_version, prepare, upgrade_profile
from core.builder import Builder
from core.cli import main as cli_main
from core.kitstore import KitStore
from core.library import KnowledgeLibrary
from core.model import KitError, ToolCapability
from tests.test_build_completion import complete_synthetic_construction
from tests.unit.test_provenance import researched_kit


REPO_ROOT = Path(__file__).resolve().parents[2]


class HermesProfileUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.profile = self.root / "profile"
        self.data = self.profile / "plugin-data" / "adeptory"
        self.library = KnowledgeLibrary(self.profile / "library")
        self.store = KitStore(self.data)
        self.builder = Builder(self.store, self.library)

        kit = researched_kit()
        kit.fixture = False
        kit.capabilities = [ToolCapability(
            "reader", "available", "Read synthetic file", ["file"], ["text"],
            ["read"], [], "Compare preserved text",
        )]
        saved = self.builder.propose(kit.to_dict())
        complete_synthetic_construction(self.builder, saved.id)
        self.kit = self.store.adopt(saved.id, origin="verified-user-command", actor="owner")

        # Populate a realistic Hermes profile with user/profile assets + another plugin
        (self.profile / "SOUL.md").write_text("# Custom Soul\nKeep my voice intact.\n", encoding="utf8")
        (self.profile / "config.yaml").write_text("plugins:\n  enabled:\n    - adeptory\n    - custom-guard\n", encoding="utf8")
        (self.profile / "profile.yaml").write_text("name: specialist-profile\nowner: local\n", encoding="utf8")
        (self.profile / "skills" / "custom").mkdir(parents=True)
        (self.profile / "skills" / "custom" / "SKILL.md").write_text("# Local Profile Skill\n", encoding="utf8")
        (self.profile / "plugins" / "custom-guard").mkdir(parents=True)
        (self.profile / "plugins" / "custom-guard" / "guard.py").write_text("GUARD = True\n", encoding="utf8")

        # Install an older versioned copy of plugins/adeptory with starter artifacts
        self.plugin_dir = self.profile / "plugins" / "adeptory"
        self._copy_repo(REPO_ROOT, self.plugin_dir)
        old_yaml = (self.plugin_dir / "plugin.yaml").read_text(encoding="utf8").replace(
            f"version: {plugin_version(REPO_ROOT)}", "version: 0.1.9"
        )
        (self.plugin_dir / "plugin.yaml").write_text(old_yaml, encoding="utf8")
        (self.plugin_dir / "core" / "stale_helper.py").write_text("STALE = True\n", encoding="utf8")
        starter = self.kit.to_dict()
        starter["version"] = 1
        starter["scope"]["import_origin"] = {"kit_id": self.kit.id, "version": self.kit.version}
        starter["adoption"] = {"status": "proposed", "origin": "none", "choices": {}}
        (self.plugin_dir / "starter-kit.json").write_text(
            json.dumps(starter, indent=2), encoding="utf8"
        )
        (self.plugin_dir / "starter-authority.json").write_text(
            json.dumps({
                "origin": "verified-user-build-request",
                "actor": "owner",
                "choices": {},
                "starter_sha256": "placeholder",
            }), encoding="utf8"
        )
        (self.plugin_dir / "starter-library" / self.kit.id).mkdir(parents=True)
        (self.plugin_dir / "starter-library" / self.kit.id / "seed.txt").write_text("seed data", encoding="utf8")

    @staticmethod
    def _copy_repo(src, dst):
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("__init__.py", "plugin.yaml", "README.md", "LICENSE"):
            if (src / name).is_file():
                shutil.copy2(src / name, dst / name)
        for folder in ("core", "adapter_hermes", "skills", "docs"):
            if (src / folder).is_dir():
                shutil.copytree(
                    src / folder,
                    dst / folder,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )

    def _snapshot_outside_plugin(self):
        snapshot = {}
        plugin_resolved = self.plugin_dir.resolve()
        for path in sorted(self.profile.rglob("*")):
            if path.is_file() and not path.resolve().is_relative_to(plugin_resolved):
                snapshot[path.relative_to(self.profile)] = path.read_bytes()
        return snapshot

    def test_plugin_version_reads_dynamically_from_plugin_yaml(self):
        self.assertEqual(plugin_version(REPO_ROOT), "0.2.0")
        custom_repo = self.root / "custom-repo"
        self._copy_repo(REPO_ROOT, custom_repo)
        (custom_repo / "plugin.yaml").write_text(
            (custom_repo / "plugin.yaml").read_text(encoding="utf8").replace("version: 0.2.0", "version: 0.9.4"),
            encoding="utf8",
        )
        self.assertEqual(plugin_version(custom_repo), "0.9.4")
        bundle = prepare(self.store, self.library, self.kit.id, "version-check", {})
        dist_yaml = (Path(bundle["directory"]) / "distribution.yaml").read_text(encoding="utf8")
        self.assertIn("version: 0.2.0", dist_yaml)

    def test_upgrade_profile_updates_only_plugin_code_and_preserves_all_profile_state(self):
        before = self._snapshot_outside_plugin()
        source_repo = self.root / "upgraded-repo"
        self._copy_repo(REPO_ROOT, source_repo)
        (source_repo / "plugin.yaml").write_text(
            (source_repo / "plugin.yaml").read_text(encoding="utf8").replace("version: 0.2.0", "version: 0.3.0"),
            encoding="utf8",
        )

        result = upgrade_profile(self.profile, source_repo=source_repo)
        self.assertTrue(result["verified"])
        self.assertFalse(result["rolled_back"])
        self.assertEqual(result["previous_version"], "0.1.9")
        self.assertEqual(result["version"], "0.3.0")
        self.assertEqual(plugin_version(self.plugin_dir), "0.3.0")

        # Stale old code file is removed, starter seeds are preserved
        self.assertFalse((self.plugin_dir / "core" / "stale_helper.py").exists())
        saved_starter = json.loads((self.plugin_dir / "starter-kit.json").read_text(encoding="utf8"))
        self.assertEqual(saved_starter["id"], self.kit.id)
        self.assertEqual(saved_starter["scope"]["import_origin"]["kit_id"], self.kit.id)
        self.assertTrue((self.plugin_dir / "starter-authority.json").is_file())
        self.assertEqual(
            (self.plugin_dir / "starter-library" / self.kit.id / "seed.txt").read_text(encoding="utf8"),
            "seed data",
        )

        # Every byte outside plugins/adeptory is strictly identical (SOUL, config, profile, plugin-data, library, skills, other plugins)
        after = self._snapshot_outside_plugin()
        self.assertEqual(before, after)
        # Adoption record intact
        reloaded_kit = KitStore(self.data).load(self.kit.id)
        self.assertEqual(reloaded_kit.adoption.status, "adopted")
        self.assertEqual(reloaded_kit.adoption.actor, "owner")

    def test_upgrade_profile_rolls_back_automatically_on_broken_plugin_code(self):
        before_outside = self._snapshot_outside_plugin()
        before_plugin = {
            p.relative_to(self.plugin_dir): p.read_bytes()
            for p in sorted(self.plugin_dir.rglob("*"))
            if p.is_file()
        }
        broken_repo = self.root / "broken-repo"
        self._copy_repo(REPO_ROOT, broken_repo)
        (broken_repo / "plugin.yaml").write_text(
            (broken_repo / "plugin.yaml").read_text(encoding="utf8").replace("version: 0.2.0", "version: 0.4.0"),
            encoding="utf8",
        )
        (broken_repo / "adapter_hermes" / "runtime.py").write_text("def broken(:\n", encoding="utf8")

        with self.assertRaisesRegex(KitError, "rolled back"):
            upgrade_profile(self.profile, source_repo=broken_repo)

        after_plugin = {
            p.relative_to(self.plugin_dir): p.read_bytes()
            for p in sorted(self.plugin_dir.rglob("*"))
            if p.is_file()
        }
        self.assertEqual(before_plugin, after_plugin)
        self.assertEqual(plugin_version(self.plugin_dir), "0.1.9")
        self.assertTrue((self.plugin_dir / "core" / "stale_helper.py").is_file())
        self.assertEqual(before_outside, self._snapshot_outside_plugin())

    def test_cli_upgrade_profile_command(self):
        backup_dir = self.root / "saved-backup"
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = cli_main([
                "upgrade-profile", str(self.profile),
                "--source", str(REPO_ROOT),
                "--backup-dir", str(backup_dir),
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        payload = json.loads(stdout.getvalue())
        self.assertTrue(payload["verified"])
        self.assertEqual(payload["previous_version"], "0.1.9")
        self.assertEqual(payload["version"], "0.2.0")
        self.assertTrue((backup_dir / "plugin.yaml").is_file())
        self.assertEqual(plugin_version(backup_dir), "0.1.9")

    def test_upgrade_profile_rolls_back_on_keyboard_interrupt(self):
        from unittest.mock import patch
        import adapter_hermes.profile_bundle as profile_bundle

        before_outside = self._snapshot_outside_plugin()
        before_plugin = {
            p.relative_to(self.plugin_dir): p.read_bytes()
            for p in sorted(self.plugin_dir.rglob("*"))
            if p.is_file()
        }
        source_repo = self.root / "interrupt-repo"
        self._copy_repo(REPO_ROOT, source_repo)
        (source_repo / "plugin.yaml").write_text(
            (source_repo / "plugin.yaml").read_text(encoding="utf8").replace("version: 0.2.0", "version: 0.5.0"),
            encoding="utf8",
        )

        with patch.object(profile_bundle, "_verify_upgraded_plugin", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                upgrade_profile(self.profile, source_repo=source_repo)

        after_plugin = {
            p.relative_to(self.plugin_dir): p.read_bytes()
            for p in sorted(self.plugin_dir.rglob("*"))
            if p.is_file()
        }
        self.assertEqual(before_plugin, after_plugin)
        self.assertEqual(plugin_version(self.plugin_dir), "0.1.9")
        self.assertTrue((self.plugin_dir / "core" / "stale_helper.py").is_file())
        self.assertEqual(before_outside, self._snapshot_outside_plugin())

    def test_upgrade_profile_rejects_broken_core_tools_even_when_core_on_sys_path(self):
        import os
        import subprocess
        import sys
        from unittest.mock import patch

        before_plugin = {
            p.relative_to(self.plugin_dir): p.read_bytes()
            for p in sorted(self.plugin_dir.rglob("*"))
            if p.is_file()
        }
        # Put a working core package (including core/tools.py) into a user-site dir on sys.path
        user_base = self.root / "user-site-base"
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_dir = user_base / "lib" / py_ver / "site-packages"
        shutil.copytree(
            REPO_ROOT / "core",
            site_dir / "core",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (site_dir / "core" / "tools.py").write_text("VALID_SITE_TOOLS = True\n", encoding="utf8")

        env = {**os.environ, "PYTHONUSERBASE": str(user_base)}
        env.pop("PYTHONPATH", None)
        probe = subprocess.run(
            [sys.executable, "-c", "import core.tools; assert core.tools.VALID_SITE_TOOLS"],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)

        broken_repo = self.root / "broken-tools-repo"
        self._copy_repo(REPO_ROOT, broken_repo)
        (broken_repo / "plugin.yaml").write_text(
            (broken_repo / "plugin.yaml").read_text(encoding="utf8").replace("version: 0.2.0", "version: 0.6.0"),
            encoding="utf8",
        )
        (broken_repo / "core" / "tools.py").write_text(
            "from nonexistent_upgrade_dep import broken\n",
            encoding="utf8",
        )

        with patch.dict(os.environ, {"PYTHONUSERBASE": str(user_base)}):
            with self.assertRaisesRegex(KitError, "rolled back"):
                upgrade_profile(self.profile, source_repo=broken_repo)

            # Also break core/kitstore.py with an ImportError that previously fell back to site-packages/core
            broken_fallback_repo = self.root / "broken-fallback-repo"
            self._copy_repo(REPO_ROOT, broken_fallback_repo)
            (broken_fallback_repo / "core" / "kitstore.py").write_text(
                "from nonexistent_upgrade_dep import broken\n",
                encoding="utf8",
            )
            with self.assertRaisesRegex(KitError, "rolled back"):
                upgrade_profile(self.profile, source_repo=broken_fallback_repo)

        after_plugin = {
            p.relative_to(self.plugin_dir): p.read_bytes()
            for p in sorted(self.plugin_dir.rglob("*"))
            if p.is_file()
        }
        self.assertEqual(before_plugin, after_plugin)
        self.assertEqual(plugin_version(self.plugin_dir), "0.1.9")


if __name__ == "__main__":
    unittest.main()
