<!-- SPDX-License-Identifier: Apache-2.0 -->

# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (0.x: the contract may still change).

## [Unreleased]

## [0.1.0] - unreleased

First public release. The date is set when the tag is pushed.

### Added
- Negation-explicit ATMS core (labels, nogoods, complementary assumption pairs).
- Event-sourced persistence: in-memory and Postgres stores, replay with stable ids.
- REST API (FastAPI) and MCP server (stdio and streamable HTTP).
- Limits on what a record's labels may come to (`label_limit`, `work_limit`,
  `record_limit`): a write past one is refused with nothing written, and an
  older record past one is refused alone (EXTENSIONS.md §15).
- A write whose process is far behind its record's log folds some of the
  missing rows with the record's lock held and the rest without it, so the
  record's other writers wait less for it (`catch_up_limit`, `catch_ups`,
  EXTENSIONS.md §13). The first write to a large record its
  process has not read can be 503 `busy` several times, each send going on
  from the last while the cache keeps the record (`cache_records` at least the
  number of large records written in turn); a read of the record first warms
  the process.
- A database that keeps its connections open and stops answering is 503
  `busy` past the request's bound; once a write's `COMMIT` is sent it is 504
  `outcome_unknown` (EXTENSIONS.md §10).
- Contract v2 (CONTRACT.md) and its conformance fixtures. The sibling Common Lisp
  build holds contract 1 for now.
- Project files: CONTRIBUTING (clean-room rules, DCO sign-off), SECURITY,
  CODE_OF_CONDUCT, NOTICE, this changelog.
- CI runs the tests against Postgres and `twine check` on the built
  distribution; tagged releases publish to PyPI.

[Unreleased]: https://github.com/tinballoon/cairn-py/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/tinballoon/cairn-py/releases/tag/v0.1.0
