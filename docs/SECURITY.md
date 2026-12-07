# Security

- **Secrets** come from environment variables only (`.env` locally, never committed). Loaded as `SecretStr`; the log formatter redacts anything that looks like a key, signature or bearer token.
- **No exchange trading keys.** Paper trading only (D-002): `Settings` has no exchange credential fields, and any `BINANCE_*` variables in `.env` are ignored (tested). Market data uses public endpoints that need no key. Never give this app keys with trading or withdrawal permission.
- **Operator auth**: `OPERATOR_TOKEN` bearer token compared in constant time. A blank or whitespace token locks the protected endpoints (503) instead of opening them (fixed 2026-12-07, D-003). The `Bearer ` scheme is required. Milestone 9 replaces this with real user accounts + roles.
- **Network**: bind the API to `127.0.0.1` only until user accounts exist. Docker Compose publishes on `127.0.0.1:8000` only; PostgreSQL has no published port. Uvicorn always runs with `--no-proxy-headers`. By default it trusts `X-Forwarded-For` from 127.0.0.1, which let a local caller fake the audited `source_ip` (found in review, 2026-12-07). There is no proxy, so proxy headers are never trusted. A test guards every launch command.
- **Docker**: base images pinned by version and digest. `.dockerignore` keeps `.env`, `.git` and local environments out of the build context. The container runs as a non-root user. Compose requires `POSTGRES_PASSWORD` (no default).
- **CI**: needs no secrets. Workflow permissions are read-only, actions are pinned to commit SHAs, and checkout does not keep the Git token.
- **Approvals** (Phase 6): authenticated operator only; an agent cannot approve; approvals expire.
- **External content** (news, web pages) is untrusted data. See the prompt-injection policy in AGENT_DESIGN.md. Agents have no action-taking tools.
- **Audit log**: kill-switch changes, risk decisions, approvals and orders are written to the `audit_log` table. There is no delete endpoint. The `actor` is decided by the server, never taken from the request: `local-operator` (valid token) or `unauthenticated` (plus source IP). Until user accounts exist (Milestone 9), `local-operator` means whoever holds `OPERATOR_TOKEN` (D-012).
- **Market data** (Milestone 2.1): stored candles are insert-only in code. The only way to change one is the manual, audited CLI `python -m tradeplat.market_data resolve`: it needs a written reason, always records `local-operator`, preserves the original values, and works in one transaction (D-015). The database itself does not block direct SQL edits.
- **Static checks**: Ruff with the bandit (`S`) security rules, and Mypy strict, must pass.
- **Dependencies**: version ranges in `pyproject.toml`, exact versions in `requirements-lock.txt`. Run `pip-audit` in CI (Milestone 1).
- **Backups**: Postgres `pg_dump` nightly in the Docker setup (Phase 11 runbook). SQLite dev DB is disposable.
