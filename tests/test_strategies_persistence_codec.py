"""M4.9b: strict canonical Signal codec, versioned LifecyclePolicy and append-operation keys. Pure, no database."""
import dataclasses
import hashlib
import json
from decimal import Decimal

import pytest

from tests.test_analytics_mtf import H1
from tests.test_strategies_breakout import decide as breakout_decide
from tests.test_strategies_mean_reversion import RANGE_CLOSES
from tests.test_strategies_mean_reversion import decide as mean_reversion_decide
from tests.test_strategies_momentum import decide as momentum_decide
from tests.test_strategies_trend import decide as trend_decide
from tests.test_strategies_trend import zigzag
from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies import persistence_codec as codec
from tradeplat.strategies.contract import Evidence, EvidenceCategory, Signal, Stance
from tradeplat.strategies.errors import LifecycleError, PayloadError
from tradeplat.strategies.lifecycle import EventKind as K
from tradeplat.strategies.lifecycle import LifecyclePolicy, submit
from tradeplat.strategies.persistence_codec import (
    SCHEMA,
    operation_key,
    operation_key_of,
    payload_sha256,
    signal_from_canonical,
    signal_to_canonical,
    verify_payload,
)

STRATEGY_SIGNALS = {
    "trend": trend_decide(zigzag()), "mean_reversion": mean_reversion_decide(RANGE_CLOSES),
    "breakout": breakout_decide(10), "momentum": momentum_decide(),
}
H = H1.duration_ms
OPEN = 1_700_000_000_000 - 1_700_000_000_000 % H
HEX = "ab" * 32


def hand(**over) -> Signal:
    """A fully hand-built signal with awkward numbers: exact decimals, a float that is not exactly representable."""
    ev = Evidence(EvidenceCategory.MOMENTUM, "rsi", 0.1 + 0.2, H1, OPEN, OPEN + H, Stance.SUPPORTS, "rsi is 0.3 ish")
    flag = Evidence(EvidenceCategory.VOLUME, "flag", True, H1, OPEN, OPEN + H, Stance.NEUTRAL, "bool value")
    whole = Evidence(EvidenceCategory.STRUCTURE, "count", 3, H1, OPEN, OPEN + H, Stance.SUPPORTS, "int value")
    text = Evidence(EvidenceCategory.TREND, "label", "up é", H1, OPEN, OPEN + H, Stance.CONTRADICTS, "text")
    base = dict(
        strategy_id="hand", strategy_version="1", config_hash=HEX, exchange="binance", symbol="BTCUSDT", timeframe=H1,
        decision_candle_open_ms=OPEN, decision_time_ms=OPEN + H + 2000, entry_zone_low=Decimal("99.9999999999999999"),
        entry_zone_high=Decimal("100.5"), stop_loss=Decimal("95.123456789012345678"),
        take_profit_levels=(Decimal("110"), Decimal("120.000000000000000001")), risk_reward=Decimal("1.9"),
        confidence_score=0.1 + 0.2, market_regime=Regime.SIDEWAYS, indicator_evidence=(ev, flag, whole),
        structure_evidence=(), contradicting_evidence=(text,), invalidation_conditions=("close below the stop",),
        expires_at_ms=OPEN + 5 * H, source_fingerprints=(("1h", HEX),), data_timestamps=(("a", 1), ("b", 2)))
    return Signal.create(**{**base, **over})


def reload(payload: str, edit) -> str:
    """Re-encode after an edit, in canonical layout, so only the intended defect remains."""
    doc = json.loads(payload)
    edit(doc)
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


GOOD = signal_to_canonical(hand())


# ---------- round trips ----------

@pytest.mark.parametrize("name", list(STRATEGY_SIGNALS))
def test_round_trip_of_every_strategy_signal(name):
    sig = STRATEGY_SIGNALS[name]
    assert isinstance(sig, Signal)
    text = signal_to_canonical(sig)
    back = signal_from_canonical(text)
    assert back == sig and back.signal_id == sig.signal_id and back.content_fingerprint == sig.content_fingerprint
    assert signal_to_canonical(back) == text and signal_to_canonical(sig) == text  # stable, byte for byte
    assert payload_sha256(text) == payload_sha256(signal_to_canonical(back))
    assert verify_payload(text, sha256=payload_sha256(text), signal_id=sig.signal_id,
                          content_fingerprint=sig.content_fingerprint) == sig
    assert text.isascii() and text.startswith('{"schema":"signal-payload-v1","signal":{')


