"""Read-only AuroraSQL initialization preflight; no schema or journal writes."""

import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from .cli_check import _load_config, _select_models
from .connections import (
    Connection,
    _mysql_database_identity,
    _postgres_database_identity,
    connect,
)
from .schema_inspection import inspect_table
from .schema_planning import plan_schema


def _preflight(connection, models, alias, *, project_root=None):
    # Refuse unknown existing schema rather than silently adopting it.
    dialect = connection.dialect

    if dialect == "sqlite":
        rows = connection.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        existing = {row["name"] for row in rows}
    elif dialect == "mysql":
        rows = connection.fetch_all(
            "SELECT TABLE_NAME AS name FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'"
        )
        existing = {row["name"] for row in rows}
    else:
        rows = connection.fetch_all(
            "SELECT tablename AS name FROM pg_catalog.pg_tables WHERE schemaname = current_schema()"
        )
        existing = {row["name"] for row in rows}

    target = {model.__table_name__ for model in models}
    plans = [plan_schema(connection, model, models=models) for model in models]
    missing = [p.table for p in plans if not p.exists]
    warnings = [warning for p in plans for warning in p.warnings]
    drift = [p.table for p in plans if p.exists and (p.changes or p.warnings)]
    unexpected = existing - target
    verified_current = False

    if dialect in ("mysql", "postgresql") and existing.intersection(
        {"migrations", "__migrations__"}
    ):
        from .migration_history import read_history
        from .snapshots import schema_snapshot

        try:
            _, latest = read_history(connection, project_root or Path.cwd(), alias)
            # An index recorded in the verified physical history is not
            # unreviewed drift. The history reader already compared that
            # entire witness with the current server catalog.
            indexed = {item["table"]: set(item["indexes"]) for item in latest["physical_schema"]}
            plans = [
                plan_schema(
                    connection,
                    model,
                    models=models,
                    trusted_indexes=indexed.get(model.__table_name__, ()),
                )
                for model in models
            ]
            missing = [plan.table for plan in plans if not plan.exists]
            warnings = [warning for plan in plans for warning in plan.warnings]
            drift = [
                plan.table for plan in plans if plan.exists and (plan.changes or plan.warnings)
            ]
            unexpected -= {"migrations", "__migrations__"}
            if "__sessions__" in unexpected:
                from .schema_inspection import _server_session_table

                if _server_session_table(connection):
                    unexpected.remove("__sessions__")
            if "__backups__" in unexpected:
                from .backup_catalog import _catalog_exists

                if _catalog_exists(connection):
                    unexpected.remove("__backups__")
            verified_current = (
                not unexpected
                and not missing
                and not drift
                and latest["models"]
                == schema_snapshot(*models, dialect=dialect, allow_v2=True)["tables"]
            )
        except (RuntimeError, ValueError, OSError) as error:
            return {
                "database_alias": alias,
                "read_only": True,
                "status": "REFUSED",
                "reason": str(error),
                "existing_tables": sorted(existing),
                "missing_tables": missing,
                "unexpected_tables": sorted(unexpected),
                "review_warnings": warnings,
                "model_tables": sorted(target),
            }
    if dialect == "sqlite" and existing.intersection({"migrations", "__migrations__"}):
        from .migration_history import sqlite_read_history as read_history
        from .migration_review import sqlite_matches_models as matches_models

        # Do not confuse a malformed or incomplete single-table history with
        # a harmless model change. Its independent schema witness must agree.
        try:
            database_path = connection._raw.execute("PRAGMA database_list").fetchall()[0][2]
            base_dir = Path(project_root) if project_root is not None else Path.cwd()
            read_history(connection._raw, base_dir, database_path)
            from .schema_inspection import _sqlite_session_table

            if _sqlite_session_table(connection._raw):
                unexpected.discard("__sessions__")
            unexpected -= {"migrations", "__migrations__"}
            if "__backups__" in unexpected:
                from .cli_backup import _catalog_exists

                if _catalog_exists(connection._raw):
                    unexpected.remove("__backups__")
            verified_current = (
                not unexpected
                and not missing
                and not drift
                and matches_models(connection._raw, models)
            )
        except (RuntimeError, ValueError, sqlite3.Error) as error:
            return {
                "database_alias": alias,
                "read_only": True,
                "status": "REFUSED",
                "reason": str(error),
                "existing_tables": sorted(existing),
                "missing_tables": missing,
                "unexpected_tables": sorted(unexpected),
                "review_warnings": warnings,
                "model_tables": sorted(target),
            }
    elif dialect == "sqlite" and existing:
        from .migration_timeline import _JOURNALS, inspect_native_history, verify_current_models

        # Internal history tables are never model tables. Trust their presence
        # only when the complete chain and physical schema independently agree.
        unexpected -= _JOURNALS

        if not unexpected and not missing and not drift:
            timeline, entries, findings = inspect_native_history(connection, alias)
            verified_current = (
                not findings
                and timeline is not None
                and verify_current_models(connection._raw, models, timeline, entries)
            )

    status = (
        "EMPTY"
        if not existing
        else "ALREADY_INITIALIZED"
        if verified_current
        else "REFUSED"
        if unexpected or missing or drift
        else "EXISTING_UNVERIFIED"
    )
    return {
        "database_alias": alias,
        "read_only": True,
        "status": status,
        "existing_tables": sorted(existing),
        "missing_tables": missing,
        "unexpected_tables": sorted(unexpected),
        "review_warnings": warnings,
        "model_tables": sorted(target),
    }


