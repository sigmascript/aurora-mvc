"""Only genuine session failures receive the session-unavailable response."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

from aurora.core.application import Application
from aurora.core.http_exception import HTTPException
from aurora.security.sessions import (
    SessionConflict,
    SessionManager,
    SessionSettings,
    SessionStorageError,
)


def exchange(app, cookie=None):
    events = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event):
        events.append(event)

    headers = [] if cookie is None else [(b"cookie", cookie.encode("ascii"))]
    asyncio.run(
        app(
            {
                "type": "http",
                "path": "/",
                "method": "GET",
                "query_string": b"",
                "headers": headers,
            },
            receive,
            send,
        )
    )
    start = events[0]
    body = b"".join(event.get("body", b"") for event in events[1:])
    return start["status"], dict(start["headers"]), body


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("error_type", [sqlite3.IntegrityError, OSError])
def test_unhandled_application_failure_is_500(tmp_path, enabled, error_type):
    settings = SessionSettings(str(tmp_path / "sessions.db")) if enabled else False
    app = Application(sessions=settings)

    def crash(request):
        raise error_type("private details")

    @app.error(500)
    def failure(request, error):
        assert error.detail == "Internal Server Error"
        return "safe application failure"

    app.add_route("/", crash)
    status, headers, body = exchange(app)
    assert (status, body) == (500, b"safe application failure")
    assert b"set-cookie" not in headers


def test_session_load_failure_does_not_dispatch(tmp_path):
    path = tmp_path / "sessions.db"
    app = Application(sessions=SessionSettings(str(path)))
    token = app.session_manager.store.commit(None, None, {"user": 1})
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE aurora_sessions")
    called = []
    app.add_route("/", lambda request: called.append(True) or "ok")
    status, headers, body = exchange(app, "aurora_session=" + token)
    assert (status, body) == (503, b"Session Unavailable")
    assert not called and b"set-cookie" not in headers


@pytest.mark.parametrize("invalidate", [False, True])
@pytest.mark.parametrize("error_type", [sqlite3.OperationalError, OSError, SessionConflict])
def test_session_save_failure_discards_success_and_cookie(
    tmp_path, monkeypatch, invalidate, error_type
):
    app = Application(sessions=SessionSettings(str(tmp_path / "sessions.db")))
    store = app.session_manager.store
    token = store.commit(None, None, {"user": 1})

    async def handler(request):
        if invalidate:
            await request.session.invalidate()
        else:
            await request.session.regenerate()
        return "successful authentication"

    def fail(*args, **kwargs):
        raise error_type("private storage details")

    monkeypatch.setattr(store, "commit", fail)
    app.add_route("/", handler)
    status, headers, body = exchange(app, "aurora_session=" + token)
    assert (status, body) == (503, b"Session Unavailable")
    assert b"set-cookie" not in headers
    assert store.load(token)[0] == {"user": 1}


def test_storage_boundary_preserves_native_cause():
    original = OSError("private storage details")

    def fail():
        raise original

    with pytest.raises(SessionStorageError) as caught:
        asyncio.run(SessionManager._storage_call(fail))
    assert caught.value.__cause__ is original


def test_explicit_application_response_and_http_exception(tmp_path):
    app = Application(sessions=SessionSettings(str(tmp_path / "sessions.db")))

    def handled(request):
        try:
            raise sqlite3.IntegrityError("private details")
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Conflict")

    app.add_route("/", handled)
    status, _, body = exchange(app)
    assert (status, body) == (409, b"Conflict")
