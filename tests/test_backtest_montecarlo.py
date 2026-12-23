"""M6-S9-B sampler tests. All trade values are hand-written and synthetic: no performance meaning."""
import decimal
from decimal import Decimal as D
from itertools import count

import pytest

from tradeplat.backtest import montecarlo as mc
from tradeplat.strategies.canonical import sha256_hex

FOLDS = [[D(10), D(-20), D(5)], [D(100), D(-1)]]


def cfg(method=mc.IID, paths=20, seed=7, **kw):
    kw.setdefault("block_length", None if method == mc.IID else 2)
    return mc.MonteCarloConfig(method, seed, paths, kw.pop("max_paths", 1000), **kw)


def run(folds=FOLDS, capital="1000", config=None, fp="src"):
    return mc.simulate(folds, D(capital), fp, config or cfg())


def force(monkeypatch, draws):
    it = iter(draws)
    monkeypatch.setattr(mc, "_words", lambda *a: lambda: next(it))


def test_iid_path_by_hand(monkeypatch):
    force(monkeypatch, [1, 0, 3, 1, 1])  # pool: 10 -20 5 100 -1  ->  -20 10 100 -20 -20
    r = run(config=cfg(paths=1))
    # equity 980 990 1090 1070 1050; peak 1000 then 1090; dd = max(20/1000, 40/1090)
    assert r.paths == (mc.Path(D("0.05"), D("0.03669724770642201834862385321"), False),)
    assert (r.status, r.source_trades, r.fold_trades, r.loss_paths, r.ruin_paths) == ("ok", 5, (3, 2), 0, 0)


def test_blocks_wrap_inside_their_own_fold(monkeypatch):
    force(monkeypatch, [2, 1, 1])  # fold 1: block(start 2) 5,10 then start 1 -> -20; fold 2: start 1 -> -1,100
    seen = []
    real = mc._path
    monkeypatch.setattr(mc, "_path", lambda pnl, cap: seen.append(pnl) or real(pnl, cap))
    run(config=cfg(mc.BLOCK, paths=1))
    assert seen == [[5, 10, -20, -1, 100]]


def test_every_path_keeps_the_source_length_and_folds_stay_apart(monkeypatch):
    seen = []
    real = mc._path
    monkeypatch.setattr(mc, "_path", lambda pnl, cap: seen.append(pnl) or real(pnl, cap))
    for method, length in ((mc.IID, None), (mc.BLOCK, 1), (mc.BLOCK, 2), (mc.BLOCK, 9)):
        seen.clear()
        run(config=cfg(method, block_length=length))
        assert {len(p) for p in seen} == {5}
        if method == mc.BLOCK:
            assert all(set(p[:3]) <= {10, -20, 5} and set(p[3:]) <= {100, -1} for p in seen)


def test_block_as_long_as_the_fold_only_rotates_it_and_is_flagged():
    r = run([[D(10), D(-20), D(5)]], config=cfg(mc.BLOCK, block_length=3))
    assert r.degenerate_blocks and {p.net_return for p in r.paths} == {D("-0.005")}
    assert run([[D(1)] * 3], config=cfg(mc.BLOCK, block_length=7)).degenerate_blocks
    assert not run([[D(1)] * 3, []], config=cfg(mc.BLOCK)).degenerate_blocks and not run().degenerate_blocks


def test_seeded_repeatable_independent_of_context_and_of_other_paths():
    a = run()
    with decimal.localcontext() as c:
        c.prec = 2
        assert run() == a
    assert run(config=cfg(paths=5)).paths == a.paths[:5]
    assert run(config=cfg(seed=8)).paths != a.paths and run(fp="other").paths != a.paths
    assert len(set(a.paths)) > 1


def test_rejection_sampling_has_no_modulo_bias():
    words = iter([mc._SPACE - 1, mc._SPACE - mc._SPACE % 3, 4])
    assert mc._below(3, lambda: next(words)) == 1
    top = mc._SPACE - mc._SPACE % 3 - 1
    assert mc._below(3, lambda: top) == top % 3
    counts = count()
    assert [mc._below(4, lambda: next(counts)) for _ in range(8)] == [0, 1, 2, 3, 0, 1, 2, 3]


def test_ruin_is_permanent_even_after_recovery():
    assert mc._path([mc.Fraction(-100), mc.Fraction(500)], mc.Fraction(100)) == (4, 1, True)
    assert mc._path([mc.Fraction(-99)], mc.Fraction(100))[2] is False
    r = run([[D(-100), D(-100)]], "100")
    assert r.ruin_paths == 20 == r.loss_paths and r.net_return.minimum == r.net_return.maximum == D(-2)
    assert r.trade_close_drawdown.maximum == D(2)