def test_decimal_float_and_value_types_are_preserved_exactly():
    sig = hand()
    back = signal_from_canonical(GOOD)
    assert back == sig
    assert back.entry_zone_low == Decimal("99.9999999999999999") and str(back.stop_loss) == "95.123456789012345678"
    assert back.take_profit_levels[1] == Decimal("120.000000000000000001")
    assert back.confidence_score == 0.1 + 0.2 and back.confidence_score != 0.3  # the exact binary value survives
    by = {e.name: e for e in back.indicator_evidence + back.structure_evidence + back.contradicting_evidence}
    assert by["rsi"].value == 0.1 + 0.2 and type(by["rsi"].value) is float
    assert by["flag"].value is True and type(by["count"].value) is int and by["label"].value == "up é"
    assert back.logical_key is None
    assert signal_from_canonical(signal_to_canonical(hand(logical_key="k:1"))).logical_key == "k:1"
    whole = hand(confidence_score=1)  # an int score stays an int, not 1.0
    assert type(signal_from_canonical(signal_to_canonical(whole)).confidence_score) is int
    assert signal_to_canonical(hand(confidence_score=1.0)) != signal_to_canonical(whole)


def test_golden_payload_hash_and_ids_are_stable():
    assert GOOD.startswith('{"schema":"signal-payload-v1","signal":{"confidence_score":{"f":"0.30000000000000004"},'
                           '"config_hash":"' + HEX + '"')
    assert payload_sha256(GOOD) == payload_sha256(signal_to_canonical(hand()))
    assert payload_sha256(GOOD) == "c8dd07196a6ddf6b802d9420df0bd127072d5858833c3795c3b884094897f121"


def test_encoder_refuses_a_non_signal_or_a_tampered_signal():
    with pytest.raises(PayloadError):
        signal_to_canonical("nope")  # type: ignore[arg-type]
    forged = hand()
    object.__setattr__(forged, "stop_loss", Decimal("1"))
    with pytest.raises(PayloadError):
        signal_to_canonical(forged)


# ---------- refusals ----------

def test_malformed_text_and_envelope():
    for bad in ("", "{", "[]", "null", "1", '"x"', "{}", '{"schema":"signal-payload-v1"}', GOOD + " ", " " + GOOD,
                GOOD.replace(":", ": ", 1), "﻿" + GOOD):
        with pytest.raises(PayloadError):
            signal_from_canonical(bad)
    with pytest.raises(PayloadError):
        signal_from_canonical(b"{}")  # type: ignore[arg-type]
    with pytest.raises(PayloadError):
        signal_from_canonical("[" * 100_000)  # nesting must not crash the reader
    with pytest.raises(PayloadError):
        signal_from_canonical(GOOD + " " * codec.MAX_PAYLOAD_BYTES)
    with pytest.raises(PayloadError):
        signal_from_canonical(GOOD.replace("up \\u00e9", "up é"))  # raw non-ASCII text


def test_unknown_schema_versions_fail_closed():
    for version in ("signal-payload-v2", "signal-payload-v0", "", "SIGNAL-PAYLOAD-V1"):
        with pytest.raises(PayloadError, match="unsupported payload schema"):
            signal_from_canonical(reload(GOOD, lambda d, v=version: d.__setitem__("schema", v)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d.__setitem__("schema", 1)))
    assert SCHEMA == "signal-payload-v1"


