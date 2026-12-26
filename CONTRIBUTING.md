<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- SPDX-FileCopyrightText: 2026 Tin Balloon LLC -->

# Contributing to cairn-py

Collaboration is welcome: issues, ideas and pull requests. Thank you for helping.
cairn-py is a **clean-room** implementation, and that shapes how every contribution is
made.

## The clean-room rules

- Work only from the published papers (de Kleer 1986a, 1986b, 1988; see the
  README's references) and your own understanding.
- **Do not consult, copy, quote or paraphrase any other ATMS or TMS
  implementation**, in any language, while working on this project. That
  includes cairn-cl, the sibling Common Lisp build: the two must stay
  independent, and cairn-cl is used only as a black-box output oracle when
  checking fixtures.
- Test scenarios in `tests/fixtures/` are written fresh from their published
  descriptions, never copied from another repository's encoding.
- By opening a pull request you confirm that your contribution follows these
  rules and that you have the right to submit it under Apache-2.0.

## Sign your commits off

Each commit in a pull request from outside the project carries a Developer Certificate
of Origin sign-off (<https://developercertificate.org>), which `git commit -s` adds:

```
Signed-off-by: Your Name <you@example.com>
```

## Development

```sh
pip install -e ".[dev]"
ruff check src tests
pytest -q                                   # in-memory store
docker compose up -d postgres
NATMS_TEST_DSN=postgresql://natms:natms@localhost:5432/natms pytest -q   # with Postgres
```

- Every source file starts with the SPDX header:
  `# SPDX-License-Identifier: Apache-2.0` and the copyright line.
- `src/natms/core/atms.py` stays free of I/O and framework imports.
- REST (`src/natms/api`) and MCP (`src/natms/mcp`) both go through
  `service.Instances`; add behaviour there, not in a transport.
- Persistence is an append-only event log replayed into the `ATMS`; a new
  mutation kind goes in `service.apply_event` and gets a replay test.

### The oldest versions taken

`pyproject.toml` takes older versions of each dependency than
`requirements.lock` holds, and a run on the lock says nothing of them. So
run the whole suite, with Postgres, on the oldest of each before a release,
and after a change to a bound in `pyproject.toml` or to how the code calls a
dependency:

```sh
uv venv --python 3.12 /tmp/oldest
uv pip install --python /tmp/oldest/bin/python --resolution lowest-direct -e ".[dev]"
NATMS_TEST_DSN=postgresql://natms:natms@localhost:5432/natms /tmp/oldest/bin/python -m pytest -q
```

A dependency comes newer than its own bound where another asks more of it.
What the code names of psycopg's, `tests/test_psycopg_oldest.py` checks
against the oldest in every run. When psycopg's bound changes, run that file
as a script in such an environment: it records the names anew.

With `NATMS_V1_PIN` naming the python of an environment that has contract
1's pinned build installed (its last, not public), the suite also checks
`tests/v1_pin/golden.json` against that build itself.

## The contract

[CONTRACT.md](CONTRACT.md) is the observable behaviour every Cairn build
guarantees, and it is meant to be byte-identical in each build's repository, as
are the conformance fixtures. For now they differ: cairn-cl, which is not public
yet, holds contract 1. A change to either needs the matching change in the
other build; say so in the pull request, and a maintainer will coordinate it.

## Reporting bugs and proposing changes

Open an issue with the smallest event log that shows the problem and the
labels or nogoods you expected (cite the paper section where it matters).
Security problems go through [SECURITY.md](SECURITY.md), not the issue
tracker.
