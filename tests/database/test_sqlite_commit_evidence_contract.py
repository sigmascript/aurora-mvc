"""SQLite commit interruptions must preserve committed migration evidence."""

import sqlite3
from contextlib import closing

import pytest

from aurora.database import Model, column
from aurora.database.initialization import sqlite_initialize
from aurora.database.migration_execution import sqlite_migrate_additions
from aurora.database.migration_history import sqlite_read_history
from aurora.database.model_renaming import sqlite_apply_explicit_rename


class Original(Model):
    id = column(int, primary_key=True)


class Added(Model):
    id = column(int, primary_key=True)


class InterruptedCommit(sqlite3.Connection):
    committed = False

    def commit(self):
        if self.committed:
            super().commit()

        raise KeyboardInterrupt("Injected interruption at commit")


@pytest.mark.parametrize("operation", ["initialize", "add"])
@pytest.mark.parametrize("committed", [False, True])
def test_commit_interrupt_preserves_consistent_history(tmp_path, operation, committed):
    database = tmp_path / "data.sqlite3"
    if operation == "add":
        with closing(sqlite3.connect(database, isolation_level=None)) as raw:
            sqlite_initialize(raw, tmp_path, database, [Original], "Initial")
            raw.execute("INSERT INTO original VALUES (7)")

    with closing(sqlite3.connect(database, isolation_level=None, factory=InterruptedCommit)) as raw:
        raw.committed = committed
        with pytest.raises(KeyboardInterrupt):
            if operation == "initialize":
                sqlite_initialize(raw, tmp_path, database, [Original], "Initial")
            else:
                sqlite_migrate_additions(raw, tmp_path, database, [Original, Added], "Add table")

    with closing(sqlite3.connect(database)) as raw:
        assert raw.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        if operation == "initialize" and not committed:
            assert raw.execute("SELECT name FROM sqlite_master").fetchall() == []
            assert not list((tmp_path / "__migrations__").rglob("*.json"))
            return

        rows, _ = sqlite_read_history(raw, tmp_path, database)
        assert len(rows) == (2 if operation == "add" and committed else 1)
        assert len(list((tmp_path / "__migrations__").rglob("*.json"))) == len(rows)
        if operation == "add":
            assert raw.execute("SELECT id FROM original").fetchall() == [(7,)]
            assert (
                bool(raw.execute("SELECT name FROM sqlite_master WHERE name='added'").fetchone())
                is committed
            )


@pytest.mark.parametrize("committed", [False, True])
def test_rename_interrupt_keeps_source_aligned(tmp_path, committed):
    database = tmp_path / "data.sqlite3"
    source = tmp_path / "model.py"
    before = b"class Original: pass\n"
    after = b"class Added: pass\n"
    source.write_bytes(before)
    with closing(sqlite3.connect(database, isolation_level=None)) as raw:
        sqlite_initialize(raw, tmp_path, database, [Original], "Initial")
        raw.execute("INSERT INTO original VALUES (7)")

    with closing(sqlite3.connect(database, isolation_level=None, factory=InterruptedCommit)) as raw:
        raw.committed = committed
        with pytest.raises(KeyboardInterrupt):
            sqlite_apply_explicit_rename(
                raw,
                tmp_path,
                database,
                [Added],
                "Rename",
                {"kind": "rename_table", "table": "original", "new_table": "added"},
                source_edits={source: (before, after)},
            )

    with closing(sqlite3.connect(database)) as raw:
        rows, _ = sqlite_read_history(raw, tmp_path, database)
        assert len(rows) == (2 if committed else 1)
        assert len(list((tmp_path / "__migrations__").rglob("*.json"))) == len(rows)
        table = "added" if committed else "original"
        assert raw.execute(f"SELECT id FROM {table}").fetchall() == [(7,)]
    assert source.read_bytes() == (after if committed else before)
