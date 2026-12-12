"""Opaque-token server-side HTTP sessions.

SQLite transactions serialize competing writers. A version check prevents stale
requests from restoring data after logout or overwriting another request.
"""

import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from aurora.core.session import Session

_COOKIE_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


class SessionStorageError(RuntimeError):
    """Stored session data is invalid or cannot be safely used."""


class SessionConflict(RuntimeError):
    """The session was changed or revoked by another request."""


@dataclass(frozen=True)
class SessionSettings:
    """Configuration for standalone or integrated server-side sessions.

    Use secure=True behind HTTPS in production. Integrated storage is explicitly provisioned.
    """

    database_path: str | None
    cookie_name: str = "aurora_session"
    lifetime: int = 3600
    secure: bool = True
    samesite: str = "Lax"
    max_data_bytes: int = 16384
    backend: str = "standalone"
    database: str | None = None
    _project_root: Path | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.backend == "standalone":
            if not self.database_path or self.database_path == ":memory:":
                raise ValueError("Sessions require a persistent SQLite database path")
            if self.database is not None or self._project_root is not None:
                raise ValueError("Standalone sessions cannot select an application database")
        elif self.backend == "integrated":
            if self.database_path is not None or self._project_root is None:
                raise ValueError("Integrated sessions require a configured project database")
            if not isinstance(self.database, str) or not re.fullmatch(
                r"[a-z][a-z0-9_]*", self.database
            ):
                raise ValueError("sessions.database must be a configured lowercase database name")
        else:
            raise ValueError("sessions.backend must be standalone or integrated")

        if (
            not isinstance(self.lifetime, int)
            or isinstance(self.lifetime, bool)
            or self.lifetime <= 0
        ):
            raise ValueError("Session lifetime must be a positive integer")

        if not isinstance(self.cookie_name, str) or not _COOKIE_NAME.fullmatch(self.cookie_name):
            raise ValueError("Invalid session cookie name")

        if self.samesite not in ("Lax", "Strict", "None"):
            raise ValueError("Invalid SameSite policy")

        if self.samesite == "None" and not self.secure:
            raise ValueError("SameSite=None requires secure cookies")

        if not isinstance(self.secure, bool):
            raise ValueError("secure must be a boolean")

        if (
            not isinstance(self.max_data_bytes, int)
            or isinstance(self.max_data_bytes, bool)
            or self.max_data_bytes <= 0
        ):
            raise ValueError("max_data_bytes must be a positive integer")

        if self.cookie_name.startswith(("__Host-", "__Secure-")) and not self.secure:
            raise ValueError("__Host- and __Secure- cookies require secure=True")


def _token_hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _decode_data(payload):
    try:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("Session record is not an object")
    except (ValueError, TypeError) as exc:
        raise SessionStorageError("Invalid stored session data") from exc
    return data


