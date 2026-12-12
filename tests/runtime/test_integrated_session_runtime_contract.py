"""Integrated sessions through actual project configuration and ASGI dispatch."""

import asyncio
import json
import sqlite3
from argparse import Namespace
from http.cookies import SimpleCookie

import pytest

from aurora import Aurora
from aurora.database.cli_init import run_init_apply


def setup_project(root, *, integrated=True):
    sessions = (
        {"enabled": True, "backend": "integrated", "database": "main", "secure": False}
        if integrated
        else {"enabled": False}
    )
    (root / "aurora_config.json").write_text(
        json.dumps({"production": False, "sessions": sessions})
    )
    (root / "aurora_databases.json").write_text(
        json.dumps({"databases": {"main": {"engine": "sqlite"}, "other": {"engine": "sqlite"}}})
    )
    (root / "models.py").write_text(
        "from aurora.database import Model, column\nclass Item(Model):\n    id = column(int, primary_key=True)\n"
    )
    return Namespace(
        config=str(root / "aurora_databases.json"),
        database="main",
        model=["models:Item"],
        models_config=str(root / "aurora_models.json"),
        confirm="yes",
        approve=None,
        title=None,
    )


def request(app, path, token=None):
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
                "headers": [(b"cookie", ("aurora_session=" + token).encode())] if token else [],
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


def get_token(headers):
    cookie = SimpleCookie()
    cookie.load(headers[b"set-cookie"].decode())
    return cookie["aurora_session"].value


@pytest.mark.parametrize("enable_later", [False, True])
def test_cli_provision_and_http_session_lifecycle(tmp_path, monkeypatch, enable_later):
    args = setup_project(tmp_path, integrated=not enable_later)
    monkeypatch.chdir(tmp_path)
    assert run_init_apply(args) == 0
    if enable_later:
        args = setup_project(tmp_path)
        assert run_init_apply(args) == 0
    assert run_init_apply(args) == 0
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    app = Aurora.from_project(tmp_path / "app.py")

    def login(req):
        req.session.rotate()
        req.session["user"] = 1
        return "logged in"

    def account(req):
        return str(req.session.get("user", "anonymous"))

    def logout(req):
        req.session.revoke()
        return "logged out"

    app.add_route("/login", login, methods=["POST"])
    app.add_route("/account", account, methods=["POST"])
    app.add_route("/logout", logout, methods=["POST"])
    status, headers, _ = request(app, "/login")
    assert status == 200
    token = get_token(headers)
    assert request(app, "/account", token)[2] == b"1"
    assert request(app, "/logout", token)[0] == 200
    assert request(app, "/account", token)[2] == b"anonymous"
    with sqlite3.connect(tmp_path / "main.sqlite3") as raw:
        assert raw.execute("SELECT count(*) FROM __sessions__").fetchone() == (0,)
        assert raw.execute("SELECT count(*) FROM __migrations__").fetchone() == (1,)
    assert not (tmp_path / "other.sqlite3").exists()
    assert not list(other.glob("*.sqlite3"))
    assert not (tmp_path / "sessions.sqlite3").exists()


def test_missing_store_fails_closed_without_creating_file(tmp_path):
    setup_project(tmp_path)
    app = Aurora.from_project(tmp_path / "app.py")

    def forbidden(req):
        pytest.fail("Missing session store must not execute application action")

    app.add_route("/", forbidden, methods=["POST"])
    assert request(app, "/")[0] == 503
    assert not (tmp_path / "main.sqlite3").exists()


def test_config_invalid_combinations(tmp_path):
    setup_project(tmp_path)
    path = tmp_path / "aurora_config.json"
    for sessions in (
        {"enabled": True, "backend": "integrated", "database": "unknown"},
        {"enabled": True, "backend": "integrated", "database": "main", "path": "sessions.sqlite3"},
        {"enabled": True, "backend": "integrated"},
        {"enabled": True, "backend": "standalone", "path": "sessions.sqlite3", "database": "main"},
        {"enabled": True, "backend": "database", "database": "main"},
    ):
        path.write_text(json.dumps({"sessions": sessions}))
        with pytest.raises(ValueError):
            Aurora.from_project(tmp_path / "app.py")
        assert not list(tmp_path.glob("*.sqlite3"))
