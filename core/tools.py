"""Portable tool schemas and policy-gated tool dispatch."""
from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import uuid

from .model import KitError, Observation
from .rules import check_consequences
from .select import is_adopted
from .transport_policy import (
    allows_adoption_carryover,
    enforce_tool_access,
    get_policy,
    receipt_origin_for,
)


TOOL_ORDER = (
    "adeptory_build",
    "adeptory_library",
    "adeptory_propose",
    "adeptory_source",
    "adeptory_lookup",
    "adeptory_note",
    "adeptory_check",
)


def encode_json(value):
    if hasattr(value, "to_dict"):
        value = value.to_dict()
    return json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        default=lambda item: asdict(item) if is_dataclass(item) else str(item),
    )


def _record_schema(properties, required):
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _all_tool_specs(transport="hermes"):
    policy = get_policy(transport)
    text = {"type": "string"}
    strings = {"type": "array", "items": text}

    build_ops = [
        op for op in ("start", "status", "plan", "progress", "bundle", "refresh_profile", "question", "finish")
        if op in policy.build_operations
    ]
    library_ops = [
        op for op in ("document", "document_read", "entry", "search", "read", "status", "import")
        if op in policy.library_operations
    ]

    source_schema = {
        "type": "object",
        "properties": {
            "id": text,
            "url": text,
            "title": text,
            "retrieved_at": text,
            "excerpt": text,
            "locator": text,
            "retrieval_tool": text,
            "effective_or_published": {"type": ["string", "null"], "description": "ISO date/timestamp or null when unavailable"},
            "quality": {"type": "string", "enum": ["primary", "secondary", "user", "unknown"]},
            "limitations": strings,
            "jurisdiction": {"type": ["string", "null"]},
            "receipt": {"type": "object"},
        },
        "required": ["id", "url", "title", "retrieved_at", "excerpt", "locator", "retrieval_tool"],
        "additionalProperties": False,
    }
    claim = _record_schema(
        {
            "id": text,
            "text": text,
            "source_ids": strings,
            "support": {"type": "string", "enum": ["supported", "partial", "contradicted", "unverified"]},
            "review": {"type": "object"},
            "contradictions": strings,
            "inference": {"type": "boolean"},
        },
        ["id", "text", "source_ids"],
    )
    workflow = _record_schema(
        {
            "id": text,
            "instruction": text,
            "reason": text,
            "evidence_requirements": strings,
            "exceptions": strings,
            "priority": text,
            "consequence": text,
            "claim_ids": strings,
            "keywords": strings,
        },
        ["id", "instruction", "reason", "evidence_requirements", "exceptions", "priority", "consequence", "claim_ids"],
    )
    capability = _record_schema(
        {
            "id": text,
            "readiness": {"type": "string", "enum": ["available", "configurable", "build-required", "missing"]},
            "why": text,
            "inputs": strings,
            "outputs": strings,
            "access": strings,
            "setup": strings,
            "verification": text,
        },
        ["id", "readiness", "why", "inputs", "outputs", "access", "setup", "verification"],
    )
    data_mapping = _record_schema(
        {
            "key": text,
            "meaning": text,
            "mechanism": text,
            "decision": text,
            "priority": text,
            "consequence": text,
            "exceptions": strings,
            "evidence": {
                "type": "array",
                "items": text,
                "description": "Existing source, claim or workflow IDs supporting this mapping",
            },
        },
        ["key", "meaning", "mechanism", "decision", "priority", "consequence", "exceptions", "evidence"],
    )

    build_data = {
        "type": "object",
        "description": "Plan fields: outcomes, requirements, questions, tasks. Completed tasks require evidence.",
    }
    if transport == "hermes":
        build_data["properties"] = {
            "native_receipt_id": text,
            "native_completion_receipt_id": text,
            "native_verification": {
                "type": "object",
                "description": "Independent comparison of the actual generated-profile task; actual_result is the exact final stream result text.",
                "properties": {
                    **{key: text for key in (
                        "input", "input_provenance", "actual_result",
                        "expected_result", "expected_provenance", "comparison",
                    )},
                    "independent": {"type": "boolean"},
                    "passed": {"type": "boolean"},
                },
                "required": [
                    "input", "input_provenance", "actual_result", "expected_result",
                    "expected_provenance", "comparison", "independent", "passed",
                ],
                "additionalProperties": False,
            },
        }

    build_properties = {
        "operation": {"type": "string", "enum": build_ops},
        "goal": text,
        "subject": text,
        "scope": {
            "type": "object",
            "properties": {
                "delivery": {
                    "type": "string",
                    "enum": ["profile", "current-chat"],
                    "description": "Default profile creates a separate installed specialist.",
                },
            },
        },
        "kit_id": text,
        "data": build_data,
    }
    if transport == "hermes":
        build_properties["profile_name"] = text

    library_properties = {
        "operation": {"type": "string", "enum": library_ops},
        "kit_id": text,
        "query": text,
        "entry_id": text,
        "document_id": text,
        "offset": {"type": "integer", "minimum": 0},
        "chars": {"type": "integer", "minimum": 1, "maximum": 20000},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10},
    }
    if any(op in library_ops for op in ("document", "entry")):
        library_properties["data"] = {"type": "object"}
    if "import" in library_ops:
        library_properties["filename"] = {
            "type": "string",
            "description": "Prepared UTF-8 corpus JSON relative to this workspace library/imports",
        }

    note_properties = {"text": text, "evidence": text, "keywords": strings}
    check_properties = {
        "action": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["delete", "remove", "unlink", "read"]},
                "asset": text,
            },
            "required": ["operation", "asset"],
            "additionalProperties": False,
            "description": "Exact proposed operation and asset; this tool performs no action",
        },
    }
    if transport != "hermes":
        note_properties["kit_id"] = text
        note_properties["session_id"] = text
        check_properties["kit_id"] = text
        check_properties["session_id"] = text

    fields = {
        "adeptory_build": build_properties,
        "adeptory_library": library_properties,
        "adeptory_propose": {
            "data": _record_schema(
                {
                    "id": text,
                    "goal": text,
                    "subject": text,
                    "version": {"type": "integer"},
                    "schema_version": {"type": "integer", "enum": [1]},
                    "fixture": {"type": "boolean"},
                    "scope": {"type": "object"},
                    "sources": {"type": "array", "items": source_schema},
                    "claims": {"type": "array", "items": claim},
                    "workflow": {"type": "array", "items": workflow},
                    "capabilities": {"type": "array", "items": capability},
                    "data_map": {"type": "array", "items": data_mapping},
                    "pending_choices": strings,
                    "adoption": {"type": "object", "description": "Keep status proposed and origin none; model tools cannot adopt"},
                    "rules": {"type": "array", "items": {"type": "object"}},
                    "gaps": strings,
                },
                ["id"],
            ),
        },
        "adeptory_source": {"kit_id": text, "data": source_schema},
        "adeptory_lookup": {
            "kit_id": text,
            "section": {
                "type": "string",
                "enum": [
                    "summary", "sources", "claims", "workflow", "capabilities",
                    "data_map", "rules", "scope", "pending_choices", "gaps", "adoption",
                ],
            },
            "record_id": text,
            "offset": {"type": "integer"},
            "limit": {"type": "integer"},
            "excerpt_offset": {"type": "integer"},
        },
        "adeptory_note": note_properties,
        "adeptory_check": check_properties,
    }

    descriptions = {
        "adeptory_build": (
            "Build a specialist from an ordinary goal. Start then persist outcomes, knowledge requirements, "
            "questions and construction tasks with plan; resume with progress. Research authority and instructional material proactively."
        ),
        "adeptory_library": (
            "Build/search this workspace's specialist library. document preserves full retrieved text with authority, "
            "role, dates and license. entry stores authored knowledge with exact source passages, applicability, "
            "exceptions and dependencies. search/read return intact entries and source freshness."
        ),
        "adeptory_propose": (
            "Create a kit with id/goal/subject, or update selected fields with id/current version. "
            "Omitted fields stay unchanged. Model tools cannot adopt packages."
        ),
        "adeptory_source": "Record a retrieved primary source with evidence and provenance.",
        "adeptory_lookup": "Read package data by kit ID or list available packages.",
        "adeptory_note": "Record an expiring unverified observation with evidence for the active subject.",
        "adeptory_check": "Check declared asset-removal consequences against observation leads.",
    }
    if transport == "mcp-readonly":
        descriptions["adeptory_library"] = (
            "Search and read this workspace's specialist library in read-only mode "
            "(search, read, document_read, status)."
        )

    required_map = {
        "adeptory_library": ["operation", "kit_id"],
        "adeptory_propose": ["data"],
        "adeptory_source": ["kit_id", "data"],
        "adeptory_note": ["text", "evidence"],
        "adeptory_check": ["action"],
    }

    schemas = []
    for name in TOOL_ORDER:
        if name not in policy.tools:
            continue
        schemas.append({
            "name": name,
            "description": descriptions[name],
            "parameters": {
                "type": "object",
                "properties": deepcopy(fields[name]),
                "required": list(required_map.get(name, [])),
                "additionalProperties": False,
            },
        })
    return schemas


