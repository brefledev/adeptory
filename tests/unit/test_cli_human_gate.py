"""Tests for the standalone human control-plane CLI (adeptory)."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.builder import Builder
from core.cli import SUPPORTED_HARNESS_CLIENTS, main as cli_main
from core.kitstore import KitStore
from core.library import KnowledgeLibrary
from core.model import Kit, Observation, ToolCapability
from core.notes import NoteStore
from core.session_store import SessionStore
from tests.test_build_completion import complete_synthetic_construction
from tests.unit.test_provenance import researched_kit


class CliHumanControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "workspace"
        self.store = KitStore(self.root)
        self.library = KnowledgeLibrary(self.root / "library")
        self.builder = Builder(self.store, self.library, transport="cli-human")

    def _run(self, argv, *, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        patcher = patch.dict(os.environ, env, clear=False) if env else None
        if patcher:
            patcher.start()
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli_main(argv)
        finally:
            if patcher:
                patcher.stop()
        return code, stdout.getvalue(), stderr.getvalue()

    def _ready_kit(self, kit_id="cli-kit", pending_choices=None):
        kit = researched_kit()
        kit.id = kit_id
        kit.fixture = False
        kit.capabilities = [ToolCapability(
            "reader", "available", "Read files", ["file"], ["text"],
            ["read"], [], "Compare text",
        )]
        kit.rules = [{"id": "rule-logo", "kind": "asset-removal", "asset": "/assets/logo.svg"}]
        if pending_choices:
            kit.pending_choices = list(pending_choices)
        self.builder.propose(kit.to_dict())
        complete_synthetic_construction(self.builder, kit.id)
        return self.store.load(kit.id)

    def test_full_human_cli_lifecycle_using_root_and_adeptory_home(self):
        self._ready_kit(pending_choices=["Max hops"])

        # list via ADEPTORY_HOME env var (no --root flag)
        code, out, err = self._run(["list"], env={"ADEPTORY_HOME": str(self.root)})
        self.assertEqual(code, 0, err)
        listed = json.loads(out)
        self.assertEqual([k["id"] for k in listed["kits"]], ["cli-kit"])

        # choose before review must fail
        code, _out, err = self._run(["choose", "cli-kit", "1", "4", "--root", str(self.root)])
        self.assertEqual(code, 2)
        self.assertIn("review", json.loads(err)["error"])

        # review -> choose -> adopt -> mount -> check -> dismiss -> why
        code, out, err = self._run(["review", "cli-kit", "--root", str(self.root), "--session", "s1"])
        self.assertEqual(code, 0, err)
        reviewed = json.loads(out)
        self.assertTrue(reviewed["ready_for_review"])
        self.assertEqual(reviewed["pending_choices"], ["Max hops"])

        code, out, err = self._run(["choose", "cli-kit", "1", "4", "--root", str(self.root), "--session", "s1"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["value"], 4)

        code, out, err = self._run([
            "adopt", "cli-kit", "--root", str(self.root), "--session", "s1", "--actor", "operator",
        ])
        self.assertEqual(code, 0, err)
        adopted = json.loads(out)
        self.assertEqual(adopted["adoption"]["status"], "adopted")
        self.assertEqual(adopted["adoption"]["origin"], "verified-user-command")
        self.assertEqual(adopted["adoption"]["actor"], "operator")
        self.assertEqual(adopted["adoption"]["choices"]["Max hops"], 4)

        # mount with wrong subject fails
        code, _out, err = self._run([
            "mount", "cli-kit", "--subject", "Wrong subject", "--root", str(self.root), "--session", "s1",
        ])
        self.assertEqual(code, 2)

        kit = self.store.load("cli-kit")
        code, out, err = self._run([
            "mount", "cli-kit", "--subject", kit.subject, "--root", str(self.root), "--session", "s1",
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["mounted"], "cli-kit")

        # add note, run check (uses mounted session!), then dismiss note
        NoteStore(self.root).add(Observation(
            "obs-1", kit.id, kit.subject,
            "Header template references /assets/logo.svg",
            "Read header.html", "cli-test",
            "2026-11-01T00:00:00Z", "2099-01-01T00:00:00Z",
            ["/assets/logo.svg"],
        ))
        code, out, err = self._run([
            "check", "--operation", "delete", "--asset", "/assets/logo.svg",
            "--root", str(self.root), "--session", "s1",
        ])
        self.assertEqual(code, 0, err)
        checked = json.loads(out)
        self.assertEqual(checked["decision"], "ask")
        self.assertEqual(checked["observation_ids"], ["obs-1"])
        self.assertEqual(checked["receipt_origin"], "self-reported")

        code, out, err = self._run([
            "check", "cli-kit", "--operation", "read", "--asset", "/assets/logo.svg",
            "--root", str(self.root),
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["decision"], "allow")

        code, out, err = self._run(["dismiss", "obs-1", "--root", str(self.root)])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"dismissed": "obs-1"})

        # why reflects persisted session receipt
        SessionStore(self.root).save("s1", {
            "kit_id": kit.id, "subject": kit.subject, "receipt": {"reason": "matched adopted workflow"},
        })
        code, out, err = self._run(["why", "--root", str(self.root), "--session", "s1"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["receipt"]["reason"], "matched adopted workflow")

    def test_activate_defers_choices_and_profile_root_alias_works(self):
        self._ready_kit(pending_choices=["Threshold"])
        code, out, err = self._run([
            "activate", "cli-kit", "--defer-choices",
            "--profile-root", str(self.root), "--session", "s2",
        ])
        self.assertEqual(code, 0, err)
        activated = json.loads(out)
        self.assertEqual(activated["mounted"], "cli-kit")
        self.assertEqual(activated["adoption"]["choices"]["Threshold"]["status"], "deferred")
        self.assertEqual(SessionStore(self.root).load("s2")["kit_id"], "cli-kit")

    def test_export_supports_root_and_format_portable(self):
        self._ready_kit()
        dest = Path(self.temp.name).resolve() / "portable-out"
        code, out, err = self._run([
            "export", "--root", str(self.root), "--kit", "cli-kit",
            "--destination", str(dest), "--format", "portable",
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"export": str(dest)})
        self.assertTrue((dest / "kit.yaml").is_file())
        self.assertTrue((dest / "library" / "cli-kit" / "manifest.json").is_file())

    def test_doctor_reports_healthy_workspace_and_detects_drift(self):
        self._ready_kit()
        code, out, err = self._run(["doctor", "--root", str(self.root)])
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertTrue(report["healthy"], report)
        self.assertEqual(len(report["kits"]), 1)
        self.assertTrue(report["kits"][0]["library_fingerprint_ok"])

        # Corrupt library manifest fingerprint relative to kit -> doctor flags issue
        manifest = self.library.directory("cli-kit") / "manifest.json"
        raw = manifest.read_bytes()
        manifest.write_bytes(raw.replace(b"Classify a synthetic missing field", b"Drifted title"))
        code, out, err = self._run(["doctor", "--root", str(self.root)])
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertFalse(report["healthy"])
        self.assertTrue(any("fingerprint" in issue for issue in report["issues"]))

    def test_init_harness_generates_experimental_configs_for_all_clients(self):
        for client in SUPPORTED_HARNESS_CLIENTS:
            with self.subTest(client=client):
                code, out, err = self._run(["init-harness", client, "--root", str(self.root)])
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertEqual(data["client"], client)
                self.assertEqual(data["status"], "experimental")
                self.assertTrue(data["experimental"])
                self.assertIn("Experimental", data["verification_note"])
                self.assertEqual(data["transport"], "mcp-readonly")
                self.assertIn("--read-only", data["config_snippet"])
                self.assertIn("adeptory-mcp", data["config_snippet"])
                if client == "codex":
                    self.assertEqual(data["config_format"], "toml")
                    self.assertIn("[mcp_servers.adeptory]", data["config_snippet"])
                else:
                    self.assertEqual(data["config_format"], "json")
                    parsed = json.loads(data["config_snippet"])
                    self.assertIsInstance(parsed, dict)

        # Explicit --allow-writes switches transport to mcp-controlled
        code, out, err = self._run(["init-harness", "claude", "--root", str(self.root), "--allow-writes"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["transport"], "mcp-controlled")
        self.assertIn("--allow-writes", data["config_snippet"])

    def test_cli_activate_default_session_aligns_with_default_mcp_check(self):
        from core.mcp_server import AdeptoryMcpServer

        kit = self._ready_kit()
        code, out, err = self._run(["activate", "cli-kit", "--root", str(self.root)])
        self.assertEqual(code, 0, err)
        activated = json.loads(out)
        self.assertEqual(activated["session"], "default")

        NoteStore(self.root).add(Observation(
            "obs-aligned", kit.id, kit.subject,
            "Footer uses /assets/logo.svg", "Read footer.html", "cli-test",
            "2026-11-01T00:00:00Z", "2099-01-01T00:00:00Z", ["/assets/logo.svg"],
        ))
        server = AdeptoryMcpServer(root=self.root, allow_writes=False)
        resp = server.handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "adeptory_check",
                "arguments": {"action": {"operation": "delete", "asset": "/assets/logo.svg"}},
            },
        })
        self.assertFalse(resp["result"]["isError"])
        checked = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(checked["decision"], "ask")
        self.assertIn("obs-aligned", checked["observation_ids"])

    def test_readonly_cli_commands_do_not_create_nonexistent_workspace_dirs(self):
        missing = Path(self.temp.name).resolve() / "never-created-root"
        self.assertFalse(missing.exists())

        code, out, err = self._run(["list", "--root", str(missing)])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["kits"], [])
        self.assertFalse(missing.exists())
        self.assertFalse((missing / "kits").exists())

        code, out, err = self._run(["why", "--root", str(missing)])
        self.assertEqual(code, 0, err)
        self.assertFalse(missing.exists())

        code, _out, err = self._run([
            "check", "--operation", "read", "--asset", "/a", "--root", str(missing),
        ])
        self.assertEqual(code, 2)
        self.assertFalse(missing.exists())

    def test_cli_check_verifies_mounted_session_subject(self):
        self._ready_kit()
        code, _out, err = self._run(["activate", "cli-kit", "--root", str(self.root)])
        self.assertEqual(code, 0, err)
        # Corrupt persisted mounted subject relative to current kit.subject
        SessionStore(self.root).save("default", {"kit_id": "cli-kit", "subject": "Stale subject"})
        code, _out, err = self._run([
            "check", "--operation", "delete", "--asset", "/assets/logo.svg",
            "--root", str(self.root),
        ])
        self.assertEqual(code, 2)
        self.assertIn("mounted subject differs", json.loads(err)["error"])

    def test_export_and_validate_succeed_without_pyyaml(self):
        import sys

        self._ready_kit()
        dest = Path(self.temp.name).resolve() / "no-yaml-export"
        with patch.dict(sys.modules, {"yaml": None}):
            code, out, err = self._run([
                "export", "--root", str(self.root), "--kit", "cli-kit", "--destination", str(dest),
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {"export": str(dest)})
            self.assertTrue((dest / "kit.yaml").is_file())
            parsed = json.loads((dest / "kit.yaml").read_text(encoding="utf-8"))
            self.assertEqual(parsed["id"], "cli-kit")

            code, out, err = self._run(["validate", "--kit", str(dest)])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["kit_id"], "cli-kit")


if __name__ == "__main__":
    unittest.main()
