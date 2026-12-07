import pytest
from pydantic import ValidationError

from tests.conftest import proposal_dict
from tradeplat.core.schemas import TradeProposal


def test_valid_proposal():
    assert TradeProposal(**proposal_dict()).symbol == "BTCUSDT"


@pytest.mark.parametrize("over", [
    {"proposed_stop_loss": "101000"},                       # long stop above entry
    {"direction": "SHORT"},                                  # no short selling in spot v1
    {"direction": "SHORT", "proposed_stop_loss": "101000", "proposed_take_profit": "97000"},  # short levels
    {"market_type": "USDT_M_PERPETUAL"},                     # perpetual futures removed (D-011)
    {"market_type": "COIN_M_DELIVERY"},                      # unsupported contract
    {"timeframe": "7m"},
    {"supporting_evidence": []},
    {"invalidation_conditions": []},
    {"confidence_score": 1.5},
    {"leverage": 1},                                         # leverage field no longer exists
    {"estimated_funding": "0"},                              # funding field no longer exists
    {"symbol": "btcusdt"},
    {"execute_now": True},                                   # unknown field
])
def test_invalid_proposals_rejected(over):
    with pytest.raises(ValidationError):
        TradeProposal(**proposal_dict(**over))


def test_intervals_are_exactly_the_timeframe_enum():
    from tradeplat.core.schemas import INTERVALS
    from tradeplat.core.timeframes import Timeframe
    assert INTERVALS == {t.value for t in Timeframe}
    assert len(INTERVALS) == 8


@pytest.mark.parametrize("tf", ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"])
def test_every_supported_timeframe_is_accepted(tf):
    assert TradeProposal(**proposal_dict(timeframe=tf)).timeframe == tf


@pytest.mark.parametrize("tf", ["3m", "2h", "6h", "8h", "12h", "3d"])
def test_timeframes_removed_in_d014_are_rejected(tf):
    # These were accepted before D-014, but no market data is stored for them.
    with pytest.raises(ValidationError):
        TradeProposal(**proposal_dict(timeframe=tf))


def test_missing_field_rejected():
    d = proposal_dict()
    del d["invalidation_conditions"]
    with pytest.raises(ValidationError):
        TradeProposal(**d)


def test_naive_timestamp_rejected():
    from datetime import datetime
    with pytest.raises(ValidationError):
        TradeProposal(**proposal_dict(data_timestamps={"price": datetime(2026, 12, 6, 12)}))
