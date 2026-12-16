import json
import math
import random
from pathlib import Path
from statistics import NormalDist

import jsonschema
import pytest

from conftest import replay_probe_events
from codegreen import schemas
from codegreen.analysis import attribution as at
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config

S = 10**9
KW = {"ci_blocks": 5, "ci_level": 0.95, "max_outside_fraction": 0.1}
SERIES = [(0, 0.0), (S, 10.0), (2 * S, 30.0)]
ROOT = Path(__file__).parents[1]


def smp(t, leaf, tid=1, name="main", *above):
    return (t, tid, name, (*above, leaf))


def run(series, samples, **kw):
    return at.sampled_energy(series, samples, **{**KW, **kw})


def self_sum(r, key):
    return sum(m[key] for m in r["methods"].values())


def valid(doc, name):
    return jsonschema.Draft202012Validator(schemas.load(name)).is_valid(json.loads(json.dumps(doc)))


def test_identity_holds_for_raw_and_dynamic_energy_and_static_closes_it():
    samples = [smp(1, "a", 1, "main", "m"), smp(2, "b", 1, "main", "m"), smp(S + 1, "a", 1, "main", "m"), smp(2 * S + 5, "a")]
    r = run(SERIES, samples, idle_w=2.0)
    run_ = r["run"]
    assert run_["energy_j"] == 30.0 and run_["static_j"] == 4.0 and run_["dyn_j"] == 26.0 and run_["samples_outside"] == 1
    assert run_["flags"] == [at.SAMPLES_OUTSIDE_WINDOW] and at.A_SPLIT in run_["assumptions"] and at.A_UNTIMED not in run_["assumptions"]
    assert self_sum(r, "self_raw_j") + run_["unattributed_j"] == pytest.approx(30.0)
    assert self_sum(r, "self_dyn_j") + run_["unattributed_dyn_j"] == pytest.approx(26.0)
    assert run_["dyn_j"] + run_["static_j"] == pytest.approx(run_["energy_j"])
    a, b, m = (r["methods"][n] for n in "abm")
    assert (a["self_raw_j"], b["self_raw_j"]) == (25.0, 5.0) and a["self_dyn_j"] == pytest.approx(8 / 2 + 18)
    assert m["self_raw_j"] == 0.0 and m["total_raw_j"] == 30.0 and m["total_samples"] == 3 and a["samples"] == 2
    assert a["self_share"] == pytest.approx((4 + 18) / 26)


@pytest.mark.parametrize("seed", range(4))
def test_identity_holds_when_dynamic_energy_nearly_cancels(seed):
    rng, n, dt = random.Random(seed), 20000, 10**6
    series = [(0, 1e6)]
    for k in range(n):
        series.append(((k + 1) * dt, series[-1][1] + 0.2 + rng.gauss(0, 0.05)))
    idle = (series[-1][1] - series[0][1]) / (n * dt / S)
    samples = [(k * dt + 1, 1, "main", (rng.choice("abcdefgh"),)) for k in range(n) if rng.random() < 0.9]
    r = run(series, samples, idle_w=idle, ci_blocks=10)["run"]
    assert abs(r["dyn_j"]) < 1e-6 * r["abs_dyn_j"] and r["negative_dyn_intervals"] > 0


def test_parallel_threads_split_the_interval_by_sample_count_and_never_exceed_the_total():
    samples = [smp(1, "f", 1), smp(2, "f", 1), smp(3, "g", 2, "worker")]
    r = run([(0, 0.0), (S, 9.0)], samples, idle_w=0.0)
    assert (r["methods"]["f"]["self_raw_j"], r["methods"]["g"]["self_raw_j"]) == (6.0, 3.0)
    assert sum(m["self_share"] for m in r["methods"].values()) == pytest.approx(1.0)
    assert r["run"]["unattributed_j"] == 0.0


def test_sample_periods_weight_the_split_and_mixed_weights_fail_loud():
    r = run([(0, 0.0), (S, 10.0)], [(1, 1, "m", ("fast",), 3), (2, 2, "w", ("slow",), 1)])
    assert (r["methods"]["fast"]["self_raw_j"], r["methods"]["slow"]["self_raw_j"]) == (7.5, 2.5)
    assert r["methods"]["fast"]["samples"] == 1
    with pytest.raises(ValueError, match="mix weighted"):
        run(SERIES, [(1, 1, "m", ("a",), 3), smp(2, "b")])
    with pytest.raises(ValueError, match="positive"):
        run(SERIES, [(1, 1, "m", ("a",), 0)])


def test_a_sleeping_thread_without_samples_gets_nothing_and_an_empty_interval_is_unattributed():
    r = run(SERIES, [smp(1, "busy")], idle_w=1.0)
    assert "sleeper" not in r["methods"] and r["methods"]["busy"]["self_raw_j"] == 10.0
    assert r["run"]["unattributed_j"] == 20.0 and r["run"]["unattributed_dyn_j"] == pytest.approx(19.0)


def test_recursion_counts_total_energy_once_per_sample():
    r = run([(0, 0.0), (S, 4.0)], [(1, 1, "main", ("A", "B", "A")), (2, 1, "main", ("A", "B"))])
    assert r["methods"]["A"]["total_raw_j"] == 4.0 and r["methods"]["A"]["self_raw_j"] == 2.0
    assert r["methods"]["B"]["total_raw_j"] == 4.0 and r["methods"]["B"]["self_raw_j"] == 2.0 and r["methods"]["A"]["total_samples"] == 2


def test_a_decreasing_series_stays_signed_and_invalidates_the_result():
    r = run([(0, 2.0), (10, 1.0), (20, 4.0)], [smp(5, "m"), smp(15, "m")])
    assert r["methods"]["m"]["self_raw_j"] == pytest.approx(2.0) and r["run"]["energy_j"] == 2.0
    assert (r["run"]["valid"], r["run"]["invalid_reason"], r["run"]["negative_intervals"]) == (False, "negative_energy", 1)
    ok = run([(0, 0.0), (10, 1.0)], [smp(5, "m")])
    assert (ok["run"]["valid"], ok["run"]["invalid_reason"], ok["run"]["negative_intervals"]) == (True, None, 0)


def test_dynamic_energy_below_idle_is_signed_and_counted():
    r = run([(0, 0.0), (S, 1.0)], [smp(1, "m")], idle_w=3.0)
    assert r["methods"]["m"]["self_dyn_j"] == pytest.approx(-2.0) and r["run"]["negative_dyn_intervals"] == 1 and r["run"]["valid"]


