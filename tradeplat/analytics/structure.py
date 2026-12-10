"""Market structure (M3.5). Descriptive only: no signals, no orders, no strategy decisions.

PIVOTS. Bar i is a swing high if high_i is strictly greater than the `left` highs before it and greater than or equal to
the `right` highs after it (the left side is strict, so of two equal extremes the earlier one wins); a swing low is the
mirror. A pivot belongs to bar i but becomes KNOWABLE only when bar i + right has closed, so every pivot carries both
`pivot_open_ms` (its candle) and `confirmed_at_ms` (the availability time of bar i + right). Pivots are listed in
confirmation order, and the list for a prefix of the series is exactly the leading part of the whole series' list.

LABELS (M3.10): each confirmed pivot is compared with the previous confirmed pivot of the same kind: HH/LH/EH for
highs, HL/LL/EL for lows (equal means exactly equal). The first pivot of each kind has no label.

TREND at bar t uses only pivots confirmed at or before t: UP when the last two highs and the last two lows both rise,
DOWN when both fall, RANGE when both kinds have two pivots but neither holds (an equal pivot is neither rising nor
falling), UNDEFINED with fewer than two highs or two lows.

ZONES are an append-only event log, so nothing published is ever rewritten. A zone's `level` is its first pivot's price
and never changes. A pivot confirmed at bar c joins the nearest zone of its kind (support from lows, resistance from
highs; ties go to the oldest zone) when it lies within `tolerance_atr * ATR(atr_period)[c]` of the level, otherwise it
opens a new zone. Each pivot appends one event holding the zone's new touch count (= pivots joined) and its first and
last confirmation times. A pivot with no ATR value yet (warm-up) produces no zone event. The state of a zone at time t
is its latest event with `available_at_ms <= t`.

STRUCTURE EVENTS (BOS / CHoCH) are judged on closes with strict comparisons; a wick is never a break. At bar j the level
is the newest pivot of each kind confirmed at a bar BEFORE j (so it was known before bar j became available), the trend
is the trend as of bar j - 1, and a level is consumed once an event has fired on it. A close above the newest swing
high or below the newest swing low is, in an UP or DOWN trend, a BOS when it goes with the trend and a CHoCH when it
goes against it. In RANGE or UNDEFINED nothing is reported and the level is not consumed. A BOS consumes its level
(it fires once). A CHoCH is limited by trend EPISODE instead: an episode starts when the trend (as of bar j - 1)
enters UP or DOWN from any other value and ends when the value changes, and at most one CHoCH per direction is
reported in an episode (a later opposing close in the same episode, for example while the confirming pivot is still
pending, is not repeated).

BREAKOUTS (descriptive; append-only; each outcome is its own event). A resistance zone's boundary is level + tolerance
and a support zone's is level - tolerance, taken from the zone's latest event known BEFORE the candle (a zone event
confirmed at bar c is usable from bar c + 1). A zone is ARMED once a close is inside it (close <= boundary for
resistance, >= for support; a new zone is judged on the close of its confirmation bar). A close strictly beyond the
boundary of an armed zone with no pending breakout is a BREAKOUT (status PENDING; level, tolerance and boundary are
frozen in the event). On each of the next `horizon` (5) bars the first close back inside (not strictly beyond) the
frozen boundary appends a FAILED event and re-arms the zone at once. If none occurs through bar b + horizon, a
CONFIRMED_CONTINUATION event is appended at that bar and the zone re-arms only after a later close inside. A breakout
whose window is unfinished is still pending: no terminal event exists yet. One terminal event per breakout; nothing
is ever edited or removed.
shortcut: pivot search is O(n * (left + right)); breakout scan is O(n * zones).
"""
import math
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.common import check_period
from tradeplat.analytics.series import Series
from tradeplat.core.timeframes import Timeframe


class PivotKind(StrEnum):
    HIGH = "high"
    LOW = "low"


class Trend(StrEnum):
    UP = "up"
    DOWN = "down"
    RANGE = "range"
    UNDEFINED = "undefined"


class ZoneKind(StrEnum):
    SUPPORT = "support"
    RESISTANCE = "resistance"


class StructureEventKind(StrEnum):
    BOS = "bos"
    CHOCH = "choch"


class Direction(StrEnum):
    UP = "up"
    DOWN = "down"


@dataclass(frozen=True)
class Pivot:
    kind: PivotKind
    index: int  # position of the pivot candle in the series
    pivot_open_ms: int  # the pivot's own candle
    price: float
    confirmed_index: int  # index + right: the bar whose close makes the pivot knowable
    confirmed_at_ms: int  # that bar's available_at_ms


