"""M2-C6b-4: the documents must not claim more for the CoinGecko code than it does."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def doc(name):
    return (ROOT / "docs" / name).read_text(encoding="utf-8")


def test_d024_exists_once_and_states_that_the_provider_is_unverified():
    text = doc("DECISIONS.md")
    assert len(re.findall(r"^## D-033:", text, flags=re.M)) == 1
    record = text[text.index("## D-033:"):]
    for phrase in ("synthetic", "NOT verified against the real CoinGecko API", "PROVISIONAL", "-1121"):
        assert phrase in record, phrase


def test_the_m2_row_says_coingecko_was_deferred_not_delivered():
    (row,) = [line for line in doc("ROADMAP.md").splitlines() if line.startswith("| 2 |")]
    assert "CoinGecko market cap and order book deferred" in row


def test_no_coingecko_http_route_exists_or_is_documented():
    from tradeplat.api.main import create_app

    assert not [p for p in create_app().openapi()["paths"] if "coingecko" in p.lower()]
    assert "/api/v1/coingecko" not in doc("API.md")