def tool_schemas(transport="hermes"):
    """Return portable tool schemas filtered by the transport's policy."""
    return _all_tool_specs(transport)


def mcp_tool_schemas(transport="mcp-readonly"):
    """Return MCP-format tool definitions (inputSchema) for a transport."""
    return [
        {
            "name": spec["name"],
            "description": spec["description"],
            "inputSchema": spec["parameters"],
        }
        for spec in _all_tool_specs(transport)
    ]


class ToolDispatcher:
    """Policy-gated portable dispatcher shared by Hermes and MCP transports."""

    def __init__(
        self,
        *,
        store,
        library,
        builder,
        notes,
        transport="hermes",
        session_store=None,
        get_session=None,
        mounted_resolver=None,
        build_hooks=None,
    ):
        self.policy = get_policy(transport)
        self.transport = transport
        self.store = store
        self.library = library
        self.builder = builder
        self.notes = notes
        self.session_store = session_store
        self._get_session = get_session
        self._mounted_resolver = mounted_resolver
        self._build_hooks = build_hooks or {}

    def summary(self, kit):
        result = self.builder.status(kit.id)
        result.pop("provenance", None)
        result.pop("tools", None)
        result.pop("scope", None)
        result["record_ids"] = {
            name: [item.id for item in getattr(kit, name)]
            for name in ("sources", "claims", "workflow", "capabilities")
        }
        return result

    def _session_state(self, session_id):
        if not session_id:
            return {}
        if self._get_session is not None:
            return self._get_session(session_id)
        if self.session_store is not None:
            return self.session_store.load(session_id)
        return {}

    def visible_kit(self, kit_id, session_id):
        kit = self.store.load(kit_id)
        if kit.fixture:
            if self.transport != "hermes":
                raise KitError("evaluation fixtures are unavailable on this transport")
            active = self._session_state(session_id)
            if active.get("kit_id") != kit.id or active.get("subject") != kit.subject or not is_adopted(kit):
                raise KitError("evaluation fixtures are unavailable to unmounted builder sessions")
        return kit

    def _resolve_mounted(self, session_id, kit_id=None):
        if self._mounted_resolver is not None:
            return self._mounted_resolver(session_id)
        state = self._session_state(session_id)
        resolved_kit_id = kit_id or state.get("kit_id")
        if not resolved_kit_id:
            raise KitError("mount an adopted kit through the local adeptory CLI or pass an adopted kit_id")
        kit = self.store.load(resolved_kit_id)
        if kit.fixture:
            raise KitError("evaluation fixtures are unavailable on this transport")
        if not is_adopted(kit):
            raise KitError("mounted kit version requires renewed adoption")
        if not self.library.matches_fingerprint(kit.id, kit.scope.get("library_fingerprint")):
            raise KitError("specialist library changed; review and activate the current guidance")
        subject = state.get("subject") if not kit_id else kit.subject
        if subject != kit.subject:
            raise KitError("mounted subject differs from current kit")
        return kit, {**state, "kit_id": kit.id, "subject": kit.subject}

    def _record_note(self, kit, text, evidence, keywords):
        now = datetime.now(timezone.utc)
        origin = "model-tool-unverified" if self.transport == "hermes" else "mcp-tool-unverified"
        return self.notes.add(
            Observation(
                uuid.uuid4().hex,
                kit.id,
                kit.subject,
                text,
                evidence,
                origin,
                now.isoformat(),
                (now + timedelta(days=30)).isoformat(),
                keywords,
            )
        )

    def dispatch(self, name, args, session_id=None):
        """Execute a tool call and return a Python dict/list result (raises KitError on failure)."""
        if not isinstance(args, dict):
            raise KitError("tool arguments must be an object")
        if any(key in args for key in ("adoption", "origin", "actor", "fixture_harness")):
            raise KitError("adoption metadata belongs to the user command path")
        enforce_tool_access(self.transport, name, args)

        carryover = allows_adoption_carryover(self.transport)
        origin_tag = receipt_origin_for(self.transport)

        if name == "adeptory_build":
            operation = args.get("operation", "status")
            if operation == "start":
                raw_scope = args.get("scope")
                if raw_scope is not None and not isinstance(raw_scope, dict):
                    raise KitError("scope must be an object")
                scope = dict(raw_scope or {})
                default_delivery = "profile" if self.transport == "hermes" else "current-chat"
                scope.setdefault("delivery", default_delivery)
                if scope["delivery"] not in {"profile", "current-chat"}:
                    raise KitError("scope.delivery must be profile or current-chat")
                kit = self.builder.start(args["goal"], args["subject"], scope)
                on_start = self._build_hooks.get("start")
                if on_start is not None:
                    return on_start(kit, scope, session_id)
                return {
                    **kit.to_dict(),
                    "construction": self.builder.plans.progress(kit.id),
                    "receipt_origin": origin_tag,
                }
            if operation in ("plan", "progress", "bundle", "refresh_profile", "finish", "question"):
                kit = self.visible_kit(args["kit_id"], session_id)
                if kit.fixture:
                    raise KitError("builder tools cannot modify evaluation fixtures")
                if operation == "plan":
                    data = args.get("data")
                    if not isinstance(data, dict):
                        raise KitError("build plan data must be an object")
                    questions = data.get("questions", [])
                    if not isinstance(questions, list) or any(not isinstance(q, dict) for q in questions):
                        raise KitError("build plan questions must be a list of objects")
                    tasks = data.get("tasks", [])
                    if not isinstance(tasks, list) or any(not isinstance(t, dict) for t in tasks):
                        raise KitError("build plan tasks must be a list of objects")
                    on_plan = self._build_hooks.get("plan")
                    if on_plan is not None:
                        return on_plan(kit, data, session_id)
                    existing_questions = {q["id"]: q for q in self.builder.plans.read(kit.id)["questions"]}
                    for question in questions:
                        old = existing_questions.get(question.get("id"), {})
                        resolution = question.get("resolution")
                        if resolution and resolution != old.get("resolution") and (
                            question.get("requires_user")
                            or old.get("requires_user")
                            or (isinstance(resolution, dict) and resolution.get("origin") == "native-user-response")
                        ):
                            raise KitError(
                                "Record a required user answer through the native clarify question; "
                                "model text cannot supply human provenance."
                            )
                        if old.get("resolution") and question.get("question") != old.get("question"):
                            raise KitError(
                                "Use a new question ID for a changed question; "
                                "its earlier answer belongs to the original question."
                            )
                    if any(t.get("id") == "install-profile" and t.get("status") == "complete" for t in tasks):
                        raise KitError("finish verifies the installed profile and completes its delivery task")
                    result = self.builder.plans.update(kit.id, data)
                    return {**result, "receipt_origin": origin_tag}
                if operation == "progress":
                    on_progress = self._build_hooks.get("progress")
                    if on_progress is not None:
                        return on_progress(kit, session_id)
                    return {**self.builder.plans.progress(kit.id), "receipt_origin": origin_tag}
                hook = self._build_hooks.get(operation)
                if hook is None:
                    raise KitError(f"adeptory_build operation '{operation}' is not available on transport {self.transport}")
                return hook(kit, args, session_id)
            return self.summary(self.visible_kit(args["kit_id"], session_id))

        if name == "adeptory_library":
            kit = self.visible_kit(args["kit_id"], session_id)
            if kit.fixture:
                raise KitError("builder tools cannot access evaluation fixture libraries")
            operation = args["operation"]
            if operation == "document":
                result = self.library.document(kit.id, args["data"])
                payload = {**result, "kit_version": self.store.load(kit.id).version}
                if self.transport != "hermes":
                    payload["receipt_origin"] = origin_tag
                return payload
            if operation == "entry":
                result = self.library.entry(kit.id, args["data"])
                payload = {**result, "kit_version": self.store.load(kit.id).version}
                if self.transport != "hermes":
                    payload["receipt_origin"] = origin_tag
                return payload
            if operation == "search":
                return self.library.search(kit.id, args["query"], args.get("limit", 5))
            if operation == "read":
                return self.library.read(kit.id, args["entry_id"])
            if operation == "document_read":
                return self.library.document_read(
                    kit.id, args["document_id"], args.get("offset", 0), args.get("chars", 12000)
                )
            if operation == "status":
                return self.library.status(kit.id)
            if operation == "import":
                result = self.library.import_batch(kit.id, args["filename"], args.get("limit", 10))
                payload = {**result, "kit_version": self.store.load(kit.id).version}
                if self.transport != "hermes":
                    payload["receipt_origin"] = origin_tag
                return payload
            raise KitError("library supports document, document_read, entry, search, read and status")

        if name == "adeptory_propose":
            data = args["data"]
            if not isinstance(data, dict) or data.get("fixture"):
                raise KitError("proposals require a content object; the isolated harness owns fixtures")
            if data.get("id") and self.store._kit_path(data["id"]).exists() and self.store.load(data["id"]).fixture:
                raise KitError("model builder tools cannot revise evaluation fixtures")
            saved = self.builder.propose(
                data,
                allow_adoption_carryover=carryover,
                author_transport=self.transport,
            )
            result = self.summary(saved)
            if self.transport != "hermes":
                result["receipt_origin"] = origin_tag
            return result

        if name == "adeptory_source":
            if self.store.load(args["kit_id"]).fixture:
                raise KitError("model builder tools cannot write evaluation fixture sources")
            saved = self.builder.source(
                args["kit_id"],
                args["data"],
                allow_adoption_carryover=carryover,
                author_transport=self.transport,
            )
            result = self.summary(saved)
            if self.transport != "hermes":
                result["receipt_origin"] = origin_tag
            return result

        if name == "adeptory_lookup":
            if not args.get("kit_id"):
                active = self._session_state(session_id).get("kit_id") if session_id else None
                return [
                    self.summary(k)
                    for k in self.store.list()
                    if not k.fixture or (self.transport == "hermes" and k.id == active)
                ]
            kit = self.visible_kit(args["kit_id"], session_id)
            on_lookup = self._build_hooks.get("lookup")
            if on_lookup is not None:
                on_lookup(kit, session_id)
            section = args.get("section", "summary")
            if section == "summary":
                return self.summary(kit)
            data = kit.to_dict()
            if section not in {
                "sources", "claims", "workflow", "capabilities",
                "data_map", "rules", "scope", "pending_choices", "gaps", "adoption",
            }:
                raise KitError("unknown package section")
            records = data[section]
            if isinstance(records, list):
                if args.get("record_id"):
                    records = [r for r in records if isinstance(r, dict) and r.get("id") == args["record_id"]]
                offset, limit = args.get("offset", 0), args.get("limit", 1)
                if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
                    raise KitError("offset must be nonnegative and limit between 1 and 5")
                total = len(records)
                records = records[offset:offset + limit]
                if section == "sources":
                    for record in records:
                        excerpt = record["excerpt"]
                        start = args.get("excerpt_offset", 0)
                        if type(start) is not int or start < 0:
                            raise KitError("excerpt_offset must be nonnegative")
                        record["excerpt"] = excerpt[start:start + 1500]
                        record["excerpt_window"] = {
                            "offset": start,
                            "total_chars": len(excerpt),
                            "returned_chars": len(record["excerpt"]),
                        }
                return {"id": kit.id, "version": kit.version, "section": section, "total": total, "records": records}
            return {"id": kit.id, "version": kit.version, "section": section, "value": records}

        effective_session = args.get("session_id") or session_id
        explicit_kit_id = args.get("kit_id") if self.transport != "hermes" else None
        kit, state = self._resolve_mounted(effective_session, kit_id=explicit_kit_id)

        if name == "adeptory_note":
            keywords = args.get("keywords", [])
            if not isinstance(keywords, list) or any(not isinstance(item, str) for item in keywords):
                raise KitError("keywords must be a list of strings")
            payload = asdict(self._record_note(kit, args["text"], args["evidence"], keywords))
            if self.transport != "hermes":
                payload["receipt_origin"] = origin_tag
            return payload

        if name == "adeptory_check":
            action = args.get("action")
            if not isinstance(action, dict):
                raise KitError("action must be an object")
            observations = self.notes.relevant(kit.id, state["subject"], encode_json(action))
            payload = asdict(check_consequences(kit, action, observations))
            if self.transport != "hermes":
                payload["receipt_origin"] = origin_tag
            return payload

        raise KitError("unknown Adeptory tool")

    def call_json(self, name, args, session_id=None):
        """Run dispatch and return a JSON string with structured gap errors."""
        try:
            return encode_json(self.dispatch(name, args, session_id=session_id))
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
            return encode_json({"error": str(exc), "status": "gap"})
