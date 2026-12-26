<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- SPDX-FileCopyrightText: 2026 Tin Balloon LLC -->

# Security

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **Report a
vulnerability** button on this repository's Security tab (private security
advisories), not in a public issue. You should get an acknowledgement within a
few working days.

## Deployment notes

- **The REST API has no authentication.** Run it on a private network, or on
  localhost, never where the public can reach it: anyone who can reach it can
  read every instance and write to it. Only closing or deleting an instance
  takes a credential. The MCP server has no authentication either, and
  belongs in the same places.
- Both bind to `127.0.0.1` by default, and `docker-compose.yml` publishes its
  ports on `127.0.0.1` only. Before exposing either to a network, put an
  authenticating reverse proxy (and TLS) in front.
- **A web page can reach whatever server its browser's machine can.** A page
  whose own name is made to resolve to 127.0.0.1, or to any address
  (DNS rebinding), is of one origin with whatever answers there, so binding
  to `127.0.0.1` does not keep it out; what tells such a request apart is the
  page's name in its `Host` and `Origin`. `natms-mcp --http` checks both, wherever it listens: `/mcp`
  answers only a request for a loopback name, for the host it listens on, or
  for a name `NATMS_MCP_ALLOWED_HOSTS` adds, and refuses an `Origin` that is
  none of them (`/health` answers any). This is no authentication: a program
  that can reach the server sends whatever `Host` it likes. **The REST API
  checks neither, wherever it listens**, so such a page can read every
  instance and write to it. (A page that keeps its own origin cannot write:
  a body not sent as `application/json` is refused, which needs FastAPI
  0.132 or later, and a browser asks before it sends one that is, and is
  told no.) So run `natms-api` where no browser that opens
  untrusted pages can reach it, or where the only way to it is a proxy that
  refuses a `Host` it does not know.
- The default Postgres password in `docker-compose.yml` (`natms`) is for local
  development; set `NATMS_PG_PASSWORD` for anything else.
- Data stored in an instance (datums, sources, informants) is free text kept
  as given; do not store secrets in it.
- **A label can grow exponentially, so its size is limited.** k independent
  assumption pairs that all feed one justification give its node 2^k
  environments. A write that would take a label past `label_limit`, a record
  past `record_limit`, or more work than `work_limit` is refused before
  anything is written, and an older record already past a limit is refused
  alone, the other instances served ([EXTENSIONS.md](EXTENSIONS.md) §15,
  which also names what is not bounded). The limits are for each write and
  each record: a client that may create records without end can still fill
  a process. So let only writers you trust with that reach either server,
  cap the process's memory, set the limits and `cache_records` to fit it,
  and run one process per tenant you need to keep apart. `docs/scale.md`
  measures how labels grow.
