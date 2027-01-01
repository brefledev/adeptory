"""Explicit per-transport operation and provenance policy."""
from dataclasses import dataclass

from .model import KitError

TRANSPORTS = ("hermes", "cli-human", "mcp-readonly", "mcp-controlled")
RECEIPT_ORIGINS = ("hook-observed", "self-reported")

HUMAN_ONLY_OPERATIONS = frozenset({"adopt", "activate", "mount", "choose", "dismiss"})
MCP_EXCLUDED_BUILD_OPERATIONS = frozenset({"bundle", "refresh_profile", "finish", "question"})

ALL_BUILD_OPERATIONS = frozenset({
    "start", "status", "plan", "progress", "bundle", "refresh_profile", "question", "finish",
})
MCP_CONTROLLED_BUILD_OPERATIONS = frozenset({"start", "status", "plan", "progress"})

ALL_LIBRARY_OPERATIONS = frozenset({
    "document", "document_read", "entry", "search", "read", "status", "import",
})
READONLY_LIBRARY_OPERATIONS = frozenset({"document_read", "search", "read", "status"})

ALL_TOOLS = frozenset({
    "adeptory_build",
    "adeptory_library",
    "adeptory_propose",
    "adeptory_source",
    "adeptory_lookup",
    "adeptory_note",
    "adeptory_check",
})
MCP_READONLY_TOOLS = frozenset({"adeptory_lookup", "adeptory_library", "adeptory_check"})


@dataclass(frozen=True)
class TransportPolicy:
    transport: str
    receipt_origin: str
    allow_adoption_carryover: bool
    human_operations: frozenset[str]
    tools: frozenset[str]
    build_operations: frozenset[str]
    library_operations: frozenset[str]
    resources_readable: bool


POLICIES = {
    "hermes": TransportPolicy(
        transport="hermes",
        receipt_origin="hook-observed",
        allow_adoption_carryover=True,
        human_operations=frozenset({
            "welcome", "help", "list", "review", "why", "build",
            "adopt", "activate", "mount", "choose", "dismiss",
        }),
        tools=ALL_TOOLS,
        build_operations=ALL_BUILD_OPERATIONS,
        library_operations=ALL_LIBRARY_OPERATIONS,
        resources_readable=True,
    ),
    "cli-human": TransportPolicy(
        transport="cli-human",
        receipt_origin="self-reported",
        allow_adoption_carryover=False,
        human_operations=frozenset({
            "list", "review", "why", "adopt", "activate", "mount", "choose", "dismiss",
            "check", "doctor", "export", "validate", "eval", "upgrade-profile", "init-harness",
        }),
        tools=frozenset(),
        build_operations=frozenset(),
        library_operations=frozenset(),
        resources_readable=True,
    ),
    "mcp-readonly": TransportPolicy(
        transport="mcp-readonly",
        receipt_origin="self-reported",
        allow_adoption_carryover=False,
        human_operations=frozenset(),
        tools=MCP_READONLY_TOOLS,
        build_operations=frozenset(),
        library_operations=READONLY_LIBRARY_OPERATIONS,
        resources_readable=True,
    ),
    "mcp-controlled": TransportPolicy(
        transport="mcp-controlled",
        receipt_origin="self-reported",
        allow_adoption_carryover=False,
        human_operations=frozenset(),
        tools=ALL_TOOLS,
        build_operations=MCP_CONTROLLED_BUILD_OPERATIONS,
        library_operations=ALL_LIBRARY_OPERATIONS,
        resources_readable=True,
    ),
}


def get_policy(transport: str) -> TransportPolicy:
    policy = POLICIES.get(transport)
    if policy is None:
        raise KitError(f"unsupported transport: {transport}")
    return policy


def receipt_origin_for(transport: str) -> str:
    return get_policy(transport).receipt_origin


def allows_adoption_carryover(transport: str) -> bool:
    return get_policy(transport).allow_adoption_carryover


def enforce_human_operation(transport: str, operation: str) -> None:
    policy = get_policy(transport)
    op = str(operation).casefold()
    if transport in ("mcp-readonly", "mcp-controlled") and op in HUMAN_ONLY_OPERATIONS:
        raise KitError(
            f"transport {transport} refuses human-only operation '{op}'; "
            "use the local adeptory CLI or verified local host command"
        )
    if op not in policy.human_operations:
        raise KitError(f"operation '{op}' is not permitted for transport {transport}")


def enforce_tool_access(transport: str, tool_name: str, args: dict | None = None) -> None:
    policy = get_policy(transport)
    args = args if isinstance(args, dict) else {}
    normalized = str(tool_name)
    # Reject disguised human-only commands invoked as tool names or operations.
    bare = normalized.removeprefix("adeptory_")
    if bare in HUMAN_ONLY_OPERATIONS:
        raise KitError(
            f"transport {transport} refuses human-only operation '{bare}' on tool interface; "
            "use the local adeptory CLI or verified local host command"
        )
    operation = args.get("operation")
    if isinstance(operation, str) and operation.casefold() in HUMAN_ONLY_OPERATIONS:
        raise KitError(
            f"transport {transport} refuses human-only operation '{operation}' on tool '{normalized}'"
        )
    if normalized not in policy.tools:
        if normalized in ALL_TOOLS:
            raise KitError(f"tool '{normalized}' is not permitted for transport {transport}")
        raise KitError("unknown Adeptory tool")
    if normalized == "adeptory_build":
        op = args.get("operation", "status")
        if transport in ("mcp-readonly", "mcp-controlled") and op in MCP_EXCLUDED_BUILD_OPERATIONS:
            raise KitError(
                f"transport {transport} refuses privileged adeptory_build operation '{op}'"
            )
        if op not in policy.build_operations:
            if transport == "hermes":
                raise KitError("build supports start, status, plan, progress, bundle, refresh_profile, question and finish")
            raise KitError(f"adeptory_build operation '{op}' is not permitted for transport {transport}")
    elif normalized == "adeptory_library":
        op = args.get("operation")
        if op not in policy.library_operations:
            if transport == "hermes":
                raise KitError("library supports document, document_read, entry, search, read and status")
            raise KitError(f"adeptory_library operation '{op}' is not permitted for transport {transport}")
