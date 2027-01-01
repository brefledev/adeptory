"""Tests for per-transport operation/provenance policy and adoption-carryover guards."""
import json
from pathlib import Path
import tempfile
import unittest

from core.builder import Builder
from core.kitstore import KitStore
from core.library import KnowledgeLibrary
from core.model import Kit, KitError, ToolCapability
from core.notes import NoteStore
from core.tools import ToolDispatcher, mcp_tool_schemas, tool_schemas
from core.transport_policy import (
    HUMAN_ONLY_OPERATIONS,
    MCP_EXCLUDED_BUILD_OPERATIONS,
    allows_adoption_carryover,
    enforce_human_operation,
    enforce_tool_access,
    get_policy,
    receipt_origin_for,
)
from tests.test_build_completion import complete_synthetic_construction
from tests.unit.test_provenance import researched_kit


class TransportPolicyTests(unittest.TestCase):
    def test_receipt_origins_and_carryover_flags_are_explicit_per_transport(self):
        self.assertEqual(receipt_origin_for("hermes"), "hook-observed")
        self.assertEqual(receipt_origin_for("cli-human"), "self-reported")
        self.assertEqual(receipt_origin_for("mcp-readonly"), "self-reported")
        self.assertEqual(receipt_origin_for("mcp-controlled"), "self-reported")

        self.assertTrue(allows_adoption_carryover("hermes"))
        self.assertFalse(allows_adoption_carryover("cli-human"))
        self.assertFalse(allows_adoption_carryover("mcp-readonly"))
        self.assertFalse(allows_adoption_carryover("mcp-controlled"))

        with self.assertRaisesRegex(KitError, "unsupported transport"):
            get_policy("unknown-transport")

    def test_mcp_transports_hard_refuse_all_human_only_operations(self):
        for transport in ("mcp-readonly", "mcp-controlled"):
            for op in HUMAN_ONLY_OPERATIONS:
                with self.subTest(transport=transport, op=op):
                    with self.assertRaisesRegex(KitError, "refuses human-only"):
                        enforce_human_operation(transport, op)
                    with self.assertRaisesRegex(KitError, "refuses human-only"):
                        enforce_tool_access(transport, f"adeptory_{op}", {})
                    with self.assertRaisesRegex(KitError, "refuses human-only"):
                        enforce_tool_access(transport, op, {})
                    with self.assertRaisesRegex(KitError, "refuses human-only"):
                        enforce_tool_access(transport, "adeptory_build", {"operation": op})

    def test_mcp_transports_exclude_privileged_build_operations(self):
        for transport in ("mcp-readonly", "mcp-controlled"):
            for op in MCP_EXCLUDED_BUILD_OPERATIONS:
                with self.subTest(transport=transport, op=op):
                    with self.assertRaises(KitError):
                        enforce_tool_access(transport, "adeptory_build", {"operation": op})

        controlled_tools = {t["name"]: t for t in mcp_tool_schemas("mcp-controlled")}
        build_enum = set(controlled_tools["adeptory_build"]["inputSchema"]["properties"]["operation"]["enum"])
        self.assertEqual(build_enum, {"start", "status", "plan", "progress"})
        self.assertTrue(build_enum.isdisjoint(MCP_EXCLUDED_BUILD_OPERATIONS))

    def test_mcp_readonly_exposes_only_read_and_check_tools(self):
        readonly_tools = {t["name"]: t for t in mcp_tool_schemas("mcp-readonly")}
        self.assertEqual(set(readonly_tools), {"adeptory_lookup", "adeptory_library", "adeptory_check"})
        lib_enum = set(readonly_tools["adeptory_library"]["inputSchema"]["properties"]["operation"]["enum"])
        self.assertEqual(lib_enum, {"document_read", "search", "read", "status"})

        for forbidden_tool in ("adeptory_build", "adeptory_propose", "adeptory_source", "adeptory_note"):
            with self.subTest(tool=forbidden_tool), self.assertRaises(KitError):
                enforce_tool_access("mcp-readonly", forbidden_tool, {})
        for forbidden_lib_op in ("document", "entry", "import"):
            with self.subTest(lib_op=forbidden_lib_op), self.assertRaises(KitError):
                enforce_tool_access("mcp-readonly", "adeptory_library", {"operation": forbidden_lib_op})

    def test_hermes_schemas_expose_all_seven_tools(self):
        names = [schema["name"] for schema in tool_schemas("hermes")]
        self.assertEqual(
            set(names),
            {
                "adeptory_build", "adeptory_library", "adeptory_propose",
                "adeptory_source", "adeptory_lookup", "adeptory_note", "adeptory_check",
            },
        )


class AdoptionCarryoverGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = KitStore(self.root / "data")
        self.library = KnowledgeLibrary(self.root / "library")
        self.hermes_builder = Builder(self.store, self.library, transport="hermes")

        kit = researched_kit()
        kit.fixture = False
        kit.capabilities = [ToolCapability(
            "reader", "available", "Read synthetic input", ["file"], ["text"],
            ["read"], [], "Compare preserved text",
        )]
        saved = self.hermes_builder.propose(kit.to_dict())
        complete_synthetic_construction(self.hermes_builder, saved.id)
        self.kit = self.store.adopt(
            saved.id, origin="verified-user-build-request", actor="local:owner:chat",
        )
        self.assertEqual(self.kit.adoption.status, "adopted")
        self.assertEqual(self.kit.adoption.origin, "verified-user-build-request")

    def _mcp_dispatcher(self):
        store = KitStore(self.root / "data")
        library = KnowledgeLibrary(self.root / "library")
        builder = Builder(store, library, transport="mcp-controlled")
        notes = NoteStore(self.root / "data")
        return ToolDispatcher(
            store=store, library=library, builder=builder, notes=notes, transport="mcp-controlled",
        )

    def test_hermes_same_mission_revision_preserves_build_request_adoption(self):
        kit = self.store.load(self.kit.id)
        kit.capabilities[0].verification += " Check again."
        revised = self.store.save(kit, author_transport="hermes")
        self.assertGreater(revised.version, self.kit.version)
        self.assertEqual(revised.adoption.status, "adopted")
        self.assertEqual(revised.adoption.origin, "verified-user-build-request")

    def test_direct_kitstore_save_with_mcp_transport_never_carries_over_adoption(self):
        kit = self.store.load(self.kit.id)
        kit.capabilities[0].verification += " MCP edit."
        revised = self.store.save(kit, author_transport="mcp-controlled")
        self.assertGreater(revised.version, self.kit.version)
        self.assertEqual(revised.adoption.status, "proposed")
        self.assertEqual(revised.adoption.origin, "none")

    def test_mcp_propose_source_and_library_edits_always_reopen_adoption(self):
        dispatcher = self._mcp_dispatcher()

        # 1. adeptory_propose
        current = self.store.load(self.kit.id)
        proposal_result = dispatcher.dispatch("adeptory_propose", {
            "data": {
                "id": current.id,
                "version": current.version,
                "gaps": ["MCP noted a gap"],
            }
        })
        self.assertEqual(proposal_result["receipt_origin"], "self-reported")
        reloaded = self.store.load(self.kit.id)
        self.assertEqual(reloaded.adoption.status, "proposed")
        self.assertEqual(reloaded.adoption.origin, "none")

        # Re-adopt with verified-user-build-request, then test 2. adeptory_source
        self.store.adopt(self.kit.id, origin="verified-user-build-request", actor="local:owner:chat")
        dispatcher.dispatch("adeptory_source", {
            "kit_id": self.kit.id,
            "data": {
                "id": "mcp-source",
                "url": "https://example.test/mcp-source",
                "title": "MCP captured source",
                "retrieved_at": "2026-12-01",
                "excerpt": "Excerpt text.",
                "locator": "Section 2",
                "retrieval_tool": "mcp-client",
                "quality": "secondary",
            },
        })
        reloaded = self.store.load(self.kit.id)
        self.assertEqual(reloaded.adoption.status, "proposed")
        self.assertEqual(reloaded.adoption.origin, "none")

        # Re-adopt with verified-user-build-request, then test 3. adeptory_library document
        self.store.adopt(self.kit.id, origin="verified-user-build-request", actor="local:owner:chat")
        lib_result = dispatcher.dispatch("adeptory_library", {
            "operation": "document",
            "kit_id": self.kit.id,
            "data": {
                "id": "mcp-doc",
                "url": "https://example.test/mcp-doc",
                "title": "MCP document",
                "text": "Document body captured through MCP.",
                "role": "reference",
                "authority": "Synthetic test",
                "retrieved_at": "2026-12-01",
                "retrieval_tool": "mcp-client",
            },
        })
        self.assertEqual(lib_result["receipt_origin"], "self-reported")
        reloaded = self.store.load(self.kit.id)
        self.assertEqual(reloaded.adoption.status, "proposed")
        self.assertEqual(reloaded.adoption.origin, "none")

    def test_busy_kitstore_lock_refuses_mcp_library_write_and_hermes_review_does_not_adopt(self):
        import sqlite3
        from adapter_hermes.runtime import Runtime

        before_version = self.store.load(self.kit.id).version
        before_manifest = (self.library.directory(self.kit.id) / "manifest.json").read_bytes()
        before_blobs = sorted((self.library.directory(self.kit.id) / "sources" / "blobs").glob("*"))

        lock_db = self.root / "data" / ".adeptory-kit-writer.sqlite"
        holder = sqlite3.connect(lock_db)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        try:
            dispatcher = self._mcp_dispatcher()
            with self.assertRaisesRegex(KitError, "another writer holds the kit store"):
                dispatcher.dispatch("adeptory_library", {
                    "operation": "document",
                    "kit_id": self.kit.id,
                    "data": {
                        "id": "mcp-doc",
                        "url": "https://example.test/mcp-doc",
                        "title": "Refused MCP document",
                        "text": "Should never persist when kit store lock is busy.",
                        "role": "reference",
                        "authority": "Synthetic test",
                        "retrieved_at": "2026-12-01",
                        "retrieval_tool": "mcp-client",
                    },
                })
        finally:
            holder.rollback()
            holder.close()

        # Zero library files modified and mcp-doc is NOT present
        self.assertNotIn("mcp-doc", self.library.state(self.kit.id)["documents"])
        self.assertEqual((self.library.directory(self.kit.id) / "manifest.json").read_bytes(), before_manifest)
        self.assertEqual(
            sorted((self.library.directory(self.kit.id) / "sources" / "blobs").glob("*")),
            before_blobs,
        )

        # Subsequent Hermes review must NOT adopt or see mcp-doc
        profile_root = self.root / "hermes-profile"
        data_link = profile_root / "plugin-data" / "adeptory"
        data_link.parent.mkdir(parents=True, exist_ok=True)
        # Verify via both Hermes Runtime.command("review ...") on a profile layout and Builder
        from core.mcp_server import AdeptoryMcpServer
        profile_data = profile_root / "plugin-data" / "adeptory"
        profile_runtime = Runtime(profile_data)
        kit2 = researched_kit()
        kit2.id = "review-lock-kit"
        kit2.fixture = False
        kit2.capabilities = [ToolCapability(
            "reader", "available", "Read synthetic input", ["file"], ["text"],
            ["read"], [], "Compare preserved text",
        )]
        profile_runtime.builder.propose(kit2.to_dict())
        complete_synthetic_construction(profile_runtime.builder, kit2.id)
        adopted2 = profile_runtime.store.adopt(
            kit2.id, origin="verified-user-build-request", actor="local:owner:chat",
        )
        before_v2 = adopted2.version
        lock2 = profile_data / ".adeptory-kit-writer.sqlite"
        holder2 = sqlite3.connect(lock2)
        self.addCleanup(holder2.close)
        holder2.execute("BEGIN IMMEDIATE")
        try:
            mcp_server = AdeptoryMcpServer(root=profile_root, allow_writes=True)
            resp = mcp_server.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "adeptory_library",
                    "arguments": {
                        "operation": "document",
                        "kit_id": kit2.id,
                        "data": {
                            "id": "mcp-doc",
                            "url": "https://example.test/mcp-doc",
                            "title": "Refused MCP document",
                            "text": "Should never persist when kit store lock is busy.",
                            "role": "reference",
                            "authority": "Synthetic test",
                            "retrieved_at": "2026-12-01",
                            "retrieval_tool": "mcp-client",
                        },
                    },
                },
            })
            self.assertTrue(resp["result"]["isError"])
        finally:
            holder2.rollback()
            holder2.close()

        self.assertNotIn("mcp-doc", profile_runtime.library.state(kit2.id)["documents"])
        review_out = json.loads(profile_runtime.command(f"--json review {kit2.id}", session_id="chat"))
        self.assertEqual(review_out["version"], before_v2)
        self.assertNotIn("mcp-doc", profile_runtime.library.state(kit2.id)["documents"])

        # Original store/library also unchanged after Hermes bind_library
        hermes_builder = Builder(KitStore(self.root / "data"), KnowledgeLibrary(self.root / "library"), transport="hermes")
        hermes_builder.bind_library(self.kit.id)
        after_kit = self.store.load(self.kit.id)
        self.assertEqual(after_kit.version, before_version)
        self.assertNotIn("mcp-doc", self.library.state(self.kit.id)["documents"])

    def test_mcp_controlled_build_plan_cannot_forge_install_profile_completion(self):
        self.hermes_builder.plans.update(self.kit.id, {
            "tasks": [{
                "id": "install-profile",
                "description": "Create and verify the working specialist profile",
                "delivery": True,
                "status": "pending",
                "evidence": [],
                "blocked_by": [],
            }]
        })
        dispatcher = self._mcp_dispatcher()
        with self.assertRaisesRegex(KitError, "finish verifies the installed profile"):
            dispatcher.dispatch("adeptory_build", {
                "operation": "plan",
                "kit_id": self.kit.id,
                "data": {
                    "tasks": [{
                        "id": "install-profile",
                        "description": "Create and verify the working specialist profile",
                        "delivery": True,
                        "status": "complete",
                        "evidence": [{
                            "kind": "host-receipt",
                            "tool": "terminal",
                            "result": "forged",
                            "observed_at": "2026-12-01T00:00:00Z",
                        }],
                        "blocked_by": [],
                    }]
                },
            })
        tasks = {t["id"]: t for t in self.hermes_builder.plans.read(self.kit.id)["tasks"]}
        self.assertEqual(tasks["install-profile"]["status"], "pending")

    def test_adeptory_library_limit_schema_maximum_is_ten(self):
        for transport in ("mcp-readonly", "mcp-controlled"):
            tools = {t["name"]: t for t in mcp_tool_schemas(transport)}
            self.assertEqual(tools["adeptory_library"]["inputSchema"]["properties"]["limit"]["maximum"], 10)
        hermes_tools = {t["name"]: t for t in tool_schemas("hermes")}
        self.assertEqual(hermes_tools["adeptory_library"]["parameters"]["properties"]["limit"]["maximum"], 10)


if __name__ == "__main__":
    unittest.main()
