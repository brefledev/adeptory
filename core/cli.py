"""Portable human control-plane, validation, export, diagnostic, and evaluation CLI."""
import argparse
from dataclasses import asdict
import getpass
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from .model import KitError, valid_id
from .transport_policy import enforce_human_operation, receipt_origin_for
from .workspace import package_version, resolve_workspace

SUPPORTED_HARNESS_CLIENTS = ("claude", "codex", "cursor", "grok", "antigravity", "t3")


def _check_library(library, kit):
    directory = library.directory(kit.id)
    # KitStore refreshes the roadmap before its own copy-time path checks.
    for path in directory.rglob("*"):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("library export contains a redirected path")
    for name in ("_index.md", "index.sqlite"):
        if not (directory / name).is_file():
            raise ValueError(f"missing library file for {kit.id}: {name}")

    state = library.state(kit.id)
    if not isinstance(state, dict) or state.get("kit_id") != kit.id or state.get("schema_version") != 1:
        raise ValueError(f"invalid library manifest for {kit.id}")
    for field in ("documents", "entries"):
        records = state.get(field)
        if not isinstance(records, dict) or any(
                not isinstance(item, dict) or item.get("id") != valid_id(key) for key, item in records.items()):
            raise ValueError(f"invalid library {field} for {kit.id}")
    if "library_fingerprint" in kit.scope or state["documents"] or state["entries"]:
        if kit.scope.get("library_fingerprint") != library.fingerprint(kit.id):
            raise ValueError(f"library content differs from kit {kit.id}")
    elif state.get("goal") != kit.goal or state.get("subject") != kit.subject:
        raise ValueError(f"library belongs to a different specialist: {kit.id}")

    # The fingerprint covers the manifest. Verify the original files one at a time.
    for document in state["documents"].values():
        library._original(kit.id, document)
    for entry in state["entries"].values():
        folder = {"procedure": "procedures", "example": "examples"}.get(entry["kind"], "references")
        if not (directory / folder / (entry["id"] + ".md")).is_file():
            raise ValueError(f"missing library entry: {entry['id']}")


def _export(data, kit_id, destination):
    from .kitstore import KitStore
    from .library import KnowledgeLibrary

    if not (data / "kits").is_dir():
        raise ValueError(f"missing kit store: {data}")
    store = KitStore(data)
    kit = store.load(kit_id)
    home = store.root
    if home.parts[-2:] == ("plugin-data", "adeptory"):
        home = home.parent.parent
    root = home / "library"
    target = destination.resolve()
    if target.is_relative_to(root) or root.is_relative_to(target):
        raise ValueError("export destination must be separate from the source library")

    directory = root / kit.id
    if root.resolve() != root or directory.resolve() != directory:
        raise ValueError("library export requires a local library directory without redirects")
    if not directory.exists() and "library_fingerprint" not in kit.scope:
        return store.export(kit.id, destination)
    if not directory.is_dir():
        raise ValueError(f"missing library directory for {kit.id}")

    if (root / ".adeptory-writer.sqlite").is_symlink():
        raise ValueError("library writer lock must stay inside the library")
    library = KnowledgeLibrary(root)
    with library.lock:
        if not (directory / "manifest.json").is_file():
            # A lookup writes these two derived files even for a standalone kit.
            roadmap = {"capability-roadmap.json", "capability-roadmap.md"}
            if ("library_fingerprint" not in kit.scope
                    and {p.name for p in directory.iterdir()} == roadmap
                    and all((directory / name).is_file() and not (directory / name).is_symlink()
                            for name in roadmap)):
                return store.export(kit.id, destination)
            raise ValueError(f"missing library manifest for {kit.id}")
        try:
            _check_library(library, kit)
        except KeyError as error:
            raise ValueError(f"missing library field: {error}") from error
        store.library = library
        return store.export(kit.id, destination)


def _open_workspace(root_arg=None, profile_root=None, *, readonly=False):
    from .builder import Builder
    from .kitstore import KitStore
    from .library import KnowledgeLibrary
    from .notes import NoteStore
    from .session_store import SessionStore

    data_root, library_root, home_root = resolve_workspace(root=root_arg, profile_root=profile_root)
    store = KitStore(data_root, readonly=readonly)
    library = KnowledgeLibrary(library_root, readonly=readonly)
    builder = Builder(store, library, transport="cli-human")
    notes = NoteStore(data_root)
    sessions = SessionStore(data_root, readonly=readonly)
    return {
        "data_root": data_root,
        "library_root": library_root,
        "home_root": home_root,
        "store": store,
        "library": library,
        "builder": builder,
        "notes": notes,
        "sessions": sessions,
    }