def test_duplicate_keys_extra_and_missing_fields():
    dup = GOOD.replace('"schema":"signal-payload-v1"', '"schema":"signal-payload-v1","schema":"signal-payload-v1"')
    with pytest.raises(PayloadError, match="duplicate"):
        signal_from_canonical(dup)
    inner = GOOD.replace('"direction":"LONG"', '"direction":"LONG","direction":"LONG"')
    with pytest.raises(PayloadError, match="duplicate"):
        signal_from_canonical(inner)
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d.__setitem__("extra", 1)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("extra", 1)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"]["indicator_evidence"][0].__setitem__("extra", 1)))
    for field in codec._SIGNAL_FIELDS:
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, lambda d, f=field: d["signal"].pop(f)))
    for field in codec._EVIDENCE_FIELDS:
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, lambda d, f=field: d["signal"]["indicator_evidence"][0].pop(f)))


def test_unknown_enum_values():
    edits = [
        lambda d: d["signal"].__setitem__("timeframe", "2h"), lambda d: d["signal"].__setitem__("timeframe", "H1"),
        lambda d: d["signal"].__setitem__("market_regime", "SIDEWAYS2"),
        lambda d: d["signal"].__setitem__("direction", "SIDEWAYS"),
        lambda d: d["signal"].__setitem__("direction", "SHORT"),  # a real enum value, still not a valid v1 signal
        lambda d: d["signal"]["indicator_evidence"][0].__setitem__("category", "magic"),
        lambda d: d["signal"]["indicator_evidence"][0].__setitem__("stance", "maybe"),
        lambda d: d["signal"]["indicator_evidence"][0].__setitem__("source_timeframe", "3m"),
        lambda d: d["signal"].__setitem__("timeframe", 5),
    ]
    for edit in edits:
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, edit))


def test_decimal_and_float_wrappers():
    def set_price(value):
        return lambda d: d["signal"].__setitem__("stop_loss", value)

    for bad in ({"d": "95.10"}, {"d": "abc"}, {"d": 95}, "95.1", 95.1, {"d": "NaN"}, {"d": "Infinity"}, {"d": ""},
                {"d": "1e2"}, {"d": "095"}, {"d": "95.1", "x": 1}, {"x": "95.1"}, None, True, [], {"f": "95.1"}):
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, set_price(bad)))
    score = lambda value: (lambda d: d["signal"].__setitem__("confidence_score", value))  # noqa: E731
    for bad in ({"f": "0.50"}, {"f": "nan"}, {"f": "inf"}, {"f": "-inf"}, {"f": "x"}, {"f": 0.5}, {"f": ""},
                {"d": "0.5"}, 0.5, "0.5", True, {"f": "0.5", "g": 1}, {"f": "1.5"}, {"f": "-0.1"}, {"f": "1e-05"}):
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, score(bad)))
    with pytest.raises(PayloadError):
        signal_from_canonical(GOOD.replace('"confidence_score":{"f":"0.30000000000000004"}', '"confidence_score":0.5'))
    for token in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(PayloadError):
            signal_from_canonical(GOOD.replace('"confidence_score":{"f":"0.30000000000000004"}',
                                               f'"confidence_score":{token}'))
    with pytest.raises(PayloadError, match="raw JSON number"):
        signal_from_canonical(GOOD.replace('"confidence_score":{"f":"0.30000000000000004"}', '"confidence_score":0.5'))
    with pytest.raises(PayloadError, match="not allowed"):
        signal_from_canonical(GOOD.replace('"confidence_score":{"f":"0.30000000000000004"}',
                                           '"confidence_score":NaN'))
    with pytest.raises(PayloadError):  # a raw JSON float where an integer is required
        signal_from_canonical(GOOD.replace(f'"expires_at_ms":{OPEN + 5 * H}', f'"expires_at_ms":{OPEN + 5 * H}.0'))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"]["indicator_evidence"][0].__setitem__(
            "value", {"f": "nan"})))


def test_bool_int_substitution_and_range():
    for field in ("decision_candle_open_ms", "decision_time_ms", "created_at_ms", "expires_at_ms"):
        for bad in (True, False, "5", 1.5, None, 2**63, -1):
            with pytest.raises(PayloadError):
                signal_from_canonical(reload(GOOD, lambda d, f=field, b=bad: d["signal"].__setitem__(f, b)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"]["indicator_evidence"][0].__setitem__(
            "source_candle_open_ms", True)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("confidence_score", True)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"]["indicator_evidence"][2].__setitem__("value", 2**63)))
    with pytest.raises(PayloadError):  # a pair holding a bool instead of an int
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("data_timestamps", [["a", True]])))
    for bad in ([["a"]], [["a", 1, 2]], [1], "x", [["a", 1], "b"]):
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, lambda d, b=bad: d["signal"].__setitem__("data_timestamps", b)))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("take_profit_levels", {"d": "110"})))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("invalidation_conditions", [1])))


