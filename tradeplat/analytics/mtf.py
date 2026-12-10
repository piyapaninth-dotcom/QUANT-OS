"""
Multi-timeframe alignment (M3.6): a higher-timeframe indicator seen from lower-timeframe rows, point-in-time safe.

A lower-timeframe row (the candle that closes at its `available_at_ms`, call it `a`) may use a higher-timeframe
value only if that higher candle was already knowable: higher `available_at_ms` <= `a` (equality is allowed).
The one candidate is the newest higher candle satisfying that, i.e. the one that opened at
`latest_closed_open_ms(higher timeframe, a)`. Nothing else is ever used: there is no interpolation and no carry-
forward. If that candle is not in the higher series the row gets None with MISSING_HTF, never an older value. If
its indicator value is still warming up the row gets None with WARMUP. Both series must use the same settle
margin, so a higher candle that closes at the same instant as the lower one is visible to it.

Because a `Series` cannot contain a gap, a missing higher candle shows up as the higher series starting later or
ending earlier than the lower rows need; those rows are MISSING_HTF. Every row carries the lower and higher
timestamps and both source fingerprints, so a corrected candle on either side is visible in the output. Only
plain `IndicatorSeries` values are aligned here; no caching.
"""
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.analytics.errors import InvalidParameter, InvalidSeries
from tradeplat.analytics.indicators.common import IndicatorSeries
from tradeplat.analytics.series import Series
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import latest_closed_open_ms


class AlignReason(StrEnum):
    OK = "ok"
    WARMUP = "warmup"  # the higher candle is there but its indicator has no value yet
    MISSING_HTF = "missing_htf"  # the higher candle that should be visible is not in the higher series
    NOT_YET_AVAILABLE = "not_yet_available"  # no higher candle can have closed by then


@dataclass(frozen=True)
class AlignedRow:
    open_time_ms: int  # the lower candle
    available_at_ms: int  # when the lower candle became knowable
    source_timeframe: Timeframe  # the higher timeframe the value comes from
    htf_open_ms: int | None  # the higher candle used (None when it is not in the series)
    htf_available_at_ms: int | None
    value: float | None
    reason: AlignReason


@dataclass(frozen=True)
class AlignedSeries:
    name: str
    timeframe: Timeframe  # the lower timeframe
    source_timeframe: Timeframe
    rows: tuple[AlignedRow, ...]
    lower_fingerprint: str
    source_fingerprint: str  # the higher series' fingerprint

    def __len__(self) -> int:
        return len(self.rows)


def align(lower: Series, higher: Series, values: IndicatorSeries) -> AlignedSeries:
    """`values` is an indicator computed on `higher`; the result has one row per `lower` candle."""
    if (lower.exchange, lower.symbol) != (higher.exchange, higher.symbol):
        raise InvalidSeries("lower and higher series must have the same exchange and symbol")
    if higher.timeframe.duration_ms <= lower.timeframe.duration_ms:
        raise InvalidParameter("the higher timeframe must be strictly longer than the lower timeframe")
    if lower.settle_ms != higher.settle_ms:
        raise InvalidSeries("lower and higher series must use the same settle margin")
    if values.source_fingerprint != higher.fingerprint or values.open_time_ms != higher.open_time_ms \
            or values.timeframe != higher.timeframe:
        raise InvalidSeries("the indicator values were not computed on the higher series")
    position = {t: i for i, t in enumerate(higher.open_time_ms)}
    rows: list[AlignedRow] = []
    for open_ms, avail in zip(lower.open_time_ms, lower.available_at_ms, strict=True):
        expected = latest_closed_open_ms(higher.timeframe, avail, lower.settle_ms)
        if expected is None:
            rows.append(AlignedRow(open_ms, avail, higher.timeframe, None, None, None, AlignReason.NOT_YET_AVAILABLE))
        elif expected not in position:
            rows.append(AlignedRow(open_ms, avail, higher.timeframe, None, None, None, AlignReason.MISSING_HTF))
        else:
            k = position[expected]
            value = values.values[k]
            rows.append(AlignedRow(open_ms, avail, higher.timeframe, expected, higher.available_at_ms[k], value,
                                   AlignReason.OK if value is not None else AlignReason.WARMUP))
    return AlignedSeries(values.name, lower.timeframe, higher.timeframe, tuple(rows), lower.fingerprint,
                         higher.fingerprint)
