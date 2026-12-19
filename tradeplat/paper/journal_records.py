"""Canonical evidence records for the journal (M5-G4-C-J1). Pure: builders read plain attributes, import no exchange.

A record is a canonical list (repo encoder: Decimals as canonical text objects, UTC ISO times). `ident` is the record's
own identity (existing identities are kept: event_id, entry_id, fill_id, gap_id); `fingerprint` hashes the whole record.
"""
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from tradeplat.core.decimals import canonical_text
from tradeplat.strategies.canonical import sha256_hex

_SAFE_MESSAGE = re.compile(r"[A-Za-z0-9_:.\-]{1,80}")  # a fixed code or an exception class name, never raw text


def _t(t: datetime) -> str:
    return t.astimezone(UTC).isoformat()


def _d(x: Decimal) -> str:
    return canonical_text(x)


@dataclass(frozen=True)
class Evidence:
    stream: str
    ident: str
    record: tuple[Any, ...]

    @property
    def fingerprint(self) -> str:
        return sha256_hex(list(self.record))

    def record_ident(self) -> str:
        """The identity the record itself carries: record[1], except a reporting failure, which is its content hash."""
        return sha256_hex(list(self.record)) if self.stream == "reporting_failure" else str(self.record[1])


def order_event(e: Any) -> Evidence:
    rec = ("order_event", e.event_id, e.fingerprint, e.order_id, e.kind.value, e.ordinal, _t(e.at),
           [list(p) for p in e.data])
    return Evidence("order_event", e.event_id, rec)


def ledger_entry(e: Any) -> Evidence:
    rec = ("ledger_entry", e.entry_id, _t(e.at), e.memo, [[x.account, _d(x.debit), _d(x.credit)] for x in e.lines],
           [list(p) for p in e.meta])
    return Evidence("ledger_entry", e.entry_id, rec)


def fill(f: Any) -> Evidence:
    rec = ("fill", f.fill_id, f.order_id, f.symbol, str(f.side), _d(f.qty), _d(f.price), _d(f.fee), _t(f.at))
    return Evidence("fill", f.fill_id, rec)


def fill_budget(fill_id: str, budget: Decimal) -> Evidence:
    return Evidence("fill_budget", fill_id, ("fill_budget", fill_id, _d(budget)))


def risk_event(e: Any) -> Evidence:
    rec = ("risk_event", e.event_id, e.fingerprint, e.kind.value, e.trade_id, e.stage, e.bar_key, _t(e.at),
           sorted(e.violations), [list(p) for p in e.evidence])
    return Evidence("risk_event", e.event_id, rec)


def bar_gap(g: Any) -> Evidence:
    rec = ("bar_gap", g.gap_id, g.fingerprint, g.symbol, g.timeframe, g.revealed_by_bar_key,
           _t(g.first_missing_open), g.missing_intervals, g.aligned_to_stream)
    return Evidence("bar_gap", g.gap_id, rec)


def lifecycle(entry_order_id: str, symbol: str, submission_equity: Decimal, submission_budget: Decimal,
              risk_config_sha256: str, submitted_at: datetime) -> Evidence:
    return Evidence("lifecycle", entry_order_id, ("lifecycle", entry_order_id, symbol, _d(submission_equity),
                                                  _d(submission_budget), risk_config_sha256, _t(submitted_at)))


def reporting_failure(kind: str, subject_id: str, bar_key: str, message: str) -> Evidence:
    """Only the established sanitized contract is stored: a fixed code or an exception class name, never raw text."""
    if not _SAFE_MESSAGE.fullmatch(message):
        raise ValueError("reporting failure message is not a sanitized code")
    rec = ("reporting_failure", kind, subject_id, bar_key, message)
    return Evidence("reporting_failure", sha256_hex(list(rec)), rec)


def submission(trade_id: str, proposal_fingerprint: str, approved: bool, order_id: str | None, event_id: str | None,
               at: datetime, peak_before: Decimal | None, peak_after: Decimal | None, equity_used: Decimal | None,
               marks: tuple[tuple[str, Decimal], ...], risk_config_sha256: str, decision_json: str) -> Evidence:
    """The first and only outcome of a trade id: what was decided (the full risk decision, so a rebuilt exchange can
    answer a retry exactly), and the high-water-mark transition it committed."""
    def opt(x: Decimal | None) -> str | None:
        return None if x is None else _d(x)
    rec = ("submission", trade_id, proposal_fingerprint, approved, order_id, event_id, _t(at), opt(peak_before),
           opt(peak_after), opt(equity_used), [[s, _d(p)] for s, p in marks], risk_config_sha256, decision_json)
    return Evidence("submission", trade_id, rec)


def symbol_rule(ident: str, symbol: str, tick_size: Decimal, step_size: Decimal) -> Evidence:
    """One immutable, versioned rule record per accepted submission: a later submission never overwrites history."""
    return Evidence("symbol_rule", ident, ("symbol_rule", ident, symbol, _d(tick_size), _d(step_size)))


def bar(key: str, fingerprint: str, symbol: str, timeframe: str, opened: datetime, close: Decimal) -> Evidence:
    """The bar that was committed: identity, content fingerprint, stream position and the mark it published."""
    return Evidence("bar", key, ("bar", key, fingerprint, symbol, timeframe, _t(opened), _d(close)))


def action(key: str, kind: str, actor: str, at: datetime, subject: str) -> Evidence:
    """Who did what, and when: the provenance an order event alone cannot carry (a close that cancels nothing)."""
    return Evidence("action", key, ("action", key, kind, actor, _t(at), subject))


def valuation(key: str, at: datetime, peak_before: Decimal, peak_after: Decimal, equity: Decimal,
              marks: tuple[tuple[str, Decimal], ...]) -> Evidence:
    """An explicit high-water-mark transition, the only one apart from a committed submission."""
    return Evidence("valuation", key, ("valuation", key, _t(at), _d(peak_before), _d(peak_after), _d(equity),
                                       [[s, _d(p)] for s, p in marks]))


_REASON = re.compile(r"[A-Za-z0-9_:.,\- ]{1,200}")


def _operator(stream: str, key: str, actor: str, at: datetime, reason: str, bound_seq: int, state_fp: str,
              extra: Any) -> Evidence:
    if not actor or not _REASON.fullmatch(reason) or bound_seq < 1:
        raise ValueError("an operator action needs an actor, a plain reason and a verified journal sequence")
    return Evidence(stream, key, (stream, key, actor, _t(at), reason, bound_seq, state_fp, extra))


def operator_resume(key: str, actor: str, at: datetime, reason: str, bound_seq: int, state_fp: str,
                    halt_seq: int) -> Evidence:
    """Explicit permission to take new entries again, bound to the journal head it was given for and its halt."""
    return _operator("operator_resume", key, actor, at, reason, bound_seq, state_fp, halt_seq)


def integrity_clearance(key: str, actor: str, at: datetime, reason: str, bound_seq: int, state_fp: str,
                        examined: tuple[str, ...]) -> Evidence:
    """A separate act: the integrity failures (by identity) the operator examined and clears."""
    return _operator("integrity_clearance", key, actor, at, reason, bound_seq, state_fp, sorted(examined))
