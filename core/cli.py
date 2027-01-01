"""Portable validation, export and evaluation commands."""
import argparse
import json
import sqlite3
import subprocess
from pathlib import Path
import sys


def _check_library(library, kit):
    from .model import valid_id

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


def main(argv=None):
    parser = argparse.ArgumentParser(prog="adeptory")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate")
    validate.add_argument("--kit", required=True)
    export = commands.add_parser("export")
    export.add_argument("--data", required=True)
    export.add_argument("--kit", required=True)
    export.add_argument("--destination", required=True)
    evaluation = commands.add_parser("eval")
    evaluation.add_argument("--suite", required=True)
    evaluation.add_argument("--mechanics-only", action="store_true")
    evaluation.add_argument("--output")
    evaluation.add_argument("--run-live", action="store_true")
    evaluation.add_argument("--profile-root")
    evaluation.add_argument("--kit-id")
    evaluation.add_argument("--runner")
    upgrade = commands.add_parser("upgrade-profile")
    upgrade.add_argument("profile_root")
    upgrade.add_argument("--source", dest="source_repo")
    upgrade.add_argument("--backup-dir")
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            from .kitstore import kit_from_dict, validate_kit
            path = Path(args.kit)
            if path.is_dir():
                path = path / ("kit.json" if (path / "kit.json").is_file() else "kit.yaml")
            content = path.read_text(encoding="utf-8-sig")
            if path.suffix.lower() in {".yaml", ".yml"}:
                import yaml
                data = yaml.safe_load(content)
            else:
                data = json.loads(content)
            kit = kit_from_dict(data)
            gaps = validate_kit(kit)
            result = {"kit_id": kit.id, "version": kit.version, "adoption": kit.adoption.status, "gaps": gaps}
        elif args.command == "export":
            result = {"export": str(_export(Path(args.data), args.kit, Path(args.destination)))}
        elif args.command == "upgrade-profile":
            try:
                from ..adapter_hermes.profile_bundle import upgrade_profile
            except ImportError:
                from adapter_hermes.profile_bundle import upgrade_profile
            result = upgrade_profile(args.profile_root, source_repo=args.source_repo, backup_dir=args.backup_dir)
        else:
            if args.run_live:
                if args.mechanics_only or not args.profile_root or not args.kit_id or not args.runner:
                    raise ValueError("live evaluation needs an explicitly reviewed --runner, --profile-root and --kit-id")
                import tempfile
                with tempfile.TemporaryDirectory(prefix="adeptory-eval-") as temp:
                    receipt = Path(temp) / "runner-result.json"
                    subprocess.run([sys.executable, str(Path(args.runner).resolve()), "--suite", args.suite,
                                    "--profile-root", args.profile_root, "--kit-id", args.kit_id,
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
    except (ValueError, OSError, TypeError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
