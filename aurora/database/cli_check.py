"""Opt-in read-only AuroraSQL CLI schema planning.

Never create SQLite files, history, migrations, or schema. The existing CLI
planning never applies schema changes or creates databases.
"""

import importlib
import importlib.machinery
import importlib.util
import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .configuration import _ALIAS, DatabaseConfiguration
from .connections import Connection
from .models import Model
from .schema_planning import plan_schema


def _existing_sqlite_path(url, base_dir):
    """Resolve a SQLite URL without opening or creating the database.

    Three slashes denote a project-relative path; four denote an absolute
    filesystem path. Refuse memory and non-file URLs in read-only commands.
    """
    parsed = urlsplit(url)

    if (
        parsed.scheme not in ("sqlite", "sqlite+pysqlite")
        or parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Read-only inspection requires a SQLite file URL")

    path = unquote(parsed.path)

    if path in ("/:memory:", "//:memory:") or not path:
        raise ValueError("Read-only inspection requires an existing SQLite file")

    if path.startswith("//"):
        candidate = Path(path[1:]).expanduser()
    elif path.startswith("/"):
        candidate = Path(base_dir) / path[1:]
    else:
        raise ValueError("Invalid SQLite file URL")

    if not candidate.is_file():
        raise ValueError("SQLite database does not exist")

    return candidate.resolve()


def _model_free_report(url, base_dir, alias):
    """Inspect an existing SQLite database without absent model metadata."""
    db_file = _existing_sqlite_path(url, base_dir)
    raw = sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)

    try:
        count = raw.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
    finally:
        raw.close()

    return {
        "backend": "aurorasql",
        "database_alias": alias,
        "schema_status": "UNVERIFIED",
        "status": "UNVERIFIED",
        "advisory_only": True,
        "table_count": count,
        "models": [],
        "warnings": ["No models supplied or registered; schema differences cannot be evaluated."],
    }


def _model_free_server_report(config, alias):
    """Count selected server tables without creating history or applying DDL."""
    with config.connect(alias) as connection:
        if connection.dialect == "mysql":
            rows = connection.fetch_all(
                "SELECT TABLE_NAME AS name FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE'"
            )
        elif connection.dialect == "postgresql":
            rows = connection.fetch_all(
                "SELECT tablename AS name FROM pg_catalog.pg_tables "
                "WHERE schemaname=current_schema()"
            )
        else:
            raise ValueError("Unsupported AuroraSQL server backend")

    return {
        "backend": "aurorasql",
        "database_alias": alias,
        "schema_status": "UNVERIFIED",
        "status": "UNVERIFIED",
        "advisory_only": True,
        "table_count": len(rows),
        "models": [],
        "warnings": ["No models supplied or registered; schema differences cannot be evaluated."],
    }


