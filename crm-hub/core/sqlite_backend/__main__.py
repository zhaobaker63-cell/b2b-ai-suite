"""Local operation entry point. Run with python -m sqlite_backend."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from .repository import ROOT, SQLiteCatalog, SQLiteRepository, state_root
from .update import configure


def public_state(descriptor):
    return {key: descriptor[key] for key in (
        "snapshot_id", "source_snapshot_id", "generated_at", "sqlite_bytes", "row_counts",
        "integrity_check", "conversion_seconds", "reconciled_factory_customers", "previous_snapshot",
        "publication_status", "history", "history_evidence_path",
    ) if key in descriptor}


def configured_state_dir():
    """Resolve the same private SQLite catalog as the desktop update program."""
    private = (ROOT / "private").resolve()
    configured_path = os.environ.get("CRM_AI_BRIDGE_MANUAL_CONFIG")
    config_path = Path(configured_path or (private / "manual-update.json")).resolve()
    if not config_path.is_relative_to(private):
        raise ValueError("CRM update configuration must stay in private/")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if configured_path:
            raise
        config = {}
    if not isinstance(config, dict):
        raise ValueError("Invalid CRM update configuration")
    # The query server resolves the SQLite setting without touching the .bak
    # directory or loading the SQL maintenance stack.
    sqlite_config = {key: config[key] for key in ("sqlite_catalog_dir",) if key in config}
    configure(sqlite_config, config_path, private)
    return sqlite_config.get("sqlite_catalog_dir", private / "sqlite-v1")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "import", "status", "check", "rollback", "export-history"))
    parser.add_argument("--state-dir", type=Path, help="Override the SQLite catalog configured for manual updates")
    parser.add_argument("--snapshot-id", help="Explicit previously validated target for rollback")
    parser.add_argument("--require-history", action="store_true", help="Require the complete history archive when importing")
    args = parser.parse_args(argv)
    if args.snapshot_id and args.action != "rollback":
        parser.error("--snapshot-id only applies to rollback")
    if args.require_history and args.action != "import":
        parser.error("--require-history only applies to import")
    try:
        state = state_root(args.state_dir or configured_state_dir())
        if args.action == "export-history":
            from .history_source import export_history

            result = export_history(state, manage_service=True)
            print(json.dumps(result, ensure_ascii=False))
            return int(result.get("sql_service", {}).get("cleanup") in {"FAILED", "OWNERSHIP_UNCONFIRMED"})
        if args.action != "import" and not (state / "active.json").is_file():
            raise FileNotFoundError("No active SQLite snapshot. Run the CRM manual update to publish one.")
        if args.action == "serve":
            from functools import partial
            from data_service import DataService
            from mcp_adapter import build_server
            from dynamic_analysis import register_if_available as register_dynamic_analysis
            from .history import register_if_available as register_history

            def register_extensions(registry, service):
                register_history(registry, service)
                register_dynamic_analysis(registry, service)

            catalog = SQLiteCatalog(state)
            catalog.active()
            service = DataService(catalog=catalog, repository_factory=partial(SQLiteRepository, catalog.root),
                                  source_extension=register_extensions)
            build_server(service).run(transport="stdio")
            return 0
        from .importer import import_snapshot, rollback, validate_snapshot

        if args.action == "import":
            descriptor = import_snapshot(state, require_history=args.require_history)
        elif args.action == "rollback":
            descriptor = rollback(state, args.snapshot_id)
        else:
            catalog = SQLiteCatalog(state)
            descriptor = catalog.active()
            if args.action == "check":
                validate_snapshot(catalog, descriptor)
        print(json.dumps(public_state(descriptor), ensure_ascii=False))
        return 0
    except sqlite3.Error as error:
        print(f"SQLite operation failed ({getattr(error, 'sqlite_errorname', 'SQLITE_ERROR')})", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError, OSError) as error:
        # Expected errors carry only diagnostics, never driver SQL or source values.
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