class SQLiteSessionStore:
    """Persist opaque-token sessions in SQLite with guarded writes."""

    def __init__(self, path):
        self.path = str(Path(path))
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def _initialize(self):
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS aurora_sessions (
                token_hash TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                expires_at REAL NOT NULL,
                version INTEGER NOT NULL
            )""")

    _hash = staticmethod(_token_hash)

    def load(self, token):
        if not token or len(token) > 256 or not token.isascii():
            return None

        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT data, expires_at, version FROM aurora_sessions WHERE token_hash=?",
                (self._hash(token),),
            ).fetchone()

        if row is None or row[1] <= time.time():
            return None

        return _decode_data(row[0]), row[2]

    def cleanup_expired(self, *, limit=1000, now=None):
        """Delete at most ``limit`` expired sessions; never touch active sessions.

        This is explicit maintenance, not a request-time operation. Call it
        periodically from an operator-owned maintenance job when needed.
        """

        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise ValueError("limit must be a positive integer")

        if now is None:
            now = time.time()

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                "DELETE FROM aurora_sessions WHERE token_hash IN ("
                "SELECT token_hash FROM aurora_sessions WHERE expires_at <= ? "
                "ORDER BY expires_at, token_hash LIMIT ?)",
                (now, limit),
            )
            return result.rowcount

    def commit(self, old_token, version, data, *, rotate=False, invalidate=False, lifetime=3600):
        """Atomically revoke/update/rotate a token with optimistic locking."""
        new_token = None

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")

            if old_token is not None:
                row = db.execute(
                    "SELECT version, expires_at FROM aurora_sessions WHERE token_hash=?",
                    (self._hash(old_token),),
                ).fetchone()

                if row is None or row[0] != version or row[1] <= time.time():
                    raise SessionConflict("Session has expired or changed")

            if invalidate:
                if old_token is not None:
                    db.execute(
                        "DELETE FROM aurora_sessions WHERE token_hash=?", (self._hash(old_token),)
                    )

                return None

            if rotate or old_token is None:
                if old_token is not None:
                    db.execute(
                        "DELETE FROM aurora_sessions WHERE token_hash=?", (self._hash(old_token),)
                    )

                new_token = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO aurora_sessions VALUES (?, ?, ?, ?)",
                    (
                        self._hash(new_token),
                        json.dumps(data, allow_nan=False),
                        time.time() + lifetime,
                        1,
                    ),
                )
            else:
                result = db.execute(
                    "UPDATE aurora_sessions SET data=?, version=version+1 WHERE token_hash=? AND version=?",
                    (json.dumps(data, allow_nan=False), self._hash(old_token), version),
                )

                if result.rowcount != 1:
                    raise SessionConflict("Session was changed")

        return new_token


class _IntegratedSessionStore:
    """Persist sessions using independent AuroraSQL connections to a verified table.

    The caller must supply a factory for a new, owned connection to an existing
    database. This store never provisions schema or borrows a controller scope.
    The reserved table must be provisioned and verified before using the store.
    """

    def __init__(self, connection_factory):
        self._connect = connection_factory

    def load(self, token):
        with self._connect() as db:
            if not token or len(token) > 256 or not token.isascii():
                return None
            row = db.fetch_first(
                "SELECT data, expires_at, version FROM __sessions__ WHERE token_hash=:token",
                {"token": _token_hash(token)},
            )

        if row is None or row["expires_at"] <= time.time():
            return None

        return _decode_data(row["data"]), row["version"]

    def commit(self, old_token, version, data, *, rotate=False, invalidate=False, lifetime=3600):
        """Lock and verify the old record before changing it; commit atomically."""
        new_token = None

        with self._connect() as db, db._transaction(immediate=db.dialect == "sqlite"):
            token_hash = _token_hash(old_token) if old_token is not None else None
            if token_hash is not None:
                lock = "" if db.dialect == "sqlite" else " FOR UPDATE"
                row = db.fetch_first(
                    "SELECT version, expires_at FROM __sessions__ WHERE token_hash=:token" + lock,
                    {"token": token_hash},
                )
                if row is None or row["version"] != version or row["expires_at"] <= time.time():
                    raise SessionConflict("Session has expired or changed")

                if invalidate or rotate:
                    count = db.execute_write(
                        "DELETE FROM __sessions__ WHERE token_hash=:token AND version=:version",
                        {"token": token_hash, "version": version},
                    )
                    if count != 1:
                        raise SessionConflict("Session was changed")

            if invalidate:
                return None

            payload = json.dumps(data, allow_nan=False)
            if rotate or token_hash is None:
                new_token = secrets.token_urlsafe(32)
                count = db.execute_write(
                    "INSERT INTO __sessions__ (token_hash, data, expires_at, version) "
                    "VALUES (:token, :data, :expiry, 1)",
                    {
                        "token": _token_hash(new_token),
                        "data": payload,
                        "expiry": time.time() + lifetime,
                    },
                )
                if count != 1:
                    raise SessionStorageError("Session insertion did not affect one row")
            else:
                count = db.execute_write(
                    "UPDATE __sessions__ SET data=:data, version=version+1 "
                    "WHERE token_hash=:token AND version=:version",
                    {"data": payload, "token": token_hash, "version": version},
                )
                if count != 1:
                    raise SessionConflict("Session was changed")

        return new_token

    def cleanup_expired(self, *, limit=1000, now=None):
        """Explicit bounded cleanup; recheck expiry when deleting each record."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if now is None:
            now = time.time()

        with self._connect() as db, db._transaction(immediate=db.dialect == "sqlite"):
            lock = "" if db.dialect == "sqlite" else " FOR UPDATE"
            rows = db.fetch_all(
                "SELECT token_hash FROM __sessions__ WHERE expires_at <= :now "
                "ORDER BY expires_at, token_hash LIMIT :limit" + lock,
                {"now": now, "limit": limit},
            )
            return sum(
                db.execute_write(
                    "DELETE FROM __sessions__ WHERE token_hash=:token AND expires_at <= :now",
                    {"token": row["token_hash"], "now": now},
                )
                for row in rows
            )