def test_forged_ids_fingerprints_and_content():
    other = HEX[::-1].replace("b", "c")
    for field in ("signal_id", "content_fingerprint", "config_hash"):
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, lambda d, f=field: d["signal"].__setitem__(f, other)))
    for bad in ("XYZ", "AB" * 32, "ab" * 31, 5):  # not 64 lowercase hex
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, lambda d, b=bad: d["signal"].__setitem__("signal_id", b)))
    with pytest.raises(PayloadError):  # content changed, fingerprint kept
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("stop_loss", {"d": "95"})))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("symbol", "ETHUSDT")))  # id mismatch
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("logical_key", "forged")))


def test_invalid_evidence_timestamps_and_levels():
    with pytest.raises(PayloadError):  # evidence available before its candle closed
        signal_from_canonical(reload(GOOD, lambda d: d["signal"]["indicator_evidence"][0].__setitem__(
            "available_at_ms", OPEN)))
    with pytest.raises(PayloadError):  # evidence newer than the decision
        signal_from_canonical(reload(GOOD, lambda d: d["signal"]["indicator_evidence"][0].__setitem__(
            "available_at_ms", OPEN + 9 * H)))
    with pytest.raises(PayloadError):  # stop above entry
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("stop_loss", {"d": "200"})))
    with pytest.raises(PayloadError):
        signal_from_canonical(reload(GOOD, lambda d: d["signal"].__setitem__("indicator_evidence", [])))  # no support


def test_non_canonical_but_valid_json_is_refused():
    doc = json.loads(GOOD)
    spaced = json.dumps(doc, sort_keys=True)  # default separators add spaces
    unsorted = json.dumps(doc, separators=(",", ":"))
    for text in (spaced, unsorted, json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)):
        if text == GOOD:
            continue
        with pytest.raises(PayloadError):
            signal_from_canonical(text)
    assert json.dumps(doc, sort_keys=True, separators=(",", ":")) == GOOD  # the canonical form itself is accepted
    with pytest.raises(PayloadError, match="canonical"):  # same number, other spelling
        signal_from_canonical(GOOD.replace('{"d":"110"}', '{"d":"110.0"}'))


def test_verify_payload_checks_every_stored_column():
    sig = hand()
    sha, sid, fp = payload_sha256(GOOD), sig.signal_id, sig.content_fingerprint
    assert verify_payload(GOOD, sha256=sha, signal_id=sid, content_fingerprint=fp) == sig
    for kw in (dict(sha256=HEX), dict(signal_id=HEX), dict(content_fingerprint=HEX), dict(sha256="zz"),
               dict(signal_id=None), dict(content_fingerprint="A" * 64)):
        args = dict(sha256=sha, signal_id=sid, content_fingerprint=fp) | kw
        with pytest.raises(PayloadError):
            verify_payload(GOOD, **args)
    with pytest.raises(PayloadError):  # a different but valid payload under the old hash
        verify_payload(signal_to_canonical(hand(confidence_score=0.5)), sha256=sha, signal_id=sid,
                       content_fingerprint=fp)
    with pytest.raises(PayloadError):
        payload_sha256(5)  # type: ignore[arg-type]
    with pytest.raises(PayloadError):
        payload_sha256("é")


# ---------- policy ----------

