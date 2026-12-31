"""The trusted-time file (D-039): offline, fake clocks, a temporary folder."""
import inspect
import os
import subprocess
import sys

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


def make(path, clock, mono=None):
    return ClockFileTime(path, local_ms=clock, mono_ms=mono or (lambda: clock.now))  # by default they agree


def saved(offset, path, mono=T):
    save(offset, path, mono_ms=lambda: mono)


def test_a_saved_measurement_gives_exchange_time_until_it_is_too_old(tmp_path):
    path, clock = tmp_path / "c", Clock()
    supplier = make(path, clock)
    assert supplier() is None  # nothing measured yet
    saved(ClockOffset(500, T), path)
    assert supplier() == T + 500
    clock.now = T + MAX_OFFSET_AGE_MS
    assert supplier() == clock.now + 500
    clock.now += 1
    assert supplier() is ClockRefusal.OFFSET_NOT_TRUSTED


def test_a_clock_moved_backwards_is_refused(tmp_path):
    path, clock = tmp_path / "c", Clock(T + 60_000)
    saved(ClockOffset(0, T), path)
    supplier = make(path, clock)
    assert supplier() == clock.now
    clock.now = T + 30_000
    assert supplier() is ClockRefusal.LOCAL_CLOCK_BACKWARDS


@pytest.mark.parametrize("jump", [-300_000, -3_000, 3_000, 300_000])
def test_a_changed_computer_clock_is_refused_even_by_a_fresh_reader(tmp_path, jump):
    clock, mono = Clock(T + 400_000), Clock(T + 400_000)
    saved(ClockOffset(0, T), tmp_path / "c")
    clock.now += jump
    assert make(tmp_path / "c", clock, mono)() is ClockRefusal.OFFSET_NOT_TRUSTED


def test_a_restarted_computer_is_refused(tmp_path):
    saved(ClockOffset(0, T), tmp_path / "c", mono=9_000_000)
    assert make(tmp_path / "c", Clock(T + 1_000), lambda: 1_000)() is ClockRefusal.OFFSET_NOT_TRUSTED


@pytest.mark.parametrize("text", [
    "", "{", "[]", "null", '{"offset_ms": 1}', '{"offset_ms": true, "measured_at_ms": 1}',
    '{"offset_ms": 1.5, "measured_at_ms": 1}', '{"offset_ms": "1", "measured_at_ms": 1}', "[" * 5_000,
])
def test_a_damaged_file_means_no_time(tmp_path, text):
    (tmp_path / "c").write_text(text, encoding="utf-8")
    assert make(tmp_path / "c", Clock())() is None


def test_an_unwritable_location_does_not_raise(tmp_path):
    save(ClockOffset(0, T), tmp_path / "no-such-folder" / "c")


def test_the_served_app_uses_the_file():
    assert "app = create_app(trusted_time=ClockFileTime())" in inspect.getsource(main)


def test_state_dir_moves_both_written_files(tmp_path):
    code = ("from tradeplat.market_data import clock_file, network_cli;"
            "print(clock_file.PATH.parent); print(network_cli.ID_PATH.parent)")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "STATE_DIR": str(tmp_path)},  # noqa: S603
                         capture_output=True, text=True, check=True).stdout.split("\n")
    assert out[:2] == [str(tmp_path), str(tmp_path)]