def _postgres_read_only_preflight(connection, models, alias, *, project_root=None):
    """Inspect one PostgreSQL schema snapshot with server-enforced read-only access.

    AuroraSQL's PostgreSQL connections normally use autocommit. Explicitly
    opening a READ ONLY transaction ensures all catalog queries share a stable
    snapshot and cannot accidentally execute DDL or write journal entries.
    """

    if connection.dialect != "postgresql":
        raise ValueError("PostgreSQL preflight requires a PostgreSQL connection")

    connection._ensure_open()

    if connection._transaction_active:
        raise RuntimeError("Cannot inspect inside an active AuroraSQL transaction")

    raw = connection._raw
    raw.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

    try:
        report = _preflight(connection, models, alias, project_root=project_root)
        report["transaction_mode"] = "REPEATABLE READ, READ ONLY"
        report["write_enabled"] = False
        return report
    finally:
        # Roll back even on success. Preflight must leave no open transaction.
        raw.rollback()


def _dialect_for_init_scheme(scheme):
    """Validate DDL using the actual configured engine, never SQLite by default."""

    if scheme in ("sqlite", "sqlite+pysqlite"):
        return "sqlite"

    if scheme == "postgresql+psycopg":
        return "postgresql"

    if scheme in ("mysql+pymysql", "mysql+mysqlconnector"):
        return "mysql"

    raise ValueError("Unsupported database driver for AuroraSQL initialization")


def _sqlite_init_path(parsed, base_dir):
    """Resolve SQLite initialization to the same file as the connection layer.

    Three-slash URLs are project-relative; four-slash URLs are absolute.
    Never follow a symbolic-link database target during initialization.
    """
    if (
        parsed.scheme not in ("sqlite", "sqlite+pysqlite")
        or parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Initialization requires a SQLite file URL without host or URL options")

    path = unquote(parsed.path)
    if path == "/:memory:":
        raise ValueError("In-memory initialization is not supported")
    if path.startswith("//"):
        target = Path(path[1:]).expanduser()
    elif path.startswith("/"):
        target = Path(base_dir) / path[1:]
    else:
        raise ValueError("Invalid SQLite initialization path")

    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("SQLite initialization requires an ordinary database file")
    if not target.exists() and not target.parent.is_dir():
        raise ValueError("New SQLite file creation requires an existing directory")
    return target


def _validate_initial_models(models, dialect):
    """Validate declarations and reserved table names before provisioning."""
    from . import migration_history
    from .schema import validate_init_models

    models = validate_init_models(models, dialect=dialect, allow_extended=True)
    reserved = {
        migration_history.TABLE,
        migration_history.LEGACY_TABLE,
        migration_history.SQLITE_BACKUP_TABLE,
    }
    if dialect == "sqlite":
        reserved.update(migration_history._SQLITE_OLD)
    if any(
        model.__table_name__ in reserved
        or (dialect != "sqlite" and model.__table_name__.startswith("aurorasql_"))
        for model in models
    ):
        raise ValueError("Model table name is reserved for migration history")
    return models


def _integrated_sessions_selected(root, alias, config):
    """Resolve the approved session alias without opening a database."""
    from aurora.core.app_settings import load_application_settings

    path = Path(root) / "aurora_config.json"
    if not path.exists():
        return False
    settings = load_application_settings(path).constructor_options.get("sessions")
    if not settings or settings.backend != "integrated":
        return False
    config.resolve(settings.database)
    return settings.database == alias


def run_init_check(args):
    """Inspect whether initialization is safe without applying schema changes."""
    config, base_dir = _load_config(args.config)
    refs, models = _select_models(args, base_dir)
    url = config.resolve(args.database)
    parsed = urlsplit(url)
    dialect = _dialect_for_init_scheme(parsed.scheme)
    models = _validate_initial_models(models, dialect)
    integrated_sessions = _integrated_sessions_selected(base_dir, args.database, config)

    if parsed.scheme in ("sqlite", "sqlite+pysqlite"):
        db_file = _sqlite_init_path(parsed, base_dir)

        if not db_file.is_file():
            report = {
                "database_alias": args.database,
                "read_only": True,
                "status": "MISSING_DATABASE",
                "model_tables": sorted(m.__table_name__ for m in models),
            }
        else:
            raw = sqlite3.connect(
                db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
            )

            with Connection(raw, "sqlite") as connection:
                report = _preflight(connection, models, args.database, project_root=base_dir)
                if integrated_sessions and report["status"] in ("EMPTY", "ALREADY_INITIALIZED"):
                    from .schema_inspection import _sqlite_session_table

                    report["integrated_sessions"] = (
                        "VERIFIED" if _sqlite_session_table(raw) else "PENDING"
                    )
    elif parsed.scheme == "postgresql+psycopg":
        with config.connect(args.database) as connection:
            report = _postgres_read_only_preflight(
                connection, models, args.database, project_root=base_dir
            )
            report["write_enabled"] = False
            report["proposal_sha256"] = (
                _postgres_approval_digest(
                    models,
                    args.database,
                    _postgres_database_identity(connection, parsed),
                    **({"integrated_sessions": True} if integrated_sessions else {}),
                )
                if report["status"] == "EMPTY" and not _unsafe_warnings(report)
                else None
            )
            report["approval_sha256"] = None
            if integrated_sessions and report["status"] in ("EMPTY", "ALREADY_INITIALIZED"):
                from .schema_inspection import _server_session_table

                report["integrated_sessions"] = (
                    "VERIFIED" if _server_session_table(connection) else "PENDING"
                )
    else:
        # MySQL remains read-only by convention; a dedicated permission-limited
        # account is required until its own guarded preflight is implemented.
        with config.connect(args.database) as connection:
            report = _mysql_read_only_preflight(
                connection, models, args.database, project_root=base_dir
            )
            if integrated_sessions and report["status"] in ("EMPTY", "ALREADY_INITIALIZED"):
                from .schema_inspection import _server_session_table

                report["integrated_sessions"] = (
                    "VERIFIED" if _server_session_table(connection) else "PENDING"
                )

    if integrated_sessions and report["status"] == "MISSING_DATABASE":
        report["integrated_sessions"] = "PENDING"
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] in ("EMPTY", "MISSING_DATABASE", "ALREADY_INITIALIZED") else 3


