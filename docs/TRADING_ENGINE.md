# Trading engine (paper exchange)

Status: in `main`. The exchange works in memory and records every step in a journal; `paper.cli` keeps that journal
in the database (D-045). No live trading exists or is planned for version 1.

## Execution model
- Orders: MARKET, LIMIT, STOP_LOSS, TAKE_PROFIT; an entry creates its protective stop and target, armed from the next bar.
- Fills use CLOSED OHLCV bars only and a conservative model: a limit never fills just because a candle touched it; a bar
  in which stop and target are both reachable resolves against the position. Only MARKET and STOP_LOSS pay slippage.
- Partial fills are capped by `participation` x bar volume. Every fill pays a taker fee. A remainder below the step size
  ends the order as FILLED with terminal reason DUST (residual recorded).
- Accounting: double-entry Decimal ledger (CASH, CAPITAL, FEES, ASSET:<symbol>); money uses exact arithmetic under a
  `NumericPolicy`; any numeric failure rolls the whole bar back, halts the exchange and keeps the original error.
- Risk: every entry passes the risk engine at submission and again at fill. Exposure limits are strict (>); daily,
  weekly and drawdown limits are inclusive (>=). A halt blocks new entries, never protective exits.
- The high-water mark advances only through a committed submission or `record_valuation()`; `portfolio_snapshot()` is read-only.

## Journal (one gapless sequence, SHA-256 chain)
- Genesis identity (risk config, numeric policy, initial cash, mode, participation, versions) is the chain's first
  predecessor. Sequence 1 is the `operator` unit keyed `genesis`, holding the one initial-deposit ledger entry.
- One operation = one unit: `submission`, `bar`, `cancel`, `manual_close`, `halt`, `valuation`, `operator`. The unit
  commits last, inside the operation's rollback boundary; a refusal restores peak, orders, order events, risk events,
  ledger, fills, budgets, checkpoints, marks, rules and submissions. A lost acknowledgement is recovered by retrying the
  identical unit, which returns the stored one. A refused write goes to a conflict log outside the chain; if that cannot be
  written the journal fails closed.
- Evidence order inside a unit is fixed: risk events, order events, per fill (fill, its ledger entry, budget), other ledger
  entries, gaps, reporting failures, then operation records (symbol rule, lifecycle, submission, bar footer, action).
- Two fingerprint layers: the native fingerprint of an existing record travels unchanged inside the record; the journal
  evidence fingerprint is the SHA-256 of the whole canonical record.

## Recovery and operators
- `load_eligible` (history sound), `state_verified` (projection consistent and equal to a live state) and
  `may_resume_entries` (new entries allowed now) are separate. Loading never resumes trading or clears an integrity block.
- Stale (older than the 60 s price age) or missing marks block new entries only.
- Resume and integrity clearance are separate audited operator units, bound to the journal head and a state fingerprint,
  by an actor in the `QUANT_OPERATOR_IDS` environment variable (empty = nobody; it is read from the environment, not from
  `.env`, outside Docker). Recovery honors them only if the bindings hold, so a forged
  history cannot lift a halt. The list is authorization; authenticating the caller is the API layer's job (not built).
  The chain has no secret key, so this stops partial forgery, not someone who rewrites the whole chain.

## Known limits
OHLCV fills (no tick data); caller-supplied marks; a valid chain proves internal consistency, not authenticity against
someone who can rewrite the whole chain; a restart rebuilds the exchange with `rebuild_exchange` (D-026, allow-list required, D-027) and refuses on any inconsistency; nothing starts the rebuild automatically yet (no worker or service wiring); the SQL journal (`SqlJournal`, M5-G4-C-J6)
stores and reloads the chain; its tests ran on SQLite and on PostgreSQL 16 in CI (run #92 on `main`).
