import pytest
from pydantic import ValidationError

from tests.conftest import proposal_dict
from tradeplat.core.schemas import TradeProposal


def test_valid_proposal():
    assert TradeProposal(**proposal_dict()).symbol == "BTCUSDT"


@pytest.mark.parametrize("over", [
    {"proposed_stop_loss": "101000"},                       # long stop above entry
    {"direction": "SHORT"},                                  # short with long-side levels
    {"market_type": "COIN_M_DELIVERY"},                      # unsupported contract
    {"timeframe": "7m"},
    {"supporting_evidence": []},
    {"invalidation_conditions": []},
    {"confidence_score": 1.5},
    {"leverage": 0},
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
