# Security

- **Secrets** come from environment variables only (`.env` locally, never committed). Loaded as `SecretStr`; the log formatter redacts anything that looks like a key, signature or bearer token.
- **No exchange trading keys.** Paper trading only (D-002): `Settings` has no exchange credential fields, and any `BINANCE_*` variables in `.env` are ignored (tested). Market data uses public endpoints that need no key. Never give this app keys with trading or withdrawal permission.
- **Operator auth**: `OPERATOR_TOKEN` bearer token compared in constant time. A blank or whitespace token locks the protected endpoints (503) instead of opening them (fixed 2026-12-07, D-003). The `Bearer ` scheme is required. Milestone 9 replaces this with real user accounts + roles.
- **Network**: bind the API to `127.0.0.1` only until user accounts exist. Docker Compose publishes on `127.0.0.1:8000` only.
- **Approvals** (Phase 6): authenticated operator only; an agent cannot approve; approvals expire.
- **External content** (news, web pages) is untrusted data. See the prompt-injection policy in AGENT_DESIGN.md. Agents have no action-taking tools.
- **Audit log**: kill-switch changes, risk decisions, approvals and orders are written to the `audit_log` table. There is no delete endpoint.
- **Static checks**: Ruff with the bandit (`S`) security rules, and Mypy strict, must pass.
- **Dependencies**: version ranges in `pyproject.toml`, exact versions in `requirements-lock.txt`. Run `pip-audit` in CI (Milestone 1).
- **Backups**: Postgres `pg_dump` nightly in the Docker setup (Phase 11 runbook). SQLite dev DB is disposable.
