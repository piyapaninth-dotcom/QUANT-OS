"""Analytics errors. Everything derives from ValueError so a caller can catch one type; nothing is ever repaired."""


class AnalyticsError(ValueError):
    """Base class: the input or parameters cannot be used, and nothing was computed."""


class InvalidSeries(AnalyticsError):
    """The candles are not a clean series (empty, mixed identity, unsorted, duplicated, misaligned, invalid values,
    not closed at as_of_ms, or not representable as finite floats)."""


class MissingTrustedTime(InvalidSeries):
    """as_of_ms is missing or not a plain non-negative integer: closure cannot be judged, so nothing is accepted."""


class GapInSeries(InvalidSeries):
    """Consecutive candles are not adjacent on the time grid. `gaps` lists (previous_open_ms, next_open_ms) pairs."""

    def __init__(self, message: str, gaps: tuple[tuple[int, int], ...]) -> None:
        super().__init__(message)
        self.gaps = gaps


class InvalidParameter(AnalyticsError):
    """An indicator parameter is out of range (for example a period that is not a positive integer)."""
