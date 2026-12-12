"""Synchronous lifecycle intent and existing asynchronous compatibility."""

import asyncio
import sqlite3
from http.cookies import SimpleCookie

import pytest

from aurora.core.application import Application
from aurora.core.controller import Controller
from aurora.core.session import Session
from aurora.security.sessions import SessionSettings


def test_lifecycle_intent_and_invalidated_session():
    session = Session({"user": 1, "_aurora_csrf_token": "old"})
    assert session.rotate() is None
    assert dict(session) == {"user": 1}
    assert session.changed and session.rotation_requested and not session.invalidated
    assert session.revoke() is None
    assert session.changed and session.invalidated and not session.rotation_requested
    for operation in (
        lambda: session["user"],
        lambda: session.update(user=2),
        lambda: len(session),
        lambda: iter(session),
        session.rotate,
    ):
        with pytest.raises(RuntimeError, match="invalidated"):
            operation()
    # Repeated revocation retains the preexisting idempotent invalidation contract.
    session.revoke()
    assert session.invalidated


def exchange(app, path, token):
    events = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event):
        events.append(event)

    asyncio.run(
        app(
            {
                "type": "http",
                "path": path,
                "method": "POST",
                "query_string": b"",
                "headers": [(b"cookie", ("aurora_session=" + token).encode())],
            },
            receive,
            send,
        )
    )
    return (
        events[0]["status"],
        dict(events[0]["headers"]),
        b"".join(event.get("body", b"") for event in events[1:]),
    )


def cookie(headers):
    parsed = SimpleCookie()
    parsed.load(headers[b"set-cookie"].decode())
    return parsed["aurora_session"]


@pytest.mark.parametrize("mode", ["sync", "async_legacy", "async_direct"])
def test_controller_rotation_and_revocation(tmp_path, mode):
    app = Application(sessions=SessionSettings(str(tmp_path / "sessions.db")))
    store = app.session_manager.store
    old = store.commit(None, None, {"user": 1, "_aurora_csrf_token": "old"})

    class Rotate(Controller):
        def post(self):
            self.request.session.rotate()
            self.request.session["user"] = 2
            return "rotated"

    class Revoke(Controller):
        def post(self):
            self.request.session.revoke()
            return "revoked"

    class AsyncRotate(Controller):
        async def post(self):
            if mode == "async_legacy":
                await self.request.session.regenerate()
            else:
                self.request.session.rotate()
            self.request.session["user"] = 2
            return "rotated"

    class AsyncRevoke(Controller):
        async def post(self):
            if mode == "async_legacy":
                await self.request.session.invalidate()
            else:
                self.request.session.revoke()
            return "revoked"

    app.route("/rotate", Rotate if mode == "sync" else AsyncRotate)
    app.route("/revoke", Revoke if mode == "sync" else AsyncRevoke)
    status, headers, body = exchange(app, "/rotate", old)
    assert (status, body) == (200, b"rotated")
    new = cookie(headers).value
    assert new != old and store.load(old) is None
    assert store.load(new)[0] == {"user": 2}
    status, headers, body = exchange(app, "/revoke", new)
    assert (status, body) == (200, b"revoked")
    assert cookie(headers).value == ""
    assert cookie(headers)["max-age"] == "0"
    assert store.load(new) is None


@pytest.mark.parametrize("operation", ["rotate", "revoke"])
@pytest.mark.parametrize("failure", ["storage", "stale"])
def test_sync_lifecycle_fails_closed(tmp_path, monkeypatch, operation, failure):
    app = Application(sessions=SessionSettings(str(tmp_path / "sessions.db")))
    store = app.session_manager.store
    old = store.commit(None, None, {"user": 1})

    class Change(Controller):
        def post(self):
            getattr(self.request.session, operation)()
            if failure == "stale":
                store.commit(old, store.load(old)[1], {"user": 2})
            return "success"

    if failure == "storage":

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("private storage detail")

        monkeypatch.setattr(store, "commit", fail)
    app.route("/change", Change)
    status, headers, body = exchange(app, "/change", old)
    assert (status, body) == (503, b"Session Unavailable")
    assert b"set-cookie" not in headers
    assert store.load(old)[0] == {"user": 2 if failure == "stale" else 1}
