"""Canonical session schema and history preservation on disposable SQLite."""

import sqlite3

import pytest

from aurora.database import Model, column
from aurora.database.initialization import sqlite_initialize, sqlite_provision_sessions
from aurora.database.migration_execution import sqlite_migrate_additions
from aurora.database.migration_history import sqlite_read_history
from aurora.database.schema import validate_init_models
from aurora.database.schema_inspection import _sqlite_session_table


class Note(Model):
    id = column(int, primary_key=True)
    title = column(str, length=40)


class Label(Model):
    id = column(int, primary_key=True)


@pytest.fixture
def project(tmp_path):
    (tmp_path / "aurora_config.json").write_text('{"production": false}')
    path = tmp_path / "main.sqlite3"
    with sqlite3.connect(path, isolation_level=None) as raw:
        yield raw, tmp_path, path


def test_enable_later_preserves_history_and_application_rows(project):
    raw, root, path = project
    snapshot = sqlite_initialize(raw, root, path, [Note], "Initial")
    original_bytes = snapshot.read_bytes()
    original = sqlite_read_history(raw, root, path)
    raw.execute("INSERT INTO note VALUES (1,'keep')")
    assert sqlite_provision_sessions(raw, root, path, [Note], confirm=True)
    assert _sqlite_session_table(raw)
    assert not sqlite_provision_sessions(raw, root, path, [Note], confirm=True)
    assert sqlite_read_history(raw, root, path) == original
    assert snapshot.read_bytes() == original_bytes
    assert raw.execute("SELECT * FROM note").fetchall() == [(1, "keep")]
    assert len(list(snapshot.parent.glob("*.json"))) == 1


def test_fresh_initialization_and_forward_migration(project):
    raw, root, path = project
    sqlite_initialize(raw, root, path, [Note], "Initial", integrated_sessions=True)
    raw.execute("INSERT INTO __sessions__ VALUES ('hash','{}',100,1)")
    raw.execute("INSERT INTO note VALUES (1,'keep')")
    assert _sqlite_session_table(raw)
    sqlite_migrate_additions(raw, root, path, [Note, Label], "Add label")
    records, current = sqlite_read_history(raw, root, path)
    assert len(records) == 2
    assert {item["name"] for item in current["models"]} == {"note", "label"}
    assert raw.execute("SELECT * FROM __sessions__").fetchall() == [("hash", "{}", 100, 1)]
    assert raw.execute("SELECT * FROM note").fetchall() == [(1, "keep")]


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE __sessions__ (token_hash TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL, expires_at REAL NOT NULL, version INTEGER NOT NULL)",
        "CREATE VIEW __sessions__ AS SELECT 1",
        "CREATE TABLE __SESSIONS__ (id INTEGER PRIMARY KEY)",
    ],
)
def test_conflicting_object_never_exempted(project, ddl):
    raw, root, path = project
    sqlite_initialize(raw, root, path, [Note], "Initial")
    raw.execute(ddl)
    before = raw.execute("SELECT * FROM sqlite_master").fetchall()
    with pytest.raises(RuntimeError, match="Conflicting __sessions__"):
        sqlite_provision_sessions(raw, root, path, [Note], confirm=True)
    assert raw.execute("SELECT * FROM sqlite_master").fetchall() == before


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE INDEX unexpected ON __sessions__ (expires_at)",
        "CREATE TRIGGER unexpected AFTER DELETE ON __sessions__ BEGIN SELECT 1; END",
        "CREATE TABLE dependent (id INTEGER REFERENCES __sessions__(token_hash))",
    ],
)
def test_added_objects_or_dependencies_refuse(project, ddl):
    raw, root, path = project
    sqlite_initialize(raw, root, path, [Note], "Initial", integrated_sessions=True)
    raw.execute(ddl)
    with pytest.raises(RuntimeError):
        sqlite_read_history(raw, root, path)


def test_provision_requires_approval_development_identity_and_history(project):
    raw, root, path = project
    sqlite_initialize(raw, root, path, [Note], "Initial")
    with pytest.raises(PermissionError):
        sqlite_provision_sessions(raw, root, path, [Note])
    with pytest.raises(RuntimeError, match="target differs"):
        sqlite_provision_sessions(raw, root, root / "other.sqlite3", [Note], confirm=True)
    with pytest.raises(RuntimeError, match="models differ"):
        sqlite_provision_sessions(raw, root, path, [Note, Label], confirm=True)
    (root / "aurora_config.json").write_text('{"production": true}')
    with pytest.raises(PermissionError):
        sqlite_provision_sessions(raw, root, path, [Note], confirm=True)
    assert not _sqlite_session_table(raw)


def test_reserved_model_refused():
    class Collision(Model):
        __table__ = "__sessions__"
        id = column(int, primary_key=True)

    with pytest.raises(ValueError, match="reserved for integrated sessions"):
        validate_init_models([Collision])
