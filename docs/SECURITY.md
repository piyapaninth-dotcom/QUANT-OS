# Security

- **Secrets** come from environment variables only (`.env` locally, never committed). Loaded as `SecretStr`; the log formatter redacts anything that looks like a key, signature or bearer token.
- **Exchange keys**: separate keys for testnet and live. Enable Futures trading only, **never withdrawals**, and restrict to your server IP in Binance's API management page.
- **Test mode** (`APP_ENV=test`) refuses to start if a live key is set, so tests cannot reach live credentials.
- **Who sees keys**: only the execution adapter (Phase 7). Agents, prompts, logs, notifications and the dashboard never receive them.
- **Operator auth**: `OPERATOR_TOKEN` bearer token compared in constant time. Phase 10 replaces this with real user accounts + roles (viewer / operator / admin).
- **Approvals** (Phase 6): authenticated operator only; an agent cannot approve; approvals expire.
- **External content** (news, web pages) is untrusted data. See the prompt-injection policy in AGENT_DESIGN.md. Agents have no action-taking tools.
- **Audit log**: kill-switch changes, risk decisions, approvals and orders are written to the `audit_log` table. There is no delete endpoint.
- **Dependencies**: run `pip-audit` in CI (Phase 1 follow-up when CI is added).
- **Backups**: Postgres `pg_dump` nightly in the Docker setup (Phase 11 runbook). SQLite dev DB is disposable.
