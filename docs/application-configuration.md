# Application configuration

Aurora projects can use **one small, optional general configuration file** called
`aurora_config.json`. The file is not a database manifest, a Python module, or a
user-preference store.

The generated minimal, MVC, and modular starters create the file alongside
`app.py` and load it explicitly. Existing `Aurora(...)` constructors remain
unchanged and do not automatically search the filesystem.

## Example

```json
{
    "production": false,
    "application": {
        "name": "Aiomax CMS",
        "timezone": "UTC",
        "locales": ["en", "ku"],
        "default_locale": "en",
        "locale_cookie_name": "site_language",
        "locale_entry_policy": "explicit"
    },
    "default_database": "data",
    "limits": {
        "max_request_body_bytes": 16777216
    },
    "constants": {
        "SITE_TITLE": "Aiomax CMS",
        "FEATURE_ENABLED": true
    }
}
```

From `app.py`:

```python
from aurora import Aurora

app = Aurora.from_project(__file__)
```

`app.settings["name"]` provides the configured name,
`app.settings["timezone"]` the IANA identifier, `app.timezone` the associated
time-zone object, and `app.constants["SITE_TITLE"]` a validated, read-only
constant. Constants are simple JSON scalars only; they are not injected into
Python globals or rendered templates automatically.

Locales and default locale follow Aurora's existing route-locale contract.
Enabling locales changes how URL prefixes are matched; adding locales to an
existing application requires updating its routes appropriately. The locale
cookie must be selected explicitly and remains subject to session-cookie
collision checks. Set `locale_entry_policy` to `explicit` (default), `default`, or
`remembered`; the latter requires a preference cookie name. See the
[multilingual guide](multilingual.md#native-entry-policies).

The optional request-body size limit corresponds to the existing
`max_request_body_bytes` constructor option. **It is not a per-file upload
limit and does not provide secure media-upload processing.**

## Production mode

Set the top-level `"production": false` in a local development project to allow
reviewed database initialization and migrations. Set `"production": true` for
production safeguards. Omitting the key defaults to `true`; use a JSON Boolean,
not `"false"` or a misspelled key. Unknown keys (including `prodcution`) are
rejected. There is no environment-variable override for this policy.

Ordinary application CRUD remains available in either mode. Unexpected HTTP
errors are sanitized in both modes; development logs include tracebacks, while
production logs omit the internal exception details. The operational policy
refuses schema-changing CLI operations in production. It is not a complete
production deployment or access-control policy.

## Session storage

Sessions are opt-in. The server-side session lifetime is configured with
`sessions.lifetime` in seconds (default 3600); CSRF tokens share that lifetime
and have no separate expiration setting. Existing standalone SQLite configuration remains valid;
omitting `backend` selects `standalone`.

```json
{
    "sessions": {
        "enabled": true,
        "backend": "standalone",
        "path": "sessions.sqlite3"
    }
}
```

To keep sessions in a configured application database instead:

```json
{
    "production": false,
    "sessions": {
        "enabled": true,
        "backend": "integrated",
        "database": "main",
        "secure": false
    }
}
```

`main` must be a configured database name in `aurora_databases.json` (for a
server database, it must also match the physical database name). In a generated
MVC project the default name is normally `data`; use that name instead if it
is the database you want. Integrated storage uses the
reserved `__sessions__` table and an independent connection, not a controller's
transaction. The `path` and `database` options are mutually exclusive. The
example's `secure: false` is for local HTTP development only; use secure cookies
over HTTPS in production.

In development, review and explicitly confirm `aurora db init --database main`
to initialize a new database or provision the internal table in a verified,
current initialized database. Existing forward migration history and application
rows are retained. A conflicting internal table or unverified history must be
resolved before proceeding. Older history layouts must first complete their
supported history-adoption workflow. Starting the application does not create an
integrated database or table; unavailable storage fails closed with HTTP 503.
Stopping sessions or selecting standalone storage does not delete existing
integrated session records. The session cookies and records are not automatically
transferred between storage modes. Stop and restart the application after
changing storage settings.

## Compatibility and validation

- Direct `Aurora(...)` keyword construction is fully supported. The generated
  starters use `Aurora.from_project(__file__)` to load project conventions;
  `Aurora.from_config(...)` remains available for explicit configuration loading.
- Python constructor arguments may provide settings such as `views_directory`,
  session managers, and database lifecycle components. Passing the same option
  both inside JSON and in Python is rejected instead of silently overriding.
- Unknown keys, duplicate JSON keys, malformed identifiers, oversized files,
  nonstandard JSON numeric constants, and unsupported types are rejected.
- All configured settings are loaded and validated once at startup; editing
  `aurora_config.json` later does not silently change a running application.
- The default time zone is `UTC`. Other IANA zones such as `Asia/Baghdad` use
  Python `zoneinfo`; on Windows an IANA database may require installing
  `tzdata` separately. Aurora does **not** modify the operating system clock.
- Configured constants and settings views are read-only. User-editable values
  are application data and should be stored in the database or suitable sessions.


## Development HTTP server versus database server

The optional `"server"` object in **`aurora_config.json`** controls only `aurora run` (Uvicorn HTTP development settings). It does **not** identify a MySQL/PostgreSQL server or choose AuroraSQL's configured default database.

```json
{
    "application": {
        "name": "MyApp",
        "timezone": "UTC"
    },
    "server": {
        "host": "127.0.0.1",
        "port": 9000,
        "reload": true
    }
}
```

Here `port: 9000` is where the *web application* listens for HTTP requests. Without this optional section, Aurora uses host `127.0.0.1`, HTTP port `8000`, and reload enabled. Explicit `aurora run --host`, `--port`, `--reload` and `--no-reload` options override corresponding settings. This is a local development server, not a production-deployment recipe.

For MySQL or PostgreSQL use **`aurora_databases.json`** and its `engine`, `host`, `port`, `username`, and `password_env` fields; the default MySQL port is 3306 and PostgreSQL is 5432. See [database configuration examples](database.md#choose-your-database). These two different `host`/`port` concepts must not be confused. Neither loading application settings nor starting the HTTP server automatically initializes database tables.

## Reload after configuration changes

Automatic reload is a convenience for Python source edits. The application
worker loads application settings when constructed, while the Uvicorn
supervisor receives host, port and reload settings when `aurora run` starts.
Changing JSON files does not guarantee that either process reloads them.

After editing `aurora_config.json`, `aurora_databases.json`,
`aurora_models.json` or relevant environment variables, stop the server with
Ctrl+C and run `aurora run` again from the project directory. Re-run any
separate CLI command with the updated configuration. A Python worker reload
alone cannot change the listening port or supervisor reload policy.

## Three distinct responsibilities

| File | Purpose |
| --- | --- |
| `aurora_config.json` | General, **nonsecret** application defaults |
| `aurora_databases.json` | AuroraSQL named connections |
| `aurora_models.json` | Trusted model registration for database commands |

None of these files belongs under a publicly served `statics/` directory.
Keep database credentials and session secrets in environment variables or an
approved secret manager, and keep user preferences in protected application
data. Do not make JSON files writable by untrusted users. A general application
configuration file must not be treated as a database migration-operation file;
`aurora db migrate -c/--change` accepts a different, strictly validated format.
