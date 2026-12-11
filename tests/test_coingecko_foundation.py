"""M2-C6a: the pure CoinGecko-style metadata foundation. Every payload is SYNTHETIC; nothing here uses the network."""
import ast
import dataclasses
import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from tradeplat.market_data.providers.coingecko import mapping, parsing
from tradeplat.market_data.providers.coingecko.mapping import ASSET_MAP, CoinRef, build_mapping, coin_for
from tradeplat.market_data.providers.coingecko.models import AssetMetadata
from tradeplat.market_data.providers.coingecko.parsing import (
    FUTURE_TOLERANCE,
    MAX_PAYLOAD_BYTES,
    MetadataCode,
    MetadataError,
    QualityCode,
    parse_asset_metadata,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "coingecko_synthetic" / "markets_btc_eth.synthetic.json"
PACKAGE = ROOT / "tradeplat" / "market_data" / "providers" / "coingecko"
NOW = datetime(2026, 12, 1, 10, 5, tzinfo=UTC)

BTC = {"id": '"bitcoin"', "symbol": '"btc"', "market_cap": "843210987654", "market_cap_rank": "1",
       "circulating_supply": "19512345.0", "total_supply": "21000000.0", "max_supply": "21000000",
       "last_updated": '"2026-12-01T10:00:00.123Z"'}
ETH = {"id": '"ethereum"', "symbol": '"eth"', "market_cap": "277654321098.5", "market_cap_rank": "2",
       "circulating_supply": "120123456.789012345678", "total_supply": "120123456.789012345678",
       "max_supply": "null", "last_updated": '"2026-12-01T10:00:05+00:00"'}


def row(base, **over):
    """A JSON object as raw text from JSON-literal strings; a value of None removes the key."""
    fields = {**base, **over}
    return "{" + ",".join(f'"{k}": {v}' for k, v in fields.items() if v is not None) + "}"


def reply(*rows):
    return "[" + ",".join(rows) + "]"


def parse(payload, assets=("BTC", "ETH"), **kw):
    return parse_asset_metadata(payload, list(assets), kw.pop("observed_at", NOW), **kw)


def rejects(code, payload, assets=("BTC", "ETH"), **kw):
    with pytest.raises(MetadataError) as e:
        parse(payload, assets, **kw)
    assert e.value.code is code
    return e.value


# --- mapping ---

def test_btc_and_eth_map_only_through_the_reviewed_table():
    assert coin_for("BTC") == CoinRef("bitcoin", "btc") and coin_for("ETH") == CoinRef("ethereum", "eth")
    assert set(ASSET_MAP) == {"BTC", "ETH"}


@pytest.mark.parametrize("asset", ["SOL", "btc", "BTCUSDT", "", " BTC", "BТC", None, 5, ("BTC",)])
def test_unknown_or_malformed_assets_are_unmapped_never_guessed(asset):
    assert coin_for(asset) is None


def test_the_mapping_is_read_only():
    with pytest.raises(TypeError):
        ASSET_MAP["SOL"] = CoinRef("solana", "sol")  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ASSET_MAP["BTC"].coin_id = "x"  # type: ignore[misc]


def test_build_mapping_rejects_duplicates_and_bad_entries():
    ok = CoinRef("bitcoin", "btc")
    for pairs in ([("BTC", ok), ("BTC", CoinRef("other", "o"))], [("BTC", ok), ("XBT", ok)],
                  [("btc", ok)], [("BTC", CoinRef("Bitcoin", "btc"))], [("BTC", CoinRef("bitcoin", "BTC"))],
                  [("BTC", CoinRef("", "btc"))], [("BTC", CoinRef("a" * 65, "btc"))],
                  [("٢٣", CoinRef("x", "x"))]):
        with pytest.raises(ValueError):
            build_mapping(pairs)
    assert build_mapping([("BTC", ok)])["BTC"] == ok


def test_the_module_documents_that_the_mapping_is_provisional():
    doc = " ".join((mapping.__doc__ or "").split())
    assert "PROVISIONAL" in doc and "not been verified" in doc


# --- the happy path and the fixture ---

def test_the_synthetic_fixture_parses_exactly():
    text = FIXTURE.read_text(encoding="utf-8")
    result = parse(text)
    btc, eth = result.items
    assert [i.asset for i in result.items] == ["BTC", "ETH"] and result.warnings == ()
    assert btc.market_cap_usd == Decimal("843210987654") and btc.market_cap_rank == 1
    assert btc.circulating_supply == Decimal("19512345.0") and btc.max_supply == Decimal("21000000")
    assert eth.circulating_supply == Decimal("120123456.789012345678")  # no float rounding anywhere
    assert eth.max_supply is None and eth.market_cap_usd == Decimal("277654321098.5")
    assert btc.provider_last_updated == datetime(2026, 12, 1, 10, 0, 0, 123000, tzinfo=UTC)
    assert btc.source == "coingecko:coins-markets" and btc.observed_at == NOW
    assert not any(isinstance(v, float) for i in result.items for v in i.model_dump().values())


def test_fixture_is_labelled_synthetic_everywhere():
    readme = (FIXTURE.parent / "README.md").read_text(encoding="utf-8")
    assert "SYNTHETIC" in readme and "NOT a recorded" in readme and "synthetic" in FIXTURE.name
    assert all(r["_synthetic"] is True for r in json.loads(FIXTURE.read_text(encoding="utf-8")))


def test_bytes_and_text_give_the_same_result_and_order_follows_the_request():
    text = reply(row(ETH), row(BTC))
    a, b = parse(text), parse(text.encode("utf-8"))
    assert a == b
    assert [i.asset for i in parse(text, ("ETH", "BTC")).items] == ["ETH", "BTC"]
    assert [i.asset for i in parse(text, ("BTC", "ETH")).items] == ["BTC", "ETH"]


def test_a_subset_request_must_not_receive_extra_assets():
    rejects(MetadataCode.UNEXPECTED_ID, reply(row(BTC), row(ETH)), ("BTC",))
    assert [i.asset for i in parse(reply(row(BTC)), ("BTC",)).items] == ["BTC"]


def test_extra_unrelated_fields_are_ignored():
    extra = {"name": '"Synthetic"', "image": '"x"', "nested": '{"a": [1.5, {"b": null}]}', "roi": "null"}
    assert parse(reply(row({**BTC, **extra}), row({**ETH, **extra}))).items[0].asset == "BTC"


def test_null_optional_fields_stay_none():
    nulls = {"market_cap": "null", "market_cap_rank": "null", "circulating_supply": "null", "total_supply": "null",
             "max_supply": "null"}
    item = parse(reply(row({**BTC, **nulls})), ("BTC",)).items[0]
    assert (item.market_cap_usd, item.market_cap_rank, item.circulating_supply, item.total_supply,
            item.max_supply) == (None, None, None, None, None)


def test_exact_decimals_and_very_large_values():
    big = row(BTC, market_cap="999999999999999999999999.123456", circulating_supply="1E+20",
              total_supply="0.000000000000000000000000000001")
    item = parse(reply(big), ("BTC",)).items[0]
    assert item.market_cap_usd == Decimal("999999999999999999999999.123456")
    assert item.circulating_supply == Decimal("1E+20") and item.total_supply == Decimal("1E-30")
    assert item.model_dump(mode="json")["market_cap_usd"] == "999999999999999999999999.123456"
    assert "E" not in item.model_dump_json()  # plain decimal strings only


def test_integers_and_decimal_points_are_both_exact_and_zero_is_allowed():
    item = parse(reply(row(BTC, market_cap="0", circulating_supply="-0.0", total_supply="0.0")), ("BTC",)).items[0]
    assert item.market_cap_usd == 0 and item.circulating_supply == 0
    assert not str(item.circulating_supply).startswith("-")  # negative zero is normalized


# --- identity conflicts ---

def test_conflicting_provider_id_is_rejected():
    rejects(MetadataCode.UNEXPECTED_ID, reply(row(BTC, id='"bitcoin-cash"'), row(ETH)))
    rejects(MetadataCode.DUPLICATE_ID, reply(row(BTC), row(ETH, id='"bitcoin"')))  # a second bitcoin entry
    rejects(MetadataCode.BAD_VALUE, reply(row(BTC, id='"Bitcoin"'), row(ETH)))
    rejects(MetadataCode.BAD_VALUE, reply(row(BTC, id='"bitcоin"'), row(ETH)))
    rejects(MetadataCode.BAD_VALUE, reply(row(BTC, id="5"), row(ETH)))


def test_conflicting_symbol_is_rejected():
    rejects(MetadataCode.SYMBOL_MISMATCH, reply(row(BTC, symbol='"eth"'), row(ETH)))
    rejects(MetadataCode.SYMBOL_MISMATCH, reply(row(BTC, symbol='"btcc"'), row(ETH)))
    rejects(MetadataCode.BAD_VALUE, reply(row(BTC, symbol='"bтc"'), row(ETH)))
    rejects(MetadataCode.BAD_VALUE, reply(row(BTC, symbol="null"), row(ETH)))
    assert parse(reply(row(BTC, symbol='"BTC"'), row(ETH))).items[0].provider_symbol == "BTC"  # case is not identity


def test_duplicate_ids_and_missing_assets_are_rejected():
    rejects(MetadataCode.DUPLICATE_ID, reply(row(BTC), row(BTC), row(ETH)))
    rejects(MetadataCode.MISSING_ASSET, reply(row(BTC)))
    rejects(MetadataCode.MISSING_ASSET, "[]")


def test_unmapped_unknown_and_duplicate_requested_assets_are_rejected():
    rejects(MetadataCode.UNMAPPED_ASSET, reply(row(BTC)), ("BTC", "SOL"))
    rejects(MetadataCode.BAD_REQUEST, reply(row(BTC)), ("BTC", "BTC"))
    for bad in ((), "BTC", b"BTC", ("btc",), ("BTC", 5), ("BТC",), [str(i) for i in range(21)], None, {"BTC"}):
        with pytest.raises(MetadataError) as e:
            parse_asset_metadata(reply(row(BTC)), bad, NOW)  # type: ignore[arg-type]
        assert e.value.code in {MetadataCode.BAD_REQUEST, MetadataCode.UNMAPPED_ASSET}


# --- raw JSON strictness ---

@pytest.mark.parametrize("text", ["", "   ", "{", "[1,", "nope", "[{]", '[{"id": "bitcoin",}]', "﻿[]", "[] x",
                                  "[" * 100000])
def test_malformed_json_is_rejected(text):
    rejects(MetadataCode.MALFORMED_JSON, text)


def test_invalid_utf8_bytes_are_rejected():
    rejects(MetadataCode.MALFORMED_JSON, b"\xff\xfe[]")


def test_duplicate_json_keys_are_rejected_at_any_depth():
    rejects(MetadataCode.DUPLICATE_KEY, '[{"id": "bitcoin", "id": "ethereum"}]')
    rejects(MetadataCode.DUPLICATE_KEY, reply(row({**BTC, "x": '{"a": 1, "a": 2}'}), row(ETH)))


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_constants_are_rejected_even_in_unread_fields(literal):
    rejects(MetadataCode.NON_FINITE_NUMBER, reply(row(BTC, market_cap=literal), row(ETH)))
    rejects(MetadataCode.NON_FINITE_NUMBER, reply(row({**BTC, "other": literal}), row(ETH)))


def test_overflowing_exponents_are_rejected_not_crashed():
    for literal in ("1e999999999999999999999", "1E+400", "1E-400", "1" + "0" * 40, "0E+99"):
        rejects(MetadataCode.MALFORMED_JSON if "99999999999999" in literal else MetadataCode.BAD_VALUE,
                reply(row(BTC, market_cap=literal), row(ETH)))


def test_decoded_data_and_floats_are_refused():
    for bad in ([{"id": "bitcoin"}], {"id": "bitcoin"}, 1.5, None, Decimal("1"), 5):
        rejects(MetadataCode.BAD_REQUEST, bad)  # type: ignore[arg-type]
    for bad in (1.5, float("nan"), float("inf"), True):
        with pytest.raises(MetadataError) as e:
            parsing._number(bad, "x")
        assert e.value.code is MetadataCode.BAD_VALUE
    assert parsing._number(5, "x") == Decimal(5) and parsing._number(Decimal("1.50"), "x") == Decimal("1.50")


def test_oversized_payloads_are_rejected():
    rejects(MetadataCode.PAYLOAD_TOO_LARGE, b"[" + b" " * MAX_PAYLOAD_BYTES + b"]")
    rejects(MetadataCode.PAYLOAD_TOO_LARGE, "[" + " " * MAX_PAYLOAD_BYTES + "]")
    assert parse(reply(row(BTC), row(ETH)).encode()).items  # normal sizes are fine


@pytest.mark.parametrize("text", ['{"id": "bitcoin"}', '"bitcoin"', "5", "null", "[1]", '[[{"id": "bitcoin"}]]',
                                  '["bitcoin"]'])
def test_wrong_top_level_shapes_are_rejected(text):
    rejects(MetadataCode.BAD_SHAPE, text)


def test_missing_required_fields_are_rejected():
    for field in ("id", "symbol", "market_cap", "market_cap_rank", "circulating_supply", "total_supply", "max_supply",
                  "last_updated"):
        err = rejects(MetadataCode.MISSING_FIELD if field != "id" else MetadataCode.BAD_VALUE,
                      reply(row(BTC, **{field: None}), row(ETH)))
        if field != "id":
            assert field in err.detail


# --- value validation ---

@pytest.mark.parametrize("field", ["market_cap", "circulating_supply", "total_supply", "max_supply"])
@pytest.mark.parametrize("literal", ["-1", "-0.000001", "-1E+3", '"1"', "true", "false", "[]", "{}", '"١٢"',
                                     "1.5.2"])
def test_negative_or_wrongly_typed_numbers_are_rejected(field, literal):
    code = MetadataCode.MALFORMED_JSON if literal == "1.5.2" else MetadataCode.BAD_VALUE
    rejects(code, reply(row(BTC, **{field: literal}), row(ETH)))


@pytest.mark.parametrize("literal", ["0", "-1", "1.5", "1.0", '"1"', "true", "false", "1e2", '"١"', "[]",
                                     "1000000001"])
def test_invalid_ranks_are_rejected(literal):
    rejects(MetadataCode.BAD_VALUE, reply(row(BTC, market_cap_rank=literal), row(ETH)))


@pytest.mark.parametrize("value", ["2026-12-01 10:00:00Z", "2026-12-01T10:00:00", "2026-12-01", "20261201T100000Z",
                                   "2026-13-01T10:00:00Z", "2026-12-32T10:00:00Z", "2026-12-01T25:00:00Z",
                                   "2026-12-01T10:00:00+24:00", "2026-12-01T10:00:00+0100", "2026-12-01T10:00:00z",
                                   "٢026-12-01T10:00:00Z", "2026-12-01T10:00:00.1234567Z", " 2026-12-01T10:00:00Z",
                                   "2026-12-01T10:00:00Z\n", "2026-12-01T10:00:00.Z"])
def test_malformed_timestamps_are_rejected(value):
    rejects(MetadataCode.BAD_TIME, reply(row(BTC, last_updated=json.dumps(value)), row(ETH)))
    for literal in ("null", "1796119200", "true"):
        rejects(MetadataCode.BAD_TIME, reply(row(BTC, last_updated=literal), row(ETH)))


def test_explicit_offsets_normalize_to_utc():
    item = parse(reply(row(BTC, last_updated='"2026-12-01T17:00:00+07:00"'),
                       row(ETH, last_updated='"2026-12-01T05:30:00-04:30"')), observed_at=NOW).items
    assert item[0].provider_last_updated == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert item[1].provider_last_updated == datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert all(i.provider_last_updated.utcoffset() == timedelta(0) for i in item)
    local = NOW.astimezone(timezone(timedelta(hours=7)))
    assert parse(reply(row(BTC), row(ETH)), observed_at=local).items[0].observed_at == NOW


def test_future_timestamps_beyond_the_tolerance_are_rejected():
    edge = NOW + FUTURE_TOLERANCE
    stamp = edge.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert parse(reply(row(BTC, last_updated=json.dumps(stamp)), row(ETH))).items  # exactly at the limit is allowed
    later = (edge + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rejects(MetadataCode.FUTURE_TIME, reply(row(BTC, last_updated=json.dumps(later)), row(ETH)))
    rejects(MetadataCode.FUTURE_TIME, reply(row(BTC, last_updated='"2026-12-01T20:00:00+00:00"'), row(ETH)))


def test_a_naive_or_wrong_observation_time_and_bad_source_are_rejected():
    text = reply(row(BTC), row(ETH))
    for bad in (datetime(2026, 12, 1, 10, 5), "2026-12-01", None, 5):
        with pytest.raises(MetadataError) as e:
            parse_asset_metadata(text, ["BTC", "ETH"], bad)  # type: ignore[arg-type]
        assert e.value.code is MetadataCode.BAD_REQUEST
    for bad in ("", "x" * 65, "café", "a\nb", None):
        with pytest.raises(MetadataError):
            parse(text, source=bad)  # type: ignore[arg-type]
    assert parse(text, source="synthetic:test").items[0].source == "synthetic:test"


# --- inconsistent supplies are reported, never repaired ---

def test_supply_inconsistency_is_a_typed_warning_and_values_are_untouched():
    odd = row(BTC, circulating_supply="30", total_supply="25", max_supply="20")
    result = parse(reply(odd, row(ETH)))
    assert {w.code for w in result.warnings} == {QualityCode.MAX_SUPPLY_BELOW_CIRCULATING,
                                                 QualityCode.TOTAL_SUPPLY_BELOW_CIRCULATING,
                                                 QualityCode.MAX_SUPPLY_BELOW_TOTAL}
    assert all(w.asset == "BTC" for w in result.warnings)
    btc = result.items[0]
    assert (btc.circulating_supply, btc.total_supply, btc.max_supply) == (Decimal(30), Decimal(25), Decimal(20))


def test_consistent_or_missing_supplies_produce_no_warning():
    assert parse(FIXTURE.read_text(encoding="utf-8")).warnings == ()
    same = row(BTC, circulating_supply="21000000", total_supply="21000000", max_supply="21000000")
    assert parse(reply(same, row(ETH))).warnings == ()
    nulls = row(BTC, circulating_supply="5", total_supply="null", max_supply="null")
    assert parse(reply(nulls, row(ETH))).warnings == ()


# --- model, determinism, immutability ---

def test_parsing_is_deterministic():
    text = FIXTURE.read_text(encoding="utf-8")
    first = parse(text)
    for _ in range(3):
        assert parse(text) == first and parse(text.encode()) == first
    assert json.dumps([i.model_dump(mode="json") for i in first.items], sort_keys=True) == json.dumps(
        [i.model_dump(mode="json") for i in parse(text).items], sort_keys=True)


def test_results_are_immutable():
    result = parse(FIXTURE.read_text(encoding="utf-8"))
    with pytest.raises(ValidationError):
        result.items[0].market_cap_usd = Decimal(1)  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.items = ()  # type: ignore[misc]
    assert isinstance(result.items, tuple) and isinstance(result.warnings, tuple)
    with pytest.raises(ValidationError):
        AssetMetadata(**{**result.items[0].model_dump(), "extra": 1})


def test_the_model_itself_refuses_floats_negatives_and_naive_times():
    good = parse(FIXTURE.read_text(encoding="utf-8")).items[0].model_dump()
    for field, bad in (("market_cap_usd", 1.5), ("market_cap_usd", Decimal(-1)), ("max_supply", Decimal("NaN")),
                       ("market_cap_rank", 0), ("market_cap_rank", True), ("asset", "btc"), ("source", ""),
                       ("provider_last_updated", datetime(2026, 12, 1)), ("provider_coin_id", "Bitcoin")):
        with pytest.raises(ValidationError):
            AssetMetadata(**{**good, field: bad})


# --- isolation ---

FORBIDDEN_IMPORTS = ("httpx", "requests", "urllib", "socket", "http", "ssl", "asyncio", "sqlalchemy", "psycopg",
                     "alembic", "time", "random", "secrets", "subprocess", "os", "threading")
FORBIDDEN_TRADEPLAT = ("tradeplat.db", "tradeplat.trading", "tradeplat.strategies", "tradeplat.signals",
                       "tradeplat.api", "tradeplat.analytics", "tradeplat.market_data.providers.http",
                       "tradeplat.market_data.providers.binance", "tradeplat.market_data.lease",
                       "tradeplat.market_data.repository", "tradeplat.market_data.provider_gate",
                       "tradeplat.market_data.provider_state")
SOURCES = sorted(PACKAGE.glob("*.py"))


def imported(path):
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def test_the_package_exists_with_six_modules():
    assert [p.name for p in SOURCES] == ["__init__.py", "adapter.py", "mapping.py", "models.py", "parsing.py",
                                         "transport.py"]


# M2-C6b-3: the offline transport factory, and only it, builds on the shared Transport.
TRANSPORT_ONLY = {"httpx", "tradeplat.market_data.providers.http"}


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_network_database_trading_or_clock_imports(path):
    found = imported(path) - (TRANSPORT_ONLY if path.name == "transport.py" else set())
    assert [m for m in found if m.split(".")[0] in FORBIDDEN_IMPORTS] == []
    assert [m for m in found if m.startswith(FORBIDDEN_TRADEPLAT)] == []
    text = path.read_text(encoding="utf-8")
    assert not any(token in text for token in (".now(", ".utcnow(", ".today(", "utcnow", "time.time", "monotonic"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_float_conversion_and_ascii_digit_classes_only(path):
    text = path.read_text(encoding="utf-8")
    assert "float(" not in text and "\\d" not in text and "parse_float=float" not in text


def test_no_production_allowlist_or_provider_state_mentions_the_provider():
    from tradeplat.market_data.provider_state import ALLOWED_PROVIDERS
    from tradeplat.market_data.providers.binance import endpoints
    assert not any("coingecko" in h for h in endpoints.ALLOWED_HOSTS)
    assert not any("coingecko" in p for p in endpoints.ENDPOINTS) and "coingecko" not in ALLOWED_PROVIDERS
    others = [p for p in (ROOT / "tradeplat").rglob("*.py") if PACKAGE not in p.parents]
    assert not [p.name for p in others if "coingecko.com" in p.read_text(encoding="utf-8").lower()]