def test_negative_dynamic_blocks_do_not_break_the_interval_or_shares():
    series = [(k * S, float(k * 10)) for k in range(6)]
    series[3] = (3 * S, 20.5)
    samples = [(k * S + 1, 1, "m", ("a" if k % 2 else "b",)) for k in range(5)] + [(k * S + 2, 1, "m", ("b",)) for k in range(5)]
    r = run(series, samples, idle_w=9.9)
    assert r["run"]["negative_intervals"] == 0 and len(r["methods"]["a"]["self_share_ci"]) == 2


def test_runtime_threads_are_bucketed_by_name_and_do_not_reach_methods():
    samples = [smp(1, "work"), (2, 7, "GC Thread#0", ("gc",)), (3, 8, "GC Thread#0", ("gc",)), (4, 9, "C2 CompilerThread0", ("jit",))]
    r = run([(0, 0.0), (S, 8.0)], samples, idle_w=0.0, runtime_thread_pattern=r"(GC Thread|C[12] CompilerThread)")
    assert set(r["methods"]) == {"work"} and r["methods"]["work"]["self_raw_j"] == 2.0
    assert r["run"]["runtime_threads"] == {"GC Thread#0": {"raw_j": 4.0, "dyn_j": 4.0}, "C2 CompilerThread0": {"raw_j": 2.0, "dyn_j": 2.0}}
    assert self_sum(r, "self_raw_j") + 6.0 + r["run"]["unattributed_j"] == pytest.approx(8.0)


def test_an_interval_holding_only_runtime_thread_samples_is_charged_to_them_not_unattributed():
    r = run([(0, 0.0), (S, 1.0), (2 * S, 3.0)], [(1, 1, "GC Thread#0", ()), smp(S + 1, "x")], runtime_thread_pattern="GC Thread")
    assert r["run"]["runtime_threads"] == {"GC Thread#0": {"raw_j": 1.0, "dyn_j": None}} and r["run"]["unattributed_j"] == 0.0
    assert r["methods"]["x"]["self_raw_j"] == 2.0 and r["methods"]["x"]["self_share"] == pytest.approx(2 / 3)


def test_without_idle_power_dynamic_fields_are_none_and_shares_use_raw_energy():
    r = run(SERIES, [smp(1, "a")])
    run_, a = r["run"], r["methods"]["a"]
    assert run_["dyn_j"] is None and run_["static_j"] is None and run_["unattributed_dyn_j"] is None and run_["abs_dyn_j"] is None
    assert a["self_dyn_j"] is None and a["total_dyn_j"] is None and a["self_share"] == pytest.approx(10 / 30)


def test_untimed_samples_use_one_run_level_interval():
    r = run(SERIES, [(None, 1, "main", ("a",)), (None, 1, "main", ("b",)), (None, 1, "main", ("b",))])
    assert r["run"]["untimed"] and at.A_UNTIMED in r["run"]["assumptions"] and r["methods"]["b"]["self_raw_j"] == 20.0 and r["run"]["unattributed_j"] == 0.0
    lo, hi = r["methods"]["a"]["self_share_ci"]
    p, h = 10 / 30, NormalDist().inv_cdf(0.975) * math.sqrt(10 / 30 * (20 / 30) / 3)
    assert (lo, hi) == (pytest.approx(p - h), pytest.approx(p + h)) and r["methods"]["a"]["self_share"] == pytest.approx(p)
    all_in_a = run([(0, 0.0), (S, 0.1), (3 * S, 0.3)], [(None, 1, "main", ("a",))] * 7, idle_w=1e-9)["methods"]["a"]
    assert all_in_a["self_share_ci"] == (pytest.approx(1.0), pytest.approx(1.0))
    with pytest.raises(ValueError, match="mix timed"):
        run(SERIES, [(None, 1, "main", ("a",)), smp(1, "b")])


def test_samples_at_the_window_start_count_and_at_its_end_fall_outside():
    r = run([(0, 0.0), (S, 1.0), (2 * S, 3.0)], [smp(0, "w"), smp(S, "x"), smp(2 * S, "y")])
    assert {k: v["self_raw_j"] for k, v in r["methods"].items()} == {"w": 1.0, "x": 2.0}
    assert r["run"]["samples_outside"] == 1 and r["run"]["flags"] == [at.SAMPLES_OUTSIDE_WINDOW]
    assert run([(0, 0.0), (S, 1.0)], [smp(1, "a")] * 10 + [smp(3 * S, "z")], max_outside_fraction=0.1)["run"]["flags"] == []


def test_misaligned_clocks_and_bad_inputs_fail_loud():
    with pytest.raises(ValueError, match="clocks not aligned"):
        run([(0, 0.0), (10, 1.0)], [smp(10**18, "m")])
    with pytest.raises(ValueError, match="at least two"):
        run([(0, 0.0)], [])
    with pytest.raises(ValueError, match="ci_blocks"):
        run(SERIES, [], ci_blocks=1)
    with pytest.raises(ValueError, match="without frames"):
        run(SERIES, [(1, 1, "main", ())])


def ci_run(per_interval: int):
    rng, n = random.Random(7), 20
    samples = [smp(k * S + 1 + j, "a" if rng.random() < 0.5 else "b") for k in range(n) for j in range(per_interval)]
    return run([(k * S, float(k)) for k in range(n + 1)], samples)["methods"]["a"]


def test_confidence_interval_shrinks_with_more_samples_and_covers_the_true_share():
    small, large = ci_run(4), ci_run(400)
    assert large["self_share_ci"][1] - large["self_share_ci"][0] < small["self_share_ci"][1] - small["self_share_ci"][0]
    assert large["self_share_ci"][0] <= 0.5 <= large["self_share_ci"][1]


def test_confidence_interval_is_centred_on_the_pooled_share_with_unequal_blocks():
    series = [(k * S, float(e)) for k, e in enumerate([0, 100, 101, 102, 103, 104])]
    samples = [smp(1, "a"), smp(2, "a"), smp(3, "a"), smp(4, "b")] + [smp(k * S + j, "b") for k in range(1, 5) for j in (1, 2, 3)] + [smp(k * S + 4, "a") for k in range(1, 5)]
    a = run(series, samples)["methods"]["a"]
    lo, hi = a["self_share_ci"]
    assert a["self_share"] == pytest.approx(76 / 104) and (lo + hi) / 2 == pytest.approx(a["self_share"]) and lo < a["self_share"] < hi


T_TABLE = [(0.975, 1, 12.706), (0.975, 2, 4.303), (0.975, 3, 3.182), (0.975, 4, 2.776), (0.975, 9, 2.262), (0.975, 19, 2.093), (0.95, 4, 2.132), (0.95, 9, 1.833),
           (0.995, 2, 9.925), (0.995, 3, 5.841), (0.995, 4, 4.604), (0.995, 9, 3.250), (0.9995, 9, 4.781)]


