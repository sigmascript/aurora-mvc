# Multilingual applications

Aurora MVC supports optional locale-aware routing. Applications choose their supported locales and default locale explicitly; multilingual behavior is not automatically enabled for every project.

## Try the maintained example

From the Aurora MVC repository root, after installing the development dependencies:

```bash
cd examples/multilingual
aurora run --no-reload
```

The example configures `locales=["en", "ku", "ar"]`, `default_locale="en"`, and `locale_cookie_name="preferred_language"` on `Aurora`.

Try these routes:

| Path | Expected behavior |
| --- | --- |
| `/` | Redirects to `/en/` with HTTP 302 (example middleware) |
| `/en/`, `/ku/`, `/ar/` | Displays the active URL locale |
| `/en/articles/123/` | Displays article `123` in the `en` locale context |
| `/es/` | Returns HTTP 404 because `es` is unsupported |

The application registers ordinary routes (`/` and `/articles/{id}/`); Aurora handles the configured locale prefixes. The root redirect is implemented by **example-specific middleware**, not a universal framework redirect policy.

## Native entry policies

Configure `locale_entry_policy` on `Aurora(...)` or in the `application` object of
`aurora_config.json`. All supported languages retain explicit URL prefixes.

| Policy | Unprefixed registered GET/HEAD route |
| --- | --- |
| `explicit` (default) | No automatic redirect; use a localized URL |
| `default` | Temporary HTTP 302 to the configured default language |
| `remembered` | Temporary HTTP 302 to a valid preference cookie, otherwise the default |

For instance, with a registered home route:

```python
from aurora import Aurora

app = Aurora(
    locales=["en", "ku"],
    default_locale="en",
    locale_cookie_name="site_language",
    locale_entry_policy="remembered",
)
app.add_route("/", lambda request: request.locale)
```

A direct `/en/` remains English even if the cookie prefers Kurdish. The
remembered policy requires a cookie name and can update the preference on
eligible successful localized GET/HEAD responses. Unknown routes, API entry
paths and state-changing requests do not receive automatic entry redirects.
Validated query strings are preserved. Cookie-dependent redirects and
automatic preference updates carry `Cache-Control: private, no-store` and
`Vary: Cookie`; configure any reverse proxy to respect these headers.
The framework does not select a language from IP address or Accept-Language.

## Localized URLs and SEO

Keep explicit localized URLs stable and directly accessible. Where appropriate,
use reciprocal hreflang, self-referencing canonical URLs and localized sitemap
URLs in the application. An unprefixed language-neutral entry can be an
x-default fallback only if it actually serves or redirects visitors to an
appropriate page. When moving an existing unprefixed site to localized
paths, map old URLs to their equivalent original-language URLs using deliberate
permanent redirects (301/308); temporary preference redirects are not a migration
strategy. Translation, SEO metadata, and redirect mappings remain application
responsibilities. No crawler-specific behavior is built in.

## Locale selection and cookies

In the example, the URL is authoritative when it includes a supported locale. A preference cookie is optional and is not an authentication session. No language-switching endpoint or translation catalog is supplied by this example.

## Generator support

The CLI currently provides `aurora new NAME`, `aurora new NAME --mvc`, and `aurora new NAME --modular`. There is no `--multilingual` flag. The repository example was adapted from a minimal generated project; see [Project templates and examples](project-templates.md).
