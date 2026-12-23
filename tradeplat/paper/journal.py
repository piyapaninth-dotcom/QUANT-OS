"""Durable journal core (M5-G4-C-J1): units of evidence, a gapless hash chain and an in-memory single-writer store.

Pure: no database, clock, network or exchange import (evidence builders read plain attributes). One JournalUnit is the
all-or-nothing outcome of one operation; the store commits it as journal_seq n+1 or refuses it whole.

genesis_hash = sha256(["QUANT-JOURNAL-v1", identity])                          identity: see GenesisIdentity
content_hash = sha256([[stream, pos, ident, fingerprint], ...])                  the ordered evidence of one unit
entry_hash   = sha256(["QUANT-JOURNAL-v1", seq, unit_type, unit_key, prev_hash, content_hash])
evidence fingerprint = sha256(record), where a record is the canonical list built by journal_records.py.

Two fingerprint layers exist and must not be confused: the NATIVE fingerprint of an existing record (OrderEvent,
RiskEvent, BarGap ...) is carried unchanged inside the record; the JOURNAL evidence fingerprint is the SHA-256 of
the whole canonical record. A valid chain proves internal consistency, not authenticity against someone who
can rewrite the whole
chain (external anchoring was declined for the paper exchange, D-023).

Ordering is (journal_seq, pos), never a timestamp. A refused write goes to `conflict_log`, which is NOT part of the
chain (a refusal is not evidence of an economic event). Checkpoints are not part of this slice.
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from tradeplat.paper.journal_records import Evidence
from tradeplat.strategies.canonical import sha256_hex

JOURNAL_VERSION = "QUANT-JOURNAL-v1"
UNIT_TYPES = frozenset({"submission", "bar", "cancel", "manual_close", "halt", "valuation", "operator"})
CODES = frozenset({
    "SEQ_GAP", "PREV_HASH", "ENTRY_HASH", "DUPLICATE_UNIT_KEY", "DUPLICATE_EVIDENCE",
    "ORDINAL_VIOLATION", "UNKNOWN_UNIT_TYPE", "EVIDENCE_IDENTITY", "EMPTY_UNIT"})


class JournalError(ValueError):
    """Fixed-text refusal; offered values are never echoed."""


class StaleWriter(JournalError):
    pass


class JournalConflict(JournalError):
    pass


class AckLost(RuntimeError):
    """Test double of a lost acknowledgement: the unit WAS committed, the caller was not told."""


@dataclass(frozen=True)
class GenesisIdentity:
    """Everything exchange-level that can change a historical decision. A later change is a new journal unit."""
    risk_config_sha256: str
    policy_fingerprint: str
    initial_cash: Decimal
    mode: str
    participation: Decimal
    order_event_version: int = 1
    risk_event_version: int = 1
    replay_rule: str = "order-status-v1"
    schema: int = 2  # 2: the submission record carries the full risk decision (D-026); a schema-1 journal is refused
    symbol_rules: tuple[tuple[str, str, str], ...] = ()  # (symbol, tick, step); empty at creation, journaled later

    @property
    def hash(self) -> str:
        return sha256_hex([JOURNAL_VERSION, {
            "initial_cash": self.initial_cash, "mode": self.mode, "order_event_version": self.order_event_version,
            "participation": self.participation, "policy_fingerprint": self.policy_fingerprint,
            "replay_rule": self.replay_rule, "risk_config_sha256": self.risk_config_sha256,
            "risk_event_version": self.risk_event_version, "schema": self.schema,
            "symbol_rules": [list(r) for r in self.symbol_rules]}])


@dataclass(frozen=True)
class JournalUnit:
    unit_type: str
    unit_key: str
    evidence: tuple[Evidence, ...]

    @property
    def content_hash(self) -> str:
        return sha256_hex([[e.stream, i, e.ident, e.fingerprint] for i, e in enumerate(self.evidence)])


def entry_hash(seq: int, unit_type: str, unit_key: str, prev_hash: str, content_hash: str) -> str:
    return sha256_hex([JOURNAL_VERSION, seq, unit_type, unit_key, prev_hash, content_hash])


@dataclass(frozen=True)
class JournalEntry:
    seq: int
    prev_hash: str
    entry_hash: str
    writer_epoch: int
    unit: JournalUnit


@dataclass(frozen=True)
class CommitResult:
    seq: int
    entry_hash: str
    replayed: bool  # True = an identical unit was already committed; nothing was written


@dataclass(frozen=True)
class Conflict:
    code: str  # fixed code
    unit_type: str
    unit_key: str


def _ordinal_problems(entries: list[JournalEntry]) -> set[str]:
    """Per-order ordinals across ALL event types must run 0, 1, 2 ... in (seq, pos) order, and event ids must match."""
    nxt: dict[str, int] = {}
    bad: set[str] = set()
    for en in entries:
        for ev in en.unit.evidence:
            if ev.stream != "order_event":
                continue
            _, event_id, _, order_id, kind, ordinal, *_ = ev.record
            if ordinal != nxt.get(order_id, 0) or event_id != sha256_hex([order_id, kind, ordinal]):
                bad.add(order_id)
            nxt[order_id] = nxt.get(order_id, 0) + 1
    return bad


def verify_chain(genesis: str, entries: list[JournalEntry]) -> list[tuple[str, int]]:
    """Recompute everything from the stored evidence. Returns (code, seq) pairs; empty = verified. Never raises."""
    out: list[tuple[str, int]] = []
    prev, keys, ids = genesis, set(), set()
    for i, en in enumerate(entries):
        u = en.unit
        if en.seq != i + 1:
            out.append(("SEQ_GAP", en.seq))
        if en.prev_hash != prev:
            out.append(("PREV_HASH", en.seq))
        if u.unit_type not in UNIT_TYPES:
            out.append(("UNKNOWN_UNIT_TYPE", en.seq))
        if not u.evidence:
            out.append(("EMPTY_UNIT", en.seq))
        if (u.unit_type, u.unit_key) in keys:
            out.append(("DUPLICATE_UNIT_KEY", en.seq))
        keys.add((u.unit_type, u.unit_key))
        for ev in u.evidence:
            if ev.ident != ev.record_ident():
                out.append(("EVIDENCE_IDENTITY", en.seq))
            if (ev.stream, ev.ident) in ids:
                out.append(("DUPLICATE_EVIDENCE", en.seq))
            ids.add((ev.stream, ev.ident))
        if en.entry_hash != entry_hash(en.seq, u.unit_type, u.unit_key, en.prev_hash, u.content_hash):
            out.append(("ENTRY_HASH", en.seq))
        prev = en.entry_hash
    out.extend(("ORDINAL_VIOLATION", 0) for _ in _ordinal_problems(entries))
    return out


@dataclass
class InMemoryJournal:
    """The single-writer store. `commit` is all-or-nothing: every check happens before the first mutation."""
    genesis: str
    entries: list[JournalEntry] = field(default_factory=list)
    conflict_log: list[Conflict] = field(default_factory=list)  # outside the chain, by design
    epoch: int = 0
    failed_closed: bool = False  # a refusal that could not be recorded: no later write is accepted until recovery
    lose_next_ack: bool = False  # test hook: commit, then raise AckLost
    before_append: Callable[[], None] | None = None  # test hook: raise to prove nothing was written
    _by_key: dict[tuple[str, str], int] = field(default_factory=dict)
    _ids: set[tuple[str, str]] = field(default_factory=set)
    _ordinals: dict[str, int] = field(default_factory=dict)

    @property
    def head_hash(self) -> str:
        return self.entries[-1].entry_hash if self.entries else self.genesis

    def take_over(self, expected_epoch: int) -> int:
        """Become the writer: compare-and-set on the current epoch, so exactly one taker wins."""
        if expected_epoch != self.epoch:
            raise StaleWriter("the writer epoch moved")
        self.epoch += 1
        return self.epoch

    def _refuse(self, code: str, unit: JournalUnit, exc: type[JournalError], text: str) -> Any:
        try:
            self.conflict_log.append(Conflict(code, unit.unit_type, unit.unit_key))
        except BaseException:
            self.failed_closed = True  # an unrecorded refusal must never be followed by silent writes
            raise
        raise exc(text)

    def commit(self, unit: JournalUnit, writer_epoch: int) -> CommitResult:
        if self.failed_closed:
            raise JournalError("the journal failed closed: a refusal could not be recorded")
        if writer_epoch != self.epoch:
            self._refuse("STALE_WRITER", unit, StaleWriter, "writer epoch is stale")
        if unit.unit_type not in UNIT_TYPES or not unit.evidence:
            self._refuse("BAD_UNIT", unit, JournalConflict, "unit is not valid")
        known = self._by_key.get((unit.unit_type, unit.unit_key))
        if known is not None:
            old = self.entries[known - 1]
            if old.unit.content_hash == unit.content_hash:
                return CommitResult(old.seq, old.entry_hash, True)  # lost acknowledgement or plain retry
            self._refuse("UNIT_KEY_CONFLICT", unit, JournalConflict, "unit key already used with other content")
        new_ids, counts = set(), dict(self._ordinals)
        for ev in unit.evidence:
            if ev.ident != ev.record_ident():
                self._refuse("EVIDENCE_IDENTITY", unit, JournalConflict, "evidence identity does not match its record")
            if (ev.stream, ev.ident) in self._ids or (ev.stream, ev.ident) in new_ids:
                self._refuse("DUPLICATE_EVIDENCE", unit, JournalConflict, "evidence already recorded")
            new_ids.add((ev.stream, ev.ident))
            if ev.stream == "order_event":
                _, event_id, _, order_id, kind, ordinal, *_ = ev.record
                if ordinal != counts.get(order_id, 0) or event_id != sha256_hex([order_id, kind, ordinal]):
                    self._refuse("ORDINAL_VIOLATION", unit, JournalConflict, "order event ordinal is not the next")
                counts[order_id] = ordinal + 1
        seq = len(self.entries) + 1
        entry = JournalEntry(seq, self.head_hash, entry_hash(seq, unit.unit_type, unit.unit_key, self.head_hash,
                                                             unit.content_hash), writer_epoch, unit)
        if self.before_append is not None:
            self.before_append()  # may raise: nothing has been written yet
        self.entries.append(entry)
        self._by_key[(unit.unit_type, unit.unit_key)] = seq
        self._ids |= new_ids
        self._ordinals = counts
        if self.lose_next_ack:
            self.lose_next_ack = False
            raise AckLost
        return CommitResult(seq, entry.entry_hash, False)

    def verify(self) -> list[tuple[str, int]]:
        return verify_chain(self.genesis, self.entries)
