"""M6-S7-B window tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
import decimal

import pytest

from tests.test_backtest_dataset import T0, H, bar, build
from tradeplat.backtest.walkforward import EXPANDING, ROLLING, WalkForwardConfig, WalkForwardError, make_windows


def config(mode=ROLLING, train=8, validation=4, test=4, min_history=1, **kw):
    return WalkForwardConfig(mode, train, validation, test, min_history, **kw)


def data(n=24, **kw):
    return build([bar(i) for i in range(n)], **kw)


def spans(result, name):
    return [(getattr(f, name).start, getattr(f, name).stop) for f in result.folds]


def close(i):
    return T0 + (i + 1) * H  # bar i closes one hour after it opens


def test_rolling_hand_calculated():
    r = make_windows(data(), config())
    assert spans(r, "train") == [(0, 8), (4, 12), (8, 16)]
    assert spans(r, "validation") == [(8, 12), (12, 16), (16, 20)]
    assert spans(r, "test") == [(12, 16), (16, 20), (20, 24)] and r.unused_trailing == 0
    first = r.folds[0]
    assert (first.train.last_close, first.validation.first_close) == (close(7), close(8))  # boundary bar stays earlier
    assert (first.validation.last_close, first.test.first_close) == (close(11), close(12))
    assert first.test.last_close == close(15) and first.test.warmup_first_close is None
    assert [f.index for f in r.folds] == [0, 1, 2]


def test_expanding_keeps_the_training_start():
    r = make_windows(data(), config(EXPANDING))
    assert spans(r, "train") == [(0, 8), (0, 12), (0, 16)]
    assert spans(r, "test") == [(12, 16), (16, 20), (20, 24)]


def test_embargo_bars_are_scored_by_nothing_and_leave_a_reported_tail():
    r = make_windows(data(), config(embargo=2))
    assert spans(r, "validation") == [(8, 12), (12, 16)] and spans(r, "test") == [(14, 18), (18, 22)]
    assert r.unused_trailing == 2


def test_warmup_precedes_every_segment_and_shifts_the_first_fold():
    r = make_windows(data(), config(warmup=3, min_history=4))
    f = r.folds[0]
    assert [(s.warmup_start, s.start) for s in (f.train, f.validation, f.test)] == [(0, 3), (8, 11), (12, 15)]
    assert f.train.warmup_first_close == close(0) and f.validation.warmup_first_close == close(8)
    assert spans(r, "test") == [(15, 19), (19, 23)] and r.unused_trailing == 1


@pytest.mark.parametrize("n,folds,unused", [(16, 1, 0), (19, 1, 3), (20, 2, 0), (27, 3, 3)])
def test_a_partial_trailing_window_is_never_evaluated(n, folds, unused):
    r = make_windows(data(n), config())
    assert (len(r.folds), r.unused_trailing) == (folds, unused)


def refused(code, fn):
    with pytest.raises(WalkForwardError) as e:
        fn()
    assert e.value.code == code


def test_refusals_are_coded():
    refused("insufficient_warmup", lambda: config(warmup=2, min_history=4))
    refused("insufficient_data", lambda: make_windows(data(15), config()))
    gapped = build([bar(i) for i in range(30) if i != 5], allow_gaps=True)
    refused("incomplete_data", lambda: make_windows(gapped, config()))
    for bad in (dict(mode="random"), dict(train=1), dict(validation=1), dict(test=1), dict(min_history=0),
                dict(warmup=-1), dict(embargo=-1), dict(train=8.0), dict(test=True)):
        refused("invalid_config", lambda bad=bad: config(**bad))


def test_later_data_never_moves_an_earlier_fold():
    short, long = make_windows(data(20), config()), make_windows(data(40), config())
    assert [(f.train, f.validation, f.test) for f in short.folds] == [
        (f.train, f.validation, f.test) for f in long.folds[:2]]
    assert all(f.train.stop <= f.validation.start and f.validation.stop <= f.test.start for f in long.folds)
    tests = spans(long, "test")
    assert all(a[1] == b[0] for a, b in zip(tests, tests[1:], strict=False))


def test_fingerprints_are_deterministic_and_cover_the_inputs():
    base = make_windows(data(), config())
    with decimal.localcontext() as c:
        c.prec = 3
        assert make_windows(data(), config()) == base
        assert [f.fingerprint for f in make_windows(data(), config()).folds] == [f.fingerprint for f in base.folds]
    others = [make_windows(data(25), config()), make_windows(data(), config(EXPANDING)),
              make_windows(data(), config(min_history=1, warmup=1)), make_windows(data(), config(embargo=1))]
    prints = [f.fingerprint for r in (base, *others) for f in r.folds]
    assert len(set(prints)) == len(prints)
    assert config().fingerprint != config(min_history=2, warmup=1).fingerprint


def test_expanding_training_starts_after_the_warmup():
    r = make_windows(data(), config(EXPANDING, warmup=3))
    assert spans(r, "train") == [(3, 11), (3, 15)] and r.folds[1].train.warmup_start == 0
