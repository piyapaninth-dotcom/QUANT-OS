"""The market-data section of /health (M2-C3c): storage facts, an explicitly supplied trusted time, the evaluator.

READ-ONLY. Nothing here contacts an exchange, acquires a lease, touches the provider gate, starts a worker or writes.
Trusted exchange time comes ONLY from the injected provider; the default provider returns None, so by default every
series is UNKNOWN. There is no cache of a clock measurement, no local-clock fallback and no trust in sync_state
timestamps. A storage inconsistency overrides a seemingly fresh candle: that series is UNKNOWN, never FRESH.

A series that would be FRESH but has a hole among its last RECENT_WINDOW candles is UNKNOWN (RECENT_GAPS). Older
history is not scanned, which `completeness` says.
"""
import logging
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import Engine

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.freshness import (
    FreshnessState,
    InvalidFreshnessInput,
    evaluate_freshness,
)
from tradeplat.market_data.freshness_repository import (
    RECENT_WINDOW,
    Consistency,
    FreshnessReadError,
    SeriesStorageFacts,
    read_storage_facts,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.trusted_clock import ClockRefusal

log = logging.getLogger(__name__)

type Series = tuple[Exchange, str, Timeframe]
type TrustedTimeProvider = Callable[[], int | ClockRefusal | None]

HEALTH_SYMBOLS = ("BTCUSDT", "ETHUSDT")
# The 16 configured series, symbol first, shortest timeframe first (the same order as the ingestion plan).
_BY_LENGTH = sorted(Timeframe, key=lambda t: t.duration_ms)
HEALTH_SERIES: tuple[Series, ...] = tuple((Exchange.BINANCE, sym, tf) for sym in HEALTH_SYMBOLS for tf in _BY_LENGTH)
NOT_CHECKED = {"checked": False, "note": "gaps were not measured"}
COMPLETENESS = {"checked": True, "window_candles": RECENT_WINDOW, "note": "older history is not measured by /health"}
CONSISTENT_ENOUGH = (Consistency.CONSISTENT, Consistency.EMPTY)


def no_trusted_time() -> None:
    """The default provider: there is no trusted exchange time, so nothing can be FRESH, STALE or MISSING."""
    return None


def _trusted(provider: TrustedTimeProvider) -> tuple[int | ClockRefusal | None, bool, str | None]:
    """(value for the evaluator, is there a usable trusted time, reason when there is not)."""
    try:
        value = provider()
    except Exception:  # a broken provider must not break /health, and must not be read as trusted time
        log.exception("the trusted-time provider failed")
        return None, False, "PROVIDER_ERROR"
    if isinstance(value, ClockRefusal):
        return value, False, value.value
    if value is None:
        return None, False, "NOT_AVAILABLE"
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None, False, "INVALID_TRUSTED_TIME"
    return value, True, None


def _entry(facts: SeriesStorageFacts, trusted: int | ClockRefusal | None) -> dict[str, Any]:
    exchange, symbol, timeframe = facts.series
    base: dict[str, Any] = {
        "exchange": exchange.value, "symbol": symbol, "timeframe": timeframe.value,
        "storage_consistency": facts.consistency.value, "latest_stored_open_ms": facts.latest_candle_open_ms,
        "expected_open_ms": None, "lag_candles": None, "lag_ms": None, "missing_recent": facts.missing_recent,
        "last_sync_success_at": facts.last_success_at.isoformat() if facts.last_success_at else None,  # informational
    }
    if facts.consistency not in CONSISTENT_ENOUGH:  # storage disagrees with itself: never FRESH
        return {**base, "state": FreshnessState.UNKNOWN.value, "reason": f"STORAGE_{facts.consistency.value}"}
    try:
        result = evaluate_freshness(facts.series, facts.latest_candle_open_ms, trusted)
    except InvalidFreshnessInput:
        return {**base, "state": FreshnessState.UNKNOWN.value, "reason": "INVALID_INPUT"}
    state, reason = result.state, result.reason.value
    if state is FreshnessState.FRESH and facts.missing_recent:
        state, reason = FreshnessState.UNKNOWN, "RECENT_GAPS"
    return {**base, "state": state.value, "reason": reason,
            "expected_open_ms": result.expected_open_ms, "lag_candles": result.lag_candles, "lag_ms": result.lag_ms}


def build_market_data_health(facts: Sequence[SeriesStorageFacts], provider: TrustedTimeProvider) -> dict[str, Any]:
    trusted, usable, reason = _trusted(provider)
    series = [_entry(f, trusted) for f in facts]
    summary = {state.value: sum(e["state"] == state.value for e in series) for state in FreshnessState}
    return {"checked": True, "trusted_time": usable, "trusted_time_reason": reason, "summary": summary,
            "series": series, "completeness": dict(COMPLETENESS)}


def unchecked(reason: str) -> dict[str, Any]:
    return {"checked": False, "reason": reason, "completeness": dict(NOT_CHECKED)}


def market_data_health(engine: Engine, provider: TrustedTimeProvider = no_trusted_time) -> dict[str, Any]:
    """The /health market_data section. Never raises for a database problem."""
    try:
        facts = read_storage_facts(engine, HEALTH_SERIES)
    except FreshnessReadError:
        return unchecked("MARKET_DATA_READ_FAILED")
    return build_market_data_health(facts, provider)
