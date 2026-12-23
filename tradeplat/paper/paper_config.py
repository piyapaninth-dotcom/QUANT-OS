"""config/paper.toml: the numeric policy and participation share a paper journal was written under (D-031)."""
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from tradeplat.paper.numeric import NumericPolicy

_NUMBERS = ("quote_quantum", "max_initial_cash", "max_notional", "max_balance", "participation")


class PaperConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    mode: Literal["PAPER"]
    quote_quantum: Decimal
    max_initial_cash: Decimal
    max_notional: Decimal
    max_balance: Decimal
    participation: Decimal

    @field_validator(*_NUMBERS, mode="before")
    @classmethod
    def _quoted(cls, v: object) -> object:
        if not isinstance(v, str):
            raise ValueError("numbers must be quoted strings")
        return v

    @model_validator(mode="after")
    def _sane(self) -> PaperConfig:
        self.policy()  # the engine's own validation
        if not 0 < self.participation <= 1:
            raise ValueError("participation must be in (0, 1]")
        return self

    def policy(self) -> NumericPolicy:
        return NumericPolicy(self.quote_quantum, self.max_initial_cash, self.max_notional, self.max_balance)


def load_paper_config(path: Path) -> PaperConfig:
    return PaperConfig(**tomllib.loads(path.read_bytes().decode()))