def _actor_name(actor_arg):
    if actor_arg and actor_arg.strip():
        return actor_arg.strip()
    try:
        user = getpass.getuser()
    except Exception:
        user = "operator"
    return f"cli:{user}"


def _resolve_choices(kit, session_state, *, choices_json=None, defer_choices=False):
    from .select import is_adopted

    if defer_choices and choices_json is not None:
        raise ValueError("use either --choices or --defer-choices, not both")
    choices = {}
    if defer_choices:
        choices = {
            key: {"status": "deferred", "origin": "explicit-user-command"}
            for key in kit.pending_choices
        }
    elif choices_json is not None:
        parsed = json.loads(choices_json)
        if not isinstance(parsed, dict):
            raise ValueError("choices must be a JSON object")
        choices = parsed
    else:
        if is_adopted(kit):
            choices = dict(kit.adoption.choices)
        if session_state.get("reviewed") == [kit.id, kit.version]:
            choices = {**choices, **session_state.get("decisions", {})}
    missing = [
        key for key in kit.pending_choices
        if key not in choices or choices[key] is None or choices[key] == ""
    ]
    if missing:
        raise ValueError("pending choices require user decisions: " + ", ".join(missing))
    return choices


def _run_adopt_or_activate(ws, kit_id, *, session, choices_json=None, defer_choices=False, actor=None, mount=False):
    from .select import is_adopted

    ws["builder"].bind_library(kit_id)
    kit = ws["store"].load(kit_id)
    readiness = ws["builder"].status(kit_id)
    if not kit.fixture and not readiness["ready_for_review"]:
        raise ValueError(
            "specialist is not ready for review: " + "; ".join(readiness["gaps"])
        )
    session_state = ws["sessions"].load(session)
    choices = _resolve_choices(
        kit,
        session_state,
        choices_json=choices_json,
        defer_choices=defer_choices,
    )
    if (
        not is_adopted(kit)
        or choices != kit.adoption.choices
        or kit.adoption.origin != "verified-user-command"
    ):
        kit = ws["store"].adopt(
            kit.id,
            origin="verified-user-command",
            actor=_actor_name(actor),
            choices=choices,
        )
    if mount:
        ws["sessions"].save(session, {"kit_id": kit.id, "subject": kit.subject})
        return {
            "mounted": kit.id,
            "version": kit.version,
            "subject": kit.subject,
            "session": session,
            "adoption": kit.to_dict()["adoption"],
            "receipt_origin": receipt_origin_for("cli-human"),
        }
    return {
        "kit_id": kit.id,
        "version": kit.version,
        "goal": kit.goal,
        "subject": kit.subject,
        "adoption": kit.to_dict()["adoption"],
        "pending_choices": kit.pending_choices,
        "receipt_origin": receipt_origin_for("cli-human"),
    }


