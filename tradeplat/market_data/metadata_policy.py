"""Pure rules for deciding what an incoming symbol-rules or ticker observation means against what is stored.

No database, network, clock or trading code lives here: callers pass the stored snapshot (or None) and get a decision.

Ordering is the hard part. Candles carry an exchange timestamp that gives a true order. Symbol rules carry none, and a
ticker carries only `exchange_time_ms` (the END of its 24h window). `fetched_at` is OUR clock, so it is a best-effort
order for symbol rules only, never proof of exchange freshness:
  * symbol rules: older fetched_at -> STALE; same fetched_at but different content -> AMBIGUOUS (do not guess);
    newer fetched_at with different content -> CHANGED (documented assumption: the exchange changed its rules).
  * tickers: ordered only by exchange_time_ms. Older -> STALE; same window, different content -> AMBIGUOUS.
Ticker bid/ask are informational top-of-book values at response time, NOT executable quotes.
"""
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from tradeplat.market_data.models import SymbolInfo, Ticker

SYMBOL_RULE_FIELDS = ("is_trading", "tick_size", "step_size", "min_qty", "max_qty", "min_notional")
TICKER_FIELDS = ("last_price", "bid", "ask", "volume_24h", "quote_volume_24h", "price_change_pct_24h",
                 "exchange_time_ms")


class Outcome(StrEnum):
    NEW = "NEW"
    UNCHANGED = "UNCHANGED"
    CHANGED = "CHANGED"
    STALE = "STALE"  # provably older than what is stored: ignore
    AMBIGUOUS = "AMBIGUOUS"  # cannot tell a legitimate change from a replay: needs a reviewed decision, write nothing
    INVALID = "INVALID"  # unusable on its own or contradicts the stored identity: never store


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reason: str
    changes: MappingProxyType[str, tuple[Any, Any]]  # field -> (old, new); empty unless CHANGED


def _decision(outcome: Outcome, reason: str, changes: dict[str, tuple[Any, Any]] | None = None) -> Decision:
    return Decision(outcome, reason, MappingProxyType(dict(changes or {})))


def _diff(old: object, new: object, fields: tuple[str, ...]) -> dict[str, tuple[Any, Any]]:
    # Decimal equality is numeric (1.0 == 1.00), which is what "unchanged" means for an exchange filter.
    return {f: (getattr(old, f), getattr(new, f)) for f in fields if getattr(old, f) != getattr(new, f)}


# --- symbol rules ---

def _symbol_problem(s: SymbolInfo) -> str | None:
    try:
        s.to_rules()  # the risk engine's own check: tick, step, quantities and notional must be usable
    except ValueError:
        return "invalid_filters"
    if s.min_qty > s.max_qty:
        return "min_qty_above_max_qty"
    return None


def classify_symbol(incoming: SymbolInfo, stored: SymbolInfo | None) -> Decision:
    if problem := _symbol_problem(incoming):
        return _decision(Outcome.INVALID, problem)
    if stored is None:
        return _decision(Outcome.NEW, "no stored row")
    if (incoming.exchange, incoming.symbol) != (stored.exchange, stored.symbol):
        return _decision(Outcome.INVALID, "identity_mismatch")
    if (incoming.base_asset, incoming.quote_asset) != (stored.base_asset, stored.quote_asset):
        return _decision(Outcome.INVALID, "base_quote_changed")  # assets never change: refuse
    changes = _diff(stored, incoming, SYMBOL_RULE_FIELDS)
    if not changes:
        return _decision(Outcome.UNCHANGED, "identical rules")
    if incoming.fetched_at < stored.fetched_at:
        return _decision(Outcome.STALE, "observed before the stored rules")
    if incoming.fetched_at == stored.fetched_at:
        return _decision(Outcome.AMBIGUOUS, "different rules observed at the same instant")
    return _decision(Outcome.CHANGED, "rules differ from a strictly older observation", changes)


def symbol_audit_payload(incoming: SymbolInfo, stored: SymbolInfo, decision: Decision) -> dict[str, Any]:
    """JSON-safe audit record for a CHANGED decision: canonical decimal strings, provenance, nothing else."""
    if decision.outcome is not Outcome.CHANGED:
        raise ValueError("only a CHANGED decision has an audit payload")
    return {
        "exchange": incoming.exchange.value, "symbol": incoming.symbol,
        "changed_fields": sorted(decision.changes),
        "old": {f: _plain(o) for f, (o, _) in sorted(decision.changes.items())},
        "new": {f: _plain(n) for f, (_, n) in sorted(decision.changes.items())},
        "source": incoming.source,
        "observed_at": incoming.fetched_at.isoformat(), "previous_observed_at": stored.fetched_at.isoformat(),
    }


def _plain(v: object) -> object:
    return format(v, "f") if isinstance(v, Decimal) else v


# --- tickers ---

def _ticker_problem(t: Ticker) -> str | None:
    if t.last_price <= 0:
        return "non_positive_last_price"
    if t.exchange_time_ms is None or t.exchange_time_ms <= 0:
        return "missing_exchange_time"  # without it nothing can be ordered or judged fresh
    if t.volume_24h < 0 or t.quote_volume_24h < 0:
        return "negative_volume"
    if (t.bid is None) != (t.ask is None):
        return "half_quote"
    if t.bid is not None and t.ask is not None:
        if t.bid <= 0 or t.ask <= 0:
            return "non_positive_bid_or_ask"
        if t.bid > t.ask:
            return "crossed_quote"
    return None


def classify_ticker(incoming: Ticker, stored: Ticker | None) -> Decision:
    if problem := _ticker_problem(incoming):
        return _decision(Outcome.INVALID, problem)
    if stored is None:
        return _decision(Outcome.NEW, "no stored row")
    if (incoming.exchange, incoming.symbol) != (stored.exchange, stored.symbol):
        return _decision(Outcome.INVALID, "identity_mismatch")
    changes = _diff(stored, incoming, TICKER_FIELDS)
    if not changes:
        return _decision(Outcome.UNCHANGED, "identical snapshot")
    # fetched_at is deliberately never consulted: only the exchange's own window end orders tickers.
    old_t, new_t = stored.exchange_time_ms, incoming.exchange_time_ms
    if old_t is None:
        return _decision(Outcome.CHANGED, "stored row has no exchange time", changes)
    if new_t is None or new_t < old_t:  # None cannot happen after _ticker_problem; refuse it as stale anyway
        if new_t is None:
            return _decision(Outcome.INVALID, "missing_exchange_time")
        return _decision(Outcome.STALE, "older exchange window than the stored ticker")
    if new_t == old_t:
        return _decision(Outcome.AMBIGUOUS, "same exchange window with different content")
    return _decision(Outcome.CHANGED, "newer exchange window", changes)
