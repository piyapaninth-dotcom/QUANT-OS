"""M2-C7f: the documents must not claim more for the stream-recovery code than it does."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def doc(name):
    return (ROOT / "docs" / name).read_text(encoding="utf-8")


def record():
    text = doc("DECISIONS.md")
    assert len(re.findall(r"^## D-034:", text, flags=re.M)) == 1
    return text[text.index("## D-034:"):]


def test_d025_states_the_authority_boundary_and_the_unverified_provider():
    text = record()
    for phrase in ("doorbell", "ONLY candle writer", "PROVISIONAL", "no WebSocket client", "does not authorise storage",
                   "local wall clock is never a fallback", "NO_CLOSED_RANGE", "Deferred"):
        assert phrase in text, phrase


def test_live_is_documented_as_bounded_window_completeness_only():
    text = record()
    assert "LIVE means only" in text and "does NOT mean complete history" in text
    assert "high-water mark, not completeness proof" in text


def test_the_repaired_slot_attribution_limit_is_recorded():
    text = record()
    assert "initial_missing - remaining_missing" in text and "two separate snapshots" in text
    assert "not necessarily this pass's inserts" in text


def test_m2_is_closed_with_its_deferrals_and_limits_stated():
    (row,) = [line for line in doc("ROADMAP.md").splitlines() if line.startswith("| 2 |")]
    assert "CoinGecko market cap and order book deferred" in row and "tested locally only" in row
    assert "do not prove live WebSocket behaviour" in row


def test_no_stream_route_migration_or_provider_state_identity_exists():
    from tradeplat.api.main import create_app

    paths = create_app().openapi()["paths"]
    assert not [p for p in paths if any(w in p.lower() for w in ("stream", "websocket", "subscribe"))]
    assert "no public WebSocket endpoint" in doc("API.md")
    migrations = list((ROOT / "migrations" / "versions").glob("*.py"))
    assert len(migrations) >= 6  # the folder really was found
    terms = ("websocket", "kline_notice", "stream_recovery", "stream_cursor")  # not signal_streams (M4)
    assert not [m for m in migrations if any(t in m.read_text(encoding="utf-8").lower() for t in terms)]
    for name in ("provider_gate.py", "provider_state.py"):
        path = ROOT / "tradeplat" / "market_data" / name
        if path.exists():
            assert "websocket" not in path.read_text(encoding="utf-8").lower()
    assert "REST permission does not authorise a WebSocket" in doc("SECURITY.md")
    assert "no stream-derived candle rows" in doc("DATABASE.md")
