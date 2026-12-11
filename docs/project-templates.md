# Project templates and examples

Aurora MVC includes four **repository examples** under `examples/`, but the `aurora new` CLI currently exposes **three starter layouts**. This distinction matters: multilingual routing is demonstrated in a maintained example, not selected with a `--multilingual` flag.

| Example directory | Generator | Focus |
| --- | --- | --- |
| `examples/minimal` | `aurora new NAME` | A small ASGI application without templates or a database |
| `examples/mvc` | `aurora new NAME --mvc` | Controller and Jinja view |
| `examples/modular` | `aurora new NAME --modular` | Separate apps and namespaced views |
| `examples/multilingual` | Adapted from `aurora new NAME` | Locale-aware application settings and routes |

## Generated application settings

All three generated layouts include `aurora_config.json` for
nonsecret application defaults. MVC and modular layouts also generate separate
database and model manifests; the minimal layout does not. The generated `app.py` loads conventional project configuration and resources through
`Aurora.from_project(__file__)`; existing hand-written applications using
`Aurora(...)` remain valid. Read the [Application configuration guide](application-configuration.md)
for the supported JSON settings and security rules.

## Run a repository example

First install Aurora MVC and its development dependencies from the repository root:

```bash
python -m pip install -e '.[dev]'
```

Then change into the example directory you want to try:

```bash
cd examples/minimal
aurora run --no-reload
```

The command above assumes your shell started in the repository root. For the other examples, substitute `mvc`, `modular`, or `multilingual` for `minimal`.

## What to try

- **Minimal:** open `/`.
- **MVC:** open `/` to see controller-to-view rendering.
- **Modular:** open `/` and `/blog/` to see separate applications.
- **Multilingual:** open `/` for a redirect to `/en/`; also try `/en/`, `/ku/`, `/ar/`, and `/en/articles/123`. Unsupported locales such as `/es/` return 404 in this example.

The multilingual example selects language from the URL. Native locale entry policies are described in [Multilingual applications](multilingual.md#native-entry-policies). It does not imply that every generated Aurora project automatically enables multilingual routes.

Each example has its own README documenting its behavior. The independent **NoteFlow** reference application is maintained outside the Aurora MVC framework repository.

## Shared and application models

MVC projects keep shared model classes in `models/`. Modular projects also have a root `models/` package for shared models, while application-specific classes live under `apps/APP/models/`. After generating a model, use its package's managed export:

```python
from models import Users                 # MVC or Modular shared model
from apps.blog.models import Posts       # Modular blog model
```

Models registered through the generator are associated with the configured default or selected database; imports do not change that association. See the [practical AuroraSQL walkthrough](database.md#use-models-from-application-code) for model declarations, CRUD and controllers.