def _load_config(path):
    """Load an explicit project database configuration without connecting."""
    location = Path(path).expanduser().resolve()

    try:
        raw = json.loads(location.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError("Cannot read database configuration") from None

    if not isinstance(raw, dict) or set(raw) != {"databases"}:
        raise ValueError("Expected only a databases mapping")

    return DatabaseConfiguration(raw["databases"]), location.parent


def resolve_project_database(config, project_root, selected=None):
    """Choose a database without changing its stable history identity."""
    if selected is not None:
        config.resolve(selected)
        return selected

    from aurora.core.app_settings import load_application_settings

    application_file = Path(project_root) / "aurora_config.json"
    configured = (
        load_application_settings(application_file).default_database
        if application_file.is_file()
        else None
    )
    if configured is not None:
        config.resolve(configured)
        return configured
    names = config.names()
    if len(names) == 1:
        return names[0]
    if "default" in names:
        # Preserve older multi-database projects' historical default identity.
        return "default"
    raise ValueError("Multiple databases configured; set default_database or select --database")


@contextmanager
def _project_import_path(project_root):
    """Temporarily expose the explicitly selected project's model modules."""
    root = str(Path(project_root).resolve())
    added = root not in sys.path

    if added:
        sys.path.insert(0, root)

    try:
        yield
    finally:
        if added:
            sys.path.remove(root)


def _manifest_path(args, project_root):
    """Resolve a relative manifest beside the selected database config."""
    path = Path(args.models_config).expanduser()
    return path if path.is_absolute() else Path(project_root) / path


class _FreshModelLoader(importlib.machinery.SourceFileLoader):
    """Execute current model source instead of trusting timestamp-only .pyc files."""

    def get_code(self, fullname):
        return self.source_to_code(self.get_data(self.path), self.path)


def _import_project_model(module_name, root):
    """Load a project's model from source, including same-second edits.

    Only project-local Python files use this loader; installed/external model
    modules retain normal Python import semantics. No cache files are written.
    """
    source = Path(root).joinpath(*module_name.split(".")).with_suffix(".py")
    if (
        not source.is_file()
        or source.is_symlink()
        or not source.resolve().is_relative_to(Path(root).resolve())
    ):
        return importlib.import_module(module_name)

    parent, _, leaf = module_name.rpartition(".")
    if parent:
        importlib.import_module(parent)
    loader = _FreshModelLoader(module_name, str(source))
    spec = importlib.util.spec_from_file_location(module_name, source, loader=loader)
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        loader.exec_module(module)
    except BaseException:
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous
        raise
    if parent:
        setattr(sys.modules[parent], leaf, module)
    return module


def _select_models(args, project_root=None):
    # Validate references before importing developer models. An explicit
    # config determines the project root, not the shell's working directory.
    """Resolve only explicitly selected or registered model references."""
    from .model_discovery import (
        discover_model_refs,
        read_model_mapping,
        select_model_refs,
        validate_model_source,
    )

    root = Path(project_root) if project_root is not None else Path.cwd()
    manifest = _manifest_path(args, root)
    explicit_models = getattr(args, "model", ()) or ()
    refs = (
        select_model_refs(explicit=explicit_models, database=args.database, manifest=manifest)
        if explicit_models
        else discover_model_refs(root, manifest, args.database)
    )
    assigned_refs = set(read_model_mapping(manifest).get(args.database, ()))
    models = []

    with _project_import_path(root):
        for reference in refs:
            module_name, class_name = reference.split(":", 1)
            # The explicit legacy --model path accepts existing nonconventional
            # modules until its separately approved CLI retirement is complete.
            if not explicit_models and reference not in assigned_refs:
                validate_model_source(root, module_name, class_name)
            cls = getattr(_import_project_model(module_name, root), class_name, None)

            if not isinstance(cls, type) or not issubclass(cls, Model) or cls is Model:
                raise ValueError("Reference is not an AuroraSQL model")

            models.append(cls)

    if len({model.__table_name__ for model in models}) != len(models):
        raise ValueError("Duplicate model table names")

    return refs, models


def run_plan(args, *, public_check=False):
    """Return read-only schema findings and preserve old plan callers."""
    config, base_dir = _load_config(args.config)
    _manifest_path(args, base_dir)

    refs, models = _select_models(args, base_dir)

    if not refs:
        url = config.resolve(args.database)
        scheme = urlsplit(url).scheme
        report = (
            _model_free_report(url, base_dir, args.database)
            if scheme in ("sqlite", "sqlite+pysqlite")
            else _model_free_server_report(config, args.database)
        )

        if args.format == "json":
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"Database: {args.database} (AuroraSQL; advisory only)")
            print(f"Schema readable; {report['table_count']} user table(s).")
            print("Safety warnings:")

            for warning in report["warnings"]:
                print(f"  {warning}")

        return 3 if args.check else 0

    url = config.resolve(args.database)
    parsed = urlsplit(url)

    server_review = None
    server_review_warning = None
    table_removal_review = None
    column_removal_review = None
    narrowing_warnings = {}

    if parsed.scheme in ("sqlite", "sqlite+pysqlite"):
        db_file = _existing_sqlite_path(url, base_dir)

        # Read-only SQLite URI guarantees that planning cannot create or write a DB.
        raw = sqlite3.connect(
            db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
        )

        with Connection(raw, "sqlite") as connection:
            plans = [plan_schema(connection, model, models=models) for model in models]
            from .migration_timeline import inspect_native_history
            from .model_discovery import table_rename_candidates

            rename_candidates = []
            missing_model_identities = []
            history_verified = None
            from .migration_history import sqlite_has_forward_history as has_forward_history
            from .migration_history import sqlite_read_history as read_history

            has_forward = has_forward_history(connection._raw)
            if has_forward:
                try:
                    records, recorded = read_history(connection._raw, base_dir, db_file)
                    history_verified = True
                    trusted_indexes = {
                        item["name"]
                        for item in recorded["physical_schema"]
                        if item["type"] == "index" and item["sql"] is not None
                    }
                    plans = [
                        plan_schema(
                            connection, model, models=models, trusted_indexes=trusted_indexes
                        )
                        for model in models
                    ]
                    recorded_tables = {item["name"] for item in recorded["models"]}
                    selected_tables = {model.__table_name__ for model in models}
                    missing_model_identities = sorted(recorded_tables - selected_tables)
                    if public_check:
                        from .migration_review import (
                            migration_review_reason,
                            review_sqlite_forward_change,
                        )

                        try:
                            _, _, removal, columns, _, _, _, _ = review_sqlite_forward_change(
                                base_dir, db_file, models, args.database
                            )
                            if removal is not None:
                                target, count, _ = removal
                                table_removal_review = {"table": target, "rows": count}
                                missing_model_identities = []
                            if columns is not None:
                                column_removal_review = [
                                    {"table": table, "column": column, "values": count}
                                    for table, column, count, _ in columns
                                ]
                        except (ValueError, RuntimeError) as error:
                            server_review_warning = migration_review_reason(error)
                except (RuntimeError, ValueError) as error:
                    history_verified = False
                    missing_model_identities = [str(error)]
            has_native = (
                connection.fetch_first(
                    "SELECT 1 AS present FROM sqlite_master "
                    "WHERE name='aurorasql_migration_timeline'"
                )
                is not None
            )

            if has_native:
                timeline, _, _ = inspect_native_history(connection, args.database)
                history_verified = timeline[-1]["physical_history_consistent"]
                from .model_discovery import model_identity_map

                selected = model_identity_map(models)
                missing_model_identities = sorted(
                    reference
                    for reference in timeline[-1]["model_tables"]
                    if reference not in selected
                )

                if history_verified:
                    for reference, old_table, new_table in table_rename_candidates(
                        timeline[-1]["model_tables"], models
                    ):
                        old_exists = (
                            connection.fetch_first(
                                "SELECT 1 AS present FROM sqlite_master WHERE type='table' AND name=:name",
                                {"name": old_table},
                            )
                            is not None
                        )
                        new_exists = (
                            connection.fetch_first(
                                "SELECT 1 AS present FROM sqlite_master WHERE name=:name",
                                {"name": new_table},
                            )
                            is not None
                        )

                        if not old_exists or new_exists:
                            raise ValueError("Table rename source or destination is ambiguous")

                        rename_candidates.append(
                            {
                                "model": reference,
                                "from": old_table,
                                "to": new_table,
                                "execution_allowed": False,
                            }
                        )
            if public_check:
                from .migration_review import sqlite_narrowing_warnings

                for model, plan in zip(models, plans):
                    warnings = sqlite_narrowing_warnings(connection, model, plan)
                    if warnings:
                        narrowing_warnings[plan.table] = warnings
    else:
        with config.connect(args.database) as connection:
            plans = [plan_schema(connection, model, models=models) for model in models]

            if connection.dialect in ("mysql", "postgresql"):
                from .migration_review import (
                    verify_server_initial_current,
                    verify_server_successor_current,
                )
                from .migration_timeline import inspect_server_timeline

                timeline = inspect_server_timeline(connection, args.database)
                history_verified = (
                    verify_server_initial_current(connection, models, args.database)
                    if timeline is not None and len(timeline) == 1
                    else verify_server_successor_current(connection, models, args.database)
                    if timeline is not None and len(timeline) == 2
                    else False
                    if timeline is not None
                    else None
                )

                if timeline is not None and len(timeline) > 2:
                    from .connections import _mysql_database_identity, _postgres_database_identity
                    from .migration_history import verify_server_applied_chain

                    identity = (
                        _mysql_database_identity(connection, parsed)
                        if connection.dialect == "mysql"
                        else _postgres_database_identity(connection, parsed)
                    )
                    history_verified = verify_server_applied_chain(
                        connection, models, args.database, identity
                    )

            if connection.dialect in ("mysql", "postgresql") and any(
                plan.changes for plan in plans
            ):
                from .connections import _mysql_database_identity, _postgres_database_identity
                from .migration_history import review_history
                from .migration_review import (
                    review_server_column_widening,
                    review_server_default_addition,
                    review_server_model_changes,
                    review_server_nullability_change,
                )

                try:
                    identity = (
                        _mysql_database_identity(connection, parsed)
                        if connection.dialect == "mysql"
                        else _postgres_database_identity(connection, parsed)
                    )
                    reviewers = (
                        review_server_model_changes,
                        review_server_column_widening,
                        review_server_nullability_change,
                        review_server_default_addition,
                    )
                    proposal = None

                    for reviewer in reviewers:
                        try:
                            proposal = reviewer(connection, models, args.database, identity)
                            break
                        except ValueError:
                            continue

                    if proposal is None:
                        raise ValueError("No supported single server change can be reviewed")

                    findings = review_history(connection)

                    if timeline is not None and len(timeline) > 1:
                        from .migration_history import verify_server_review_predecessor

                        # Read-only successor proof permits ordinary repeated
                        # entries, never unrelated or unresolved journal findings.
                        verify_server_review_predecessor(
                            connection, models, args.database, identity, proposal
                        )
                        findings = [
                            finding for finding in findings if finding.kind != "multiple_operations"
                        ]

                    if findings:
                        raise ValueError("Existing migration history has unresolved findings")

                    server_review = {
                        "operations": proposal.operations,
                        "statements": proposal.statements,
                        "review_fingerprint": proposal.review_sha256,
                        "execution_allowed": False,
                        "status": "ADVISORY_ONLY",
                    }
                except (ValueError, RuntimeError) as error:
                    # An unsupported proposal must not suppress the ordinary
                    # read-only drift report or suggest execution permission.
                    server_review_warning = str(error)

        rename_candidates = []
        missing_model_identities = []

        if connection.dialect not in ("mysql", "postgresql"):
            history_verified = None

    drift = bool(table_removal_review or column_removal_review) or any(
        plan.changes for plan in plans
    )
    uncertain = (
        any(plan.warnings for plan in plans)
        or bool(narrowing_warnings)
        or server_review_warning is not None
        or history_verified is False
        or bool(missing_model_identities)
        or (public_check and history_verified is None)
    )
    report = {
        "backend": "aurorasql",
        "database_alias": args.database,
        "status": ("BLOCKED" if uncertain else "CHANGES" if drift else "UP_TO_DATE")
        if public_check
        else "DRIFT"
        if drift
        else "UNVERIFIED"
        if uncertain
        else "VERIFIED",
        "advisory_only": True,
        "native_history_verified": history_verified,
        "unregistered_history_models": missing_model_identities,
        "table_rename_candidates": rename_candidates,
        "server_migration_review": server_review,
        "server_migration_warning": server_review_warning,
        "table_removal_review": table_removal_review,
        "column_removal_review": column_removal_review,
        "models": [
            {
                "reference": ref,
                "table": plan.table,
                "exists": plan.exists,
                "changes": [
                    {"kind": c.kind, "column": c.column, "detail": c.detail} for c in plan.changes
                ],
                "warnings": list(plan.warnings) + narrowing_warnings.get(plan.table, []),
            }
            for ref, plan in zip(refs, plans)
        ],
    }

    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Database: {args.database} (AuroraSQL; advisory only)")
        print(f"Schema status: {report['status']}")

        for item in report["models"]:
            print(
                f"  {item['table']}: {len(item['changes'])} change(s), {len(item['warnings'])} warning(s)"
            )

            for change in item["changes"]:
                print(
                    f"    [{change['kind']}] {change['column'] or item['table']}: {change['detail']}"
                )

            for warning in item["warnings"]:
                print(f"    [REVIEW] {warning}")

        if table_removal_review is not None:
            print(
                f"  [TABLE REMOVAL] {table_removal_review['table']}: "
                f"{table_removal_review['rows']} existing row(s); "
                "migration requires confirmation and dependency checks"
            )

        if column_removal_review is not None:
            for target in column_removal_review:
                print(
                    f"  [COLUMN REMOVAL] {target['table']}.{target['column']}: "
                    f"{target['values']} non-NULL value(s); "
                    "migration requires confirmation and dependency checks"
                )

        for candidate in rename_candidates:
            print(
                f"  [RENAME CANDIDATE] {candidate['from']} -> {candidate['to']} "
                "(historical identity; execution disabled)"
            )

        if history_verified is False:
            print("  [REVIEW] Native migration history is not verified; execution must be refused")

        for reference in missing_model_identities:
            print(f"  [REVIEW] Model no longer registered: {reference}; physical table retained")

        if server_review is not None:
            for operation in server_review["operations"]:
                print(f"  [SERVER CANDIDATE] {operation['kind']}: {operation['table']}")

            print("  [REVIEW] Server execution remains disabled pending backend safety acceptance")

        if server_review_warning is not None:
            print(f"  [REVIEW] Migration proposal refused: {server_review_warning}")

        print("No migration has been approved or executed.")

    if args.check or public_check:
        return 3 if uncertain else 2 if drift else 0

    return 0