def test_policy_hash_stability_sensitivity_and_validation():
    p = LifecyclePolicy()
    assert (p.cooldown_bars, p.max_active, p.version) == (0, 1, 1)
    assert p.canonical_text == '{"cooldown_bars":0,"kind":"lifecycle-policy-v1","max_active":1,"version":1}'
    assert p.policy_hash == LifecyclePolicy().policy_hash == LifecyclePolicy(0, 1, 1).policy_hash
    assert p.policy_hash == "60742df858a855eadd5bf23aaf3c69bfc8e3243fc4ca3f58ab4f95ea5aaf9cdb"  # a regression pin
    assert hashlib.sha256(p.canonical_text.encode("ascii")).hexdigest() == p.policy_hash  # and an independent check
    hashes = {p.policy_hash, LifecyclePolicy(cooldown_bars=1).policy_hash, LifecyclePolicy(max_active=2).policy_hash,
              LifecyclePolicy(version=2).policy_hash}
    assert len(hashes) == 4
    for bad in (dict(version=0), dict(version=-1), dict(version=True), dict(version=1.5), dict(version="1"),
                dict(cooldown_bars=-1), dict(cooldown_bars=True), dict(cooldown_bars=1.0), dict(max_active=0),
                dict(max_active=False), dict(max_active="1")):
        with pytest.raises(LifecycleError):
            LifecyclePolicy(**bad)
    with pytest.raises(TypeError):
        LifecyclePolicy(unsupported=1)  # type: ignore[call-arg]
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.version = 2  # type: ignore[misc]


def test_policy_round_trip_and_refusals():
    for p in (LifecyclePolicy(), LifecyclePolicy(5, 3, 7)):
        assert LifecyclePolicy.from_canonical(p.canonical_text) == p
    good = LifecyclePolicy().canonical_text
    bad = [good.replace(":", ": ", 1), good.replace('"version":1', '"version":1,"version":1'),
           good.replace("}", ',"extra":1}'), good.replace('"max_active":1,', ""), good.replace("v1", "v2"),
           good.replace('"version":1', '"version":1.0'), good.replace('"version":1', '"version":true'),
           good.replace('"max_active":1', '"max_active":0'), good.replace('"cooldown_bars":0', '"cooldown_bars":-1'),
           "[]", "nope", '{"kind":"lifecycle-policy-v1","version":1,"cooldown_bars":0,"max_active":1}']
    for text in bad:
        with pytest.raises(LifecycleError):
            LifecyclePolicy.from_canonical(text)


def test_policy_version_does_not_change_decisions():
    sig = STRATEGY_SIGNALS["momentum"]
    assert isinstance(sig, Signal)
    for policy in (LifecyclePolicy(), LifecyclePolicy(version=9)):
        assert submit((), sig, sig.decision_time_ms, policy).kind is K.ACCEPTED


# ---------- operation keys ----------

GROUP = ("momentum", "binance", "BTCUSDT", H1)


def key(**over):
    args = dict(kind=K.ACCEPTED, group=GROUP, signal_id=HEX, event_time_ms=5, content_fingerprint=HEX[::-1])
    args.update(over)
    return operation_key(args.pop("kind"), args.pop("group"), args.pop("signal_id"), args.pop("event_time_ms"), **args)


def test_operation_key_is_deterministic_and_separates_operations():
    base = key()
    assert base == key() and len(base) == 64
    assert base == "bd58b3d17bebc32d10765a13dbb4521871bf58ee89114d6be44abd152847d919"  # a regression pin
    variants = [key(kind=K.REVISED), key(kind=K.SUPPRESSED_DUPLICATE), key(kind=K.SUPPRESSED_COOLDOWN),
                key(group=("other", "binance", "BTCUSDT", H1)), key(group=("momentum", "bybit", "BTCUSDT", H1)),
                key(group=("momentum", "binance", "ETHUSDT", H1)),
                key(group=("momentum", "binance", "BTCUSDT", Timeframe.H4)),
                key(signal_id=HEX[::-1]), key(content_fingerprint=HEX), key(event_time_ms=6),
                key(operation_id="attempt-2")]
    assert len({base, *variants}) == len(variants) + 1
    assert key(kind=K.EXPIRED, content_fingerprint=None) != key(kind=K.SUPPRESSED_DUPLICATE, content_fingerprint=None)
    inv = key(kind=K.INVALIDATED, content_fingerprint=None, evidence_available_at_ms=4)
    assert inv == key(kind=K.INVALIDATED, content_fingerprint=None, evidence_available_at_ms=4)
    assert inv != key(kind=K.INVALIDATED, content_fingerprint=None, evidence_available_at_ms=3)
    assert key(operation_id="a") == key(operation_id="a") != key(operation_id="b")


