# Backtesting (M6)

Offline, historical, paper only. Nothing here contacts an exchange; only `web.py` reads the database (stored candles and
trading rules for the Strategy Lab page). No result says anything about
future profit. Code: `tradeplat/backtest/`; tests: `tests/test_backtest_*.py` (synthetic, hand-written bars only).

## Data and time

* `dataset.py`: an immutable snapshot of the bars it is given, validated, in UTC, ordered by (close time, symbol), with
  a SHA-256 fingerprint. Duplicates and conflicts are refused. A dataset with a gap is refused unless the caller allows
  it; nothing is interpolated, and a run on gapped data is `incomplete`, never `verified`. One timeframe per dataset.
  Splits and walk-forward windows refuse gapped data.
* `clock.py`, `events.py`: time comes from the data, moves only forward; bar events form a hash chain.
* `feed.py`: the strategy sees only a `View` holding bars that have already closed. It cannot reach the dataset, the
  feed or the exchange. Views are O(n^2) over a run: research sizes only.

## Execution (`runner.py`)

Per timestamp batch: resting orders fill against the new bars; equity is recorded at the closes; then the strategy
decides, and every entry goes through `PaperExchange.submit_entry` (the risk engine is the only approver).

* A bar is available at close + `settle_margin`. An order can only fill on a bar opening at or after its submission,
  so a decision never trades on the bar it was made on.
* Fills, fees, slippage, partial fills and limits of OHLCV data are those of `paper/fills.py` and the paper exchange
  (see TRADING_ENGINE.md): limits need a trade-through, stops trigger on touch and pay slippage, every fill pays the
  taker fee, volume participation is capped.
* Two paper-exchange behaviours make results more optimistic than real trading (both reproduced in review, neither
  changed by M6): protective stop and take-profit orders arm only from the bar after the entry fill, so a stop breach on
  the entry bar is ignored; and a stop that fills only partly (volume cap) does not stay a market exit, so the rest can
  later exit at the take-profit. Treat backtest returns as upper-end estimates until this is reviewed.
* A run is `verified` only if the ledger reconciles, the data has no gaps and no integrity block is recorded;
  otherwise `failed_reconcile`, `failed_integrity` or `incomplete`. Findings are never repaired or dropped.

## Strategy adapter (`adapter.py`)

Long only, one symbol, one timeframe. **Only the trend-following strategy can be backtested**; the other three have no
input builder and are refused, as is a config needing a higher timeframe. Entry is a limit order; size comes from the
risk budget, made smaller when it would break the position or order limit (adapter version 2; results recorded under
version 1 differ); the risk engine can still reject. The strategy reads at most the newest 500 candles at each
decision (`LOOKBACK_BARS`, adapter version 3), so long runs stay fast and runs of 500 candles or fewer are unchanged. Bid/ask are the close plus/minus a spread the caller declares; the spread
is used only by the risk check (`spread_too_wide`), fills do not pay it, so results exclude any spread cost.

## Evaluation

* **In/out of sample** (`split.py`): chronological; each side is its own run with a fresh account. Warm-up bars feed
  indicators only. Nothing carries across; open positions are not force-closed.
* **Walk-forward** (`walkforward.py`, `selection.py`): rolling or expanding training window, validation, optional
  embargo, then test; test windows do not overlap. All candidates run on train, the best `top_k` on validation, one is
  frozen and run once on test. Metric, direction, `top_k` and `min_trades` are the caller's. Ties go to the smaller
  config hash. No eligible candidate: `no_selection`, and test is not run.
* Run classifications: `eligible`, `too_few_trades`, `metric_unavailable`, `insufficient_warmup`,
  `indicator_unavailable` (no scored bar could be decided), `not_verified`, `error`.
* Walk-forward summary: **net return only** (min, median, max over test folds), including too-few-trades and
  metric-unavailable folds; no-selection and failed folds are excluded and counted. No stitched equity curve.

## Parameter sensitivity (`sensitivity_grid.py`, `sensitivity.py`, `sensitivity_record.py`)

One-at-a-time or full grid with a required size cap; refused combinations stay listed (`invalid_config`). Only training
and validation segments run; test bars are never read. Nothing is ranked or chosen.

