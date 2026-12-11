# Unreleased

Changes accepted after `1.0.0a9` belong here until the next version is prepared. Keep entries short and developer-facing; review the list before every release.

## Added

- Support safe SQLite foreign-key column additions, including nullable columns on populated tables and required columns on empty tables.

## Changed

- Share database readiness and migration eligibility checks across database commands while preserving command-specific requirements.
- Improve database diagnostics and graceful command interruption handling.

## Fixed

- Correct inconsistent schema readiness and migration decisions.
- Allow supported additive server migrations when existing extended foreign-key relationships remain unchanged.
- Support PostgreSQL 18 NOT NULL catalog entries without weakening constraint verification.
- Improve initialization readiness reporting, including pending integrated database sessions.

## Removed or retired
