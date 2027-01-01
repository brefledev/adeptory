"""Tests for the pure-stdlib JSON-RPC 2.0 stdio MCP server (adeptory-mcp)."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from core.builder import Builder
from core.kitstore import KitStore
from core.library import KnowledgeLibrary
from core.mcp_server import AdeptoryMcpServer
from core.model import Kit, Observation, ToolCapability
from core.notes import NoteStore
from core.session_store import SessionStore
from tests.test_build_completion import complete_synthetic_construction
from tests.unit.test_provenance import researched_kit


REPO_ROOT = Path(__file__).resolve().parents[2]


class McpStdioServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "workspace"
        self.store = KitStore(self.root)
        self.library = KnowledgeLibrary(self.root / "library")
        self.builder = Builder(self.store, self.library, transport="hermes")

        kit = researched_kit()
        kit.id = "mcp-kit"
        kit.fixture = False
        kit.capabilities = [ToolCapability(
            "reader", "available", "Read synthetic input", ["file"], ["text"],
            ["read"], [], "Compare text",
        )]
        kit.rules = [{"id": "remove-logo", "kind": "asset-removal", "asset": "/assets/logo.svg"}]
        self.builder.propose(kit.to_dict())
        complete_synthetic_construction(self.builder, kit.id)
        self.kit = self.store.adopt(
            kit.id, origin="verified-user-build-request", actor="local:owner:chat",
        )
        # Also create an evaluation fixture kit that MUST stay hidden from MCP
        self.store.save(Kit("hidden-fixture", "Private eval", "Eval subject", fixture=True))

        # Mount session for default check calls & add observation
        SessionStore(self.root).save("default", {"kit_id": self.kit.id, "subject": self.kit.subject})
        NoteStore(self.root).add(Observation(
            "obs-logo", self.kit.id, self.kit.subject,
            "Footer links to /assets/logo.svg", "Read footer.html",
            "tool-output-unverified",
            "2026-11-01T00:00:00Z", "2099-01-01T00:00:00Z",
            ["/assets/logo.svg"],
        ))

    def _run_subprocess(self, requests, *, extra_args=(), framing="newline"):
        cmd = [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), *extra_args]
        if framing == "content-length":
            chunks = []
            for req in requests:
                raw = (req if isinstance(req, str) else json.dumps(req)).encode("utf-8")
                chunks.append(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
            stdin_bytes = b"".join(chunks)
        else:
            lines = [(req if isinstance(req, str) else json.dumps(req)) + "\n" for req in requests]
            stdin_bytes = "".join(lines).encode("utf-8")

        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        responses = []
        out_stream = io.BytesIO(proc.stdout)
        while True:
            text, _kind = AdeptoryMcpServer._read_framed_message(out_stream)
            if text is None:
                break
            responses.append(json.loads(text))
        return responses, proc.stderr.decode("utf-8", errors="replace")

    def test_readonly_stdio_subprocess_newline_framing_and_resources(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "adeptory_lookup", "arguments": {"kit_id": "mcp-kit"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "adeptory_library",
                        "arguments": {"operation": "search", "kit_id": "mcp-kit", "query": "missing field"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "adeptory_check",
                        "arguments": {"action": {"operation": "delete", "asset": "/assets/logo.svg"}}}},
            {"jsonrpc": "2.0", "id": 7, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 8, "method": "resources/read",
             "params": {"uri": "adeptory://kits/mcp-kit/library/entries/missing-field-procedure"}},
            {"jsonrpc": "2.0", "id": 9, "method": "resources/read",
             "params": {"uri": "adeptory://kits/hidden-fixture"}},
        ]
        responses, stderr = self._run_subprocess(requests)
        self.assertEqual(stderr, "")
        by_id = {r["id"]: r for r in responses}
        # Notification produced no response
        self.assertEqual(len(responses), 9)

        # initialize
        init = by_id[1]["result"]
        self.assertEqual(init["protocolVersion"], "2024-11-05")
        self.assertEqual(init["serverInfo"]["name"], "adeptory-mcp")
        self.assertIn("mcp-readonly", init["instructions"])

        # ping
        self.assertEqual(by_id[2]["result"], {})

        # tools/list strictly read-only
        tools = {t["name"]: t for t in by_id[3]["result"]["tools"]}
        self.assertEqual(set(tools), {"adeptory_lookup", "adeptory_library", "adeptory_check"})

        # lookup
        self.assertFalse(by_id[4]["result"]["isError"])
        lookup = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertEqual(lookup["id"], "mcp-kit")

        # library search
        self.assertFalse(by_id[5]["result"]["isError"])
        search = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertEqual(search["matches"][0]["id"], "missing-field-procedure")

        # check with self-reported receipt_origin
        self.assertFalse(by_id[6]["result"]["isError"])
        checked = json.loads(by_id[6]["result"]["content"][0]["text"])
        self.assertEqual(checked["decision"], "ask")
        self.assertEqual(checked["receipt_origin"], "self-reported")

        # resources/list hides fixture kits and lists adeptory:// URIs
        uris = {res["uri"] for res in by_id[7]["result"]["resources"]}
        self.assertIn("adeptory://kits", uris)
        self.assertIn("adeptory://kits/mcp-kit", uris)
        self.assertIn("adeptory://kits/mcp-kit/library", uris)
        self.assertIn("adeptory://kits/mcp-kit/library/entries/missing-field-procedure", uris)
        self.assertIn("adeptory://kits/mcp-kit/library/documents/synthetic-spec", uris)
        self.assertFalse(any("hidden-fixture" in uri for uri in uris))

        # resources/read entry
        entry_data = json.loads(by_id[8]["result"]["contents"][0]["text"])
        self.assertEqual(entry_data["id"], "missing-field-procedure")

        # resources/read refuses fixture
        self.assertIn("error", by_id[9])

    def test_readonly_mode_refuses_all_writes_and_human_ops_without_disk_mutation(self):
        before_version = self.store.load("mcp-kit").version
        before_files = {
            p.relative_to(self.root): p.read_bytes()
            for p in sorted(self.root.rglob("*"))
            if p.is_file() and p.name != ".adeptory-writer.sqlite" and p.name != ".adeptory-kit-writer.sqlite"
        }
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "adeptory_propose", "arguments": {"data": {"id": "mcp-kit", "version": before_version, "gaps": ["x"]}}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "adeptory_library", "arguments": {"operation": "document", "kit_id": "mcp-kit", "data": {}}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "adeptory_adopt", "arguments": {"kit_id": "mcp-kit"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "adeptory_build", "arguments": {"operation": "finish", "kit_id": "mcp-kit"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "adeptory_note", "arguments": {"text": "lead", "evidence": "ev"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "adeptory_lookup", "arguments": {"kit_id": "mcp-kit"}}},
        ]
        responses, _stderr = self._run_subprocess(requests)
        for response in responses[:5]:
            self.assertTrue(response["result"]["isError"], response)
            payload = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(payload["status"], "refused")
            self.assertEqual(payload["transport"], "mcp-readonly")
        self.assertFalse(responses[5]["result"]["isError"])
        # Zero disk mutation across entire workspace
        after_files = {
            p.relative_to(self.root): p.read_bytes()
            for p in sorted(self.root.rglob("*"))
            if p.is_file() and p.name != ".adeptory-writer.sqlite" and p.name != ".adeptory-kit-writer.sqlite"
        }
        self.assertEqual(before_files, after_files)
        kit = self.store.load("mcp-kit")
        self.assertEqual(kit.version, before_version)
        self.assertEqual(kit.adoption.status, "adopted")

    def test_allow_writes_enforces_refusals_and_reopens_adoption_on_edit(self):
        before_version = self.store.load("mcp-kit").version
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            # Hard-refused human-only & privileged build ops even with --allow-writes
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "adeptory_adopt", "arguments": {"kit_id": "mcp-kit"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "adeptory_activate", "arguments": {"kit_id": "mcp-kit"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "adeptory_mount", "arguments": {"kit_id": "mcp-kit"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "adeptory_build", "arguments": {"operation": "bundle", "kit_id": "mcp-kit", "profile_name": "p"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "adeptory_build", "arguments": {"operation": "refresh_profile", "kit_id": "mcp-kit", "profile_name": "p"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "adeptory_build", "arguments": {"operation": "finish", "kit_id": "mcp-kit"}}},
            # Allowed controlled write: adeptory_propose MUST reopen adoption!
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
             "params": {"name": "adeptory_propose",
                        "arguments": {"data": {"id": "mcp-kit", "version": before_version, "gaps": ["MCP revision"]}}}},
            # Allowed controlled write: adeptory_build start
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
             "params": {"name": "adeptory_build",
                        "arguments": {"operation": "start", "goal": "Draft new MCP specialist", "subject": "MCP subject"}}},
        ]
        responses, stderr = self._run_subprocess(requests, extra_args=("--allow-writes",))
        self.assertEqual(stderr, "")
        by_id = {r["id"]: r for r in responses}

        tools = {t["name"]: t for t in by_id[1]["result"]["tools"]}
        self.assertEqual(len(tools), 7)
        self.assertEqual(
            set(tools["adeptory_build"]["inputSchema"]["properties"]["operation"]["enum"]),
            {"start", "status", "plan", "progress"},
        )

        for refused_id in (2, 3, 4, 5, 6, 7):
            self.assertTrue(by_id[refused_id]["result"]["isError"], by_id[refused_id])

        # Allowed propose succeeded and reopened adoption (no silent carryover!)
        self.assertFalse(by_id[8]["result"]["isError"], by_id[8])
        proposed = json.loads(by_id[8]["result"]["content"][0]["text"])
        self.assertEqual(proposed["receipt_origin"], "self-reported")
        reloaded = self.store.load("mcp-kit")
        self.assertEqual(reloaded.version, before_version + 1)
        self.assertEqual(reloaded.adoption.status, "proposed")
        self.assertEqual(reloaded.adoption.origin, "none")

        # Allowed build start succeeded
        self.assertFalse(by_id[9]["result"]["isError"], by_id[9])
        started = json.loads(by_id[9]["result"]["content"][0]["text"])
        self.assertEqual(started["adoption"]["status"], "proposed")
        self.assertEqual(started["receipt_origin"], "self-reported")

    def test_content_length_framing_and_malformed_json_errors(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2, "method": "unknown/method"},
        ]
        responses, stderr = self._run_subprocess(requests, framing="content-length")
        self.assertEqual(stderr, "")
        self.assertEqual(responses[0]["result"], {})
        self.assertEqual(responses[1]["error"]["code"], -32601)

        # Malformed JSON writes parse error to stdout and logs detail only to stderr
        responses, stderr = self._run_subprocess(["{not-valid-json", {"jsonrpc": "2.0", "id": 3, "method": "ping"}])
        self.assertIn("JSON parse error", stderr)
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1]["result"], {})

    def test_explicit_kit_id_check_and_adeptory_home_env_without_root_flag(self):
        import os

        # Use ADEPTORY_HOME with no --root argument and a fresh unmounted session
        env = {**os.environ, "ADEPTORY_HOME": str(self.root)}
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "adeptory_check",
                        "arguments": {"kit_id": "mcp-kit", "session_id": "unmounted-session",
                                      "action": {"operation": "delete", "asset": "/assets/logo.svg"}}}},
        ]
        stdin_bytes = "".join(json.dumps(r) + "\n" for r in reqs).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--read-only"],
            input=stdin_bytes,
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        resp = json.loads(proc.stdout.decode("utf-8").strip())
        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["decision"], "ask")
        self.assertEqual(data["receipt_origin"], "self-reported")


if __name__ == "__main__":
    unittest.main()
