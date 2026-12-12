"""Simulated native catalog checks; these do not certify live server behavior."""

from unittest.mock import Mock, patch

import pytest

from aurora.database.schema_inspection import ColumnInfo, TableInfo, _server_session_table


def mysql_catalog():
    db = Mock(dialect="mysql")
    db.fetch_first.return_value = None
    rows = [
        {"name": "token_hash", "kind": "varchar(64)", "collation": "ascii_bin"},
        {"name": "data", "kind": "longtext", "collation": "utf8mb4_bin"},
        {"name": "expires_at", "kind": "double", "collation": None},
        {"name": "version", "kind": "bigint", "collation": None},
    ]
    for row in rows:
        row.update(nullable="NO", default_sql=None, extra="", generated="")
    db.fetch_all.side_effect = [
        [
            {
                "name": "__sessions__",
                "kind": "BASE TABLE",
                "engine": "InnoDB",
                "marker": "aurora.sessions.v1",
            }
        ],
        rows,
        [{"name": "PRIMARY", "col": "token_hash", "non_unique": 0, "position": 1, "prefix": None}],
        [{"kind": "PRIMARY KEY"}],
    ]
    return db


def postgres_catalog():
    db = Mock(dialect="postgresql")
    db.fetch_first.return_value = None
    db.fetch_all.side_effect = [
        [
            {
                "name": "__sessions__",
                "kind": "r",
                "persistence": "p",
                "partitioned": False,
                "inherited": False,
                "rls": False,
                "force_rls": False,
                "resolves": True,
            }
        ],
        [{"name": "aurora_sessions_v1", "kind": "p", "deferrable": False, "validated": True}],
        [{"valid": True, "ready": True, "primary_key": True, "keys": 1, "columns": 1}],
    ]
    table = TableInfo(
        "__sessions__",
        True,
        (
            ColumnInfo("token_hash", "character varying(64)", False, True),
            ColumnInfo("data", "text", False, False),
            ColumnInfo("expires_at", "double precision", False, False),
            ColumnInfo("version", "bigint", False, False),
        ),
        indexes=("aurora_sessions_v1",),
        constraints_verified=True,
        uniqueness_verified=True,
    )
    return db, table


def test_mysql_generated_column_catalog_alias_is_quoted():
    """MySQL 8 reserves GENERATED; keep the catalog result key unchanged."""
    db = mysql_catalog()
    assert _server_session_table(db)
    sql = db.fetch_all.call_args_list[1].args[0]
    assert "GENERATION_EXPRESSION AS `generated`," in sql


def test_mysql_verified_schema_and_nontransactional_refusal():
    db = mysql_catalog()
    assert _server_session_table(db)
    db = mysql_catalog()
    db.fetch_all.side_effect = [
        [
            {
                "name": "__sessions__",
                "kind": "BASE TABLE",
                "engine": "MyISAM",
                "marker": "aurora.sessions.v1",
            }
        ]
    ]
    with pytest.raises(RuntimeError, match="Conflicting"):
        _server_session_table(db)
    db.execute_write.assert_not_called()


@pytest.mark.parametrize("dialect", ["mysql", "postgresql"])
def test_server_dependency_refuses(dialect):
    if dialect == "mysql":
        db = mysql_catalog()
        db.fetch_first.side_effect = [None, {"found": 1}]
        with pytest.raises(RuntimeError, match="dependency"):
            _server_session_table(db)
    else:
        db, table = postgres_catalog()
        db.fetch_first.side_effect = [None, {"found": 1}]
        with patch("aurora.database.schema_inspection.inspect_table", return_value=table):
            with pytest.raises(RuntimeError, match="dependency"):
                _server_session_table(db)
    db.execute_write.assert_not_called()


def test_postgres_verified_schema_and_shadow_refusal():
    db, table = postgres_catalog()
    with patch("aurora.database.schema_inspection.inspect_table", return_value=table):
        assert _server_session_table(db)
    db, _ = postgres_catalog()
    db.fetch_all.side_effect = [[]]
    db.fetch_first.return_value = {"target": "other.__sessions__"}
    with pytest.raises(RuntimeError, match="outside the selected schema"):
        _server_session_table(db)
    db.execute_write.assert_not_called()
