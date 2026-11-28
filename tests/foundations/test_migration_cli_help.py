"""Keep public database help aligned with the supported CLI contract."""

import pytest

from aurora import cli
from aurora.database import cli_migrate


def help_text(capsys, *arguments):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["db", *arguments, "--help"])
    assert stopped.value.code == 0
    return " ".join(capsys.readouterr().out.split())


def test_database_group_help(capsys):
    output = help_text(capsys)
    for description in (
        "Check database readiness and model changes without making changes",
        "Initialize database tables and required framework storage",
        "Review and apply supported database schema changes",
        "Create a verified database backup",
        "Restore a database (currently disabled)",
        "Show recorded migrations or backup verification results",
    ):
        assert description in output
    assert "always refused" not in output


@pytest.mark.parametrize(
    ("action", "description"),
    [
        ("check", "without writing changes"),
        ("init", "provision newly enabled integrated sessions"),
        ("backup", "Existing backups are never overwritten"),
        ("restore", "Restore is currently disabled on all database backends"),
        ("history", "--backups to list backup artifacts and their verification status"),
    ],
)
def test_individual_database_help(capsys, action, description):
    assert description in help_text(capsys, action)


def test_migration_help_describes_supported_model_changes(capsys):
    output = help_text(capsys, "migrate")
    assert "Review and apply supported schema changes based on your models" in output
    assert "JSON changes file" in output
    assert "requires confirmation" in output
    assert "Destructive changes may require additional acknowledgment" in output
    assert "Backups are optional and separate" in output
    assert "Unsupported or unsafe changes are refused" in output
    assert "Migration is disabled in production" in output
    assert "--reconcile-interrupted" not in output


@pytest.mark.parametrize("extra", [[], ["--title", "Recovery", "--confirm", "yes"]])
def test_retired_recovery_flag_refused_before_dispatch(monkeypatch, capsys, extra):
    def unexpected(*args, **kwargs):
        pytest.fail("Retired recovery flag must never reach a migration executor")

    monkeypatch.setattr(cli_migrate, "run_interrupted_reconciliation", unexpected)
    monkeypatch.setattr(cli_migrate, "run_model_migration", unexpected)
    monkeypatch.setattr(cli_migrate, "run_explicit_operations", unexpected)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["db", "migrate", "--reconcile-interrupted", "note.title", *extra])
    assert stopped.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
