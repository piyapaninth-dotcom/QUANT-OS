"""Strict, pure, database-free foundations for storing signals (M4.9b).

PAYLOAD. A signal is stored as the exact canonical JSON text `{"schema":"signal-payload-v1","signal":{...}}` produced
by `canonical.canonical_json` (sorted keys, no spaces, ASCII, Decimals as {"d": text}, floats as {"f": repr}). The text,
its SHA-256 and the signal's own signal_id / content_fingerprint are verified again on every read.

`signal_from_canonical` is deliberately strict. It accepts only that format and: rejects duplicate object keys, raw JSON
floats, NaN / Infinity, missing or extra fields, unknown enum values, wrong wrappers, bool where an int is required (and
the reverse), integers beyond the signed 64-bit range, non-ASCII text and payloads over MAX_PAYLOAD_BYTES; rebuilds the
immutable Signal and Evidence records (which re-run every Signal validation and recompute signal_id and
content_fingerprint); and finally re-encodes the rebuilt object and requires it to equal the input byte for byte, so a
payload that parses but is not canonical (key order, spacing, "1.0" for "1") is refused. Unknown schema versions fail
closed. It uses no eval, pickle, dynamic import, clock, randomness or database.

OPERATION KEY. `operation_key` identifies one intended lifecycle append so an uncertain commit can be reconciled by a
read instead of a second write. It is independent of any database sequence, and the same intended operation always gets
the same key. See its docstring for what it includes.
"""
import hashlib
import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from tradeplat.core.decimals import canonical_text
from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.canonical import canonical_json, sha256_hex
from tradeplat.strategies.contract import HEX64, Direction, Evidence, EvidenceCategory, Signal, Stance
from tradeplat.strategies.errors import InvalidSignal, PayloadError
from tradeplat.strategies.lifecycle import EventKind, Group, LifecycleEvent

SCHEMA = "signal-payload-v1"
MAX_PAYLOAD_BYTES = 1_048_576
_INT_LIMIT = 2**63
_OPERATION_ID = re.compile(r"^[A-Za-z0-9._:-]{0,128}$")

_SIGNAL_FIELDS = tuple(Signal.__dataclass_fields__)
_EVIDENCE_FIELDS = tuple(Evidence.__dataclass_fields__)


# ---------- encoding ----------

def signal_to_canonical(signal: Signal) -> str:
    """The canonical payload text. The signal is re-validated first, so an invalid or tampered one is never encoded."""
    if not isinstance(signal, Signal):
        raise PayloadError("only a Signal can be encoded")
    try:
        signal.__post_init__()
        return canonical_json({"schema": SCHEMA, "signal": signal})
    except (InvalidSignal, ValueError, TypeError) as exc:
        raise PayloadError(f"signal cannot be encoded: {exc}") from exc


def payload_sha256(payload: str) -> str:
    if not isinstance(payload, str) or not payload.isascii():
        raise PayloadError("a payload is ASCII text")
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


# ---------- strict decoding ----------

def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise PayloadError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _reject(token: str) -> Any:
    raise PayloadError(f"{token} is not allowed in a payload")


def _raw_float(token: str) -> Any:
    raise PayloadError(f"raw JSON number {token}: floats must use the {{\"f\": text}} wrapper")