@pytest.mark.parametrize("p, df, expected", T_TABLE)
def test_t_quantile_matches_tabulated_values_at_95_and_99_percent_and_beyond(p, df, expected):
    assert at.t_quantile(p, df) == pytest.approx(expected, abs=6e-4)


def test_t_quantile_inverts_the_distribution_function_and_rejects_bad_input():
    for df in (1, 2, 5, 8, 30, 99):
        for p in (0.6, 0.9, 0.99):
            assert at.t_cdf(at.t_quantile(p, df), df) == pytest.approx(p, abs=1e-12)
    for bad in ((0.5, 3), (1.0, 3), (0.9, 0), (0.9, 2.5)):
        with pytest.raises(ValueError):
            at.t_quantile(*bad)


def test_a_higher_confidence_level_widens_the_interval():
    rng = random.Random(11)
    series = [(k * S, float(k)) for k in range(51)]
    samples = [smp(k * S + 1 + j, rng.choice("ab")) for k in range(50) for j in range(5)]
    width = {}
    for level in (0.95, 0.99):
        lo, hi = run(series, samples, ci_blocks=10, ci_level=level)["methods"]["a"]["self_share_ci"]
        width[level] = hi - lo
    assert width[0.99] / width[0.95] == pytest.approx(at.t_quantile(0.995, 9) / at.t_quantile(0.975, 9))


RUN5 = run([(0, 0.0), (5 * S, 40.0)], [smp(1, "m")], idle_w=2.0)["run"]


def wall(root_frames, other=()):
    return [(i, 1, "main", f) for i, f in enumerate(root_frames)] + [(i, 2, "w", f) for i, f in enumerate(other)]