* Summary per configuration and segment covers **net return, max drawdown and trade count only**, each with its
  difference from the base. Interactions (full grid): (M_AB - M_A) - (M_B - M_base), which needs the base value to be
  listed among each parameter's values, else `missing_config`.
* **Neighbouring-value differences are a derived view, not stored and not implemented as code.** Definition: for one
  numeric parameter, take the configurations differing from the base only in it (plus the base), sort by that value,
  and subtract each metric of the lower value from the next, per fold and segment; a missing run gives no difference.
* **Validation reuse:** these runs read the same validation bars selection reads. Changing the grid because of them
  makes later results on that data dependent evidence, not independent out-of-sample proof.

## Monte Carlo (`montecarlo.py`, `montecarlo_record.py`)

Resamples the NET P&L of completed round trips from one `verified` split (out-of-sample) or walk-forward (test folds)
record. `iid` draws from all folds together; `block` is a circular moving-block bootstrap inside each fold. Each path
has the source's trade count. Randomness is SHA-256 over (version, method, block length, seed, source fingerprint,
path, draw) with rejection sampling.

* Fixed money, no resizing or compounding; drawdown at trade closes only; a path that reaches zero stays `ruined`.
* Fewer than `min_trades` (at least 2): `insufficient_sample`, no statistics.
* More paths add no observations. With few source trades the results are weak evidence.
* Loading a record re-runs the sampler. To check the trades really came from the source, call
  `verify_source(record, source)` with the original record.

## Metrics (`metrics.py`, version 3)

Computed over scored bars, only for a `verified` run. Money results are exact, rounded once to 28 digits, half-even, in
a private Decimal context; Sharpe, Sortino and Calmar are floats.

| Metric | Definition |
|---|---|
| net_return | last equity / first equity - 1 (fees and slippage inside) |
| gross_return | net_return + (posted fees + slippage cost) / first equity. Slippage cost: fill price against the same order's price without slippage or tick rounding (so it includes tick rounding); price improvement would be negative. A static add-back of the executed trades, not a rerun without costs |
| max_drawdown | largest peak-to-trough fall of bar-close equity |
| win_rate, profit_factor, expectancy | over completed round trips; profit_factor empty with no losses |
| average_win, average_loss, breakeven_trades | mean net P&L of winners / losers; zero results counted apart |
| average_holding_seconds | first entry fill to final exit fill; fills carry bar close times |
| trades_per_year | round trips / scored calendar days x 365.25 |
| average_exposure, max_exposure | position value at bar close / equity at that close |
| turnover | bought + sold notional / mean bar-close equity; not annualized |
| sharpe, sortino | mean bar return over sample deviation (Sortino: downside, root mean square), annualized by bars per year (365 days), risk-free 0 |
| calmar | annualized return / max_drawdown; empty without drawdown or if too large (`calmar_overflow`) |
| benchmark_return, excess_return | buy all starting cash at the first scored open with the same slippage and taker fee, value at the last close, no exit cost, no lot/volume/risk limits; a yardstick, not an executable strategy. excess = net - benchmark |

A value with no denominator is empty, never zero, and the new averages give a reason in `undefined`. A round trip is
complete only when the position returns to zero; open positions stay in equity and exposure but are not trades;
resting orders are reported as `pending_orders`.

## Records

`record.py`, `walkforward_record.py`, `sensitivity_record.py`, `montecarlo_record.py`: one canonical JSON string plus
its SHA-256, with inputs, assumptions, versions and results. Creation time is not hashed. The hash detects changes; it
is **not a signature**. "Verified" means the accounting reconciled on complete data, nothing about profitability.
Each record type sets its own rule for failed candidates (see its module docstring).

## Limits

Single symbol, long only, one strategy (trend following). No funding costs, no portfolio-level or multi-asset
simulation, no order-book data. Records live in memory or as JSON text; no database storage; the only web route (`/api/v1/backtest`) keeps nothing. Tests use
synthetic data only. CI run #93 on `ea24bf3` passed (PostgreSQL 16, 3855 passed, 0 skipped); M6 has no database storage, so
that says nothing about persisting backtests.