def _obj(value: Any, fields: tuple[str, ...], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(fields):
        raise PayloadError(f"{name} must be an object with exactly the fields {sorted(fields)}")
    return value


def _list(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise PayloadError(f"{name} must be a list")
    return value


def _str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise PayloadError(f"{name} must be a string")
    return value


def _int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not -_INT_LIMIT <= value < _INT_LIMIT:
        raise PayloadError(f"{name} must be a 64-bit integer (a bool is not one)")
    return value


def _float(value: Any, name: str) -> float:
    wrapper = _obj(value, ("f",), name)
    text = _str(wrapper["f"], name)
    try:
        number = float(text)
    except ValueError as exc:
        raise PayloadError(f"{name} is not a float") from exc
    if not math.isfinite(number) or repr(number) != text:
        raise PayloadError(f"{name} must be a finite float in its shortest round-trip text")
    return number


def _decimal(value: Any, name: str) -> Decimal:
    wrapper = _obj(value, ("d",), name)
    text = _str(wrapper["d"], name)
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise PayloadError(f"{name} is not a decimal") from exc
    if not number.is_finite() or canonical_text(number) != text:
        raise PayloadError(f"{name} must be a finite decimal in canonical text")
    return number


def _enum[E](cls: type[E], value: Any, name: str) -> E:
    try:
        return cls(_str(value, name))  # type: ignore[call-arg]
    except ValueError as exc:
        raise PayloadError(f"{name} has the unknown value {value!r}") from exc


def _evidence_value(value: Any, name: str) -> float | int | str | bool | None:
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, dict):
        return _float(value, name)
    return _int(value, name)


def _evidence(raw: Any) -> Evidence:
    o = _obj(raw, _EVIDENCE_FIELDS, "evidence")
    return Evidence(
        _enum(EvidenceCategory, o["category"], "evidence category"), _str(o["name"], "evidence name"),
        _evidence_value(o["value"], "evidence value"), _enum(Timeframe, o["source_timeframe"], "evidence timeframe"),
        _int(o["source_candle_open_ms"], "evidence source_candle_open_ms"),
        _int(o["available_at_ms"], "evidence available_at_ms"), _enum(Stance, o["stance"], "evidence stance"),
        _str(o["explanation"], "evidence explanation"))


def _pairs(raw: Any, name: str, kind: str) -> tuple[tuple[str, Any], ...]:
    out = []
    for item in _list(raw, name):
        pair = _list(item, name)
        if len(pair) != 2:
            raise PayloadError(f"{name} entries must be [name, value] pairs")
        out.append((_str(pair[0], name), _str(pair[1], name) if kind == "str" else _int(pair[1], name)))
    return tuple(out)


def _signal(raw: Any) -> Signal:
    o = _obj(raw, _SIGNAL_FIELDS, "signal")
    score = o["confidence_score"]
    key = o["logical_key"]
    return Signal(
        signal_id=_str(o["signal_id"], "signal_id"), strategy_id=_str(o["strategy_id"], "strategy_id"),
        strategy_version=_str(o["strategy_version"], "strategy_version"),
        config_hash=_str(o["config_hash"], "config_hash"), exchange=_str(o["exchange"], "exchange"),
        symbol=_str(o["symbol"], "symbol"), timeframe=_enum(Timeframe, o["timeframe"], "timeframe"),
        direction=_enum(Direction, o["direction"], "direction"),
        decision_candle_open_ms=_int(o["decision_candle_open_ms"], "decision_candle_open_ms"),
        decision_time_ms=_int(o["decision_time_ms"], "decision_time_ms"),
        created_at_ms=_int(o["created_at_ms"], "created_at_ms"),
        entry_zone_low=_decimal(o["entry_zone_low"], "entry_zone_low"),
        entry_zone_high=_decimal(o["entry_zone_high"], "entry_zone_high"),
        stop_loss=_decimal(o["stop_loss"], "stop_loss"),
        take_profit_levels=tuple(_decimal(t, "take_profit level") for t in _list(o["take_profit_levels"], "targets")),
        risk_reward=_decimal(o["risk_reward"], "risk_reward"),
        confidence_score=_float(score, "confidence_score") if isinstance(score, dict) else _int(score, "score"),
        market_regime=_enum(Regime, o["market_regime"], "market_regime"),
        indicator_evidence=tuple(_evidence(e) for e in _list(o["indicator_evidence"], "indicator_evidence")),
        structure_evidence=tuple(_evidence(e) for e in _list(o["structure_evidence"], "structure_evidence")),
        contradicting_evidence=tuple(_evidence(e) for e in _list(o["contradicting_evidence"], "contradicting")),
        invalidation_conditions=tuple(_str(c, "invalidation condition")
                                      for c in _list(o["invalidation_conditions"], "invalidation_conditions")),
        expires_at_ms=_int(o["expires_at_ms"], "expires_at_ms"),
        source_fingerprints=_pairs(o["source_fingerprints"], "source_fingerprints", "str"),
        data_timestamps=_pairs(o["data_timestamps"], "data_timestamps", "int"),
        content_fingerprint=_str(o["content_fingerprint"], "content_fingerprint"),
        logical_key=None if key is None else _str(key, "logical_key"))


def signal_from_canonical(payload: str) -> Signal:
    """Rebuild a Signal from its canonical payload, or raise PayloadError. See the module notes for what is refused."""
    if not isinstance(payload, str):
        raise PayloadError("a payload is text")
    if not payload.isascii() or len(payload) > MAX_PAYLOAD_BYTES:
        raise PayloadError("the payload must be ASCII and at most 1 MiB")
    try:
        document = json.loads(payload, object_pairs_hook=_no_duplicates, parse_constant=_reject,
                              parse_float=_raw_float)
    except json.JSONDecodeError as exc:
        raise PayloadError(f"the payload is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        raise PayloadError("the payload is nested too deeply") from exc
    top = _obj(document, ("schema", "signal"), "payload")
    if top["schema"] != SCHEMA:
        raise PayloadError(f"unsupported payload schema {top['schema']!r}: refusing to guess")
    try:
        signal = _signal(top["signal"])
    except InvalidSignal as exc:
        raise PayloadError(f"the payload is not a valid signal: {exc}") from exc
    if signal_to_canonical(signal) != payload:
        raise PayloadError("the payload parses but is not in canonical form")
    return signal


def verify_payload(payload: str, *, sha256: str, signal_id: str, content_fingerprint: str) -> Signal:
    """Everything a reader must check against its stored columns; returns the verified Signal."""
    for name, value in (("sha256", sha256), ("signal_id", signal_id), ("content_fingerprint", content_fingerprint)):
        if not isinstance(value, str) or not HEX64.match(value):
            raise PayloadError(f"expected {name} must be 64 lowercase hex characters")
    if payload_sha256(payload) != sha256:
        raise PayloadError("the payload does not match its stored SHA-256")
    signal = signal_from_canonical(payload)
    if signal.signal_id != signal_id or signal.content_fingerprint != content_fingerprint:
        raise PayloadError("the payload does not match the stored signal_id / content_fingerprint")
    return signal


# ---------- append-operation identity ----------

def operation_key(kind: EventKind, group: Group, signal_id: str, event_time_ms: int, *,
                  content_fingerprint: str | None = None, evidence_available_at_ms: int | None = None,
                  operation_id: str = "") -> str:
    """A deterministic idempotency key (SHA-256) for ONE intended lifecycle append.

    It covers the event kind, the stream (strategy, exchange, symbol, timeframe), the signal_id, the content
    fingerprint (ACCEPTED, REVISED and the suppressions carry one), the explicit event time, the evidence time of an
    INVALIDATED event and a caller-chosen `operation_id`. A retry of the same operation reproduces it; a different
    kind, signal, content, time or operation_id gives a different key. signal_id alone is NOT the key: one signal has
    many operations. No sequence number, clock or randomness is used, so it can be computed before the database is
    touched and checked after an uncertain commit. `operation_id` separates two deliberate attempts that would
    otherwise be identical (for example two re-submissions at the same trusted time)."""
    if not isinstance(kind, EventKind):
        raise PayloadError("kind must be an EventKind")
    if not (isinstance(group, tuple) and len(group) == 4 and all(isinstance(g, str) and g for g in group[:3])
            and isinstance(group[3], Timeframe)):
        raise PayloadError("group must be (strategy_id, exchange, symbol, Timeframe)")
    for name, value in (("signal_id", signal_id), ("content_fingerprint", content_fingerprint)):
        if value is not None and (not isinstance(value, str) or not HEX64.match(value)):
            raise PayloadError(f"{name} must be 64 lowercase hex characters")
    if not isinstance(signal_id, str):
        raise PayloadError("signal_id is required")
    needs_content = kind in (EventKind.ACCEPTED, EventKind.REVISED)
    if needs_content and content_fingerprint is None:
        raise PayloadError(f"{kind.value} needs a content fingerprint")
    if (kind is EventKind.INVALIDATED) != (evidence_available_at_ms is not None):
        raise PayloadError("exactly INVALIDATED carries evidence_available_at_ms")
    for name, number in (("event_time_ms", event_time_ms), ("evidence_available_at_ms", evidence_available_at_ms)):
        if number is not None and (isinstance(number, bool) or not isinstance(number, int)
                                   or not 0 <= number < _INT_LIMIT):
            raise PayloadError(f"{name} must be a non-negative 64-bit integer")
    if not isinstance(operation_id, str) or not _OPERATION_ID.match(operation_id):
        raise PayloadError("operation_id must be at most 128 characters of letters, digits and . _ : -")
    return sha256_hex({"kind": "lifecycle-operation-v1", "event_kind": kind.value, "strategy_id": group[0],
                       "exchange": group[1], "symbol": group[2], "timeframe": group[3],
                       "signal_id": signal_id, "content_fingerprint": content_fingerprint,
                       "event_time_ms": event_time_ms, "evidence_available_at_ms": evidence_available_at_ms,
                       "operation_id": operation_id})


def operation_key_of(event: LifecycleEvent, operation_id: str = "") -> str:
    """The key of an already built event (its fingerprint, time and group are the event's own)."""
    return operation_key(event.kind, event.group, event.signal_id, event.event_time_ms,
                         content_fingerprint=event.content_fingerprint,
                         evidence_available_at_ms=event.evidence_available_at_ms, operation_id=operation_id)