def test_operation_key_is_not_the_signal_id_and_ignores_sequence():
    sig = STRATEGY_SIGNALS["momentum"]
    assert isinstance(sig, Signal)
    first = submit((), sig, sig.decision_time_ms)
    again = submit((first,), sig, sig.decision_time_ms + 1)  # a duplicate of the same signal, later
    assert operation_key_of(first) != sig.signal_id and operation_key_of(first) != operation_key_of(again)
    assert operation_key_of(first) == operation_key_of(submit((), sig, sig.decision_time_ms))  # a retry: same key
    moved = dataclasses.replace(first, sequence=17)  # the sequence is allocated by the database: not part of the key
    assert operation_key_of(moved) == operation_key_of(first)
    assert operation_key_of(first, "retry-1") != operation_key_of(first)
    assert operation_key_of(first) == operation_key(first.kind, first.group, first.signal_id, first.event_time_ms,
                                                   content_fingerprint=first.content_fingerprint)


def test_operation_key_refuses_bad_inputs():
    bad = [dict(kind="accepted"), dict(group=("a", "b", "c")), dict(group=("a", "b", "c", "1h")),
           dict(group=("", "b", "c", H1)), dict(signal_id="x"), dict(signal_id=None), dict(content_fingerprint="x"),
           dict(content_fingerprint=None), dict(kind=K.REVISED, content_fingerprint=None),
           dict(event_time_ms=-1), dict(event_time_ms=True), dict(event_time_ms=2**63), dict(event_time_ms=1.5),
           dict(evidence_available_at_ms=3), dict(kind=K.INVALIDATED, content_fingerprint=None),
           dict(kind=K.INVALIDATED, content_fingerprint=None, evidence_available_at_ms=-1),
           dict(operation_id="a b"), dict(operation_id="x" * 129), dict(operation_id=5), dict(operation_id="é")]
    for over in bad:
        with pytest.raises(PayloadError):
            key(**over)
    assert key(operation_id="x" * 128)


# ---------- purity ----------

def test_codec_is_pure():
    src = open(codec.__file__, encoding="utf-8").read().split('"""', 2)[2]  # the code, not its docstring
    for banned in ("eval(", "exec(", "pickle", "importlib", "__import__", "import time", "datetime", "import random",
                   "sqlalchemy", "requests", "httpx", "socket", "os.environ", "open("):
        assert banned not in src, banned


def test_scalar_readers_are_strict_on_their_own():
    for bad in (True, False, 1.0, "1", None, 2**63, -(2**63) - 1):
        with pytest.raises(PayloadError):
            codec._int(bad, "x")
    assert codec._int(-(2**63), "x") == -(2**63) and codec._int(2**63 - 1, "x") == 2**63 - 1
    for bad in ({"d": "1.0"}, {"d": "01"}, {"d": "+1"}, {"d": "1E+2"}, {"d": "-0"}, {"d": "NaN"}, {"d": " 1"}):
        with pytest.raises(PayloadError, match="canonical|decimal"):
            codec._decimal(bad, "x")
    assert codec._decimal({"d": "1.5"}, "x") == Decimal("1.5")
    for bad in ({"f": "1e-5"}, {"f": "0.10"}, {"f": ".5"}, {"f": "+1.0"}, {"f": "1"}, {"f": "nan"}):
        with pytest.raises(PayloadError):
            codec._float(bad, "x")
    assert codec._float({"f": "1e-05"}, "x") == 0.00001
    assert codec._float({"f": "0.1"}, "x") == 0.1


def test_decoder_refuses_a_payload_whose_risk_reward_contradicts_its_levels():
    for rr in ("99", "0.0001"):
        with pytest.raises(PayloadError):
            signal_from_canonical(reload(GOOD, lambda d, rr=rr: d["signal"].__setitem__("risk_reward", {"d": rr})))
