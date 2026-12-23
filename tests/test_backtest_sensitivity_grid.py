"""M6-S8-B grid expansion tests."""
import dataclasses
import decimal

import pytest

from tests.test_strategies_trend import S
from tests.test_strategies_trend import cfg as tcfg
from tradeplat.backtest import sensitivity_grid as sg

BASE = tcfg()  # ema_fast=3, ema_slow=6, rsi_upper=80.0


def grid(parameters, mode=sg.ONE_AT_A_TIME, cap=100, base=BASE):
    return sg.expand(sg.SensitivityGridConfig.of(base, parameters, mode, cap), S)


def changes(g):
    return [e.requested_as[0] for e in g.entries]


def refused(code, fn):
    with pytest.raises(sg.GridError) as e:
        fn()
    assert e.value.code == code


def test_one_at_a_time_is_the_base_plus_each_single_change():
    g = grid({"rsi_upper": [85.0, 75.0], "ema_fast": [4]})
    assert changes(g) == [(), (("ema_fast", 4),), (("rsi_upper", 85.0),), (("rsi_upper", 75.0),)]
    assert g.entries[0].config == BASE and g.base_fingerprint == BASE.config_hash
    assert g.entries[1].config == tcfg(ema_fast=4) and g.entries[1].fingerprint == tcfg(ema_fast=4).config_hash
    assert g.requested == 4 and all(e.code == "valid" for e in g.entries)


def test_full_grid_is_the_cartesian_product_plus_the_base():
    g = grid({"rsi_upper": [85.0, 75.0], "ema_fast": [4, 5]}, sg.FULL_GRID)
    assert changes(g)[1:] == [(("ema_fast", a), ("rsi_upper", b)) for a in (4, 5) for b in (85.0, 75.0)]
    assert len(g.entries) == 5 and g.parameters == (("ema_fast", (4, 5)), ("rsi_upper", (85.0, 75.0)))


def test_duplicates_collapse_and_keep_their_provenance():
    g = grid({"ema_fast": [3, 4, 4]})  # 3 is the base value
    assert [len(e.requested_as) for e in g.entries] == [2, 2] and g.requested == 4
    assert g.entries[0].requested_as == ((), (("ema_fast", 3),))


def test_refused_combinations_stay_with_a_type_only_diagnostic_and_their_own_identity():
    g = grid({"ema_fast": [4, 9, 0, "x"]})  # 9 >= ema_slow, 0 is not a period, "x" is not a number
    bad = [e for e in g.entries if e.code == "invalid_config"]
    assert len(bad) == 3 and all(e.config is None and e.error and " " not in e.error for e in bad)
    assert len({e.fingerprint for e in g.entries}) == 5 and g.requested == 5


@pytest.mark.parametrize("mode,size", [(sg.ONE_AT_A_TIME, 6), (sg.FULL_GRID, 7)])
def test_the_cap_counts_the_base_and_is_exact(mode, size):
    params = {"ema_fast": [2, 3, 4] if mode == sg.FULL_GRID else [1, 2, 3], "ema_slow": [8, 9]}
    assert grid(params, mode, size).requested == size
    refused("too_many_configs", lambda: grid(params, mode, size - 1))


def test_an_oversized_grid_is_refused_without_building_it(monkeypatch):
    monkeypatch.setattr(sg, "product", lambda *a: pytest.fail("the product must not be built"))
    huge = {name: list(range(1, 1001)) for name in ("ema_fast", "ema_slow", "rsi_period", "atr_period")}
    refused("too_many_configs", lambda: grid(huge, sg.FULL_GRID, 10_000))  # 10^12 combinations


def test_malformed_grids_and_bases_are_refused():
    for parameters in ({}, {"ema_fast": []}, {"nope": [1]}, {"strategy_version": ["2"]}, {"ema_fast": 4},
                       {"rsi_upper": [float("nan")]}, {"ema_fast": [object()]}, {1: [2]}, [("ema_fast", [4])]):
        refused("invalid_grid", lambda p=parameters: grid(p))
    for mode, cap in (("random", 10), (sg.FULL_GRID, 0), (sg.FULL_GRID, True), (sg.FULL_GRID, 10.0)):
        refused("invalid_grid", lambda m=mode, c=cap: grid({"ema_fast": [4]}, m, c))
    refused("invalid_grid", lambda: sg.SensitivityGridConfig(BASE, (("rsi_upper", (1.0,)), ("ema_fast", (4,))),
                                                             sg.FULL_GRID, 10))  # unsorted
    refused("invalid_base", lambda: grid({"ema_fast": [4]}, base=dataclasses.replace(BASE, strategy_version="2")))


def test_deterministic_order_independent_and_inputs_untouched():
    values = [85.0, 75.0]
    parameters = {"rsi_upper": values, "ema_fast": [4]}
    a = grid(parameters)
    with decimal.localcontext() as c:
        c.prec = 2
        assert grid({"ema_fast": [4], "rsi_upper": [85.0, 75.0]}) == a
    assert grid(parameters).fingerprint == a.fingerprint and parameters == {"rsi_upper": [85.0, 75.0], "ema_fast": [4]}
    values.append(1.0)
    assert a.parameters[1] == ("rsi_upper", (85.0, 75.0))
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.mode = sg.FULL_GRID  # type: ignore[misc]
    same = {"rsi_upper": [85.0, 75.0], "ema_fast": [4]}
    others = [grid({"rsi_upper": [75.0, 85.0], "ema_fast": [4]}), grid({"ema_fast": [4]}), grid(same, cap=99),
              grid(same, sg.FULL_GRID)]
    assert len({a.fingerprint, *(o.fingerprint for o in others)}) == 5


def test_list_values_are_frozen_into_the_configuration():
    weights = [[n, w] for n, w in BASE.weights]
    g = grid({"weights": [weights]})
    assert len(g.entries) == 1 and g.requested == 2  # same as the base once frozen to tuples


def test_the_fingerprint_covers_the_declared_values_and_each_diagnostic():
    a = grid({"ema_fast": [4, 9]})
    swapped = dataclasses.replace(a, parameters=(("ema_fast", (9, 4)),))
    renamed = dataclasses.replace(a, entries=(*a.entries[:-1], dataclasses.replace(a.entries[-1], error="TypeError")))
    moved = dataclasses.replace(a, entries=(*a.entries[:-1], dataclasses.replace(a.entries[-1], requested_as=((),))))
    assert len({a.fingerprint, swapped.fingerprint, renamed.fingerprint, moved.fingerprint}) == 4


def test_the_strategys_own_validator_is_applied_to_every_combination():
    class Picky(type(S)):
        def validate_config(self, config):
            super().validate_config(config)
            if config.ema_fast == 4:
                raise ValueError("refused by the strategy")

    g = sg.expand(sg.SensitivityGridConfig.of(BASE, {"ema_fast": [4, 5]}, sg.ONE_AT_A_TIME, 10), Picky())
    assert [e.code for e in g.entries] == ["valid", "invalid_config", "valid"]
