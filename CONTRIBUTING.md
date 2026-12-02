# Contributing

DBBASIC Object Server is being extracted from a working private prototype in small, reviewed public commits.

The goal is to keep the public repository useful, testable, and safe while the production runtime is moved here piece by piece.

## Contribution Rules

- Keep commits small enough to review.
- Include focused tests with implementation changes.
- Do not copy large private subsystems into this repository before reviewing them for security and product fit.
- Do not commit secrets, credentials, private URLs, real deployment hostnames, real LAN or cloud IPs, customer data, private object source, local filesystem paths, or deployment-specific station names.
- Use `objects/` for DBBASIC object source. Do not introduce a new public object source root without updating the runtime contract.
- Preserve compatibility with the existing `dbbasic_object_core` runtime while package layout is being decided.
- Treat object execution, permissions, authentication, source loading, state, logs, files, versions, backups, and migrations as security-sensitive.

## Public Placeholder Values

Use safe placeholders in docs, tests, examples, and reports:

- `127.0.0.1` for localhost samples
- `192.0.2.0/24`, `198.51.100.0/24`, or `203.0.113.0/24` for documentation IPs
- `example.com`, `example.net`, or `example.org` for documentation domains
- `.env.example` for configuration shape, never real `.env` values

## Runtime Contract

Before changing daemon behavior, object source lookup, scheduler behavior, queue processing, event delivery, or cleanup behavior, read `docs/runtime-contract.md`.

The public runtime should avoid drifting away from the working private runtime. When a compatibility break is necessary, document it in the same commit as the code and tests.

## Local Checks

Run the tests before committing:

```bash
pytest
```

Run a safety scan before publishing copied code or docs:

```bash
rg -n "192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[0-1])\.|/Users/|/Volumes/|token|secret|password|api[_-]?key|BEGIN .*PRIVATE|askrobots\.com" .
```

Some hits are expected in policy documents, project metadata, or contact information. Review every hit before pushing.

## Release gate

`pytest` runs on one machine with one Python, a data directory that already has users in it, and
whatever tools that machine happens to have. Two regressions got past it for that reason: a brand-new
server refused to start (every test site already had users), and a node test failed on machines that
have node while the maintainer's machine, which has none, skipped it. Before a push that will be
deployed, and before a tag, run:

```bash
scripts/release_gate.sh          # all stages; or: fresh | upgrade | node
```

It needs only Docker (OrbStack or Docker Desktop). Everything it creates is named `gate-<run>-...`
and removed when it exits; it never touches other containers, volumes or images. Building the images
needs the network once; every test step runs offline. It exits non-zero if any stage fails.

| Stage | What it proves | Roughly |
|---|---|---|
| `fresh` | The current tree builds into an image that starts on an EMPTY data directory with the flags a real box uses (password login, permission enforcement, package installs, an admin token, no override env); anonymous requests to private routes are denied and the admin token works; the one-click installer's starting apps all install. Then the one-click order (starter policy saved first, setup code waiting): only `/health` and `/setup` answer, setup completes, the owner signs in, anonymous still cannot read a private record. | 10 s |
| `upgrade` | An existing box survives the upgrade: the latest tag is built from `git archive`, bootstrapped (a user with a password, every package installed, a record, an object), stopped; the current image then starts on the same data with the same env, every package reinstalls in directory order (the documented deploy loop), and the record, object and sign-in still work. If the previous tag cannot run that bootstrap for its own reasons, the stage says `skipped: <reason>` instead of passing. | 20 s |
| `node` | The `node`-marked tests (`pytest -m node`) run in a Python + nodejs container; it fails if any of them is skipped there. This is what tells you the tests that skip on a machine without node actually pass. | 30 s |

What it does not prove: it runs one Linux image and one Python version (CI covers the Python
matrix), it does not run the whole test suite (run `pytest` too), it does not exercise HTTPS, Caddy,
the systemd path or a real domain, and `upgrade` covers only the previous release, with a small
amount of data, not the migrations a large old data directory might need. Tests that need node
skip with "node not installed" instead of passing silently, so a skipped count that changes between
machines is that, not a failure.

## Pull Requests

A useful pull request should include:

- a short description of what changed
- the tests that were added or updated
- the local test result
- any runtime-contract or security implications

Docs-only changes do not need new tests, but they should still avoid private deployment details.
