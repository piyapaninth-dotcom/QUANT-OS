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


def test_missing_field_rejected():
    d = proposal_dict()
    del d["invalidation_conditions"]
    with pytest.raises(ValidationError):
        TradeProposal(**d)


def test_naive_timestamp_rejected():
    from datetime import datetime
    with pytest.raises(ValidationError):
        TradeProposal(**proposal_dict(data_timestamps={"price": datetime(2026, 12, 6, 12)}))
