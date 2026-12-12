"""Backend-independent acceptance of one-statement server additive transitions."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from aurora.database import connections as _identity_module
from aurora.database import migration_execution as executor
from aurora.database import migration_review as reviewer
from aurora.database.models import Model, column
from aurora.database.schema_planning import SchemaChange, SchemaPlan


class Notes(Model):
    __table__ = "phase1_notes"
    id = column(int, primary_key=True)
    caption = column(str, length=80, not_null=False)
    visits = column(int, default=7)
    comment = column(str, length=40, default="it's fine")


@pytest.fixture
def catalog(monkeypatch):
    state = {"changes": ("caption", "visits", "comment"), "warnings": ()}

    def fake_plan(connection, model, **kwargs):
        return SchemaPlan(
            model.__table_name__,
            True,
            tuple(SchemaChange("missing_column", name, "absent") for name in state["changes"]),
            state["warnings"],
        )

    monkeypatch.setattr(reviewer, "plan_schema", fake_plan)
    monkeypatch.setattr(
        reviewer,
        "inspect_table",
        lambda *args: SimpleNamespace(
            uniqueness_verified=True,
            indexes=("PRIMARY",) if args[0].dialect == "mysql" else ("phase1_notes_pkey",),
        ),
    )
    return state


@pytest.mark.parametrize("dialect,quote", [("mysql", "`"), ("postgresql", '"')])
def test_multiple_additions_use_one_reviewed_server_statement(catalog, dialect, quote):
    connection = SimpleNamespace(dialect=dialect)
    result = reviewer.review_server_model_changes(connection, (Notes,), "default", "verified")
    assert result.operations == (
        {
            "kind": "add_columns",
            "table": "phase1_notes",
            "columns": ("caption", "visits", "comment"),
        },
    )
    assert len(result.statements) == 1
    sql = result.statements[0]
    assert sql.startswith(f"ALTER TABLE {quote}phase1_notes{quote} ")
    assert sql.count("ADD COLUMN") == 3
    assert "DEFAULT 7 NOT NULL" in sql
    assert "DEFAULT 'it''s fine' NOT NULL" in sql
    assert "caption" in sql
    assert (
        result.review_sha256
        == reviewer.review_server_model_changes(
            connection, (Notes,), "default", "verified"
        ).review_sha256
    )
    catalog["changes"] = ("caption",)
    assert (
        result.review_sha256
        != reviewer.review_server_model_changes(
            connection, (Notes,), "default", "verified"
        ).review_sha256
    )


@pytest.mark.parametrize("dialect", ("mysql", "postgresql"))
def test_mixed_existing_column_drift_cannot_be_hidden(catalog, monkeypatch, dialect):
    monkeypatch.setattr(
        reviewer,
        "plan_schema",
        lambda c, m, **kwargs: SchemaPlan(
            m.__table_name__,
            True,
            (
                SchemaChange("missing_column", "caption", "absent"),
                SchemaChange("type_mismatch", "visits", "drift"),
            ),
            (),
        ),
    )
    with pytest.raises(ValueError, match="unsupported existing-column drift"):
        reviewer.review_server_model_changes(
            SimpleNamespace(dialect=dialect), (Notes,), "default", "verified"
        )


@pytest.mark.parametrize("dialect", ("mysql", "postgresql"))
def test_unknown_catalog_warning_prevents_addition(catalog, dialect):
    catalog["warnings"] = ("Unverified constraint",)
    with pytest.raises(ValueError, match="verified physical schema"):
        reviewer.review_server_model_changes(
            SimpleNamespace(dialect=dialect), (Notes,), "default", "verified"
        )


@pytest.mark.parametrize("dialect", ("mysql", "postgresql"))
def test_missing_default_for_new_required_field_is_refused(dialect):
    class Unsafe(Model):
        __table__ = "unsafe"
        id = column(int, primary_key=True)
        required = column(str, length=10)

    with pytest.raises(ValueError, match="nullable field or a validated literal default"):
        reviewer._add_column_statement(Unsafe, "required", dialect)


@pytest.mark.parametrize("dialect", ("mysql", "postgresql"))
def test_multi_addition_exact_review_is_rechecked_under_lock(monkeypatch, tmp_path, dialect):
    from aurora.database import cli_init

    operation = {"kind": "add_columns", "table": "phase1_notes", "columns": ("caption", "visits")}
    review = SimpleNamespace(
        operations=(operation,),
        statements=("ALTER TABLE phase1_notes ADD COLUMN caption TEXT, ADD COLUMN visits INT",),
        review_sha256="approved",
    )
    events = []

    class Connection:
        _transaction_active = False
        _migration_lock_active = False

        def __init__(self):
            self.dialect = dialect

        @contextmanager
        def transaction(self):
            events.append("begin")
            try:
                yield
            except BaseException:
                events.append("rollback")
                raise
            else:
                events.append("commit")

        def fetch_first(self, *args):
            events.append("advisory-lock")
            return {"acquired": True}

        def execute_write(self, sql, *args):
            events.append("ddl")
            raise RuntimeError("simulated failure")

    @contextmanager
    def mysql_lock(connection):
        events.append("mysql-lock")
        yield

    monkeypatch.setattr(cli_init, "_mysql_database_identity", lambda *_: "identity")
    monkeypatch.setattr(_identity_module, "_mysql_database_identity", lambda *_: "identity")
    monkeypatch.setattr(cli_init, "_postgres_database_identity", lambda *_: "identity")
    monkeypatch.setattr(_identity_module, "_postgres_database_identity", lambda *_: "identity")
    monkeypatch.setattr(executor, "read_history", lambda *_: ([{"id": 1}], {}))
    monkeypatch.setattr(executor, "history_table", lambda *_: "__migrations__")
    monkeypatch.setattr(executor, "review_server_model_changes", lambda *_: review)
    monkeypatch.setattr(executor, "migration_lock", mysql_lock)

    with pytest.raises(
        RuntimeError, match="outcome uncertain" if dialect == "mysql" else "simulated failure"
    ):
        executor.execute_server_forward_migration(
            Connection(),
            (Notes,),
            tmp_path,
            "default",
            identity="identity",
            parsed=object(),
            review=review,
            approval="approved",
            title="Add fields",
            backup_path=None,
            config_path="dummy",
        )
    assert events.count("ddl") == 1
    assert events.index("ddl") > 0
    if dialect == "postgresql":
        assert events[-1] == "rollback"


def test_mysql_text_literal_default_is_not_assumed_portable():
    class Text(Model):
        __table__ = "notes_text"
        id = column(int, primary_key=True)
        note = column(str, default="example")

    with pytest.raises(ValueError, match="TEXT/BLOB defaults"):
        reviewer._add_column_statement(Text, "note", "mysql")
    assert "DEFAULT 'example'" in reviewer._add_column_statement(Text, "note", "postgresql")


@pytest.mark.parametrize("dialect", ("mysql", "postgresql"))
def test_independent_table_addition_with_unchanged_extended_fk(monkeypatch, dialect):
    class Parent(Model):
        id = column(int, primary_key=True)

    class Child(Model):
        id = column(int, primary_key=True)
        parent_id = column(int, reference="Parent.id", on_delete="CASCADE")

    class Independent(Model):
        id = column(int, primary_key=True)

    models = (Parent, Child, Independent)

    def plan(connection, model, *, models):
        assert Parent in models and Child in models and Independent in models
        if model is Independent:
            return SchemaPlan(
                model.__table_name__, False, (SchemaChange("create_table", None, "missing"),), ()
            )
        return SchemaPlan(model.__table_name__, True, (), ())

    monkeypatch.setattr(reviewer, "plan_schema", plan)
    proposal = reviewer.review_server_model_changes(
        SimpleNamespace(dialect=dialect), models, "default", "verified"
    )
    assert proposal.operations == ({"kind": "create_table", "table": "independent"},)
    assert len(proposal.statements) == 1


@pytest.mark.parametrize(
    "change, accepted",
    [
        ("canonical", True),
        ("unrelated", False),
        ("custom_name", False),
        ("prefix", False),
        ("unique", False),
        ("descending", False),
        ("composite", False),
        ("missing_fk", False),
        ("existing_edit", False),
    ],
)
def test_mysql_plain_addition_preserves_only_verified_fk_index(monkeypatch, change, accepted):
    from aurora.database import schema_planning
    from aurora.database.schema_inspection import ColumnInfo, TableInfo

    class Member(Model):
        __table__ = "br05_member"
        id = column(int, primary_key=True)

    class Note(Model):
        __table__ = "br05_note"
        id = column(int, primary_key=True)
        owner_id = column(int, reference="br05_member.id")
        title = column(str, length=100)
        priority = column(int, nullable=True)

    row = {
        "name": "owner_id",
        "col": "owner_id",
        "non_unique": 1,
        "position": 1,
        "method": "BTREE",
        "prefix_length": None,
        "direction": "A",
    }
    rows = [row]
    if change == "unrelated":
        row.update(name="title", col="title")
    elif change == "custom_name":
        row["name"] = "custom_owner"
    elif change == "prefix":
        row["prefix_length"] = 4
    elif change == "unique":
        row["non_unique"] = 0
    elif change == "descending":
        row["direction"] = "D"
    elif change == "composite":
        rows.append(dict(row, col="title", position=2))

    parent = TableInfo(
        "br05_member",
        True,
        (ColumnInfo("id", "bigint", False, True),),
        indexes=("PRIMARY",),
        constraints_verified=True,
        uniqueness_verified=True,
        foreign_key_actions=(),
    )
    child = TableInfo(
        "br05_note",
        True,
        (
            ColumnInfo("id", "bigint", False, True),
            ColumnInfo("owner_id", "bigint", False, False),
            ColumnInfo(
                "title",
                "varchar(80)" if change == "existing_edit" else "varchar(100)",
                False,
                False,
            ),
        ),
        indexes=("PRIMARY", row["name"]),
        constraints_verified=True,
        uniqueness_verified=True,
        foreign_keys=() if change == "missing_fk" else (("owner_id", "br05_member", "id"),),
        foreign_key_actions=()
        if change == "missing_fk"
        else (("owner_id", "RESTRICT", "RESTRICT"),),
    )

    def inspect(connection, name):
        return parent if name == "br05_member" else child

    def fetch_all(sql, params):
        assert "information_schema.STATISTICS" in sql
        assert params == {"table": "br05_note"}
        return rows

    monkeypatch.setattr(reviewer, "inspect_table", inspect)
    monkeypatch.setattr(schema_planning, "inspect_table", inspect)
    connection = SimpleNamespace(dialect="mysql", fetch_all=fetch_all)
    if accepted:
        proposal = reviewer.review_server_model_changes(
            connection, (Member, Note), "default", "verified"
        )
        assert proposal.operations == (
            {"kind": "add_column", "table": "br05_note", "column": "priority"},
        )
        assert proposal.statements == ("ALTER TABLE `br05_note` ADD COLUMN `priority` BIGINT",)
    else:
        with pytest.raises(ValueError, match="verified physical schema metadata"):
            reviewer.review_server_model_changes(connection, (Member, Note), "default", "verified")