def test_static_energy_follows_root_thread_wall_share_and_closes_the_run_energy():
    wall_s = wall([("m", "a"), ("m", "a"), ("m", "b"), ("m",)], other=[("w",)]) + [(7 * S, 1, "main", ("late",))]
    cpu_s = [(0, 1, "main", ("m", "a")), (1, 1, "main", ("m", "b")), (8 * S, 2, "w", ("w",))]
    r = at.static_energy(wall_s, cpu_s, RUN5, 1, S // 10, S // 10)
    assert r["flags"] == [] and r["static_j"] == 10.0 and "late" not in r["methods"]
    assert r["methods"]["a"]["static_self_j"] == 5.0 and r["methods"]["b"]["static_self_j"] == 2.5 and r["methods"]["m"]["static_self_j"] == 2.5
    assert r["methods"]["m"]["static_total_j"] == 10.0 and r["methods"]["w"]["static_self_j"] == 0.0 and r["unattributed_static_j"] == 0.0
    assert sum(m["static_self_j"] for m in r["methods"].values()) + r["unattributed_static_j"] == pytest.approx(10.0)
    assert RUN5["dyn_j"] + r["static_j"] == pytest.approx(RUN5["energy_j"])
    assert r["methods"]["a"]["wait_ns"] == pytest.approx(S // 10) and r["methods"]["w"]["wait_ns"] == S // 10


def test_static_energy_is_run_level_only_when_another_thread_ran_on_cpu():
    wall_s = wall([("a",), ("a",)], other=[("w",)])
    cpu_s = [(0, 1, "main", ("a",)), (0, 2, "w", ("w",))]
    r = at.static_energy(wall_s, cpu_s, RUN5, 1, S, S)
    assert r["flags"] == ["STATIC_RUN_LEVEL_ONLY"] and r["static_j"] == 10.0 and r["unattributed_static_j"] is None
    assert all(m["static_self_j"] is None and m["static_total_j"] is None for m in r["methods"].values())
    assert r["methods"]["a"]["wait_ns"] == S and r["methods"]["w"]["wait_ns"] == 0.0
    assert at.static_energy(wall_s, cpu_s, RUN5, 1, S, S, require_root_only=False)["methods"]["a"]["static_self_j"] == 10.0
    gc = (1, 3, "GC Thread#1", ("gc",))
    assert at.static_energy(wall_s, cpu_s + [gc], RUN5, 1, S, S, runtime_thread_pattern="GC Thread")["flags"] == ["STATIC_RUN_LEVEL_ONLY"]
    assert at.static_energy(wall_s, [cpu_s[0], gc], RUN5, 1, S, S, runtime_thread_pattern="GC Thread")["flags"] == []


def test_static_energy_needs_an_idle_calibrated_run_and_clamps_negative_wait():
    with pytest.raises(ValueError, match="idle power"):
        at.static_energy([], [], run(SERIES, [smp(1, "a")])["run"], 1, 1, 1)
    with pytest.raises(ValueError, match="one process window"):
        at.static_energy([], [], {**RUN5, "processes": 2}, 1, 1, 1)
    run1 = run([(0, 0.0), (S, 1.0)], [smp(1, "m")], idle_w=1.0)["run"]
    r = at.static_energy([(0, 1, "m", ("a",))], [(0, 1, "m", ("a",)), (1, 1, "m", ("a",))], run1, 1, 10, 10)
    assert r["methods"]["a"]["wait_ns"] == 0.0 and r["wait_clamped_ns"] == 10.0


def rec(name, **kw):
    base = {"name": name, "calls": 10, "child_calls": 0, "incl_wall_ns": 10**8, "excl_wall_ns": 10**8, "incl_cpu_ns": 10**8, "excl_cpu_ns": 10**8,
            "excl_we_j": 5.0, "excl_wt_ns": 10**8, "incl_we_j": 5.0, "incl_wt_ns": 10**8}
    return {**base, **kw}


PE = {"run_energy_j": 30.0, "run_duration_ns": 2 * S}


def test_probe_energy_sums_records_of_a_name_subtracts_idle_time_and_gives_run_shares():
    p = at.probe_energy([rec("f", excl_we_j=2.0, excl_wt_ns=S, incl_we_j=3.0, incl_wt_ns=S), rec("f", excl_we_j=4.0, excl_wt_ns=S, incl_we_j=6.0, incl_wt_ns=S), rec("g")], 1.5, **PE)
    assert p["f"]["calls"] == 20 and p["f"]["excl_we_j"] == 6.0
    assert p["f"]["excl_dyn_j"] == pytest.approx(6.0 - 1.5 * 2) and p["f"]["incl_dyn_j"] == pytest.approx(9.0 - 3.0)
    assert p["f"]["excl_share_raw"] == pytest.approx(6 / 30) and p["f"]["excl_share_dyn"] == pytest.approx(3 / 27)
    assert p["g"]["excl_dyn_j"] == pytest.approx(5.0 - 1.5 * 0.1)
    none = at.probe_energy([rec("f")], None, **PE)["f"]
    assert none["excl_dyn_j"] is None and none["excl_share_dyn"] is None and none["excl_share_raw"] == pytest.approx(5 / 30)
    assert at.probe_energy([rec("f", incl_cpu_ns=None), rec("f")], 1.0, **PE)["f"]["incl_cpu_ns"] is None


RULE = {"min_updates_per_call": 10, "max_probe_fraction": 0.1, "min_cpu_util": 0.9, "min_excl_segment_updates": 1, "min_ratio_ticks": 10}
COST = (100.0, 50.0)


def basis(p, default="auto", cost=COST, update_ns=10**5, idle=1.0):
    sampled = run(SERIES, [smp(1, "f")], idle_w=1.0)
    return at.choose_basis(sampled, at.probe_energy([p] if p else [], idle, **PE), update_ns, RULE, default_basis=default, probe_cost_ns=cost)["f"]


@pytest.mark.parametrize("p, kw, reason", [
    (rec("f"), {}, "rule_probe"),
    (None, {}, "no_probe"),
    (rec("f", incl_cpu_ns=None), {}, "no_thread_cpu"),
    (rec("f", incl_wall_ns=10**6), {}, "short_calls"),
    (rec("f", excl_wall_ns=10**5), {}, "short_segments"),
    (rec("f"), {"cost": None}, "no_probe_cost"),
    (rec("f"), {"cost": (10**7, 0.0)}, "probe_dominated"),
    (rec("f", incl_cpu_ns=5 * 10**7), {}, "low_cpu_util"),
    (rec("f"), {"default": "sampled"}, "default_sampled"),
])
def test_choose_basis_applies_each_branch_of_the_rule(p, kw, reason):
    r = basis(p, **kw)
    assert r["basis_reason"] == reason
    assert r["primary_basis"] == ("probe" if reason == "rule_probe" else "sampled")


def test_choose_basis_reports_both_bases_and_the_difference_of_their_run_shares():
    r = basis(rec("f", excl_we_j=11.0, excl_wt_ns=S))
    assert r["sampled_self_dyn_j"] == pytest.approx(9.0) and r["probe_excl_dyn_j"] == pytest.approx(10.0)
    assert r["basis_disagreement"] == pytest.approx(abs(10 / 28 - 9 / 28)) and r["sampled_self_share"] == pytest.approx(9 / 28)
    only = at.choose_basis(run(SERIES, [smp(1, "f")]), at.probe_energy([rec("g")], None, **PE), 1, RULE, default_basis="sampled")
    assert only["g"]["primary_basis"] is None and only["g"]["basis_disagreement"] is None and only["f"]["primary_basis"] == "sampled"
    with pytest.raises(ValueError, match="default_basis"):
        basis(rec("f"), default="both")
    forced = basis(rec("f", incl_cpu_ns=None), default="probe")
    assert forced["primary_basis"] == "probe" and forced["basis_reason"] == "forced_probe"


def test_basis_disagreement_compares_raw_shares_of_both_bases_when_only_one_has_idle_power():
    r = basis(rec("f", excl_we_j=11.0, excl_wt_ns=S), idle=None)
    assert r["probe_excl_dyn_j"] is None and r["basis_disagreement"] == pytest.approx(abs(11 / 30 - 10 / 30))
    raw = at.choose_basis(run(SERIES, [smp(1, "f")]), at.probe_energy([rec("f", excl_we_j=11.0)], 1.0, **PE), 1, RULE, default_basis="sampled")["f"]
    assert raw["basis_disagreement"] == pytest.approx(abs(11 / 30 - 10 / 30))


def test_concentration_of_a_known_vector():
    c = at.concentration([0.5, 0.3, 0.1, 0.1, 0.0])
    assert (c["n_functions"], c["k50"], c["k80"], c["k90"]) == (4, 1, 2, 3) and c["excluded_negative"] == {"count": 0, "mass": 0.0}
    assert c["top1"] == pytest.approx(0.5) and c["top3"] == pytest.approx(0.9) and c["hhi"] == pytest.approx(0.36) and c["n_eff"] == pytest.approx(1 / 0.36)
    n = at.concentration([0.6, -0.1, 0.4, -0.2])
    assert n["n_functions"] == 2 and n["top1"] == pytest.approx(0.6) and n["excluded_negative"] == {"count": 2, "mass": pytest.approx(-0.3)}
    with pytest.raises(ValueError):
        at.concentration([0.0, -1.0])


def test_concentration_matches_the_frozen_output_of_the_greenfactor_reference():
    """Expected values were computed once with GreenFactor experiments/analyses/final_analysis.py concentration() on this vector."""
    rng = random.Random(3)
    c = at.concentration([rng.random() ** 3 for _ in range(40)] + [0.0])
    assert (c["n_functions"], c["k50"], c["k80"], c["k90"]) == (40, 8, 15, 20)
    for k, v in {"top1": 0.09042518970267206, "top3": 0.23705098662594995, "hhi": 0.050994390079503495, "n_eff": 19.610000206707767}.items():
        assert c[k] == pytest.approx(v, rel=1e-12)


def test_config_carries_the_attribution_block_and_one_schema_file_per_version_key():
    cfg = load_config()
    a = cfg["attribution"]
    assert a["default_basis"] in at.BASES and a["ci_blocks"] >= 2 and set(a["basis_rule"]) == set(RULE) and a["static"]["root_thread_only"] is True and 0 <= a["max_outside_fraction"] < 1
    assert set(cfg["report"]["schemas"].values()) == {"2", "3"} and cfg["report"]["schemas"]["attribution"] == "3"
    files = {f.name.removesuffix(".schema.json") for f in (ROOT / "codegreen" / "schemas").glob("*.schema.json")}
    assert files == set(cfg["report"]["schemas"]) == set(schemas.names()) >= {"run", "measure", "project", "timeseries", "calibration", "validate", "cp_sum"}
    r = run(SERIES, [smp(1, "a")], idle_w=1.0, runtime_thread_pattern=a["runtime_thread_pattern"])
    assert r["methods"]["a"]["samples"] == 1


def test_schemas_are_valid_draft_2020_12_and_ship_as_package_data():
    for n in schemas.names():
        s = schemas.load(n)
        jsonschema.Draft202012Validator.check_schema(s)
        assert s["$schema"] == "https://json-schema.org/draft/2020-12/schema" and set(s.get("required", [])) <= set(s.get("properties", s.get("required", [])))
    for f in ("pyproject.toml", "setup.py", "MANIFEST.in"):
        assert "schemas" in (ROOT / f).read_text()
    assert "jsonschema" in (ROOT / "pyproject.toml").read_text()
    with pytest.raises(ValueError, match="unknown schema"):
        schemas.load("nope")


CP_META = {"schema_version": "2", "pid": 1, "marker_reads": "last_poll", "interval_ms": 1.0, "readings": 10, "failed_reads": 0, "partial_readings": 0, "first_ns": 0, "last_ns": 9,
     "max_gap_ns": 2, "affinity_cpus": 4, "sampler_affinity_cpus": 4, "sampler_cpu": None, "codegreen_cpu_ns": 1200000, "gap_threshold_ns": 2000000, "gaps_over_threshold": 0,
     "gap_hist": {"edges_ns": [4, 8, 16], "counts": [0, 0, 0, 0]}, "gap_indices": [], "registry": None, "concurrent_sessions": [],
     "providers": [{"name": "intel_rapl", "hardware_type": "cpu", "energy_source": "counter", "boundary_source": "counter", "update_interval_ms": 1.0,
                    "counter_group": "cpu_package", "rejected": 0, "held": 0, "lost": False, "lost_ns": 0, "domains": ["package-0"]}],
     "calibration": {"enabled": True, "pairs": 5000, "blocks": 9, "c_self_wall_ns": 1400.0, "c_child_wall_ns": 1400.0, "c_self_cpu_ns": 1400.0, "c_child_cpu_ns": 1400.0},
     "probe": {"thread_cpu": True, "process_cpu": True, "process_cpu_resolution_ns": 10**7, "energy_rate": True, "legacy_events": False}}
CP_LINE = {"schema_version": "2", "pid": 41, "os_tid": 42, "thread_name": "main", "name": "org.rb.Util.low", "file": "Util.java", "line": 12, "calls": 3, "child_calls": 1,
           "incl_wall_ns": 900, "excl_wall_ns": 700, "incl_cpu_ns": 800, "excl_cpu_ns": None, "excl_we_j": 1e-6, "excl_wt_ns": 650.5, "incl_we_j": None, "incl_wt_ns": None, "root_thread": True}
FN = {"exclusive_pct": 1.0, "verdict": "minor", "self_ratio": 0.5, "calls": 3, "energy_per_call_uj": 2.0, "file": "A.java", "quality": None}
META = {"schema_version": "2", "run_id": "abc", "started_at": "t", "ended_at": "t", "duration_total_s": 1.0, "hostname": "h"}


def test_cp_sum_project_function_and_static_documents_validate_and_violations_do_not():
    assert valid(CP_LINE, "cp_sum") and not valid({**CP_LINE, "calls": "3"}, "cp_sum") and not valid({k: v for k, v in CP_LINE.items() if k != "pid"}, "cp_sum")
    assert not valid({**CP_LINE, "extra": 1}, "cp_sum") and not valid({**CP_LINE, "schema_version": "1"}, "cp_sum")
    assert valid(FN, "project_function") and not valid({**FN, "calls": -1}, "project_function") and not valid({k: v for k, v in FN.items() if k != "verdict"}, "project_function")
    st = at.static_energy(wall([("a",)]), [(0, 1, "main", ("a",))], RUN5, 1, S, S)
    assert valid(st, "static") and valid(at.static_energy(wall([("a",)], [("w",)]), [(0, 1, "main", ("a",)), (0, 2, "w", ("w",))], RUN5, 1, S, S), "static")


def test_attribution_results_of_every_variant_validate():
    ends = [(0, 0.0), (S, 1.0)]
    docs = {"noidle": run(ends, [smp(1, "f")]), "untimed": run(ends, [(None, 1, "m", ("f",))]), "empty": run(ends, []), "floattime": run([(0.0, 0.0), (1e9, 1.0)], [(1.0, 1, "m", ("f",))]),
            "idle": run(SERIES, [smp(1, "f"), smp(S + 1, "g")], idle_w=1.0)}
    docs["functions"] = {**docs["idle"], "functions": at.choose_basis(docs["idle"], at.probe_energy([rec("f")], 1.0, **PE), 10**5, RULE, default_basis="auto", probe_cost_ns=COST)}
    for name, doc in docs.items():
        assert valid(doc, "attribution"), name
    assert not valid({**docs["idle"], "run": {**docs["idle"]["run"], "valid": "yes"}}, "attribution")


def test_run_measure_project_and_timeseries_documents_validate():
    run_doc = {"meta": META, "command": ["python", "x.py"], "backend": {"name": "nemb", "driver": "nemb_native", "domains_seen": ["package-0"]},
               "runs": {"attempted": 1}, "energy_j": {"mean": 1.0}, "duration_s": {"mean": 1.0}, "power_w": {"mean": 1.0}, "budget_exceeded": False, "validity": {"status": "valid"}, "sampler": None}
    assert valid(run_doc, "run") and valid({**run_doc, "success": False, "error": "x"}, "run") and not valid({k: v for k, v in run_doc.items() if k != "meta"}, "run")
    measure = {"success": True, "file": "x.py", "language": "python", "granularity": "fine", "summary": {"total_energy_j": 1.0}, "checkpoints": [], "sampler": None, "validity": None}
    assert valid(measure, "measure") and valid({**measure, "meta": META}, "measure") and not valid({**measure, "success": "yes"}, "measure")
    project = {"schema_version": "2", "basis": "sampled", "success": True, "project": "/p", "language": "java", "runs": [{"run_idx": 0, "total_energy_j": 2.0, "functions": {"A.f": FN}}], "hotspots": [{"rank": 1, "function": "A.f"}], "meta": META}
    assert valid(project, "project") and not valid({**project, "runs": [{"run_idx": 0}]}, "project")
    assert valid([{"t_ns": 0, "energy_j": 0.0, "power_w": 5.0, "domain_w": {"gpu0": 2.5}}], "timeseries") and valid([], "timeseries")  # an empty series: no provider initialized, or no sample inside the window


def test_cpu_unresolved_calls_keep_a_frame_off_the_probe_basis_and_are_summed():
    p = at.probe_energy([rec("f", cpu_unresolved_calls=2), rec("f", gap_spanned_calls=1), rec("g")], 1.0, **PE)
    assert p["f"]["cpu_unresolved_calls"] == 2 and p["f"]["gap_spanned_calls"] == 1 and p["g"]["cpu_unresolved_calls"] == 0
    assert basis(rec("f", cpu_unresolved_calls=1))["basis_reason"] == "cpu_unresolved"
    assert basis(rec("f", cpu_unresolved_calls=0))["basis_reason"] == "rule_probe"


def test_probe_cost_is_the_median_of_the_published_calibrations_per_clock():
    cals = [{"c_self_wall_ns": 100.0, "c_child_wall_ns": 40.0, "c_self_cpu_ns": 90.0, "c_child_cpu_ns": 30.0},
            {"c_self_wall_ns": 300.0, "c_child_wall_ns": 60.0, "c_self_cpu_ns": None, "c_child_cpu_ns": None}, None,
            {"c_self_wall_ns": 200.0, "c_child_wall_ns": 50.0, "c_self_cpu_ns": 110.0, "c_child_cpu_ns": 50.0}]
    assert at.probe_cost_ns(cals) == (200.0, 50.0) and at.probe_cost_ns(cals, "cpu") == (100.0, 40.0)
    assert at.probe_cost_ns([None, {"c_self_wall_ns": None}]) is None and at.probe_cost_ns([]) is None


def test_probe_resolution_is_the_coarsest_clock_the_basis_reads():
    assert at.probe_resolution_ns(1e6, [None, 0]) == 1e6 and at.probe_resolution_ns(1e6, [None, 10**7, 5 * 10**6]) == 10**7


def test_probe_corrected_subtracts_the_calibrated_cost_and_scales_the_exclusive_energy():
    p = rec("f", calls=10, child_calls=4, excl_wall_ns=10_000, excl_cpu_ns=8_000, excl_we_j=2.0, excl_wt_ns=10_000)
    c = at.probe_corrected(p, (300.0, 100.0), (250.0, 50.0))
    assert c["excl_wall_ns_corrected"] == 10_000 - 3000 - 400 and c["excl_cpu_ns_corrected"] == 8_000 - 2500 - 200
    assert c["excl_we_j_corrected"] == pytest.approx(2.0 * 5300 / 8000) and c["excl_wt_ns_corrected"] == pytest.approx(10_000 * 5300 / 8000)
    assert p["excl_wall_ns"] == 10_000 and p["excl_we_j"] == 2.0
    assert at.probe_corrected(p, (10_000.0, 0.0), (10_000.0, 0.0))["excl_cpu_ns_corrected"] == 0.0
    none = at.probe_corrected(p, None, None)
    assert none == {"excl_wall_ns_corrected": None, "excl_cpu_ns_corrected": None, "excl_we_j_corrected": None, "excl_wt_ns_corrected": None}
    assert at.probe_corrected({**p, "excl_cpu_ns": None, "excl_we_j": None}, COST, COST)["excl_we_j_corrected"] is None


def test_probe_quality_names_probe_dominated_before_gap_spanned():
    p = rec("f", calls=10, excl_wall_ns=10_000)
    assert at.probe_quality(p, (500.0, 0.0), RULE) == "probe_dominated" and at.probe_quality(p, (50.0, 0.0), RULE) is None
    assert at.probe_quality({**p, "gap_spanned_calls": 1}, (50.0, 0.0), RULE) == "gap_spanned"
    assert at.probe_quality({**p, "gap_spanned_calls": 1}, None, RULE) == "gap_spanned" and at.probe_quality({**p, "excl_wall_ns": 0}, (1.0, 0.0), RULE) == "probe_dominated"


def test_predicted_overhead_charges_every_call_both_probe_costs_not_the_child_calls_alone():
    probes = {"f": {"calls": 100, "child_calls": 40}, "g": {"calls": 10, "child_calls": 0}}
    o = at.predicted_overhead(probes, (200.0, 50.0), 1e6)
    assert o == {"probe_pairs": 110, "probe_cost_ns": 110 * (200 + 50), "predicted_frac": pytest.approx(27_500 / 1e6)}
    with pytest.raises(ValueError, match="positive"):
        at.predicted_overhead(probes, (1.0, 1.0), 0)


def test_probe_basis_inputs_report_the_rule_inputs_and_verdict_per_frame():
    probes = at.probe_energy([rec("f"), rec("g", incl_wall_ns=10**6), rec("h", incl_cpu_ns=None)], 1.0, **PE)
    out = at.probe_basis_inputs(probes, 10**5, COST, RULE)
    assert out["f"]["mean_call_wall_updates"] == pytest.approx(100.0) and out["f"]["probe_fraction"] == pytest.approx(10 * 100 / 10**8) and out["f"]["cpu_util"] == 1.0
    assert out["f"]["ineligible"] is None and out["g"]["ineligible"] == "short_calls" and out["h"]["ineligible"] == "no_thread_cpu" and out["h"]["cpu_util"] is None
    assert at.probe_basis_inputs(probes, 10**5, None, RULE)["f"]["probe_fraction"] is None


def ev(kind, name, t, c, p, e_uj, raw, tid=1):
    return (kind, name, t, c, p, e_uj, raw, tid)


def test_replay_probe_events_segments_recursion_and_the_window_ratio_on_a_hand_computed_stream():
    """f(0..100) calls g(20..60) and recurses into f(70..90); thread CPU runs at 1/2 the wall rate, process CPU at 1/1
    (r = 0.5); the counter adds 2 uJ per ns. Exclusive f = [0,20) + [60,70) + [90,100) of the outer window, its recursive
    activation owns [70,90)."""
    t = [ev("enter", "f", 0, 0, 0, 0, 0), ev("enter", "g", 20, 10, 20, 40, 40), ev("exit", "g", 60, 30, 60, 120, 120),
         ev("enter", "f", 70, 35, 70, 140, 140), ev("exit", "f", 90, 45, 90, 180, 180), ev("exit", "f", 100, 50, 100, 200, 200)]
    a = replay_probe_events(t)
    f, g = a[(1, "f")], a[(1, "g")]
    assert (f["calls"], f["child_calls"], g["calls"], g["child_calls"]) == (2, 2, 1, 0)
    assert (f["incl_wall_ns"], f["excl_wall_ns"], f["incl_cpu_ns"], f["excl_cpu_ns"]) == (100, 100 - 40, 50, 50 - 20)
    assert (g["incl_wall_ns"], g["excl_wall_ns"]) == (40, 40) and (f["incl_uj_raw"], f["excl_uj_raw"]) == (200, 120)
    assert f["incl_we_j"] == pytest.approx(0.5 * 200 / 1e6) and f["excl_we_j"] == pytest.approx(0.5 * 120 / 1e6 + 0.5 * 0.0)
    assert f["incl_wt_ns"] == pytest.approx(50.0) and f["excl_wt_ns"] == pytest.approx(0.5 * 60 + 0.0) and f["cpu_unresolved_calls"] == 0
    assert g["excl_we_j"] == pytest.approx(0.5 * 80 / 1e6)


def test_replay_probe_events_keeps_threads_apart_unwinds_unmatched_exits_and_counts_unresolved_windows():
    t = [ev("enter", "a", 0, 0, 0, 0, 0, 1), ev("enter", "b", 5, 5, 5, 5, 5, 2), ev("enter", "c", 10, 10, 10, 10, 10, 1),
         ev("exit", "a", 30, 30, 30, 30, 30, 1), ev("exit", "zz", 31, 31, 31, 31, 31, 1), ev("exit", "b", 40, 20, 0, 40, 40, 2), ev("sample", "b", 41, 0, 0, 0, 0, 2)]
    a = replay_probe_events(t)
    assert set(a) == {(1, "a"), (1, "c"), (2, "b")} and a[(1, "a")]["incl_wall_ns"] == 30 and a[(1, "c")]["calls"] == 1
    assert a[(2, "b")]["cpu_unresolved_calls"] == 1 and a[(2, "b")]["excl_we_j"] == 0.0 and a[(1, "a")]["cpu_unresolved_calls"] == 0


def test_cp_meta_schema_validates_the_java_block_shape_and_rejects_drift():
    m = CP_META
    assert valid(m, "cp_meta") and not valid({**m, "extra": 1}, "cp_meta") and not valid({k: v for k, v in m.items() if k != "calibration"}, "cp_meta")
    assert valid({**CP_LINE, "incl_uj_raw": 5, "excl_uj_raw": None, "gap_spanned_calls": 0, "cpu_unresolved_calls": 1}, "cp_sum")
    assert not valid({**CP_LINE, "cpu_unresolved_calls": -1}, "cp_sum")


def test_exclude_probe_providers_removes_each_providers_share_of_the_totals_and_keeps_the_rest():
    r = {**rec("f"), "incl_uj_raw": 90, "excl_uj_raw": 60, "incl_we_j": 9e-5, "excl_we_j": 6e-5,
         "provider_uj": {"cpu": {"incl": 50, "excl": 30, "incl_we_j": 5e-5, "excl_we_j": 3e-5}, "gpu": {"incl": 30, "excl": 20, "incl_we_j": 3e-5, "excl_we_j": 2e-5},
                         "dram": {"incl": 10, "excl": 10, "incl_we_j": 1e-5, "excl_we_j": 1e-5}}}
    (a,) = at.exclude_probe_providers([r], ["gpu", "absent"])
    assert (a["incl_uj_raw"], a["excl_uj_raw"]) == (60, 40) and a["incl_we_j"] == pytest.approx(6e-5) and a["excl_we_j"] == pytest.approx(4e-5)
    assert list(a["provider_uj"]) == ["cpu", "dram"] and a["calls"] == r["calls"] and a["excl_wall_ns"] == r["excl_wall_ns"] and r["incl_uj_raw"] == 90
    (b,) = at.exclude_probe_providers([r], ["cpu", "gpu", "dram"])
    assert b["incl_uj_raw"] == 0 and b["provider_uj"] == {} and b["excl_we_j"] == pytest.approx(0.0)
    assert at.exclude_probe_providers([r], []) == [r]
    (n,) = at.exclude_probe_providers([{**r, "incl_we_j": None}], ["gpu"])
    assert n["incl_we_j"] is None and n["excl_we_j"] == pytest.approx(4e-5)
    with pytest.raises(KeyError):
        at.exclude_probe_providers([rec("g")], ["gpu"])
    assert at.exclude_probe_providers([rec("g")], []) == [rec("g")]


def test_a_probe_with_no_idle_power_in_a_dynamic_report_is_not_measurable_never_0_j():
    p = rec("f")
    auto = basis(p, idle=None)
    assert auto["primary_basis"] == "sampled" and auto["basis_reason"] == "no_probe_idle" and auto["probe_excl_dyn_j"] is None
    forced = basis(p, default="probe", idle=None)
    assert forced["primary_basis"] is None and forced["basis_reason"] == "no_probe_idle"
    assert basis(p, default="probe")["primary_basis"] == "probe"
    raw = at.choose_basis(run(SERIES, [smp(1, "f")]), at.probe_energy([p], None, **PE), 10**5, RULE, default_basis="probe", probe_cost_ns=COST)["f"]
    assert raw["primary_basis"] == "probe" and raw["basis_reason"] == "forced_probe"
    nocpu = basis(rec("f", incl_cpu_ns=None, excl_we_j=None, incl_we_j=None), default="probe")
    assert nocpu["primary_basis"] is None and nocpu["basis_reason"] == "no_thread_cpu"
    assert at.probe_ineligibility(at.probe_energy([p], None, **PE)["f"], 10**5, RULE, COST, dynamic=True) == "no_probe_idle"
    assert at.probe_ineligibility(at.probe_energy([p], None, **PE)["f"], 10**5, RULE, COST) is None


def test_probe_quality_flags_windows_below_the_process_cpu_clock_ticks_as_ratio_quantized():
    p = rec("f", calls=10, incl_wall_ns=10**8, excl_wall_ns=10**8)
    tick = 10**7
    assert at.probe_quality(p, COST, RULE, tick) == "ratio_quantized" and at.probe_quality(p, COST, RULE, tick // 10) is None and at.probe_quality(p, COST, RULE) is None
    assert at.probe_quality({**p, "gap_spanned_calls": 1}, COST, RULE, tick) == "ratio_quantized"
    assert at.probe_quality({**p, "excl_wall_ns": 10}, (1000.0, 0.0), RULE, tick) == "probe_dominated"


def call_patterns(language):
    import re
    s = load_config()["languages"][language]["line_sampler"]
    return [re.compile(s[k]) for k in ("api_skip_re", "stack_root_re", "package_re")]


def test_contract_stack_joins_project_frames_across_library_frames_and_names_the_library_entry_of_the_leaf():
    java = call_patterns("java")
    stack = [(None, "java.lang.Thread:run"), ("main", "Truth:main"), (None, "java.util.ArrayList:forEach"), ("main", "Truth:lambda$main$0"),
             ("leaf", "Truth:leaf"), (None, "jdk.internal.reflect.DirectMethodHandleAccessor:invoke"), (None, "java.util.Collections:shuffle"), (None, "java.util.Random:nextInt")]
    assert at.contract_stack(stack, *java) == (("main", "leaf"), (("root", "main"), ("edge", "main", "leaf"), ("lib", "leaf", "java.util", "java.util.Collections:shuffle")))
    lam = [("main", "Truth:main"), (None, "java.util.ArrayList:forEach"), ("main", "Truth:lambda$main$0")]
    assert at.contract_stack(lam, *java) == (("main",), (("root", "main"), ("own", "main"))), "a leaf lambda resolved to its enclosing function is its own work, not the library's"
    rec = [("f", "A:f"), ("g", "A:g"), ("f", "A:f"), ("h", "A:h"), (None, "java.lang.invoke.LambdaForm$MH:invoke")]
    assert at.contract_stack(rec, *java) == (("f", "g", "f", "h"), (("truncated",), ("root", "f"), ("edge", "f", "g"), ("edge", "f", "h"), ("own", "h")))
    assert at.contract_stack([(None, "[unknown]")], *java) == ((), (("truncated",),))
    py = call_patterns("python")
    for label, package, entry in (("/usr/lib/python3.11/random.py:shuffle", "random", "random.py:shuffle"),
                                  ("/v/lib/python3.11/site-packages/numpy/core/a.py:sum", "numpy", "numpy/core/a.py:sum"), ("/opt/x.so:f", None, "/opt/x.so:f")):
        assert at.contract_stack([(None, "/p/drv.py:<module>"), ("f", "/p/a.py:f"), (None, label)], *py)[1] == (("root", "f"), ("lib", "f", package, entry))


def call_run(idle_w=2.0):
    """Per interval of SERIES: drive -> p -> leaf (3 samples), drive -> q -> lib -> leaf (1), drive -> shuffler -> random (2), [unknown] (1)."""
    py = call_patterns("python")
    stacks = {"p": [(None, "/p/d.py:<module>"), ("drive", "/p/t.py:drive"), ("p", "/p/t.py:p"), ("leaf", "/p/t.py:leaf")],
              "q": [(None, "/p/d.py:<module>"), ("drive", "/p/t.py:drive"), ("q", "/p/t.py:q"), (None, "/usr/lib/python3.11/sched.py:run"), ("q", "/p/t.py:<lambda>"), ("leaf", "/p/t.py:leaf")],
              "s": [(None, "/p/d.py:<module>"), ("drive", "/p/t.py:drive"), ("shuffler", "/p/t.py:shuffler"), (None, "/usr/lib/python3.11/random.py:shuffle"), (None, "/usr/lib/python3.11/random.py:_randbelow")],
              "x": [(None, "[unknown]")]}
    samples = []
    for k in range(2):
        for i, s in enumerate("pppqssx"):
            names, keys = at.contract_stack(stacks[s], *py)
            samples.append((k * S + i + 1, 1, "main", names or ("[non-project]",), 1.0, keys))
    return run(SERIES, samples, idle_w=idle_w)


def test_keyed_crediting_gives_edges_that_split_the_callees_inclusive_energy_and_library_calls_that_split_self_energy():
    r = call_run()
    g = at.call_graph(r, min_samples=1, limits={"callers_per_function": 9, "edges": 99, "library_calls_per_function": 9, "packages": 9})
    cg, lib = g["call_graph"], g["library_calls"]
    edges = {(e["caller"], e["callee"]): e for e in cg["edges"]}
    assert set(edges) == {("drive", "p"), ("drive", "q"), ("drive", "shuffler"), ("p", "leaf"), ("q", "leaf")} and cg["unit"] == "dyn_j"
    assert edges[("p", "leaf")]["share"] == pytest.approx(0.75) and edges[("q", "leaf")]["share"] == pytest.approx(0.25) and edges[("drive", "p")]["share"] == pytest.approx(1.0)
    nodes = {n["function"]: n for n in cg["nodes"]}
    assert "<lambda>" not in nodes and nodes["drive"]["root_samples"] == 12 and nodes["leaf"]["total_samples"] == 8 and cg["truncated"]["samples"] == 2
    for f, n in nodes.items():   # I1, I2: the edges into f and its root part split its inclusive samples and energy
        into = [e for e in cg["edges"] if e["callee"] == f]
        assert sum(e["samples"] for e in into) + n["root_samples"] == n["total_samples"]
        assert sum(e["energy_j"] for e in into) + n["root_j"] == pytest.approx(n["total_j"])
    (sh,) = lib["functions"]
    assert sh["function"] == "shuffler" and sh["calls"][0]["package"] == "random" and sh["calls"][0]["entry"] == "random.py:shuffle" and sh["calls"][0]["share"] == pytest.approx(1.0)
    assert lib["packages"][0]["package"] == "random" and lib["packages"][0]["functions"] == 1 and lib["packages"][0]["share"] == pytest.approx(sh["library_j"] / sum(n["self_j"] for n in nodes.values()))
    assert json.dumps(g) == json.dumps(at.call_graph(call_run(), min_samples=1, limits={"callers_per_function": 9, "edges": 99, "library_calls_per_function": 9, "packages": 9})), "deterministic"
    defs = schemas.load("attribution")["$defs"]
    for block in ("call_graph", "library_calls"):
        jsonschema.Draft202012Validator({"$ref": f"#/$defs/{block}", "$defs": defs}).validate(json.loads(json.dumps(g[block])))
    assert at.call_graph(call_run(None), min_samples=1, limits={"callers_per_function": 9, "edges": 99, "library_calls_per_function": 9, "packages": 9})["call_graph"]["unit"] == "raw_j"


def test_call_graph_invariants_fail_loud_and_limits_only_trim_the_report():
    lim = {"callers_per_function": 9, "edges": 99, "library_calls_per_function": 9, "packages": 9}
    for key, inv in ((("edge", "p", "leaf"), "I1"), (("lib", "shuffler", "random", "random.py:shuffle"), "I4")):
        r = call_run()
        r["keyed"][key]["samples"] += 1
        with pytest.raises(AssertionError, match=inv):
            at.call_graph(r, min_samples=1, limits=lim)
    r = call_run()
    r["keyed"][("edge", "p", "leaf")]["dyn_j"] += 1.0
    with pytest.raises(AssertionError, match="I1/I2: dyn"):
        at.call_graph(r, min_samples=1, limits=lim)
    r = call_run()
    r["keyed"][("edge", "ghost", "leaf")] = {"raw_j": 0.0, "dyn_j": 0.0, "samples": 0}
    with pytest.raises(AssertionError, match="I3"):
        at.call_graph(r, min_samples=1, limits=lim)
    g = at.call_graph(call_run(), min_samples=3, limits={**lim, "callers_per_function": 1, "edges": 2})["call_graph"]
    assert [(e["caller"], e["callee"]) for e in g["edges"]] == [("drive", "p"), ("p", "leaf")] and g["omitted_edges"] == 3