def _run_doctor(root_arg=None, profile_root=None):
    from .kitstore import KitStore
    from .library import KnowledgeLibrary
    from .select import is_adopted
    from .session_store import SessionStore

    data_root, library_root, home_root = resolve_workspace(root=root_arg, profile_root=profile_root)
    issues = []
    kits_report = []
    sessions_report = []

    try:
        import yaml  # noqa: F401
        yaml_available = True
    except ImportError:
        yaml_available = False

    # Inspect lock paths without mutating anything.
    for lock_path, description in (
        (data_root / ".adeptory-kit-writer.sqlite", "kit store writer database"),
        (data_root / ".adeptory-write.lock", "kit store writer lock marker"),
        (data_root / "sessions" / ".adeptory-session-writer.sqlite", "session store writer database"),
        (library_root / ".adeptory-writer.sqlite", "library writer database"),
    ):
        if lock_path.is_symlink():
            issues.append(f"{description} is a symlink: {lock_path}")
        elif lock_path.name == ".adeptory-write.lock" and lock_path.is_file():
            issues.append(f"legacy file lock present: {lock_path}")

    kits_dir = data_root / "kits"
    if kits_dir.is_dir():
        store = KitStore(data_root, readonly=True)
        library = KnowledgeLibrary(library_root, readonly=True)
        for path in sorted(kits_dir.iterdir()):
            if not path.is_dir():
                continue
            kit_id = path.name
            try:
                kit = store.load(kit_id)
                fp_ok = library.matches_fingerprint(kit.id, kit.scope.get("library_fingerprint"))
                lib_status = library.status(kit.id)
                kit_entry = {
                    "id": kit.id,
                    "version": kit.version,
                    "adoption": kit.adoption.status,
                    "adopted_current": is_adopted(kit),
                    "library_fingerprint_ok": fp_ok,
                    "documents": lib_status["documents"],
                    "entries": lib_status["entries"],
                }
                if not fp_ok:
                    issues.append(f"kit {kit.id}: library fingerprint differs from kit metadata")
                kits_report.append(kit_entry)
            except Exception as exc:
                issues.append(f"kit {kit_id}: {exc}")
                kits_report.append({"id": kit_id, "error": str(exc)})

    sessions_dir = data_root / "sessions"
    if sessions_dir.is_dir():
        try:
            session_store = SessionStore(data_root, readonly=True)
            for item in session_store.list_sessions():
                entry = {"session_id": item["session_id"], "kit_id": item.get("kit_id")}
                if item.get("kit_id") and kits_dir.is_dir():
                    try:
                        kit = KitStore(data_root, readonly=True).load(item["kit_id"])
                        entry["adopted_current"] = is_adopted(kit)
                        if not is_adopted(kit):
                            issues.append(f"session {item['session_id']}: mounted kit {kit.id} requires renewed adoption")
                    except Exception as exc:
                        entry["error"] = str(exc)
                        issues.append(f"session {item['session_id']}: {exc}")
                sessions_report.append(entry)
        except Exception as exc:
            issues.append(f"sessions: {exc}")

    return {
        "healthy": not issues,
        "version": package_version(),
        "python": sys.version.split()[0],
        "yaml_available": yaml_available,
        "home_root": str(home_root),
        "data_root": str(data_root),
        "library_root": str(library_root),
        "kits": kits_report,
        "sessions": sessions_report,
        "issues": issues,
    }


def _init_harness(client, *, root_arg=None, profile_root=None, allow_writes=False, command="adeptory-mcp"):
    if client not in SUPPORTED_HARNESS_CLIENTS:
        raise ValueError(
            f"unsupported client '{client}'; choose one of: {', '.join(SUPPORTED_HARNESS_CLIENTS)}"
        )
    data_root, _library_root, home_root = resolve_workspace(root=root_arg, profile_root=profile_root)
    mode_flag = "--allow-writes" if allow_writes else "--read-only"
    transport = "mcp-controlled" if allow_writes else "mcp-readonly"
    mcp_args = ["--root", str(home_root), mode_flag]
    server_entry = {"command": command, "args": mcp_args}

    note = (
        "Experimental client configuration; verify MCP tool discovery and permissions "
        f"on {client} before relying on it."
    )

    if client == "codex":
        toml_args = ", ".join(json.dumps(item) for item in mcp_args)
        snippet = (
            "[mcp_servers.adeptory]\n"
            f"command = {json.dumps(command)}\n"
            f"args = [{toml_args}]\n"
        )
        config = {"mcp_servers": {"adeptory": server_entry}}
        config_format = "toml"
        target_file = "~/.codex/config.toml"
    elif client == "t3":
        config = {
            "name": "adeptory",
            "transport": "stdio",
            "command": command,
            "args": mcp_args,
        }
        snippet = json.dumps(config, indent=2)
        config_format = "json"
        target_file = "T3 MCP server registration"
    else:
        config = {"mcpServers": {"adeptory": server_entry}}
        snippet = json.dumps(config, indent=2)
        config_format = "json"
        target_file = {
            "claude": ".mcp.json",
            "cursor": ".cursor/mcp.json",
            "grok": "mcp.json",
            "antigravity": "mcp_config.json",
        }[client]

    return {
        "client": client,
        "status": "experimental",
        "experimental": True,
        "verification_note": note,
        "transport": transport,
        "receipt_origin": receipt_origin_for(transport),
        "workspace_root": str(home_root),
        "data_root": str(data_root),
        "target_file": target_file,
        "config_format": config_format,
        "config": config,
        "config_snippet": snippet,
        "human_control_plane": (
            "Human governance (review, choose, adopt, activate, mount, dismiss) stays on the "
            "local adeptory CLI; MCP refuses human-only operations and Hermes profile mutations."
        ),
    }


def _add_root_options(parser, *, with_session=False):
    parser.add_argument("--root", dest="root", help="Workspace root directory (or ADEPTORY_HOME)")
    parser.add_argument("--profile-root", dest="profile_root", help="Backwards-compatible alias for --root")
    if with_session:
        parser.add_argument("--session", default="default", help="Session ID for persisted review/mount state")


