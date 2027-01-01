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

    def test_readonly_search_zero_writes_on_clean_chmod_readonly_empty_and_legacy_index(self):
        import os
        import sqlite3
        import stat

        # (a) Clean workspace with writer sqlite files removed -> read-only search must NOT recreate them
        for lock_file in (
            self.root / "library" / ".adeptory-writer.sqlite",
            self.root / ".adeptory-kit-writer.sqlite",
        ):
            if lock_file.exists():
                lock_file.unlink()

        search_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "adeptory_library",
                "arguments": {"operation": "search", "kit_id": "mcp-kit", "query": "missing field"},
            },
        }
        responses, stderr = self._run_subprocess([search_req], extra_args=("--read-only",))
        self.assertEqual(stderr, "")
        self.assertFalse(responses[0]["result"]["isError"])
        found = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(found["matches"][0]["id"], "missing-field-procedure")
        self.assertFalse((self.root / "library" / ".adeptory-writer.sqlite").exists())
        self.assertFalse((self.root / ".adeptory-kit-writer.sqlite").exists())

        # (b) chmod -R a-w write-protected workspace -> search, lookup, check, resources all work cleanly
        all_paths = [self.root] + sorted(self.root.rglob("*"), reverse=True)
        saved_modes = {p: stat.S_IMODE(p.stat().st_mode) for p in all_paths}

        def restore_permissions():
            for p in sorted(saved_modes, key=lambda item: len(item.parts)):
                if p.exists():
                    os.chmod(p, saved_modes[p] | 0o700 if p.is_dir() else saved_modes[p] | 0o600)

        self.addCleanup(restore_permissions)
        for p in all_paths:
            os.chmod(p, saved_modes[p] & ~0o222)
        try:
            responses, stderr = self._run_subprocess([
                search_req,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "adeptory_lookup", "arguments": {"kit_id": "mcp-kit"}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "adeptory_check",
                            "arguments": {"action": {"operation": "delete", "asset": "/assets/logo.svg"}}}},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
            ], extra_args=("--read-only",))
            self.assertEqual(stderr, "")
            self.assertFalse(responses[0]["result"]["isError"])
            self.assertFalse(responses[1]["result"]["isError"])
            self.assertFalse(responses[2]["result"]["isError"])
            self.assertIn("resources", responses[3]["result"])
        finally:
            restore_permissions()

        # (c1) 0-byte empty index.sqlite -> in-memory fallback, zero bytes modified
        index_path = self.root / "library" / "mcp-kit" / "index.sqlite"
        index_path.write_bytes(b"")
        responses, stderr = self._run_subprocess([search_req], extra_args=("--read-only",))
        self.assertEqual(stderr, "")
        self.assertFalse(responses[0]["result"]["isError"])
        found = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(found["matches"][0]["id"], "missing-field-procedure")
        self.assertEqual(index_path.read_bytes(), b"")
        self.assertFalse((self.root / "library" / ".adeptory-writer.sqlite").exists())

        # (c2) Legacy 4-column index.sqlite (missing kind column) -> in-memory fallback, zero bytes modified
        index_path.unlink()
        db = sqlite3.connect(index_path)
        db.execute("create virtual table knowledge using fts5(id UNINDEXED,title,aliases,body)")
        db.commit()
        db.close()
        legacy_bytes = index_path.read_bytes()
        responses, stderr = self._run_subprocess([search_req], extra_args=("--read-only",))
        self.assertEqual(stderr, "")
        self.assertFalse(responses[0]["result"]["isError"])
        found = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(found["matches"][0]["id"], "missing-field-procedure")
        self.assertEqual(index_path.read_bytes(), legacy_bytes)
        self.assertFalse((self.root / "library" / ".adeptory-writer.sqlite").exists())

        # (d) Corrupt index.sqlite -> sqlite3.Error handled cleanly, server stays alive for ping
        index_path.write_bytes(b"not a valid sqlite database header")
        responses, _stderr = self._run_subprocess([
            search_req,
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ], extra_args=("--read-only",))
        self.assertTrue(responses[0]["result"]["isError"])
        self.assertEqual(responses[1]["result"], {})

    def test_explicit_kit_id_check_preserves_kit_subject_when_other_kit_mounted(self):
        # Mount default session to a different kit & subject
        SessionStore(self.root).save("default", {"kit_id": "other-kit", "subject": "Other unrelated subject"})
        responses, stderr = self._run_subprocess([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "adeptory_check",
                        "arguments": {"kit_id": "mcp-kit",
                                      "action": {"operation": "delete", "asset": "/assets/logo.svg"}}}},
        ], extra_args=("--read-only",))
        self.assertEqual(stderr, "")
        self.assertFalse(responses[0]["result"]["isError"])
        checked = json.loads(responses[0]["result"]["content"][0]["text"])
        self.assertEqual(checked["decision"], "ask")
        self.assertIn("obs-logo", checked["observation_ids"])

    def test_malformed_mcp_inputs_deep_recursion_and_internal_error_resilience(self):
        # Malformed plan data / questions items return structured error, never AttributeError
        responses, stderr = self._run_subprocess([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "adeptory_build",
                        "arguments": {"operation": "plan", "kit_id": "mcp-kit", "data": "not-a-dict"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "adeptory_build",
                        "arguments": {"operation": "plan", "kit_id": "mcp-kit",
                                      "data": {"questions": ["not-a-dict"]}}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "adeptory_build",
                        "arguments": {"operation": "plan", "kit_id": "mcp-kit",
                                      "data": {"tasks": ["not-a-dict"]}}}},
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        ], extra_args=("--allow-writes",))
        self.assertEqual(stderr, "")
        for idx in (0, 1, 2):
            self.assertTrue(responses[idx]["result"]["isError"])
        self.assertEqual(responses[3]["result"], {})

        # Deeply nested JSON triggering RecursionError -> Parse error -32700, server stays alive
        deep = "[" * 200000 + "]" * 200000
        responses, stderr = self._run_subprocess([
            deep,
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
        ])
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1]["result"], {})

        # Unexpected exception in handle_message returns -32603 and server stays alive
        server = AdeptoryMcpServer(root=self.root, allow_writes=False)
        orig_handle = server.handle_message
        calls = {"count": 0}

        def flaky_handle(msg):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("unexpected failure")
            return orig_handle(msg)

        server.handle_message = flaky_handle
        in_buf = io.BytesIO((
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}) + "\n"
        ).encode("utf-8"))
        out_buf = io.BytesIO()
        err_buf = io.StringIO()
        self.assertEqual(server.serve_stdio(stdin=in_buf, stdout=out_buf, stderr=err_buf), 0)
        lines = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(lines[0]["id"], 10)
        self.assertEqual(lines[0]["error"]["code"], -32603)
        self.assertEqual(lines[1]["id"], 11)
        self.assertEqual(lines[1]["result"], {})

    def test_roadmap_resource_rejects_symlinks_in_list_and_read(self):
        outside = Path(self.temp.name).resolve() / "secret-roadmap.json"
        outside.write_text(json.dumps({"secret": "do-not-leak"}), encoding="utf-8")
        roadmap = self.root / "library" / "mcp-kit" / "capability-roadmap.json"
        if roadmap.exists() or roadmap.is_symlink():
            roadmap.unlink()
        try:
            roadmap.symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))

        responses, stderr = self._run_subprocess([
            {"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read",
             "params": {"uri": "adeptory://kits/mcp-kit/roadmap"}},
        ], extra_args=("--read-only",))
        self.assertEqual(stderr, "")
        uris = {r["uri"] for r in responses[0]["result"]["resources"]}
        self.assertNotIn("adeptory://kits/mcp-kit/roadmap", uris)
        self.assertIn("error", responses[1])
        self.assertEqual(responses[1]["error"]["code"], -32002)

    def test_arbitrary_http_header_order_invalid_content_length_and_jsonrpc_batches(self):
        # 1. Content-Type before Content-Length, followed by negative/invalid Content-Length, followed by valid ping
        ping1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        ping2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        raw_stream = (
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(ping1)}\r\n\r\n".encode("ascii")
            + ping1
            + b"Content-Length: -5\r\n\r\n"
            + b"Content-Length: notanumber\r\n\r\n"
            + f"Content-Length: {len(ping2)}\r\n\r\n".encode("ascii")
            + ping2
        )
        proc = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
            input=raw_stream,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        out_stream = io.BytesIO(proc.stdout)
        parsed = []
        while True:
            text, _kind = AdeptoryMcpServer._read_framed_message(out_stream)
            if text is None:
                break
            parsed.append(json.loads(text))
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0], {"jsonrpc": "2.0", "id": 1, "result": {}})
        self.assertEqual(parsed[1]["error"]["code"], -32700)
        self.assertEqual(parsed[2]["error"]["code"], -32700)
        self.assertEqual(parsed[3], {"jsonrpc": "2.0", "id": 2, "result": {}})

        # 2. JSON-RPC 2.0 batch arrays (MCP 2025-03-26): mixed batch, notification-only batch, empty batch
        batch_reqs = [
            [
                {"jsonrpc": "2.0", "id": 10, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            ],
            [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
            [],
            {"jsonrpc": "2.0", "id": 12, "method": "ping"},
        ]
        responses, stderr = self._run_subprocess(batch_reqs, extra_args=("--read-only",))
        self.assertEqual(stderr, "")
        self.assertEqual(len(responses), 3)
        self.assertIsInstance(responses[0], list)
        self.assertEqual(len(responses[0]), 2)
        self.assertEqual(responses[0][0], {"jsonrpc": "2.0", "id": 10, "result": {}})
        self.assertEqual(responses[0][1]["id"], 11)
        self.assertIn("tools", responses[0][1]["result"])
        # Empty batch [] -> single -32600 Invalid Request
        self.assertEqual(responses[1]["error"]["code"], -32600)
        # Subsequent ping still succeeds
        self.assertEqual(responses[2], {"jsonrpc": "2.0", "id": 12, "result": {}})

    def test_readonly_wal_mode_search_creates_zero_sidecar_files_even_on_readonly_dir(self):
        import os
        import sqlite3
        import stat
        from unittest.mock import patch

        kit_dir = self.root / "library" / "mcp-kit"
        index_path = kit_dir / "index.sqlite"
        db = sqlite3.connect(index_path)
        try:
            mode = db.execute("PRAGMA journal_mode=wal").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            db.commit()
        finally:
            db.close()

        self.assertEqual(sorted(kit_dir.glob("index.sqlite-*")), [])

        ro_lib = KnowledgeLibrary(self.root / "library", readonly=True)
        res = ro_lib.search("mcp-kit", "missing field", limit=5)
        self.assertEqual(res["matches"][0]["id"], "missing-field-procedure")
        self.assertEqual(sorted(kit_dir.glob("index.sqlite-*")), [])

        # Also verify on a chmod a-w directory with WAL-mode index.sqlite
        saved_dir_mode = stat.S_IMODE(kit_dir.stat().st_mode)
        saved_file_mode = stat.S_IMODE(index_path.stat().st_mode)

        def restore_modes():
            if kit_dir.exists():
                os.chmod(kit_dir, saved_dir_mode | 0o700)
            if index_path.exists():
                os.chmod(index_path, saved_file_mode | 0o600)

        self.addCleanup(restore_modes)
        os.chmod(index_path, saved_file_mode & ~0o222)
        os.chmod(kit_dir, saved_dir_mode & ~0o222)
        try:
            res_ro_dir = ro_lib.search("mcp-kit", "missing field", limit=5)
            self.assertEqual(res_ro_dir["matches"][0]["id"], "missing-field-procedure")
            self.assertEqual(sorted(kit_dir.glob("index.sqlite-*")), [])
        finally:
            restore_modes()

        # If SQLite raises OperationalError during readonly search, fall back cleanly to in-memory search
        orig_connect = sqlite3.connect

        def flaky_connect(target, *args, **kwargs):
            if target != ":memory:":
                raise sqlite3.OperationalError("unable to open wal database")
            return orig_connect(target, *args, **kwargs)

        with patch("core.library.sqlite3.connect", side_effect=flaky_connect):
            fallback = ro_lib.search("mcp-kit", "missing field", limit=5)
        self.assertEqual(fallback["matches"][0]["id"], "missing-field-procedure")
        self.assertEqual(sorted(kit_dir.glob("index.sqlite-*")), [])

    def test_non_string_keywords_rejected_in_note_tool_and_note_store(self):
        from core.model import KitError

        # Direct NoteStore.add rejects non-string or non-list keywords without writing
        store = NoteStore(self.root)
        before_notes = sorted((self.root / "notes").glob("*.json"))
        for bad_keywords in ([123], ["ok", None], "not-a-list"):
            with self.subTest(bad_keywords=bad_keywords):
                with self.assertRaisesRegex(KitError, "keywords must be a list of strings"):
                    store.add(Observation(
                        "bad-note", self.kit.id, self.kit.subject,
                        "Observation text", "Evidence", "mcp-tool-unverified",
                        "2026-11-01T00:00:00Z", "2099-01-01T00:00:00Z",
                        bad_keywords,
                    ))
        self.assertEqual(sorted((self.root / "notes").glob("*.json")), before_notes)

        # MCP adeptory_note (--allow-writes) rejects non-string keywords and never poisons adeptory_check
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "adeptory_note",
                        "arguments": {"text": "Bad keyword note", "evidence": "ev", "keywords": [123]}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "adeptory_note",
                        "arguments": {"text": "Bad keyword note 2", "evidence": "ev", "keywords": ["valid", 42]}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "adeptory_check",
                        "arguments": {"action": {"operation": "delete", "asset": "/assets/logo.svg"}}}},
        ]
        responses, stderr = self._run_subprocess(requests, extra_args=("--allow-writes",))
        self.assertEqual(stderr, "")
        for idx in (0, 1):
            self.assertTrue(responses[idx]["result"]["isError"])
            payload = json.loads(responses[idx]["result"]["content"][0]["text"])
            self.assertIn("keywords must be a list of strings", payload["error"])
        # Subsequent check still works cleanly and no malformed note was persisted
        self.assertFalse(responses[2]["result"]["isError"])
        checked = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(checked["decision"], "ask")
        self.assertEqual(sorted((self.root / "notes").glob("*.json")), before_notes)

    def test_content_length_unicode_decode_error_emits_content_length_framed_parse_error(self):
        ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        raw_stream = (
            b"Content-Length: 4\r\n\r\n\xff\xfe\xfd\xfc"
            + f"Content-Length: {len(ping)}\r\n\r\n".encode("ascii")
            + ping
        )
        proc = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
            input=raw_stream,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertTrue(proc.stdout.startswith(b"Content-Length:"))

        out_stream = io.BytesIO(proc.stdout)
        frames = []
        while True:
            text, framing = AdeptoryMcpServer._read_framed_message(out_stream)
            if text is None:
                break
            frames.append((json.loads(text), framing))
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0][1], "content-length")
        self.assertEqual(frames[0][0]["error"]["code"], -32700)
        self.assertEqual(frames[1][1], "content-length")
        self.assertEqual(frames[1][0], {"jsonrpc": "2.0", "id": 2, "result": {}})

        # Also verify non-UTF-8 header line followed by Content-Length ping emits Content-Length frames for both
        ping3 = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}).encode("utf-8")
        bad_header_stream = (
            b"Content-Type: \xff\xfe\r\nContent-Length: 2\r\n\r\n{}"
            + f"Content-Length: {len(ping3)}\r\n\r\n".encode("ascii")
            + ping3
        )
        proc2 = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
            input=bad_header_stream,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr.decode("utf-8", errors="replace"))
        self.assertTrue(proc2.stdout.startswith(b"Content-Length:"))
        out_stream2 = io.BytesIO(proc2.stdout)
        frames2 = []
        while True:
            text, framing = AdeptoryMcpServer._read_framed_message(out_stream2)
            if text is None:
                break
            frames2.append((json.loads(text), framing))
        self.assertEqual(len(frames2), 2)
        self.assertEqual(frames2[0][1], "content-length")
        self.assertEqual(frames2[0][0]["error"]["code"], -32700)
        self.assertEqual(frames2[1][1], "content-length")
        self.assertEqual(frames2[1][0], {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_malformed_utf8_header_name_and_content_length_line_framing(self):
        p1 = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        p2 = b'{"jsonrpc":"2.0","id":2,"method":"ping"}'
        self.assertEqual(len(p1), 40)
        self.assertEqual(len(p2), 40)

        # Repro case 1: non-UTF-8 byte inside header name before valid Content-Length.
        # Must emit ONE Content-Length-framed -32700 error, discard p1 without executing it,
        # and then respond ONLY to p2 (id: 2) with Content-Length framing.
        repro1 = (
            b"Content-Typ\xff: json\r\n"
            b"Content-Length: 40\r\n\r\n"
            + p1
            + b"Content-Length: 40\r\n\r\n"
            + p2
        )
        proc1 = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
            input=repro1,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr.decode("utf-8", errors="replace"))
        self.assertTrue(proc1.stdout.startswith(b"Content-Length:"))
        out1 = io.BytesIO(proc1.stdout)
        frames1 = []
        while True:
            text, framing = AdeptoryMcpServer._read_framed_message(out1)
            if text is None:
                break
            frames1.append((json.loads(text), framing))
        self.assertEqual(len(frames1), 2)
        self.assertEqual(frames1[0][1], "content-length")
        self.assertEqual(frames1[0][0]["error"]["code"], -32700)
        self.assertEqual(frames1[1][1], "content-length")
        self.assertEqual(frames1[1][0], {"jsonrpc": "2.0", "id": 2, "result": {}})

        # Repro case 2a: non-UTF-8 byte on Content-Length value line with orphaned body.
        # Must emit only Content-Length-framed -32700 error(s), never newline-framed output,
        # and must not execute p1.
        repro2a = b"Content-Length: 40\xff\r\n\r\n" + p1
        proc2a = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
            input=repro2a,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc2a.returncode, 0, proc2a.stderr.decode("utf-8", errors="replace"))
        self.assertTrue(proc2a.stdout.startswith(b"Content-Length:"))
        out2a = io.BytesIO(proc2a.stdout)
        frames2a = []
        while True:
            text, framing = AdeptoryMcpServer._read_framed_message(out2a)
            if text is None:
                break
            frames2a.append((json.loads(text), framing))
        self.assertGreaterEqual(len(frames2a), 1)
        for payload, framing in frames2a:
            self.assertEqual(framing, "content-length")
            self.assertEqual(payload["error"]["code"], -32700)
            self.assertIsNone(payload["id"])

        # Repro case 2b: non-UTF-8 byte on Content-Length header name or value followed by next frame.
        for bad_line in (b"Content-Length: 40\xff\r\n\r\n", b"Content-Length\xff: 40\r\n\r\n"):
            with self.subTest(bad_line=bad_line):
                stream = bad_line + b"Content-Length: 40\r\n\r\n" + p2
                proc2b = subprocess.run(
                    [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
                    input=stream,
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(proc2b.returncode, 0, proc2b.stderr.decode("utf-8", errors="replace"))
                self.assertTrue(proc2b.stdout.startswith(b"Content-Length:"))
                out2b = io.BytesIO(proc2b.stdout)
                frames2b = []
                while True:
                    text, framing = AdeptoryMcpServer._read_framed_message(out2b)
                    if text is None:
                        break
                    frames2b.append((json.loads(text), framing))
                self.assertEqual(len(frames2b), 2)
                self.assertEqual(frames2b[0][1], "content-length")
                self.assertEqual(frames2b[0][0]["error"]["code"], -32700)
                self.assertEqual(frames2b[1][1], "content-length")
                self.assertEqual(frames2b[1][0], {"jsonrpc": "2.0", "id": 2, "result": {}})

        # Existing newline-delimited non-UTF-8 JSON still emits newline-framed -32700 and recovers.
        bad_newline = b'{"jsonrpc":"2.0","id":1,"method":"\xff"}\n' + p2 + b"\n"
        proc_nl = subprocess.run(
            [sys.executable, "-m", "core.mcp_server", "--root", str(self.root), "--read-only"],
            input=bad_newline,
            cwd=str(REPO_ROOT),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc_nl.returncode, 0, proc_nl.stderr.decode("utf-8", errors="replace"))
        self.assertFalse(proc_nl.stdout.startswith(b"Content-Length:"))
        out_nl = io.BytesIO(proc_nl.stdout)
        frames_nl = []
        while True:
            text, framing = AdeptoryMcpServer._read_framed_message(out_nl)
            if text is None:
                break
            frames_nl.append((json.loads(text), framing))
        self.assertEqual(len(frames_nl), 2)
        self.assertEqual(frames_nl[0][1], "newline")
        self.assertEqual(frames_nl[0][0]["error"]["code"], -32700)
        self.assertEqual(frames_nl[1][1], "newline")
        self.assertEqual(frames_nl[1][0], {"jsonrpc": "2.0", "id": 2, "result": {}})


if __name__ == "__main__":
    unittest.main()