def test_all_wins_and_all_losses():
    win = run([[D(1), D(1)]])
    assert win.loss_paths == 0 and win.trade_close_drawdown.maximum == 0
    lose = run([[D(-1), D(-1)]])
    assert lose.loss_paths == 20 and lose.ruin_paths == 0 and lose.net_return.maximum == D("-0.002")


def test_nearest_rank_percentiles_by_hand():
    d = mc._distribution([mc.Fraction(i) for i in range(20, 0, -1)])
    assert d.percentiles == ((5, 1), (25, 5), (50, 10), (75, 15), (95, 19)) and (d.minimum, d.maximum) == (1, 20)
    assert mc._distribution([mc.Fraction(1), mc.Fraction(2), mc.Fraction(3)]).percentiles[2] == (50, 2)


@pytest.mark.parametrize("folds,minimum", [([], 2), ([[], []], 2), ([[D(1)]], 2), ([[D(1)], [D(2)]], 3)])
def test_too_few_trades_give_no_statistics(folds, minimum):
    r = run(folds, config=cfg(min_trades=minimum))
    assert r.status == "insufficient_sample" and r.paths == () and r.net_return is None and r.ruin_paths is None


def test_refusals():
    for bad, code in [(dict(paths=0), "invalid_config"), (dict(seed=True), "invalid_config"),
                      (dict(seed=1.5), "invalid_config"), (dict(min_trades=1), "invalid_config"),
                      (dict(block_length=2), "invalid_config"), (dict(method="x"), "invalid_config"),
                      (dict(method=mc.BLOCK, block_length=0), "invalid_config"),
                      (dict(method=mc.BLOCK, block_length=None), "invalid_config"),
                      (dict(paths=11, max_paths=10), "too_many_paths")]:
        with pytest.raises(mc.MonteCarloError) as e:
            cfg(**bad)
        assert e.value.code == code, bad
    assert cfg(paths=10, max_paths=10).paths == 10
    bad_inputs = [(FOLDS, "0", "s"), (FOLDS, "1", ""), ([[D("NaN"), D(1)]], "1", "s"), ([[1.5]], "1", "s")]
    for folds, capital, fp in bad_inputs:
        with pytest.raises(mc.MonteCarloError) as e:
            mc.simulate(folds, D(capital), fp, cfg())
        assert e.value.code == "invalid_input"


def test_successive_draws_differ_and_a_flat_path_is_not_a_loss():
    word = mc._words(cfg(), "s", 0)
    assert len({word() for _ in range(5)}) == 5
    assert run([[D(0), D(0)]]).loss_paths == 0


def test_each_part_of_the_stream_identity_changes_the_stream():
    def first(config=None, fp="s", path=0):
        return mc._words(config or cfg(), fp, path)()

    streams = [first(), first(cfg(mc.BLOCK, block_length=1)), first(cfg(mc.BLOCK, block_length=2)),
               first(cfg(seed=8)), first(fp="t"), first(path=1)]
    assert len(set(streams)) == len(streams)
    assert first(cfg(paths=3)) == first()  # the path count is not part of it


def test_a_path_does_not_depend_on_the_order_paths_are_generated():
    forward = [mc._words(cfg(), "s", i)() for i in range(4)]
    assert [mc._words(cfg(), "s", i)() for i in reversed(range(4))] == forward[::-1]


def test_results_round_half_even_at_28_digits_and_leave_the_callers_context_alone():
    tie = mc.Fraction(10**28 + 5, 10**28)  # 29 digits ending in 5: half-even goes down
    with decimal.localcontext() as c:
        c.prec, c.rounding = 3, decimal.ROUND_UP
        c.clear_flags()
        d = mc._distribution([tie, tie])
        assert d.minimum == D("1.000000000000000000000000000") and not any(c.flags.values()) and c.prec == 3


def test_the_stream_identity_is_pinned():
    # changing this list changes every stored result: bump MONTECARLO_VERSION with it
    assert mc._words(cfg(), "s", 3)() == int(sha256_hex([1, "iid", None, 7, "s", 3, 0]), 16)
    assert mc._words(cfg(mc.BLOCK), "s", 0)() == int(sha256_hex([1, "block", 2, 7, "s", 0, 0]), 16)
