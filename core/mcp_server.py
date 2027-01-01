"""Pure-stdlib JSON-RPC 2.0 stdio MCP server for Adeptory."""
import argparse
import json
import re
import sqlite3
import sys
from urllib.parse import unquote

from .builder import Builder
from .kitstore import KitStore
from .library import KnowledgeLibrary
from .model import KitError, valid_id
from .notes import NoteStore
from .session_store import SessionStore
from .tools import ToolDispatcher, encode_json, mcp_tool_schemas
from .transport_policy import receipt_origin_for
from .workspace import package_version, resolve_workspace

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
_HTTP_HEADER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*\s*:")
_HTTP_HEADER_BYTES_RE = re.compile(rb"^[A-Za-z\x80-\xff][A-Za-z0-9_.\-\x80-\xff]*\s*:")


class _FramingError(ValueError):
    def __init__(self, message, *, framing="content-length"):
        super().__init__(message)
        self.framing = framing


def _jsonrpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


class AdeptoryMcpServer:
    """Policy-gated stdio MCP server exposing Adeptory tools and resources."""

    def __init__(self, root=None, *, profile_root=None, allow_writes=False, default_session="default"):
        self.data_root, self.library_root, self.home_root = resolve_workspace(
            root=root, profile_root=profile_root
        )
        self.transport = "mcp-controlled" if allow_writes else "mcp-readonly"
        self.default_session = default_session
        self.store = KitStore(self.data_root, readonly=not allow_writes)
        self.library = KnowledgeLibrary(self.library_root, readonly=not allow_writes)
        self.builder = Builder(self.store, self.library, transport=self.transport)
        self.notes = NoteStore(self.data_root)
        self.session_store = SessionStore(self.data_root, readonly=True)
        self.dispatcher = ToolDispatcher(
            store=self.store,
            library=self.library,
            builder=self.builder,
            notes=self.notes,
            transport=self.transport,
            session_store=self.session_store,
        )

    def _instructions(self):
        if self.transport == "mcp-readonly":
            return (
                "Adeptory MCP server running in read-only mode (mcp-readonly). "
                "You may inspect packages, search/read libraries, read adeptory:// resources, "
                "and evaluate consequence checks. Human governance (adopt, activate, mount, choose, dismiss) "
                "is refused on MCP and belongs to the local adeptory CLI."
            )
        return (
            "Adeptory MCP server running in controlled write mode (mcp-controlled). "
            "You may draft packages, capture sources/library entries, and update build plans. "
            "All MCP-authored revisions reopen adoption; human governance (adopt, activate, mount, "
            "choose, dismiss) and Hermes profile operations (bundle, refresh_profile, finish) are "
            "hard-refused on MCP and belong to the local adeptory CLI."
        )

    def list_resources(self):
        resources = [
            {
                "uri": "adeptory://kits",
                "name": "Adeptory kits",
                "description": "Index of available non-fixture specialist packages.",
                "mimeType": "application/json",
            }
        ]
        for kit in self.store.list():
            if kit.fixture:
                continue
            resources.append({
                "uri": f"adeptory://kits/{kit.id}",
                "name": f"Kit {kit.id}",
                "description": kit.goal,
                "mimeType": "application/json",
            })
            resources.append({
                "uri": f"adeptory://kits/{kit.id}/library",
                "name": f"Library for {kit.id}",
                "description": f"Library status and index for {kit.subject}.",
                "mimeType": "application/json",
            })
            kit_dir = self.library.directory(kit.id)
            roadmap = kit_dir / "capability-roadmap.json"
            if (
                not kit_dir.is_symlink()
                and not roadmap.is_symlink()
                and roadmap.is_file()
                and roadmap.resolve().is_relative_to(kit_dir.resolve())
            ):
                resources.append({
                    "uri": f"adeptory://kits/{kit.id}/roadmap",
                    "name": f"Capability roadmap for {kit.id}",
                    "description": "Available capabilities and planned setup work.",
                    "mimeType": "application/json",
                })
            state = self.library.state(kit.id)
            for entry_id, entry in sorted(state["entries"].items()):
                resources.append({
                    "uri": f"adeptory://kits/{kit.id}/library/entries/{entry_id}",
                    "name": entry.get("title", entry_id),
                    "description": f"{entry.get('kind', 'entry')} entry in {kit.id}",
                    "mimeType": "application/json",
                })
            for doc_id, doc in sorted(state["documents"].items()):
                resources.append({
                    "uri": f"adeptory://kits/{kit.id}/library/documents/{doc_id}",
                    "name": doc.get("title", doc_id),
                    "description": f"Captured source document in {kit.id}",
                    "mimeType": "application/json",
                })
        return resources

    def read_resource(self, uri):
        if not isinstance(uri, str) or not uri.startswith("adeptory://"):
            raise KitError("resource URI must begin with adeptory://")
        path = unquote(uri[len("adeptory://"):]).strip("/")
        parts = [segment for segment in path.split("/") if segment]
        if not parts or parts[0] != "kits":
            raise KitError(f"unknown resource URI: {uri}")

        if len(parts) == 1:
            kits = [
                self.dispatcher.summary(kit)
                for kit in self.store.list()
                if not kit.fixture
            ]
            payload = {"kits": kits, "receipt_origin": receipt_origin_for(self.transport)}
        else:
            kit_id = valid_id(parts[1])
            kit = self.store.load(kit_id)
            if kit.fixture:
                raise KitError("evaluation fixtures are unavailable on this transport")
            if len(parts) == 2:
                payload = self.dispatcher.summary(kit)
            elif len(parts) == 3 and parts[2] == "library":
                state = self.library.state(kit.id)
                payload = {
                    "status": self.library.status(kit.id),
                    "document_ids": sorted(state["documents"]),
                    "entry_ids": sorted(state["entries"]),
                }
            elif len(parts) == 3 and parts[2] == "roadmap":
                kit_dir = self.library.directory(kit.id)
                roadmap_path = kit_dir / "capability-roadmap.json"
                if (
                    kit_dir.is_symlink()
                    or roadmap_path.is_symlink()
                    or not roadmap_path.resolve().is_relative_to(kit_dir.resolve())
                ):
                    raise KitError("capability roadmap cannot be redirected")
                if not roadmap_path.is_file():
                    raise KitError(f"capability roadmap not found for {kit.id}")
                payload = json.loads(roadmap_path.read_text(encoding="utf-8"))
            elif len(parts) == 5 and parts[2] == "library" and parts[3] == "entries":
                entry_id = valid_id(parts[4])
                payload = self.library.read(kit.id, entry_id)
            elif len(parts) == 5 and parts[2] == "library" and parts[3] == "documents":
                doc_id = valid_id(parts[4])
                payload = self.library.document_read(kit.id, doc_id)
            else:
                raise KitError(f"unknown resource URI: {uri}")

        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": encode_json(payload),
                }
            ]
        }

    def handle_message(self, message):
        if isinstance(message, list):
            if not message:
                return _jsonrpc_error(None, -32600, "Invalid Request")
            responses = []
            for item in message:
                try:
                    response = self._handle_single_message(item)
                except Exception as exc:
                    item_id = item.get("id") if isinstance(item, dict) and "id" in item else None
                    response = _jsonrpc_error(item_id, -32603, f"Internal error: {exc}")
                if response is not None:
                    responses.append(response)
            return responses if responses else None
        return self._handle_single_message(message)

    def _handle_single_message(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid Request")
        method = message.get("method")
        has_id = "id" in message
        msg_id = message.get("id")
        params = message.get("params")

        if not isinstance(method, str) or not method:
            return _jsonrpc_error(msg_id if has_id else None, -32600, "Invalid Request")

        # JSON-RPC 2.0 notifications have no id and expect no response.
        if not has_id:
            return None

        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return _jsonrpc_error(msg_id, -32602, "Invalid params: expected object")

        if method == "initialize":
            requested = params.get("protocolVersion")
            negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return _jsonrpc_result(msg_id, {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": "adeptory-mcp",
                    "version": package_version(),
                },
                "instructions": self._instructions(),
            })

        if method == "ping":
            return _jsonrpc_result(msg_id, {})

        if method == "tools/list":
            return _jsonrpc_result(msg_id, {"tools": mcp_tool_schemas(self.transport)})

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(msg_id, -32602, "Invalid params: tool name required")
            if not isinstance(arguments, dict):
                return _jsonrpc_error(msg_id, -32602, "Invalid params: arguments must be an object")
            try:
                result = self.dispatcher.dispatch(
                    tool_name,
                    arguments,
                    session_id=arguments.get("session_id") or self.default_session,
                )
                return _jsonrpc_result(msg_id, {
                    "content": [{"type": "text", "text": encode_json(result)}],
                    "isError": False,
                })
            except (KitError, ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
                payload = {
                    "error": str(exc),
                    "status": "refused",
                    "transport": self.transport,
                    "receipt_origin": receipt_origin_for(self.transport),
                }
                return _jsonrpc_result(msg_id, {
                    "content": [{"type": "text", "text": encode_json(payload)}],
                    "isError": True,
                })

        if method == "resources/list":
            try:
                return _jsonrpc_result(msg_id, {"resources": self.list_resources()})
            except (KitError, ValueError, OSError, sqlite3.Error) as exc:
                return _jsonrpc_error(msg_id, -32603, str(exc))

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                return _jsonrpc_error(msg_id, -32602, "Invalid params: uri required")
            try:
                return _jsonrpc_result(msg_id, self.read_resource(uri))
            except (KitError, ValueError, OSError, sqlite3.Error) as exc:
                return _jsonrpc_error(msg_id, -32002, str(exc))

        return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _read_framed_message(stream, *, expected_framing=None):
        """Read either newline-delimited JSON-RPC (MCP stdio spec) or HTTP header-framed messages."""
        while True:
            line = stream.readline()
            if not line:
                return None, None
            header_decode_error = None
            is_header = False
            stripped = ""
            if isinstance(line, (bytes, bytearray)):
                if not line.strip():
                    continue
                try:
                    raw = line.decode("utf-8")
                except UnicodeDecodeError as exc:
                    if _HTTP_HEADER_BYTES_RE.match(line.lstrip()):
                        header_decode_error = exc
                        is_header = True
                    elif expected_framing == "content-length":
                        raise _FramingError(
                            f"Invalid UTF-8 in content-length stream: {exc}",
                            framing="content-length",
                        ) from exc
                    else:
                        raise
                else:
                    stripped = raw.strip()
                    is_header = bool(not stripped.startswith(("{", "[")) and _HTTP_HEADER_RE.match(stripped))
            else:
                stripped = line.strip()
                if not stripped:
                    continue
                is_header = bool(not stripped.startswith(("{", "[")) and _HTTP_HEADER_RE.match(stripped))

            if is_header:
                header_lines = [] if header_decode_error is not None else [stripped]
                # Drain all headers through the blank separator line before validating so
                # invalid headers never corrupt subsequent stream framing.
                while True:
                    header_line = stream.readline()
                    if not header_line:
                        break
                    if isinstance(header_line, (bytes, bytearray)):
                        if not header_line.strip():
                            break
                        try:
                            header_text = header_line.decode("utf-8")
                        except UnicodeDecodeError as exc:
                            if header_decode_error is None:
                                header_decode_error = exc
                            continue
                    else:
                        header_text = header_line
                        if not header_text.strip():
                            break
                    header_lines.append(header_text.strip())
                headers = {}
                malformed_header = None
                conflicting_length = False
                for entry in header_lines:
                    if ":" not in entry:
                        if malformed_header is None:
                            malformed_header = f"Malformed header: {entry}"
                        continue
                    name, value = entry.split(":", 1)
                    key = name.strip().lower()
                    val = value.strip()
                    if key == "content-length" and key in headers and headers[key] != val:
                        conflicting_length = True
                        if malformed_header is None:
                            malformed_header = "Conflicting Content-Length headers"
                        continue
                    headers[key] = val
                if header_decode_error is not None or malformed_header is not None:
                    if not conflicting_length:
                        raw_length = headers.get("content-length")
                        if raw_length is not None:
                            try:
                                drain = int(raw_length)
                            except ValueError:
                                drain = -1
                            if drain > 0:
                                stream.read(drain)
                    if header_decode_error is not None:
                        raise _FramingError(
                            f"Invalid UTF-8 in header: {header_decode_error}",
                            framing="content-length",
                        ) from header_decode_error
                    raise _FramingError(malformed_header, framing="content-length")
                raw_length = headers.get("content-length")
                if raw_length is None:
                    raise _FramingError("Missing Content-Length header", framing="content-length")
                try:
                    length = int(raw_length)
                except ValueError as exc:
                    raise _FramingError(
                        f"Invalid Content-Length header: {raw_length}",
                        framing="content-length",
                    ) from exc
                if length < 0:
                    raise _FramingError(
                        f"Negative Content-Length header: {length}",
                        framing="content-length",
                    )
                body = stream.read(length)
                if len(body) < length:
                    return None, None
                if isinstance(body, (bytes, bytearray)):
                    try:
                        text = body.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise _FramingError(
                            f"Invalid UTF-8 in message body: {exc}",
                            framing="content-length",
                        ) from exc
                else:
                    text = body
                return text, "content-length"
            if expected_framing == "content-length":
                raise _FramingError(
                    "Expected HTTP header frame in content-length stream",
                    framing="content-length",
                )
            return stripped, "newline"

    @staticmethod
    def _write_framed_message(stream, payload, framing="newline"):
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if framing == "content-length":
            raw = encoded.encode("utf-8")
            frame = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw
            if hasattr(stream, "write"):
                try:
                    stream.write(frame)
                except TypeError:
                    stream.write(frame.decode("utf-8"))
        else:
            line = encoded + "\n"
            if hasattr(stream, "write"):
                try:
                    stream.write(line.encode("utf-8"))
                except TypeError:
                    stream.write(line)
        stream.flush()

    def serve_stdio(self, stdin=None, stdout=None, stderr=None):
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer
        err_stream = stderr if stderr is not None else sys.stderr
        session_framing = None
        while True:
            try:
                raw_text, framing = self._read_framed_message(
                    in_stream,
                    expected_framing=session_framing,
                )
            except _FramingError as exc:
                if exc.framing == "content-length":
                    session_framing = "content-length"
                print(f"adeptory-mcp read error: {exc}", file=err_stream, flush=True)
                self._write_framed_message(
                    out_stream,
                    _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                    framing=exc.framing,
                )
                continue
            except (ValueError, OSError, UnicodeDecodeError) as exc:
                print(f"adeptory-mcp read error: {exc}", file=err_stream, flush=True)
                self._write_framed_message(
                    out_stream,
                    _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                    framing=session_framing or "newline",
                )
                continue
            if raw_text is None:
                return 0
            if framing == "content-length":
                session_framing = "content-length"
            try:
                message = json.loads(raw_text)
            except (ValueError, RecursionError) as exc:
                print(f"adeptory-mcp JSON parse error: {exc}", file=err_stream, flush=True)
                self._write_framed_message(
                    out_stream,
                    _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                    framing=framing or "newline",
                )
                continue
            try:
                response = self.handle_message(message)
            except Exception as exc:
                print(f"adeptory-mcp internal error: {exc}", file=err_stream, flush=True)
                msg_id = message.get("id") if isinstance(message, dict) and "id" in message else None
                response = _jsonrpc_error(msg_id, -32603, f"Internal error: {exc}")
            if response is not None:
                self._write_framed_message(out_stream, response, framing=framing or "newline")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="adeptory-mcp")
    parser.add_argument("--root", dest="root", help="Workspace root directory (or ADEPTORY_HOME)")
    parser.add_argument("--profile-root", dest="profile_root", help="Backwards-compatible alias for --root")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true", help="Read-only MCP mode (default)")
    mode.add_argument("--allow-writes", action="store_true", help="Enable policy-gated controlled writes")
    parser.add_argument("--session", default="default", help="Default session ID for mounted-session checks")
    args = parser.parse_args(argv)
    try:
        server = AdeptoryMcpServer(
            root=args.root,
            profile_root=args.profile_root,
            allow_writes=args.allow_writes,
            default_session=args.session,
        )
        return server.serve_stdio()
    except (KitError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"adeptory-mcp startup error: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