@dataclass(frozen=True)
class TrendSeries:
    name: str
    timeframe: Timeframe
    open_time_ms: tuple[int, ...]
    available_at_ms: tuple[int, ...]
    trends: tuple[Trend, ...]
    source_fingerprint: str

    def __len__(self) -> int:
        return len(self.trends)


@dataclass(frozen=True)
class ZoneEvent:
    zone_id: int  # 0, 1, 2 ... in order of creation
    kind: ZoneKind
    level: float  # fixed at creation: the first pivot's price
    tolerance: float  # the tolerance that admitted this event's pivot (ATR at its confirmation bar times the factor)
    touch_count: int  # pivots in the zone after this event
    first_confirmed_at_ms: int
    last_confirmed_at_ms: int
    pivot_index: int  # the pivot this event is about (its bar index in the series)
    pivot_open_ms: int
    available_at_ms: int  # when this event became knowable (the pivot's confirmation time)


@dataclass(frozen=True)
class StructureEvent:
    kind: StructureEventKind
    direction: Direction  # the side the close broke: UP above a swing high, DOWN below a swing low
    index: int  # the closing candle that broke the level
    open_time_ms: int
    available_at_ms: int  # that candle's availability time
    level: float
    level_pivot_index: int
    level_confirmed_at_ms: int
    trend_before: Trend


def _windows(left: object, right: object) -> tuple[int, int]:
    return check_period(left, "left"), check_period(right, "right")


def find_pivots(series: Series, left: int = 2, right: int = 2) -> tuple[Pivot, ...]:
    """Confirmed swing highs and lows, ordered by confirmation (highs before lows at the same bar)."""
    lft, rgt = _windows(left, right)
    high, low, n = series.high, series.low, len(series)
    found: list[Pivot] = []
    for i in range(lft, n - rgt):
        c = i + rgt
        if (all(high[i] > high[i - k] for k in range(1, lft + 1))
                and all(high[i] >= high[i + k] for k in range(1, rgt + 1))):
            found.append(Pivot(PivotKind.HIGH, i, series.open_time_ms[i], high[i], c, series.available_at_ms[c]))
        if (all(low[i] < low[i - k] for k in range(1, lft + 1))
                and all(low[i] <= low[i + k] for k in range(1, rgt + 1))):
            found.append(Pivot(PivotKind.LOW, i, series.open_time_ms[i], low[i], c, series.available_at_ms[c]))
    return tuple(found)  # i ascends, so confirmation ascends; a high is appended before the low of the same bar


def _classify(highs: list[Pivot], lows: list[Pivot]) -> Trend:
    if len(highs) < 2 or len(lows) < 2:
        return Trend.UNDEFINED
    h0, h1, l0, l1 = highs[-2].price, highs[-1].price, lows[-2].price, lows[-1].price
    if h1 > h0 and l1 > l0:
        return Trend.UP
    if h1 < h0 and l1 < l0:
        return Trend.DOWN
    return Trend.RANGE


def _trend_values(series: Series, pivots: tuple[Pivot, ...]) -> list[Trend]:
    highs: list[Pivot] = []
    lows: list[Pivot] = []
    out: list[Trend] = []
    cursor = 0
    for t in range(len(series)):
        while cursor < len(pivots) and pivots[cursor].confirmed_index <= t:
            (highs if pivots[cursor].kind is PivotKind.HIGH else lows).append(pivots[cursor])
            cursor += 1
        out.append(_classify(highs, lows))
    return out


def trend(series: Series, left: int = 2, right: int = 2) -> TrendSeries:
    values = _trend_values(series, find_pivots(series, left, right))
    return TrendSeries("trend", series.timeframe, series.open_time_ms, series.available_at_ms, tuple(values),
                       series.fingerprint)


def zone_events(series: Series, left: int = 2, right: int = 2, atr_period: int = 14,
                tolerance_atr: float = 0.5) -> tuple[ZoneEvent, ...]:
    """Append-only support/resistance history, in confirmation order."""
    if isinstance(tolerance_atr, bool) or not isinstance(tolerance_atr, int | float) \
            or not math.isfinite(tolerance_atr) or tolerance_atr <= 0:
        raise InvalidParameter("tolerance_atr must be a finite positive number")
    pivots = find_pivots(series, left, right)
    atr_values = atr(series, atr_period).values
    zones: list[ZoneEvent] = []  # the latest event of every zone, by zone_id
    log: list[ZoneEvent] = []
    for p in pivots:
        atr_now = atr_values[p.confirmed_index]
        if atr_now is None:
            continue
        kind = ZoneKind.RESISTANCE if p.kind is PivotKind.HIGH else ZoneKind.SUPPORT
        tolerance = tolerance_atr * atr_now
        same = [z for z in zones if z.kind is kind and abs(p.price - z.level) <= tolerance]
        if same:
            near = min(same, key=lambda z: (abs(p.price - z.level), z.zone_id))  # ties: the oldest zone
            event = ZoneEvent(near.zone_id, kind, near.level, tolerance, near.touch_count + 1,
                              near.first_confirmed_at_ms, p.confirmed_at_ms, p.index, p.pivot_open_ms,
                              p.confirmed_at_ms)
            zones[near.zone_id] = event
        else:
            event = ZoneEvent(len(zones), kind, p.price, tolerance, 1, p.confirmed_at_ms, p.confirmed_at_ms, p.index,
                              p.pivot_open_ms, p.confirmed_at_ms)
            zones.append(event)
        log.append(event)
    return tuple(log)