def _print_readiness(args, status, reason=None, *, init_command=None, sessions=None):
    """Present initialization facts without implying approval to write."""
    report = {
        "backend": "aurorasql",
        "database_alias": args.database,
        "status": status,
        "read_only": True,
    }
    if reason:
        report["reason"] = reason
    if sessions:
        report["integrated_sessions"] = sessions
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Database: {args.database} (AuroraSQL; advisory only)")
        if status == "READY":
            print("Schema status: READY for initialization review")
        else:
            print(f"Schema status: {status}")
        if reason:
            print(reason)
        if init_command:
            print(f"Next: {init_command} (requires review and confirmation).")
        print("No database or schema changes were made.")
    return 3 if status == "BLOCKED" else 0


def run_check(args):
    """Public read-only model/database readiness check.

    The older run_plan contract remains available for existing callers. A
    missing SQLite file is READY for *review*, never an implicit write permit.
    """
    config, base_dir = _load_config(args.config)
    if args.database not in config.names():
        reason = "Unknown database alias. Select a configured database name."
        alias = (
            args.database
            if isinstance(args.database, str) and _ALIAS.fullmatch(args.database)
            else None
        )
        report = {
            "backend": "aurorasql",
            "database_alias": alias,
            "status": "BLOCKED",
            "read_only": True,
            "reason": reason,
        }
        if args.format == "json":
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            label = alias if alias is not None else "invalid selection"
            print(f"Database: {label} — BLOCKED: {reason}")
        return 3
    url = config.resolve(args.database)
    init_command = "aurora db init"
    if getattr(args, "database_explicit", True) or len(config.names()) > 1:
        init_command += f" --database {args.database}"
    try:
        refs, models = _select_models(args, base_dir)
    except Exception as error:
        from aurora.cli import _database_failure

        return _print_readiness(
            args,
            "BLOCKED",
            _database_failure(error, args, "check").removeprefix("aurora: ").strip(),
        )

    if not refs:
        return _print_readiness(
            args, "BLOCKED", "No models found. Add a model with 'aurora model add NAME'."
        )

    from .cli_init import (
        _dialect_for_init_scheme,
        _integrated_sessions_selected,
        _mysql_read_only_preflight,
        _postgres_read_only_preflight,
        _preflight,
        _sqlite_init_path,
        _validate_initial_models,
        is_missing_database,
        is_verified_missing_postgres,
    )
    from .schema import model_validation_reason

    parsed = urlsplit(url)
    dialect = _dialect_for_init_scheme(parsed.scheme)

    try:
        models = _validate_initial_models(models, dialect)
    except ValueError as error:
        reason = model_validation_reason(error)
        if str(error) == "Model table name is reserved for migration history":
            reason = str(error)
        return _print_readiness(
            args,
            "BLOCKED",
            reason
            or "Selected model declarations are invalid or unsupported; review model fields and references.",
        )

    integrated = _integrated_sessions_selected(base_dir, args.database, config)

    if dialect == "sqlite":
        try:
            db_file = _sqlite_init_path(parsed, base_dir)
        except ValueError as error:
            return _print_readiness(args, "BLOCKED", str(error))

        if not db_file.exists():
            return _print_readiness(
                args,
                "READY",
                "Database is empty or missing; initialization can be reviewed.",
                init_command=init_command,
            )

        raw = sqlite3.connect(
            db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
        )
        with Connection(raw, "sqlite") as connection:
            report = _preflight(connection, models, args.database, project_root=base_dir)
            if report["status"] == "EMPTY":
                return _print_readiness(
                    args,
                    "READY",
                    "Database is empty or missing; initialization can be reviewed.",
                    init_command=init_command,
                )
            if integrated and report["status"] == "ALREADY_INITIALIZED":
                from .schema_inspection import _sqlite_session_table

                if not _sqlite_session_table(raw):
                    return _print_readiness(
                        args,
                        "UP_TO_DATE",
                        "Model schema is current; integrated sessions are pending.",
                        init_command=init_command,
                        sessions="PENDING",
                    )

    if dialect in ("mysql", "postgresql"):
        try:
            connection = config.connect(args.database)
        except Exception as error:
            if is_missing_database(error, parsed.scheme) or (
                dialect == "postgresql" and is_verified_missing_postgres(error, url)
            ):
                return _print_readiness(
                    args,
                    "READY",
                    "Selected database is missing; creation requires appropriate privileges and confirmation.",
                    init_command=init_command,
                )
            from aurora.cli import _database_failure

            return _print_readiness(
                args,
                "BLOCKED",
                _database_failure(error, args, "check").removeprefix("aurora: ").strip(),
            )

        with connection:
            preflight = (
                _postgres_read_only_preflight
                if dialect == "postgresql"
                else _mysql_read_only_preflight
            )
            report = preflight(connection, models, args.database, project_root=base_dir)
            sessions = None
            if integrated and report["status"] == "ALREADY_INITIALIZED":
                from .schema_inspection import _server_session_table

                sessions = "VERIFIED" if _server_session_table(connection) else "PENDING"

        if report["status"] == "EMPTY":
            return _print_readiness(
                args,
                "READY",
                "Database is empty; initialization can be reviewed.",
                init_command=init_command,
            )
        if report["status"] == "ALREADY_INITIALIZED":
            pending = sessions == "PENDING"
            return _print_readiness(
                args,
                "UP_TO_DATE",
                "Model schema is current; integrated sessions are pending." if pending else None,
                init_command=init_command if pending else None,
                sessions=sessions,
            )

        # Initialization refusal is not automatically migration refusal.
        from .connections import _mysql_database_identity, _postgres_database_identity
        from .migration_history import read_history
        from .migration_review import inspect_server_forward_change, migration_review_reason

        with config.connect(args.database) as connection:
            try:
                _, latest = read_history(connection, base_dir, args.database)
                identity_fn = (
                    _mysql_database_identity if dialect == "mysql" else _postgres_database_identity
                )
                identity = identity_fn(connection, parsed)
                kind, operations = inspect_server_forward_change(
                    connection, models, base_dir, args.database, identity, latest["models"]
                )
                if kind == "unchanged":
                    raise RuntimeError("Current declarations could not be independently verified")
                status = "CHANGES"
                reason = "Verified server migration candidate; confirmation required."
            except (ValueError, RuntimeError) as error:
                status = "BLOCKED"
                reason = migration_review_reason(error)
                operations = ()

        result = {
            "database_alias": args.database,
            "status": status,
            "read_only": True,
            "reason": reason,
            "operations": operations,
        }
        if args.format == "json":
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(f"Database: {args.database} — {status}: {reason}")
            for operation in operations:
                print(f"  {operation['kind']}: {operation['table']}")
            print("No migration has been approved or executed.")
        return 2 if status == "CHANGES" else 3

    return run_plan(args, public_check=True)
