# Unreleased

Changes accepted after `1.0.0a9` belong here until the next version is prepared. Keep entries short and developer-facing; review the list before every release.

## Added

- Support safe SQLite foreign-key column additions, including nullable columns on populated tables and required columns on empty tables.

## Changed

- Share database readiness and migration eligibility checks across database commands while preserving command-specific requirements.
- Improve database diagnostics and graceful command interruption handling.
- Simplify internal database import boundaries without changing the public API.
- Strengthen automated lint, formatting and source-architecture checks.
- Require security-patched Jinja2 and PyMySQL versions, and h11 when installing development tools.

## Fixed

- Correct inconsistent schema readiness and migration decisions.
- Allow supported additive server migrations when existing extended foreign-key relationships remain unchanged.
- Support PostgreSQL 18 NOT NULL catalog entries without weakening constraint verification.
- Improve initialization readiness reporting, including pending integrated database sessions.
- Reject malformed CSRF tokens and invalid Unicode password inputs safely.
- Fall back to a safe local return path for malformed UTF-8 login queries.
- Permit ordinary MySQL column additions with verified foreign-key supporting indexes.
- Preserve application cache and Vary headers when remembering a locale.
- Preserve SQLite migration snapshots and applied model-source changes when a commit may have completed before an interruption.

## Removed or retired
