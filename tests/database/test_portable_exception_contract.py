"""Native database exceptions remain catchable across supported drivers."""

import sqlite3
import sys
from types import ModuleType

import pytest

from aurora.database import Model, column, connect, database_errors, integrity_errors


class Account(Model):
    __table__ = "nf_accounts"
    id = column(int, primary_key=True)
    username = column(str)


def test_native_integrity_error_and_rollback():
    with connect("sqlite:///:memory:") as db:
        db.execute_write(
            "CREATE TABLE nf_accounts (id INTEGER PRIMARY KEY, username TEXT UNIQUE)"
        )
        accounts = Account.using(db)
        accounts.create({"username": "existing"})
        caught = None
        try:
            with db.transaction():
                accounts.create({"username": "new"})
                try:
                    accounts.create({"username": "existing"})
                except integrity_errors() as error:
                    caught = error
                    raise
        except database_errors() as error:
            assert error is caught
            assert isinstance(error, sqlite3.IntegrityError)
            assert error.__traceback__ is not None
            if hasattr(error, "sqlite_errorcode"):
                assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
        else:
            pytest.fail("Duplicate username was accepted")
        assert accounts.read() == [{"id": 1, "username": "existing"}]


def test_native_sql_failure_is_not_integrity_or_validation_failure():
    with connect("sqlite:///:memory:") as db:
        with pytest.raises(database_errors()) as failure:
            db.query("SELECT * FROM missing_table")
        assert isinstance(failure.value, sqlite3.OperationalError)
        assert not isinstance(failure.value, integrity_errors())
        with pytest.raises(TypeError) as invalid:
            Account.using(db).create([("username", "invalid")])
        assert not isinstance(invalid.value, database_errors())


def test_late_optional_driver_resolution(monkeypatch):
    for name in ("pymysql", "psycopg"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    assert database_errors() == (sqlite3.Error,)
    assert integrity_errors() == (sqlite3.IntegrityError,)

    for name in ("pymysql", "psycopg"):
        driver = ModuleType(name)
        driver.Error = type("Error", (Exception,), {})
        driver.IntegrityError = type("IntegrityError", (driver.Error,), {})
        monkeypatch.setitem(sys.modules, name, driver)
        original = driver.IntegrityError("driver constraint failure")
        try:
            raise original
        except integrity_errors() as error:
            assert error is original
        assert isinstance(original, database_errors())
        assert not isinstance(driver.Error(), integrity_errors())
    assert len(database_errors()) == len(integrity_errors()) == 3
    assert not isinstance(ValueError(), database_errors())
    assert not isinstance(OSError(), database_errors())


@pytest.mark.parametrize("name", ["pymysql", "psycopg"])
def test_installed_driver_exception_classes(name):
    driver = pytest.importorskip(name)
    assert driver.Error in database_errors()
    assert driver.IntegrityError in integrity_errors()
    assert isinstance(driver.IntegrityError("constraint"), database_errors())