def structure_events(series: Series, left: int = 2, right: int = 2) -> tuple[StructureEvent, ...]:
    """BOS and CHoCH events in order of the closing candle (see the module notes for the exact rules)."""
    pivots = find_pivots(series, left, right)
    close = series.close
    newest: dict[PivotKind, Pivot | None] = {PivotKind.HIGH: None, PivotKind.LOW: None}
    consumed: set[tuple[PivotKind, int]] = set()
    episode = Trend.UNDEFINED
    choch_directions: set[Direction] = set()
    highs: list[Pivot] = []
    lows: list[Pivot] = []
    events: list[StructureEvent] = []
    cursor = 0
    for j in range(1, len(series)):
        # state as of bar j - 1: pivots confirmed at or before j - 1 are known before bar j became available
        while cursor < len(pivots) and pivots[cursor].confirmed_index <= j - 1:
            p = pivots[cursor]
            (highs if p.kind is PivotKind.HIGH else lows).append(p)
            newest[p.kind] = p
            cursor += 1
        state = _classify(highs, lows)
        if state is not episode:  # the trend value changed: a new episode begins
            episode, choch_directions = state, set()
        if state not in (Trend.UP, Trend.DOWN):
            continue
        for kind, direction in ((PivotKind.HIGH, Direction.UP), (PivotKind.LOW, Direction.DOWN)):
            level = newest[kind]
            if level is None or (kind, level.index) in consumed or direction in choch_directions:
                continue
            broke = close[j] > level.price if direction is Direction.UP else close[j] < level.price
            if not broke:  # strict: a close equal to the level, or a wick beyond it, is not a break
                continue
            with_trend = (direction is Direction.UP) == (state is Trend.UP)
            if with_trend:
                consumed.add((kind, level.index))  # a BOS fires once per level; a CHoCH is limited by the episode
            else:
                choch_directions.add(direction)
            label = StructureEventKind.BOS if with_trend else StructureEventKind.CHOCH
            events.append(StructureEvent(label, direction, j, series.open_time_ms[j], series.available_at_ms[j],
                                         level.price, level.index, level.confirmed_at_ms, state))
    return tuple(events)


class BreakoutEventKind(StrEnum):
    BREAKOUT = "breakout"
    FAILED = "failed"
    CONFIRMED_CONTINUATION = "confirmed_continuation"


class BreakoutStatus(StrEnum):
    PENDING = "pending"  # only on the BREAKOUT event itself, which is never edited
    FAILED = "failed"
    CONFIRMED_CONTINUATION = "confirmed_continuation"


@dataclass(frozen=True)
class BreakoutEvent:
    event_id: str  # unique and deterministic: "<breakout_id>:<kind>"
    breakout_id: str  # "z<zone>:<direction>:b<index of the breakout candle>", shared by the breakout and its outcome
    kind: BreakoutEventKind
    status: BreakoutStatus
    zone_id: int
    direction: Direction
    breakout_index: int
    index: int  # the candle this event was observed on (the breakout candle itself, or the outcome candle)
    open_time_ms: int
    available_at_ms: int  # that candle's availability time
    level: float  # frozen from the zone event known before the breakout candle
    tolerance: float
    boundary: float
    horizon: int  # subsequent closed candles observed after the breakout candle


def _inside(kind: ZoneKind, close: float, boundary: float) -> bool:
    return close <= boundary if kind is ZoneKind.RESISTANCE else close >= boundary