def _approval_digest(models, alias, db_path, *, integrated_sessions=False):
    """Bind the whole dependency-ordered schema and database identity."""
    from hashlib import sha256

    from .schema import create_table_sql

    reviewed = "\n".join(
        [
            alias,
            str(db_path.resolve()),
            *(create_table_sql(model, "sqlite", models=models) for model in models),
        ]
    )
    if integrated_sessions:
        from .schema_inspection import _SQLITE_SESSION_DDL

        reviewed += "\n" + _SQLITE_SESSION_DDL
    return sha256(reviewed.encode("utf-8")).hexdigest()


def _postgres_approval_digest(models, alias, database_identity, *, integrated_sessions=False):
    """Fingerprint an ordered PostgreSQL create-only proposal without credentials.

    This is an advisory token, NOT permission to execute DDL. The actual
    execution gate requires a separate locked, transactional implementation.
    """
    from hashlib import sha256

    from .schema import create_table_sql

    if not isinstance(database_identity, str) or not database_identity:
        raise ValueError("PostgreSQL database identity is required")

    proposal = json.dumps(
        {
            "version": "aurorasql-postgresql-init-preview-v1",
            "alias": alias,
            "database_identity": database_identity,
            "ordered_ddl": [
                create_table_sql(model, "postgresql", models=models) for model in models
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    if integrated_sessions:
        from .schema_inspection import _SERVER_SESSION_DDL

        proposal += "\n" + _SERVER_SESSION_DDL["postgresql"]
    return sha256(proposal.encode("utf-8")).hexdigest()


def _mysql_approval_digest(models, alias, identity, *, integrated_sessions=False):
    """Fingerprint the entire ordered MySQL CREATE-only proposal."""
    from hashlib import sha256

    from .schema import create_table_sql

    proposal = json.dumps(
        {
            "version": "aurorasql-mysql-init-v1",
            "alias": alias,
            "database_identity": identity,
            "ordered_ddl": [create_table_sql(model, "mysql", models=models) for model in models],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    if integrated_sessions:
        from .schema_inspection import _SERVER_SESSION_DDL

        proposal += "\n" + _SERVER_SESSION_DDL["mysql"]
    return sha256(proposal.encode("utf-8")).hexdigest()


def _mysql_read_only_preflight(connection, models, alias, *, project_root=None):
    """Inspect MySQL without writes; DDL is not transactional."""

    if connection.dialect != "mysql":
        raise ValueError("MySQL preflight requires a MySQL connection")

    report = _preflight(connection, models, alias, project_root=project_root)
    report["write_enabled"] = False
    report["transactional_ddl"] = False
    return report


def _foreign_key_violations(connection):
    """Return SQLite foreign-key violations after the complete DDL batch."""
    return connection._raw.execute("PRAGMA foreign_key_check").fetchall()


def _execute_batch(connection, models, alias="default", title="Initial migration"):
    """One migration lock, per-table journal entries, no automatic recovery.

    Caller must have performed a complete locked preflight before invoking.
    """
    from hashlib import sha256
    from uuid import uuid4

    from .migration_coordination import migration_lock
    from .migration_history import (
        CreateApproval,
        execute_create,
        initialize_history,
        list_history,
        review_history,
    )
    from .migration_journal import initialize_intent_journal_locked
    from .migration_timeline import complete_initial, prepare_initial
    from .schema import _quote, create_table_sql

    # SQLite PRAGMA foreign_keys cannot be changed inside a transaction.
    # Enable it before BEGIN IMMEDIATE and fail closed if it is not active.
    if connection.dialect != "sqlite":
        raise ValueError("Coordinated initialization currently supports SQLite only")

    connection._ensure_open()

    if connection._transaction_active or connection._raw.in_transaction:
        raise RuntimeError("Foreign-key initialization requires no active transaction")

    connection._raw.execute("PRAGMA foreign_keys = ON")

    if connection._raw.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("SQLite foreign-key enforcement could not be enabled")

    operation_ids = []

    with migration_lock(connection):
        if inspect_table(connection, "aurorasql_schema_history").exists:
            raise RuntimeError("Existing migration journal requires manual review")
        # Revalidate under the lock, including any external schema change.
        report = _preflight(connection, models, alias)

        if report["status"] != "EMPTY" or _unsafe_warnings(report):
            raise RuntimeError("Database changed before locked initialization")

        initialize_history(connection, confirm=True)
        prepare_initial(connection._raw, models, alias, title)
        initialize_intent_journal_locked(connection._raw)
        journal = _quote("aurorasql_schema_history", connection.dialect)

        for model in models:
            sql = create_table_sql(model, connection.dialect)
            approval = CreateApproval(
                model.__table_name__, connection.dialect, sha256(sql.encode("utf-8")).hexdigest()
            )

            if (
                review_history(connection)
                or list_history(connection)
                and any(entry.table == model.__table_name__ for entry in list_history(connection))
            ):
                raise RuntimeError("Migration journal requires manual review")

            if inspect_table(connection, model.__table_name__).exists:
                raise RuntimeError("Table appeared during initialization")

            operation_id = str(uuid4())
            connection.execute_write(
                f"INSERT INTO {journal} (operation_id, table_name, dialect, fingerprint, status) "
                "VALUES (:id, :name, :dialect, :fingerprint, :status)",
                {
                    "id": operation_id,
                    "name": model.__table_name__,
                    "dialect": connection.dialect,
                    "fingerprint": approval.fingerprint,
                    "status": "started",
                },
            )

            try:
                execute_create(connection, model, approval, confirm=True)
            except BaseException:
                try:
                    connection.execute_write(
                        f"UPDATE {journal} SET status=:status WHERE operation_id=:id",
                        {"status": "uncertain", "id": operation_id},
                    )
                except BaseException:
                    pass

                raise

            connection.execute_write(
                f"UPDATE {journal} SET status=:status WHERE operation_id=:id",
                {"status": "applied", "id": operation_id},
            )
            operation_ids.append(operation_id)
        # Verify that the resulting schema has no broken FK references before
        # releasing coordination. Any failure leaves the journal for review.
        try:
            violations = _foreign_key_violations(connection)
        except BaseException:
            # A failed integrity inspection is not proof that the schema is safe.
            # Preserve uncertainty in the journal before releasing the lock.
            _mark_batch_uncertain(connection, journal, operation_ids)
            raise

        if violations:
            _mark_batch_uncertain(connection, journal, operation_ids)
            raise RuntimeError("SQLite foreign-key check failed; review migration journal")

        complete_initial(connection._raw)

    return operation_ids


def _mark_batch_uncertain(connection, journal, operation_ids):
    """Best-effort durable warning when post-DDL integrity cannot be certified."""

    for operation_id in operation_ids:
        try:
            connection.execute_write(
                f"UPDATE {journal} SET status=:status WHERE operation_id=:id",
                {"status": "uncertain", "id": operation_id},
            )
        except BaseException:
            # Preserve the original failure. Never auto-retry this database.
            pass


def _unsafe_warnings(report):
    return [
        warning
        for warning in report["review_warnings"]
        if warning != "Preview only: creating a table requires explicit approval and execution."
    ]


def _server_initial_decision(args, report, digest, models, dialect, *, integrated_sessions=False):
    """Review a server initialization interactively or retain explicit automation."""
    import sys

    from .migration_review import migration_title

    eligible = report["status"] == "EMPTY" and not _unsafe_warnings(report)
    interactive = args.approve is None and args.confirm is None

    if report["status"] == "ALREADY_INITIALIZED":
        print(f"Database {args.database} is already initialized; no changes made.")
        return None, 0

    if args.approve is None and args.confirm in ("yes", "y"):
        if not eligible:
            report["write_enabled"] = False
            print(json.dumps(report, indent=2, sort_keys=True))
            return None, 3

        title = migration_title(getattr(args, "title", None) or "", "Initial migration")
        return (digest, title), None

    if interactive:
        report["approval_sha256"] = digest if eligible else None
        report["write_enabled"] = False

        if not eligible or not sys.stdin.isatty():
            print(json.dumps(report, indent=2, sort_keys=True))
            return None, 0 if eligible else 3

        print(f"AuroraSQL initialization — {args.database} ({dialect})")

        for model in models:
            print(f"  create table: {model.__table_name__}")
        if integrated_sessions:
            print("  create internal table: __sessions__")

        if input("Initialize this database? [y/N]: ").strip().lower() != "y":
            print("Initialization cancelled; no database changes made.")
            return None, 0

        title = migration_title(getattr(args, "title", None), "Initial migration")
        return (digest, title), None

    if args.approve != digest or args.confirm != "APPLY":
        raise ValueError("Exact schema approval and --confirm APPLY are required")

    # Automation must never wait for an interactive title prompt.
    title = migration_title(getattr(args, "title", None) or "", "Initial migration")
    return (args.approve, title), None


def run_init_apply(args):
    """Create an absent configured database if authorized, then initialize schema."""
    try:
        return _run_init_apply_existing(args)
    except Exception as error:
        config, _ = _load_config(args.config)
        url = config.resolve(args.database)
        scheme = urlsplit(url).scheme
        if not (
            is_missing_database(error, scheme)
            or (scheme == "postgresql+psycopg" and is_verified_missing_postgres(error, url))
        ):
            raise
        _, models = _select_models(args, Path(args.config).resolve().parent)
        models = _validate_initial_models(
            models, "mysql" if scheme.startswith("mysql") else "postgresql"
        )
        integrated = _integrated_sessions_selected(
            Path(args.config).resolve().parent, args.database, config
        )
        created = provision_database(
            url,
            models,
            alias=args.database,
            confirm=getattr(args, "confirm", None),
            **({"integrated_sessions": True} if integrated else {}),
        )
        if not created:
            return 0
        try:
            # The creation review already approved initialization of the listed
            # models. Do not ask a second question after creating the database.
            from copy import copy

            approved = copy(args)
            if getattr(approved, "approve", None) is None:
                approved.confirm = "yes"
            return _run_init_apply_existing(approved)
        except Exception as failure:
            # Preserve the cause for diagnostics while never printing raw driver text.
            raise RuntimeError(
                "Server database was created, but schema initialization did not finish. "
                "Preserve the database and inspect its schema and history; do not delete or blindly retry."
            ) from failure


def _recheck_session_configuration(args, root, url):
    from aurora.core.project_policy import project_is_production

    config, _ = _load_config(args.config)
    if (
        project_is_production(root)
        or config.resolve(args.database) != url
        or not _integrated_sessions_selected(root, args.database, config)
    ):
        raise RuntimeError("Session provisioning configuration changed after approval")


def _enable_server_sessions(args, connection, models, root, url, parsed, identity):
    import sys

    from .initialization import provision_server_sessions

    if args.approve is not None or args.confirm not in (None, "yes", "y"):
        raise ValueError(
            "Enable-later session provisioning requires --confirm yes or interactive confirmation"
        )
    print(
        f"Database: {args.database} ({connection.dialect}) — create verified internal table __sessions__"
    )
    if args.confirm is None and (
        not sys.stdin.isatty()
        or input("Provision integrated sessions? [y/N]: ").strip().lower() not in ("y", "yes")
    ):
        print("Session provisioning not approved; no changes made.")
        return 0
    _recheck_session_configuration(args, root, url)
    created = provision_server_sessions(
        connection,
        root,
        args.database,
        models,
        parsed=parsed,
        expected_identity=identity,
        confirm=True,
    )
    print(
        "Integrated session table provisioned."
        if created
        else "Integrated session table already verified; no changes made."
    )
    return 0


def _run_init_apply_existing(args):
    """Initialize a verified existing database using the original guarded path."""
    config, base_dir = _load_config(args.config)
    refs, models = _select_models(args, base_dir)
    url = config.resolve(args.database)
    parsed = urlsplit(url)
    integrated_sessions = _integrated_sessions_selected(base_dir, args.database, config)

    if parsed.scheme == "postgresql+psycopg":
        models = _validate_initial_models(models, "postgresql")

        with config.connect(args.database) as connection:
            identity = _postgres_database_identity(connection, parsed)
            digest = (
                _postgres_approval_digest(models, args.database, identity, integrated_sessions=True)
                if integrated_sessions
                else _postgres_approval_digest(models, args.database, identity)
            )

            report = _postgres_read_only_preflight(
                connection, models, args.database, project_root=base_dir
            )
            if integrated_sessions and report["status"] == "ALREADY_INITIALIZED":
                from .schema_inspection import _server_session_table

                if not _server_session_table(connection):
                    return _enable_server_sessions(
                        args, connection, models, base_dir, url, parsed, identity
                    )
            decision, result = (
                _server_initial_decision(
                    args, report, digest, models, "PostgreSQL", integrated_sessions=True
                )
                if integrated_sessions
                else _server_initial_decision(args, report, digest, models, "PostgreSQL")
            )

            if decision is None:
                return result

            from .initialization import execute_server_forward_init

            if integrated_sessions:
                _recheck_session_configuration(args, base_dir, url)
            snapshot = execute_server_forward_init(
                connection,
                models,
                base_dir,
                args.database,
                approval=decision[0],
                expected_approval=digest,
                expected_identity=identity,
                parsed=parsed,
                title=decision[1],
                **({"integrated_sessions": True} if integrated_sessions else {}),
            )

        print(f"Initialized database: {args.database} (PostgreSQL).")
        print(
            f"Created {len(models)} table(s): {', '.join(model.__table_name__ for model in models)}."
        )
        print(f"Schema snapshot: {snapshot}")
        return 0

    if parsed.scheme == "mysql+pymysql":
        models = _validate_initial_models(models, "mysql")

        with config.connect(args.database) as connection:
            identity = _mysql_database_identity(connection, parsed)
            digest = (
                _mysql_approval_digest(models, args.database, identity, integrated_sessions=True)
                if integrated_sessions
                else _mysql_approval_digest(models, args.database, identity)
            )

            report = _mysql_read_only_preflight(
                connection, models, args.database, project_root=base_dir
            )
            if integrated_sessions and report["status"] == "ALREADY_INITIALIZED":
                from .schema_inspection import _server_session_table

                if not _server_session_table(connection):
                    return _enable_server_sessions(
                        args, connection, models, base_dir, url, parsed, identity
                    )
            decision, result = (
                _server_initial_decision(
                    args, report, digest, models, "MySQL", integrated_sessions=True
                )
                if integrated_sessions
                else _server_initial_decision(args, report, digest, models, "MySQL")
            )

            if decision is None:
                return result

            from .initialization import execute_server_forward_init

            if integrated_sessions:
                _recheck_session_configuration(args, base_dir, url)
            snapshot = execute_server_forward_init(
                connection,
                models,
                base_dir,
                args.database,
                approval=decision[0],
                expected_approval=digest,
                expected_identity=identity,
                parsed=parsed,
                title=decision[1],
                **({"integrated_sessions": True} if integrated_sessions else {}),
            )

        print(f"Initialized database: {args.database} (MySQL).")
        print(
            f"Created {len(models)} table(s): {', '.join(model.__table_name__ for model in models)}."
        )
        print(f"Schema snapshot: {snapshot}")
        return 0

    if parsed.scheme not in ("sqlite", "sqlite+pysqlite"):
        raise ValueError("Guarded initialization is not enabled for this database driver")

    models = _validate_initial_models(models, "sqlite")

    db_file = _sqlite_init_path(parsed, base_dir)

    digest = _approval_digest(
        models, args.database, db_file, integrated_sessions=integrated_sessions
    )
    confirm_value = getattr(args, "confirm", None)
    simple_confirm = args.approve is None and confirm_value in ("yes", "y")
    interactive = args.approve is None and confirm_value is None
    create_file = not db_file.exists()

    if create_file and not (simple_confirm or interactive):
        raise ValueError("New SQLite file creation requires approval")

    if create_file and interactive:
        import sys

        if not sys.stdin.isatty():
            raise ValueError("New SQLite database file requires an interactive terminal")

    if not create_file:
        with Connection(
            sqlite3.connect(
                db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
            ),
            "sqlite",
        ) as checked:
            preflight = _preflight(checked, models, args.database, project_root=base_dir)
            from .schema_inspection import _sqlite_session_table

            provision_sessions = (
                integrated_sessions
                and preflight["status"] == "ALREADY_INITIALIZED"
                and not _sqlite_session_table(checked._raw)
            )

        if provision_sessions:
            import sys

            if not (interactive or simple_confirm):
                raise ValueError(
                    "Enable-later session provisioning requires --confirm yes or interactive confirmation"
                )
            print(
                f"Database: {args.database} (SQLite) — create verified internal table __sessions__"
            )
            if interactive and (
                not sys.stdin.isatty()
                or input("Provision integrated sessions? [y/N]: ").strip().lower()
                not in ("y", "yes")
            ):
                print("Session provisioning not approved; no changes made.")
                return 0
            current_config, _ = _load_config(args.config)
            if current_config.resolve(args.database) != url or not _integrated_sessions_selected(
                base_dir, args.database, current_config
            ):
                raise RuntimeError("Session provisioning configuration changed after approval")
            from contextlib import closing

            from .initialization import sqlite_provision_sessions

            with closing(
                sqlite3.connect(db_file.as_uri() + "?mode=rw", uri=True, isolation_level=None)
            ) as raw:
                created = sqlite_provision_sessions(raw, base_dir, db_file, models, confirm=True)
            print(
                "Integrated session table provisioned."
                if created
                else "Integrated session table already verified; no changes made."
            )
            return 0

        if preflight["status"] == "ALREADY_INITIALIZED":
            if args.approve is not None or (args.confirm is not None and not simple_confirm):
                raise RuntimeError("Database changed after review; initialization refused")

            print(f"Database {args.database} is already initialized; no changes made.")
            return 0

        if preflight["status"] != "EMPTY":
            raise ValueError(
                "Existing SQLite database is not eligible for initialization; review with 'aurora db check' and use 'aurora db migrate' for supported model changes"
            )

    if interactive:
        import sys

        if sys.stdin.isatty():
            if not create_file:
                with Connection(
                    sqlite3.connect(
                        db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
                    ),
                    "sqlite",
                ) as checked:
                    preflight = _preflight(checked, models, args.database, project_root=base_dir)

                if preflight["status"] != "EMPTY" or _unsafe_warnings(preflight):
                    raise RuntimeError("Initialization preflight is not eligible")

            print(f"AuroraSQL initialization — {args.database} (SQLite)")

            if create_file:
                print(f"  create database file: {db_file.resolve()}")

            for model in models:
                print(f"  create table: {model.__table_name__}")
            if integrated_sessions:
                print("  create internal table: __sessions__")

            if input("Initialize this database? [y/N]: ").strip().lower() != "y":
                print("Initialization cancelled; no database changes made.")
                return 0

            approved_digest = digest
            approved_confirm = "APPLY"
        else:
            if getattr(args, "title", None) is not None:
                raise ValueError("Noninteractive initialization title requires explicit approval")

            approved_digest = None
            approved_confirm = None
    elif simple_confirm:
        approved_digest = digest
        approved_confirm = "APPLY"
    else:
        approved_digest = args.approve
        approved_confirm = args.confirm

    if approved_digest is None and approved_confirm is None:
        raw = sqlite3.connect(
            db_file.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
        )

        with Connection(raw, "sqlite") as connection:
            report = _preflight(connection, models, args.database)

        report["approval_sha256"] = (
            digest if report["status"] == "EMPTY" and not _unsafe_warnings(report) else None
        )
        report["write_enabled"] = False
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["status"] == "EMPTY" else 3

    if approved_digest != digest or approved_confirm != "APPLY":
        raise ValueError("Exact schema approval and --confirm APPLY are required")

    from .migration_review import migration_title

    title_value = getattr(args, "title", None)

    if not interactive:
        # An explicit acknowledgement must never trigger a title prompt,
        # even when subprocess stdin inherits an interactive terminal.
        title_value = title_value or ""

    # The default title is sufficient; do not ask for a second interactive approval.
    title = migration_title(title_value or "Initial migration", "Initial migration")

    from .snapshots import prepare_schema_record

    prepare_schema_record(base_dir, db_file, models)
    if integrated_sessions:
        from aurora.core.project_policy import project_is_production

        current_config, _ = _load_config(args.config)
        if (
            project_is_production(base_dir)
            or current_config.resolve(args.database) != url
            or not _integrated_sessions_selected(base_dir, args.database, current_config)
        ):
            raise RuntimeError("Session initialization configuration changed after approval")

    if create_file:
        # Exclusive creation happens only after the human confirms both path
        # and schema. Never overwrite or implicitly create parent directories.
        with db_file.open("xb"):
            pass

    raw = sqlite3.connect(db_file.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)

    with Connection(raw, "sqlite") as connection:
        report = _preflight(connection, models, args.database)

        if report["status"] != "EMPTY" or _unsafe_warnings(report):
            raise RuntimeError("Database changed after review; initialization refused")

        from .initialization import sqlite_initialize as initialize

        # A fresh project must use the approved single-table history; old
        # databases remain on their verified compatibility path.
        record = initialize(
            connection._raw,
            base_dir,
            db_file,
            models,
            title,
            integrated_sessions=integrated_sessions,
        )

    print(f"Initialized {len(models)} table(s) in {db_file.name}.")
    print(f"Schema snapshot: {record}")
    return 0


# Explicit creation of an absent configured server database.

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PORTS = {"mysql+pymysql": 3306, "postgresql+psycopg": 5432}


class ProvisioningUncertain(RuntimeError):
    """A CREATE DATABASE attempt may have taken effect; no automatic retry."""


def is_missing_database(error, scheme):
    """Recognize *only* the documented, unambiguous missing-db driver codes."""
    kind = type(error).__module__
    if scheme == "mysql+pymysql" and kind.startswith("pymysql"):
        return bool(error.args and type(error.args[0]) is int and error.args[0] == 1049)
    if scheme == "postgresql+psycopg" and kind.startswith("psycopg"):
        return getattr(error, "sqlstate", None) == "3D000"
    return False


def is_verified_missing_postgres(error, application_url):
    """Resolve ambiguous PostgreSQL connection-startup errors without guessing.

    Some libpq/psycopg connection failures omit SQLSTATE even when the named
    database does not exist. A successful independent catalog lookup using
    exactly the configured credentials is required before treating this as a
    missing database. Never interpret known authentication/permission errors
    as missing-database evidence.
    """
    if (
        not type(error).__module__.startswith("psycopg")
        or getattr(error, "sqlstate", None) is not None
    ):
        return False
    maintenance_url, name, maintenance_db = _same_connection_bootstrap(application_url)
    if urlsplit(application_url).scheme != "postgresql+psycopg":
        return False
    try:
        with connect(maintenance_url) as connection:
            if connection.dialect != "postgresql":
                return False
            row = connection.fetch_first("SELECT current_database() AS name")
            return bool(
                row
                and row["name"] == maintenance_db
                and not _present(connection, "postgresql+psycopg", name)
            )
    except Exception:
        # If the independent connection fails, absence has not been proved.
        return False


def _present(connection, scheme, name):
    if scheme == "mysql+pymysql":
        row = connection.fetch_first(
            "SELECT SCHEMA_NAME AS name FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=:name",
            {"name": name},
        )
    else:
        row = connection.fetch_first(
            "SELECT datname AS name FROM pg_catalog.pg_database WHERE datname=:name",
            {"name": name},
        )
    return row is not None


def _same_connection_bootstrap(application_url):
    """Use the configured account on a known existing server database.

    No second credential or new privilege is invented. The server decides
    whether this account may CREATE DATABASE; lack of privilege fails closed.
    """
    app = urlsplit(application_url)
    if app.scheme not in _PORTS or app.query or app.fragment:
        raise ValueError("Database creation requires a supported, plain server URL")
    name = unquote(app.path.lstrip("/"))
    if not _NAME.fullmatch(name):
        raise ValueError("Database creation requires a simple ASCII database name")
    # Bootstrap databases exist on standard MySQL/PostgreSQL installations.
    bootstrap = "mysql" if app.scheme == "mysql+pymysql" else "postgres"
    if name == bootstrap:
        raise ValueError("The configured database is a reserved server bootstrap database")
    return urlunsplit((app.scheme, app.netloc, "/" + bootstrap, "", "")), name, bootstrap


def provision_database(application_url, models, *, alias, confirm, integrated_sessions=False):
    """Create the target once after a proven missing-db error; never retry uncertain DDL.

    Returns only after the target is created. Schema initialization is separately
    verified and executed by the existing server-forward init implementation.
    """
    import sys

    maintenance_url, name, maintenance_db = _same_connection_bootstrap(application_url)
    app = urlsplit(application_url)
    if confirm not in (None, "yes", "y"):
        raise ValueError("Database creation requires --confirm yes or an interactive review")
    if confirm is None and not sys.stdin.isatty():
        raise ValueError("Database creation needs an interactive terminal or --confirm yes")

    # Validate endpoint and target through an already-existing independent DB.
    with connect(maintenance_url) as connection:
        if connection.dialect != ("mysql" if app.scheme == "mysql+pymysql" else "postgresql"):
            raise RuntimeError("Database creation driver differs from the application database")
        if app.scheme == "mysql+pymysql":
            witness = connection.fetch_first("SELECT DATABASE() AS name, @@hostname AS server_name")
        else:
            witness = connection.fetch_first(
                "SELECT current_database() AS name, current_user AS role"
            )
        if not witness or witness["name"] != maintenance_db:
            raise RuntimeError("Cannot verify the selected maintenance database identity")
        if _present(connection, app.scheme, name):
            raise RuntimeError(
                "Target database appeared during initialization review; no DDL executed"
            )

        print(f"AuroraSQL database initialization — {alias} ({connection.dialect})")
        print(f"  create database: {name}")
        for model in models:
            print(f"  then initialize table: {model.__table_name__}")
        if integrated_sessions:
            print("  then initialize internal table: __sessions__")
        print("  Aurora will verify database creation before initializing its schema.")
        if (
            confirm is None
            and input("Create this database and initialize its schema? [y/N]: ").strip().lower()
            != "y"
        ):
            print("Initialization cancelled; no database changes made.")
            return False

        # Recheck immediately before DDL; plain CREATE refuses a race instead
        # of silently adopting an unexpected database.
        if _present(connection, app.scheme, name):
            raise RuntimeError("Target database appeared before creation; no DDL executed")
        sql = (
            f"CREATE DATABASE `{name}`"
            if app.scheme == "mysql+pymysql"
            else f'CREATE DATABASE "{name}"'
        )
        try:
            connection.execute_write(sql)
        except Exception as error:
            raise ProvisioningUncertain(
                "Database creation outcome is uncertain; inspect server catalog before retrying"
            ) from error
        # The DDL may have taken effect even if subsequent verification fails;
        # do not delete it, retry CREATE, or assume schema initialization.
        if not _present(connection, app.scheme, name):
            raise ProvisioningUncertain(
                "Database creation outcome is uncertain; inspect server catalog before retrying"
            )
        print(f"Created and verified database: {name}.")
    return True
