"""Private integrated session storage contract on disposable SQLite databases.

Schema provisioning and runtime backend selection are separate acceptance gates.
"""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest

from aurora.database import connect
from aurora.security.sessions import SessionConflict, SessionStorageError, _IntegratedSessionStore


@pytest.fixture
def storage(tmp_path):
    # Only the test creates this table. The store does not provision anything.
    path = tmp_path / "main.sqlite3"
    url = "sqlite:///" + path.as_posix()
    with connect(url) as db:
        db.execute_write("CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        db.execute_write("INSERT INTO notes VALUES (1, 'Preserve me')")
        db.execute_write(
            "CREATE TABLE __sessions__ (token_hash TEXT PRIMARY KEY NOT NULL, "
            "data TEXT NOT NULL, expires_at REAL NOT NULL, version INTEGER NOT NULL)"
        )
    return _IntegratedSessionStore(lambda: connect(url)), url


def test_rotation_and_revocation(storage):
    store, url = storage
    old = store.commit(None, None, {"user": 1})
    assert store.load(old) == ({"user": 1}, 1)
    new = store.commit(old, 1, {"user": 2}, rotate=True)
    assert new != old
    assert store.load(old) is None
    assert store.load(new) == ({"user": 2}, 1)
    with connect(url) as db:
        rows = db.fetch_all("SELECT token_hash FROM __sessions__")
        assert rows == [{"token_hash": hashlib.sha256(new.encode("ascii")).hexdigest()}]
        assert db.fetch_all("SELECT * FROM notes") == [{"id": 1, "title": "Preserve me"}]
    store.commit(new, 1, {}, invalidate=True)
    assert store.load(new) is None
    with pytest.raises(SessionConflict):
        store.commit(new, 1, {"user": 2})


def test_two_independent_writers_cannot_overwrite_each_other(storage):
    store, _ = storage
    token = store.commit(None, None, {"user": 1})
    ready = Barrier(2, timeout=5)

    def write(value):
        version = store.load(token)[1]
        ready.wait()
        try:
            store.commit(token, version, {"user": value})
        except SessionConflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, [2, 3]))
    assert sorted(results) == [False, True]
    assert store.load(token)[1] == 2
    assert store.load(token)[0]["user"] in (2, 3)


def test_failed_rotation_rolls_back_old_token_deletion(storage):
    store, _ = storage
    old = store.commit(None, None, {"user": 1})
    other = store.commit(None, None, {"user": 2})
    with patch("aurora.security.sessions.secrets.token_urlsafe", return_value=other):
        with pytest.raises(sqlite3.IntegrityError):
            store.commit(old, 1, {"user": 3}, rotate=True)
    assert store.load(old) == ({"user": 1}, 1)
    assert store.load(other) == ({"user": 2}, 1)


def test_expiry_and_bounded_cleanup(storage):
    store, _ = storage
    with patch("aurora.security.sessions.time.time", return_value=100):
        expired = [store.commit(None, None, {}, lifetime=10) for _ in range(3)]
        active = store.commit(None, None, {"user": 1}, lifetime=60)
    with patch("aurora.security.sessions.time.time", return_value=105):
        store.commit(expired[0], 1, {"updated": True}, lifetime=60)
    with patch("aurora.security.sessions.time.time", return_value=110):
        assert store.load(expired[0]) is None
        with pytest.raises(SessionConflict):
            store.commit(expired[0], 1, {"user": 3})
        assert store.cleanup_expired(limit=2) == 2
        assert store.cleanup_expired(limit=2) == 1
        assert store.cleanup_expired(limit=2) == 0
        assert store.load(active) == ({"user": 1}, 1)


def test_store_does_not_create_schema(tmp_path):
    url = "sqlite:///" + (tmp_path / "main.sqlite3").as_posix()
    with connect(url) as db:
        db.execute_write("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    store = _IntegratedSessionStore(lambda: connect(url))
    with pytest.raises(sqlite3.OperationalError):
        store.commit(None, None, {"user": 1})
    with connect(url) as db:
        assert db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'") == [
            {"name": "notes"}
        ]


def test_invalid_data_is_not_treated_as_anonymous_session(storage):
    store, url = storage
    token = store.commit(None, None, {"user": 1})
    with connect(url) as db:
        db.execute_write("UPDATE __sessions__ SET data='[]'")
    with pytest.raises(SessionStorageError):
        store.load(token)
