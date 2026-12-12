"""Controller guards preserve browser, API and return-URL boundaries."""

import asyncio

import pytest

from aurora.core.application import Application
from aurora.core.controller import Controller
from aurora.core.http_exception import HTTPException
from aurora.core.request import Request
from aurora.core.response import JSONResponse
from aurora.security import login_abort, login_required, request_next, safe_next
from aurora.urls import _current_application


def _request(method="GET", authenticated=False, query=b""):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/private",
            "query_string": query,
            "authenticated": authenticated,
        }
    )


@pytest.fixture
def routes():
    app = Application()
    app.add_route("/signin", lambda request: "signin", name="auth.signin")
    app.add_route("/notes", lambda request: "notes", name="notes.index")
    token = _current_application.set(app)
    try:
        yield
    finally:
        _current_application.reset(token)


def test_browser_redirects_and_authorized_action(routes):
    class Private(Controller):
        @login_required(
            "auth.signin",
            authenticated=lambda request: request.scope["authenticated"],
            with_next=True,
        )
        def get(self):
            return "private"

    response = Private(_request(query=b"page=2")).get()
    assert response.status_code == 303
    assert response.headers["Location"] == "/signin?next=%2Fprivate%3Fpage%3D2"
    assert Private(_request(authenticated=True)).get() == "private"

    malformed = Private(_request(query=b"\xff")).get()
    assert malformed.status_code == 303
    assert malformed.headers["Location"] == "/signin?next=%2F"


def test_mutating_methods_and_api_fail_closed(routes):
    for method in ("POST", "PUT", "PATCH", "DELETE"):

        class Private(Controller):
            @login_required("auth.signin", authenticated=lambda request: False)
            def post(self):
                return "private"

        with pytest.raises(HTTPException) as rejected:
            Private(_request(method)).post()
        assert rejected.value.status_code == 403

    class Api(Controller):
        @login_required("auth.signin", authenticated=lambda request: False, api=True)
        def get(self):
            return "private"

    with pytest.raises(HTTPException) as rejected:
        Api(_request()).get()
    assert rejected.value.status_code == 401


def test_async_authentication_and_signin_redirect(routes):
    async def authenticated(request):
        return request.scope["authenticated"]

    class Private(Controller):
        @login_required("auth.signin", authenticated=authenticated)
        async def get(self):
            return "private"

    class Signin(Controller):
        @login_abort("notes.index", authenticated=authenticated)
        async def get(self):
            return "signin"

    assert asyncio.run(Private(_request(authenticated=True)).get()) == "private"
    assert asyncio.run(Private(_request()).get()).headers["Location"] == "/signin"
    assert asyncio.run(Signin(_request(authenticated=True)).get()).headers["Location"] == "/notes"


def test_return_destination_never_accepts_external_or_ambiguous_urls():
    for candidate in (
        "/%25252f%25252fevil.test",
        "/%250aevil",
        "/private\x00bad",
        "/private\r\nLocation:evil",
    ):
        assert safe_next(candidate, "/safe") == "/safe"

    for query in (b"", b"next=", b"next=%2Fone&next=%2Ftwo", b"next=https%3A%2F%2Fevil.test"):
        assert request_next(_request(query=query), "/safe") == "/safe"


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_guest_only_api_sync_refusal_without_route_lookup(method):
    called = []

    class Signin(Controller):
        @login_abort(
            "unregistered.destination",
            authenticated=lambda request: request.scope["authenticated"],
            api=True,
        )
        def post(self):
            called.append(True)
            return "signin"

    with pytest.raises(HTTPException) as rejected:
        Signin(_request(method, authenticated=True)).post()
    assert rejected.value.status_code == 409
    assert rejected.value.detail == "Already authenticated"
    assert not called
    assert Signin(_request(method)).post() == "signin"
    assert called == [True]


@pytest.mark.parametrize("async_predicate", [False, True])
def test_guest_only_api_async_action(async_predicate):
    def sync_authenticated(request):
        return request.scope["authenticated"]

    async def async_authenticated(request):
        return sync_authenticated(request)

    predicate = async_authenticated if async_predicate else sync_authenticated

    class Signin(Controller):
        @login_abort("unregistered.destination", authenticated=predicate, api=True)
        async def post(self):
            return "signin"

    with pytest.raises(HTTPException) as rejected:
        asyncio.run(Signin(_request("POST", authenticated=True)).post())
    assert rejected.value.status_code == 409
    assert asyncio.run(Signin(_request("POST")).post()) == "signin"


def test_guest_only_sync_rejects_async_predicate():
    async def authenticated(request):
        return False

    for api in (False, True):

        class Signin(Controller):
            @login_abort("notes.index", authenticated=authenticated, api=api)
            def post(self):
                pytest.fail("Async predicate must not authorize a sync action")

        with pytest.raises(
            TypeError, match="Async authentication predicates require async actions"
        ):
            Signin(_request("POST")).post()


@pytest.mark.parametrize("api", [None, 0, 1, "true"])
def test_guest_only_api_flag_requires_boolean(api):
    with pytest.raises(TypeError, match="api must be a boolean"):
        login_abort("notes.index", authenticated=lambda request: False, api=api)


def test_guest_only_api_preserves_destination_and_predicate_validation():
    with pytest.raises(ValueError, match="non-empty named route"):
        login_abort("", authenticated=lambda request: False, api=True)
    with pytest.raises(TypeError, match="authenticated must be a callable"):
        login_abort("notes.index", authenticated=True, api=True)


@pytest.mark.parametrize("api", [False, True])
def test_guest_only_http_response_and_locale(api):
    app = Application(locales=["en", "ku"], default_locale="en")
    app.add_route("/notes", lambda request: "notes", name="notes.index")
    called = []

    class Signin(Controller):
        @login_abort("notes.index", authenticated=lambda request: True, api=api)
        def post(self):
            called.append(True)
            return "signin"

    app.route("/signin", Signin)

    @app.error(409)
    def conflict(request, error):
        assert error.detail == "Already authenticated"
        return JSONResponse({"message": error.detail})

    events = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event):
        events.append(event)

    asyncio.run(
        app(
            {
                "type": "http",
                "method": "POST",
                "path": "/ku/signin",
                "headers": [],
                "query_string": b"",
            },
            receive,
            send,
        )
    )
    start = events[0]
    headers = dict(start["headers"])
    assert not called
    if api:
        assert start["status"] == 409
        assert b"location" not in headers
        assert headers[b"content-type"].startswith(b"application/json")
        assert b"Already authenticated" in events[1]["body"]
    else:
        assert start["status"] == 303
        assert headers[b"location"] == b"/ku/notes"
