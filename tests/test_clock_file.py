"""The trusted-time file (D-039): offline, fake clocks, a temporary folder."""
import inspect

import pytest

from tradeplat.api import main
from tradeplat.market_data.clock_file import ClockFileTime, save
from tradeplat.market_data.closure import MAX_OFFSET_AGE_MS, ClockOffset
from tradeplat.market_data.trusted_clock import ClockRefusal

T = 1_700_000_000_000


class Clock:
    def __init__(self, now=T):
        self.now = now

    def __call__(self):
        return self.now


def test_a_saved_measurement_gives_exchange_time_until_it_is_too_old(tmp_path):
    path, clock = tmp_path / "c", Clock()
    supplier = ClockFileTime(path, local_ms=clock)
    assert supplier() is None  # nothing measured yet
    save(ClockOffset(500, T), path)
    assert supplier() == T + 500
    clock.now = T + MAX_OFFSET_AGE_MS
    assert supplier() == clock.now + 500
    clock.now += 1
    assert supplier() is ClockRefusal.OFFSET_NOT_TRUSTED


def test_a_clock_moved_backwards_is_refused(tmp_path):
    path, clock = tmp_path / "c", Clock(T + 60_000)
    save(ClockOffset(0, T), path)
    supplier = ClockFileTime(path, local_ms=clock)
    assert supplier() == clock.now
    clock.now = T + 30_000
    assert supplier() is ClockRefusal.LOCAL_CLOCK_BACKWARDS


@pytest.mark.parametrize("text", [
    "", "{", "[]", "null", '{"offset_ms": 1}', '{"offset_ms": true, "measured_at_ms": 1}',
    '{"offset_ms": 1.5, "measured_at_ms": 1}', '{"offset_ms": "1", "measured_at_ms": 1}', "[" * 5_000,
])
def test_a_damaged_file_means_no_time(tmp_path, text):
    (tmp_path / "c").write_text(text, encoding="utf-8")
    assert ClockFileTime(tmp_path / "c", local_ms=Clock())() is None


def test_an_unwritable_location_does_not_raise(tmp_path):
    save(ClockOffset(0, T), tmp_path / "no-such-folder" / "c")


def test_the_served_app_uses_the_file():
    assert "app = create_app(trusted_time=ClockFileTime())" in inspect.getsource(main)
