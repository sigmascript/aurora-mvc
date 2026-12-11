"""Canonical AuroraSQL database API for Aurora MVC."""

from .async_work import run_database_work
from .configuration import DatabaseConfiguration, configure_databases
from .connections import Connection, connect, database_errors, integrity_errors
from .migration_execution import (
    AdditiveEntry,
    execute_add_column_recorded,
    initialize_additive_history,
    list_additive_history,
)
from .migration_history import (
    CreateApproval,
    HistoryEntry,
    HistoryFinding,
    MigrationStatus,
    RecoveryAssessment,
    RecoveryPreflight,
    RecoverySchemaFinding,
    assess_recovery,
    execute_create,
    execute_create_recorded,
    initialize_history,
    list_history,
    migration_status,
    preflight_recovery,
    prepare_create,
    review_history,
    review_recovery_schema,
    unresolved_history,
)
from .migration_review import (
    AddColumnReview,
    migration_plan,
    migration_plan_json,
    review_add_column,
    snapshot_fingerprint,
    validate_migration_plan,
)
from .migration_safety import MigrationPreflight, preflight_migration
from .models import Column, Model, Query, column
from .schema import create_table, create_table_sql, create_tables
from .schema_inspection import ColumnInfo, TableInfo, inspect_table
from .schema_planning import SchemaChange, SchemaPlan, plan_schema
from .snapshots import compare_snapshots, schema_snapshot

__all__ = [
    "Connection",
    "connect",
    "DatabaseConfiguration",
    "configure_databases",
    "run_database_work",
    "database_errors",
    "integrity_errors",
    "Column",
    "Model",
    "Query",
    "column",
    "create_table",
    "create_table_sql",
    "create_tables",
    "schema_snapshot",
    "compare_snapshots",
    "migration_plan",
    "validate_migration_plan",
    "migration_plan_json",
    "snapshot_fingerprint",
    "MigrationPreflight",
    "preflight_migration",
    "AddColumnReview",
    "review_add_column",
    "AdditiveEntry",
    "initialize_additive_history",
    "list_additive_history",
    "execute_add_column_recorded",
    "ColumnInfo",
    "TableInfo",
    "inspect_table",
    "SchemaChange",
    "SchemaPlan",
    "plan_schema",
    "CreateApproval",
    "prepare_create",
    "execute_create",
    "HistoryEntry",
    "initialize_history",
    "list_history",
    "execute_create_recorded",
    "unresolved_history",
    "HistoryFinding",
    "review_history",
    "RecoveryAssessment",
    "assess_recovery",
    "RecoverySchemaFinding",
    "review_recovery_schema",
    "RecoveryPreflight",
    "preflight_recovery",
    "MigrationStatus",
    "migration_status",
]