def _integrated_connection_factory(settings):
    """Resolve a named project database without borrowing controller state.

    The factory never provisions storage or opens a missing SQLite file.
    Configuration is resolved once, before the first request.
    """
    from urllib.parse import unquote, urlsplit

    from aurora.database.cli_check import _load_config
    from aurora.database.connections import Connection, connect
    from aurora.database.schema_inspection import _server_session_table, _sqlite_session_table

    root = Path(settings._project_root).resolve()
    location = root / "aurora_databases.json"
    if location.is_symlink() or not location.is_file():
        raise ValueError("Integrated sessions require a regular aurora_databases.json")
    config, _ = _load_config(location)
    url = config.resolve(settings.database)
    parsed = urlsplit(url)

    def open_verified():
        db = None
        try:
            if parsed.scheme in ("sqlite", "sqlite+pysqlite"):
                path = root / unquote(parsed.path.lstrip("/"))
                if path.is_symlink() or not path.is_file():
                    raise SessionStorageError("Integrated session database does not exist")
                raw = sqlite3.connect(
                    path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None
                )
                db = Connection(raw, "sqlite")
                raw.execute("PRAGMA foreign_keys=ON")
                present = _sqlite_session_table(raw)
            else:
                from aurora.database.connections import (
                    _mysql_database_identity,
                    _postgres_database_identity,
                )

                try:
                    db = connect(url)
                except ImportError as error:
                    raise SessionStorageError(
                        "Integrated session database driver is unavailable"
                    ) from error
                identify = (
                    _mysql_database_identity
                    if db.dialect == "mysql"
                    else _postgres_database_identity
                )
                identify(db, parsed)
                present = _server_session_table(db)
            if not present:
                raise SessionStorageError("Integrated session table is not provisioned")
            return db
        except (ValueError, RuntimeError) as error:
            if db is not None:
                db.close()
            if isinstance(error, SessionStorageError):
                raise
            raise SessionStorageError("Integrated session schema could not be verified") from error
        except BaseException:
            if db is not None:
                db.close()
            raise

    return open_verified


class SessionManager:
    """Coordinate session cookies and server-side session persistence."""

    def __init__(self, settings):
        self.settings = settings
        self.store = (
            SQLiteSessionStore(settings.database_path)
            if settings.backend == "standalone"
            else _IntegratedSessionStore(_integrated_connection_factory(settings))
        )

    @staticmethod
    async def _storage_call(operation, *args, **kwargs):
        """Classify native storage failures only at the session I/O boundary."""
        try:
            return await asyncio.to_thread(operation, *args, **kwargs)
        except Exception as error:
            from aurora.database.connections import database_errors

            if isinstance(error, (OSError, *database_errors())):
                raise SessionStorageError("Session storage operation failed") from error
            raise

    async def load(self, request):
        token = request.cookies.get(self.settings.cookie_name)
        record = (
            await self._storage_call(self.store.load, token)
            if token or self.settings.backend == "integrated"
            else None
        )
        session = Session(record[0] if record else None)
        session._token = token if record else None
        session._version = record[1] if record else None

        # Unknown/expired cookies should be cleared even on read-only requests.
        session._stale_cookie = bool(token and not record)
        request._session = session

    async def save(self, request, response):
        # The session manager exclusively owns its cookie. A handler must not
        # forge or overwrite it through response headers or cookie helpers.
        name = self.settings.cookie_name

        for key in response.headers:
            if key.lower() == "set-cookie":
                raise SessionStorageError("Use response.set_cookie() for application cookies")

        if any(key[0] == name for key in response._cookie_headers):
            raise SessionStorageError("Session cookie is reserved for Aurora")

        session = request.session
        token = session._token

        if session.invalidated:
            await self._storage_call(
                self.store.commit, token, session._version, {}, invalidate=True
            )
            response.delete_cookie(
                self.settings.cookie_name,
                secure=self.settings.secure,
                samesite=self.settings.samesite,
            )
            return

        if not session.changed and not session.rotation_requested:
            if session._stale_cookie:
                response.delete_cookie(
                    self.settings.cookie_name,
                    secure=self.settings.secure,
                    samesite=self.settings.samesite,
                )

            return
        # A new empty session is not persisted unless rotation was requested.
        if token is None and not session.rotation_requested and not dict(session):
            if session._stale_cookie:
                response.delete_cookie(
                    self.settings.cookie_name,
                    secure=self.settings.secure,
                    samesite=self.settings.samesite,
                )

            return

        data = dict(session)

        if len(json.dumps(data, allow_nan=False).encode("utf-8")) > self.settings.max_data_bytes:
            raise SessionStorageError("Session data exceeds configured size limit")

        new_token = await self._storage_call(
            self.store.commit,
            token,
            session._version,
            data,
            rotate=session.rotation_requested,
            lifetime=self.settings.lifetime,
        )

        if new_token is not None:
            response.set_cookie(
                self.settings.cookie_name,
                new_token,
                secure=self.settings.secure,
                httponly=True,
                samesite=self.settings.samesite,
                max_age=self.settings.lifetime,
            )