def breakout_events(series: Series, left: int = 2, right: int = 2, atr_period: int = 14, tolerance_atr: float = 0.5,
                    horizon: int = 5) -> tuple[BreakoutEvent, ...]:
    """Breakouts of confirmed zones and their terminal outcomes, in order of the observing candle (module notes)."""
    hz = check_period(horizon, "horizon")
    by_confirmation: dict[int, list[ZoneEvent]] = {}
    index_of = {t: i for i, t in enumerate(series.available_at_ms)}
    for e in zone_events(series, left, right, atr_period, tolerance_atr):
        by_confirmation.setdefault(index_of[e.available_at_ms], []).append(e)
    close = series.close
    latest: dict[int, ZoneEvent] = {}  # zone_id -> latest event known before the current bar
    armed: dict[int, bool] = {}
    pending: dict[int, BreakoutEvent] = {}
    out: list[BreakoutEvent] = []

    def emit(kind: BreakoutEventKind, status: BreakoutStatus, origin: BreakoutEvent, j: int) -> BreakoutEvent:
        event = BreakoutEvent(f"{origin.breakout_id}:{kind.value}", origin.breakout_id, kind, status, origin.zone_id,
                              origin.direction, origin.breakout_index, j, series.open_time_ms[j],
                              series.available_at_ms[j], origin.level, origin.tolerance, origin.boundary, hz)
        out.append(event)
        return event

    def boundary_of(z: ZoneEvent) -> float:
        return z.level + z.tolerance if z.kind is ZoneKind.RESISTANCE else z.level - z.tolerance

    for j in range(len(series)):
        for zone_id in sorted(pending):  # outcomes of earlier breakouts
            origin = pending[zone_id]
            kind = latest[zone_id].kind
            if _inside(kind, close[j], origin.boundary):
                emit(BreakoutEventKind.FAILED, BreakoutStatus.FAILED, origin, j)
                armed[zone_id] = True
                del pending[zone_id]
            elif j == origin.breakout_index + hz:
                emit(BreakoutEventKind.CONFIRMED_CONTINUATION, BreakoutStatus.CONFIRMED_CONTINUATION, origin, j)
                del pending[zone_id]
        for zone_id in sorted(latest):  # arming, then new breakouts, on zones known before this bar
            z = latest[zone_id]
            if zone_id in pending:
                continue
            inside = _inside(z.kind, close[j], boundary_of(z))
            if not armed[zone_id]:
                armed[zone_id] = inside
            elif not inside:
                direction = Direction.UP if z.kind is ZoneKind.RESISTANCE else Direction.DOWN
                bid = f"z{zone_id}:{direction.value}:b{j}"
                origin = BreakoutEvent(f"{bid}:{BreakoutEventKind.BREAKOUT.value}", bid, BreakoutEventKind.BREAKOUT,
                                       BreakoutStatus.PENDING, zone_id, direction, j, j, series.open_time_ms[j],
                                       series.available_at_ms[j], z.level, z.tolerance, boundary_of(z), hz)
                out.append(origin)
                pending[zone_id] = origin
                armed[zone_id] = False
        for z in by_confirmation.get(j, []):  # becomes usable from bar j + 1; a new zone is armed by close[j]
            if z.zone_id not in latest:
                armed[z.zone_id] = _inside(z.kind, close[j], boundary_of(z))
            latest[z.zone_id] = z
    return tuple(out)


class LabelKind(StrEnum):
    HH = "hh"  # higher high
    LH = "lh"  # lower high
    EH = "eh"  # equal high
    HL = "hl"  # higher low
    LL = "ll"  # lower low
    EL = "el"  # equal low


@dataclass(frozen=True)
class StructureLabel:
    label: LabelKind
    pivot_kind: PivotKind
    index: int
    pivot_open_ms: int
    confirmed_at_ms: int  # the label exists from this time on, never earlier
    price: float
    previous_index: int
    previous_price: float
    source_fingerprint: str


_LABELS = {PivotKind.HIGH: (LabelKind.HH, LabelKind.LH, LabelKind.EH),
           PivotKind.LOW: (LabelKind.HL, LabelKind.LL, LabelKind.EL)}


def structure_labels(series: Series, left: int = 2, right: int = 2) -> tuple[StructureLabel, ...]:
    """HH/LH/EH and HL/LL/EL of every confirmed pivot against the previous confirmed pivot of the SAME kind.

    Built on find_pivots (no second swing algorithm); strict float comparison, no tolerance. The first pivot of each
    kind is a baseline and gets no label. A label is available at its own pivot's confirmation time, listed in
    confirmation order, and never changed afterwards (a prefix gives exactly the leading labels of the full series).
    """
    previous: dict[PivotKind, Pivot] = {}
    out: list[StructureLabel] = []
    for p in find_pivots(series, left, right):
        before = previous.get(p.kind)
        previous[p.kind] = p
        if before is None:
            continue
        up, down, same = _LABELS[p.kind]
        label = up if p.price > before.price else down if p.price < before.price else same
        out.append(StructureLabel(label, p.kind, p.index, p.pivot_open_ms, p.confirmed_at_ms, p.price, before.index,
                                  before.price, series.fingerprint))
    return tuple(out)