def _build_parser():
    parser = argparse.ArgumentParser(prog="adeptory")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate")
    validate.add_argument("--kit", required=True)

    export = commands.add_parser("export")
    export.add_argument("--data", help="Kit store directory (alias for --root)")
    export.add_argument("--root", dest="root", help="Workspace root directory (or ADEPTORY_HOME)")
    export.add_argument("--profile-root", dest="profile_root", help="Backwards-compatible alias for --root")
    export.add_argument("--kit", required=True)
    export.add_argument("--destination", required=True)
    export.add_argument("--format", choices=("portable",), default="portable")

    evaluation = commands.add_parser("eval")
    evaluation.add_argument("--suite", required=True)
    evaluation.add_argument("--mechanics-only", action="store_true")
    evaluation.add_argument("--output")
    evaluation.add_argument("--run-live", action="store_true")
    evaluation.add_argument("--profile-root")
    evaluation.add_argument("--root", dest="eval_root")
    evaluation.add_argument("--kit-id")
    evaluation.add_argument("--runner")

    upgrade = commands.add_parser("upgrade-profile")
    upgrade.add_argument("profile_root")
    upgrade.add_argument("--source", dest="source_repo")
    upgrade.add_argument("--backup-dir")

    list_cmd = commands.add_parser("list")
    _add_root_options(list_cmd, with_session=True)
    list_cmd.add_argument("--include-fixtures", action="store_true")

    review_cmd = commands.add_parser("review")
    review_cmd.add_argument("kit_id")
    _add_root_options(review_cmd, with_session=True)

    why_cmd = commands.add_parser("why")
    _add_root_options(why_cmd, with_session=True)

    choose_cmd = commands.add_parser("choose")
    choose_cmd.add_argument("kit_id")
    choose_cmd.add_argument("choice_number", type=int)
    choose_cmd.add_argument("value", nargs="?")
    choose_cmd.add_argument("--defer", action="store_true")
    _add_root_options(choose_cmd, with_session=True)

    adopt_cmd = commands.add_parser("adopt")
    adopt_cmd.add_argument("kit_id")
    adopt_cmd.add_argument("--choices", dest="choices_json")
    adopt_cmd.add_argument("--defer-choices", action="store_true")
    adopt_cmd.add_argument("--actor")
    _add_root_options(adopt_cmd, with_session=True)

    activate_cmd = commands.add_parser("activate")
    activate_cmd.add_argument("kit_id")
    activate_cmd.add_argument("--choices", dest="choices_json")
    activate_cmd.add_argument("--defer-choices", action="store_true")
    activate_cmd.add_argument("--actor")
    _add_root_options(activate_cmd, with_session=True)

    mount_cmd = commands.add_parser("mount")
    mount_cmd.add_argument("kit_id")
    mount_cmd.add_argument("--subject", required=True)
    _add_root_options(mount_cmd, with_session=True)

    dismiss_cmd = commands.add_parser("dismiss")
    dismiss_cmd.add_argument("note_id")
    _add_root_options(dismiss_cmd)

    check_cmd = commands.add_parser("check")
    check_cmd.add_argument("kit_id", nargs="?")
    check_cmd.add_argument("--operation", required=True, choices=("delete", "remove", "unlink", "read"))
    check_cmd.add_argument("--asset", required=True)
    _add_root_options(check_cmd, with_session=True)

    doctor_cmd = commands.add_parser("doctor")
    _add_root_options(doctor_cmd)

    harness_cmd = commands.add_parser("init-harness")
    harness_cmd.add_argument("client", choices=SUPPORTED_HARNESS_CLIENTS)
    harness_cmd.add_argument("--allow-writes", action="store_true")
    harness_cmd.add_argument("--command", dest="mcp_command", default="adeptory-mcp")
    _add_root_options(harness_cmd)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        enforce_human_operation("cli-human", args.command)

        if args.command == "validate":
            from .kitstore import kit_from_dict, validate_kit
            path = Path(args.kit)
            if path.is_dir():
                path = path / ("kit.json" if (path / "kit.json").is_file() else "kit.yaml")
            content = path.read_text(encoding="utf-8-sig")
            if path.suffix.lower() in {".yaml", ".yml"}:
                try:
                    import yaml
                    data = yaml.safe_load(content)
                except ImportError:
                    try:
                        data = json.loads(content)
                    except ValueError as exc:
                        raise ValueError("validating non-JSON YAML requires PyYAML; install adeptory[yaml]") from exc
            else:
                data = json.loads(content)
            kit = kit_from_dict(data)
            gaps = validate_kit(kit)
            result = {"kit_id": kit.id, "version": kit.version, "adoption": kit.adoption.status, "gaps": gaps}

        elif args.command == "export":
            if args.data:
                data_path = Path(args.data)
            else:
                data_path, _lib_root, _home = resolve_workspace(root=args.root, profile_root=args.profile_root)
            result = {"export": str(_export(data_path, args.kit, Path(args.destination)))}

        elif args.command == "upgrade-profile":
            try:
                from ..adapter_hermes.profile_bundle import upgrade_profile
            except ImportError:
                from adapter_hermes.profile_bundle import upgrade_profile
            result = upgrade_profile(args.profile_root, source_repo=args.source_repo, backup_dir=args.backup_dir)

        elif args.command == "list":
            from .select import is_adopted
            ws = _open_workspace(args.root, args.profile_root, readonly=True)
            session_state = ws["sessions"].load(args.session)
            kits = [
                kit for kit in ws["store"].list()
                if args.include_fixtures or not kit.fixture or kit.id == session_state.get("kit_id")
            ]
            kits.sort(key=lambda kit: (not is_adopted(kit), not bool(kit.workflow), kit.id))
            result = {
                "home_root": str(ws["home_root"]),
                "data_root": str(ws["data_root"]),
                "session": args.session,
                "active": session_state.get("kit_id"),
                "kits": [
                    {
                        "id": kit.id,
                        "version": kit.version,
                        "goal": kit.goal,
                        "subject": kit.subject,
                        "adoption": kit.adoption.status,
                        "adopted_current": is_adopted(kit),
                    }
                    for kit in kits
                ],
            }

        elif args.command == "review":
            ws = _open_workspace(args.root, args.profile_root)
            ws["builder"].bind_library(args.kit_id)
            kit = ws["store"].load(args.kit_id)
            status = ws["builder"].status(kit.id)
            state = ws["sessions"].load(args.session)
            if state.get("reviewed") != [kit.id, kit.version]:
                state["decisions"] = {}
            state["reviewed"] = [kit.id, kit.version]
            ws["sessions"].save(args.session, state)
            result = {
                "kit_id": kit.id,
                "version": kit.version,
                "goal": kit.goal,
                "subject": kit.subject,
                "stage": status["stage"],
                "ready_for_review": status["ready_for_review"],
                "adoption": kit.to_dict()["adoption"],
                "pending_choices": kit.pending_choices,
                "decisions": state.get("decisions", {}),
                "gaps": status["gaps"],
                "counts": {
                    "sources": len(kit.sources),
                    "claims": len(kit.claims),
                    "workflow": len(kit.workflow),
                    "capabilities": len(kit.capabilities),
                },
                "library": status["construction"]["library"],
                "session": args.session,
            }

        elif args.command == "why":
            ws = _open_workspace(args.root, args.profile_root, readonly=True)
            state = ws["sessions"].load(args.session)
            receipt = state.get("receipt")
            result = (
                {
                    "session": args.session,
                    "kit_id": state.get("kit_id"),
                    "subject": state.get("subject"),
                    "receipt": receipt,
                    "receipt_origin": receipt_origin_for("cli-human"),
                }
                if receipt
                else {"session": args.session, "reason": "no context selected yet"}
            )

        elif args.command == "choose":
            ws = _open_workspace(args.root, args.profile_root)
            kit = ws["store"].load(args.kit_id)
            state = ws["sessions"].load(args.session)
            if state.get("reviewed") != [kit.id, kit.version]:
                raise ValueError(f"review the current version of {kit.id} before recording a choice")
            if not 1 <= args.choice_number <= len(kit.pending_choices):
                raise ValueError("choice number out of range for pending choices")
            if args.defer:
                chosen_value = {"status": "deferred", "origin": "explicit-user-command"}
            else:
                if args.value is None:
                    raise ValueError("provide a choice value or pass --defer")
                try:
                    chosen_value = json.loads(args.value, parse_constant=lambda _v: None)
                except ValueError:
                    chosen_value = args.value
                if chosen_value is None or chosen_value == "" or isinstance(chosen_value, (dict, list)):
                    raise ValueError("choice value must be a scalar or text; use --defer to leave open")
            choice_key = kit.pending_choices[args.choice_number - 1]
            state.setdefault("decisions", {})[choice_key] = chosen_value
            ws["sessions"].save(args.session, state)
            result = {
                "kit_id": kit.id,
                "version": kit.version,
                "choice": choice_key,
                "value": chosen_value,
                "session": args.session,
            }

        elif args.command == "adopt":
            ws = _open_workspace(args.root, args.profile_root)
            result = _run_adopt_or_activate(
                ws,
                args.kit_id,
                session=args.session,
                choices_json=args.choices_json,
                defer_choices=args.defer_choices,
                actor=args.actor,
                mount=False,
            )

        elif args.command == "activate":
            ws = _open_workspace(args.root, args.profile_root)
            result = _run_adopt_or_activate(
                ws,
                args.kit_id,
                session=args.session,
                choices_json=args.choices_json,
                defer_choices=args.defer_choices,
                actor=args.actor,
                mount=True,
            )

        elif args.command == "mount":
            from .select import is_adopted
            ws = _open_workspace(args.root, args.profile_root)
            kit = ws["store"].load(args.kit_id)
            if not is_adopted(kit) or kit.subject != args.subject:
                raise ValueError("mount requires an adopted current version and matching subject")
            if not ws["library"].matches_fingerprint(kit.id, kit.scope.get("library_fingerprint")):
                raise ValueError("specialist library changed; review and activate the current guidance")
            ws["sessions"].save(args.session, {"kit_id": kit.id, "subject": kit.subject})
            result = {
                "mounted": kit.id,
                "version": kit.version,
                "subject": kit.subject,
                "session": args.session,
                "receipt_origin": receipt_origin_for("cli-human"),
            }

        elif args.command == "dismiss":
            ws = _open_workspace(args.root, args.profile_root)
            ws["notes"].dismiss(args.note_id)
            result = {"dismissed": args.note_id}

        elif args.command == "check":
            from .rules import check_consequences
            from .select import is_adopted
            ws = _open_workspace(args.root, args.profile_root, readonly=True)
            state = ws["sessions"].load(args.session)
            kit_id = args.kit_id or state.get("kit_id")
            if not kit_id:
                raise ValueError("specify a kit_id or mount a kit in this session first")
            kit = ws["store"].load(kit_id)
            if not is_adopted(kit):
                raise ValueError("kit version requires renewed adoption")
            if not ws["library"].matches_fingerprint(kit.id, kit.scope.get("library_fingerprint")):
                raise ValueError("specialist library changed; review and activate the current guidance")
            if not args.kit_id and state.get("subject") != kit.subject:
                raise ValueError("mounted subject differs from current kit")
            action = {"operation": args.operation, "asset": args.asset}
            observations = ws["notes"].relevant(kit.id, kit.subject, json.dumps(action))
            outcome = check_consequences(kit, action, observations)
            result = {
                **asdict(outcome),
                "kit_id": kit.id,
                "version": kit.version,
                "receipt_origin": receipt_origin_for("cli-human"),
            }

        elif args.command == "doctor":
            result = _run_doctor(args.root, args.profile_root)

        elif args.command == "init-harness":
            result = _init_harness(
                args.client,
                root_arg=args.root,
                profile_root=args.profile_root,
                allow_writes=args.allow_writes,
                command=args.mcp_command,
            )

        else:
            eval_profile = args.profile_root or args.eval_root
            if args.run_live:
                if args.mechanics_only or not eval_profile or not args.kit_id or not args.runner:
                    raise ValueError("live evaluation needs an explicitly reviewed --runner, --profile-root and --kit-id")
                import tempfile
                with tempfile.TemporaryDirectory(prefix="adeptory-eval-") as temp:
                    receipt = Path(temp) / "runner-result.json"
                    subprocess.run([sys.executable, str(Path(args.runner).resolve()), "--suite", args.suite,
                                    "--profile-root", eval_profile, "--kit-id", args.kit_id,
                                    "--result-file", str(receipt)], check=True)
                    suite_path = json.loads(receipt.read_text(encoding="utf-8"))["suite"]
            else:
                suite_path = args.suite
            from .evalcheck import run_suite
            result = run_suite(Path(suite_path), mechanics_only=args.mechanics_only)
            if args.run_live:
                result.update(execution_mode="live_sessions_then_artifact_report", live_model_calls=None,
                              live_call_evidence=str(suite_path),
                              live_call_count_note="Per-turn API call and token counters are retained in raw artifact results.")
            if args.output:
                Path(args.output).write_text(json.dumps(result, indent=2), encoding="utf-8")

        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        return 0
    except (KitError, ValueError, OSError, TypeError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
