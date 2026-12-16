"""`codegreen validate` end to end with a fake `codegreen` CLI boundary (validate.run_cli) that returns synthetic project and run reports."""
import json
import math
import os
from pathlib import Path

import jsonschema
import pytest
from typer.testing import CliRunner

from codegreen import schemas
from codegreen.cli import validate as V
from codegreen.cli.cli import app

TRUTH = {"serial": {"weights": {"a": 3, "b": 1}, "wall_s": {}}, "threads": {"weights": {"a": 3.0, "b": 1.05}, "wall_s": {}},
         "idle": {"weights": {"idle": 1e-5, "a": 5.0}, "wall_s": {"idle": 2.0, "a": 3.0}}, "energy": {"weights": {"vec": 2.0, "mem": 6.0}, "wall_s": {}}}
GOOD = {"serial": {"a": 0.76, "b": 0.24}, "threads": {"a": 0.74, "b": 0.25, "idle": 0.0, "wait": 0.0}, "idle": {"a": 0.99, "idle": 0.01}}


def fn(share, static=None):
    return {"sampled_self_share": share, "probe_excl_share_dyn": share, **({} if static is None else {"static_self_j": static})}


def doc(shares, static=None, run_static=None, overhead=None, **extra):
    d = {"success": True, "runs": [{"functions": {f"mod.{k}": {**fn(v, (static or {}).get(k))} for k, v in shares.items()},
                                    **({} if run_static is None else {"attribution": {"run": {"static_j": run_static}}})}], **extra}
    return {**d, **({} if overhead is None else {"overhead": overhead})}


class Cli:
    """Fake run_cli: `project` writes the program's truth file and returns docs[mode], with the probe fields and the overhead
    only when `--basis probe` is passed (the sampled run has the sampled fields only); `run` returns the alone dynamic joules
    of package-0 (the headline CPU domain) beside a GPU domain and an excluded one that must not be summed, over runs whose
    energies spread by `spread`."""
    def __init__(self, docs, alone=None, spread=0.001):
        self.docs, self.alone, self.spread, self.calls = docs, alone or {}, spread, []

    def __call__(self, args, cwd, env, timeout):
        self.calls.append(args)
        if args[0] == "run":
            f = "vec" if " vec " in " ".join(args) else "mem"
            split = {"package-0": {"dynamic_j": self.alone[f], "static_j": 1.0}, "gpu0": {"dynamic_j": 1000.0, "static_j": 1.0}, "dram": {"dynamic_j": 500.0, "static_j": 1.0}}
            run = {"domains_split": split, "domains": {d: 1.0 for d in split}, "sensors": {"gpu_excluded": ["dram"]},
                   "runs": {"energies_j": [self.alone[f] * (1 + e * self.spread) for e in (-1, 0, 1)]}}
            return 0, json.dumps(run), ""
        cmd = args[args.index("-r") + 1]
        mode = "energy" if "energy.py" in cmd else next(m for m in TRUTH if f" {m} " in cmd)
        Path(env[V.TRUTH_ENV]).write_text(json.dumps(TRUTH[mode]))
        d = self.docs[mode]
        if "success" in d and not d["success"]:
            return 3, json.dumps(d), ""
        probe = args[args.index("--basis") + 1] == "probe" if "--basis" in args else False
        if "runs" in d:
            drop = "sampled_" if probe else "probe_"
            d = {**{k: v for k, v in d.items() if probe or k != "overhead"}, "runs": [{**r, "functions": {n: {k: v for k, v in f.items() if not k.startswith(drop)} for n, f in r["functions"].items()}} for r in d["runs"]]}
        return 0, json.dumps(d), ""


def invoke(monkeypatch, cli, *names, tmp_path=None):
    monkeypatch.setattr(V, "run_cli", cli)
    args = ["validate", "--json", *names] + (["-o", str(tmp_path / "r.json")] if tmp_path else [])
    res = CliRunner().invoke(app, args)
    return res, json.loads(res.output)


def statuses(report, criterion=None, basis=None):
    return {(c["program"], c["criterion"], c["basis"], c.get("function")): c["status"] for c in report["criteria"]
            if criterion in (None, c["criterion"]) and basis in (None, c["basis"])}


def test_passing_serial_threads_and_idle_exit_zero_and_report_validates(monkeypatch, tmp_path):
    docs = {"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03}),
            "threads": doc(GOOD["threads"]), "idle": doc(GOOD["idle"], static={"idle": 4.1, "a": 5.9}, run_static=10.0)}
    res, rep = invoke(monkeypatch, Cli(docs), "python_serial_coarse", "python_threads", "python_idle", tmp_path=tmp_path)
    assert res.exit_code == 0 and rep["success"] and rep["summary"]["FAIL"] == 0
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)
    assert json.loads((tmp_path / "r.json").read_text()) == rep
    s = statuses(rep)
    assert all(s[("python_serial_coarse", "shares", b, f)] == "PASS" for b in ("sampled", "instrumented") for f in ("a", "b"))
    assert s[("python_serial_coarse", "overhead", "instrumented", None)] == "PASS" and ("python_serial_coarse", "overhead", "sampled", None) not in s
    assert s[("python_threads", "dyn_sum", "sampled", None)] == "PASS" and s[("python_idle", "sleeper", "instrumented", "idle")] == "PASS"
    assert s[("python_idle", "static_wall", "sampled", "idle")] == "PASS"
    assert rep["programs"]["python_threads"]["status"] == "PASS" and rep["programs"]["python_serial_coarse"]["status"] == "PASS"


def test_a_wrong_share_a_thread_sum_above_100_percent_a_busy_sleeper_and_an_overhead_mismatch_fail(monkeypatch):
    docs = {"serial": doc({"a": 0.5, "b": 0.5}, overhead={"measured_fraction": 0.30, "predicted_fraction": 0.03}),
            "threads": doc({"a": 0.5, "b": 1.5, "idle": 0.0, "wait": 0.0}),
            "idle": doc({"a": 0.5, "idle": 0.5}, static={"idle": 9.0, "a": 1.0}, run_static=10.0)}
    res, rep = invoke(monkeypatch, Cli(docs), "python_serial_fine", "python_threads", "python_idle")
    s = statuses(rep)
    assert res.exit_code == 1 and not rep["success"] and rep["error"] and rep["summary"]["FAIL"] > 0
    assert s[("python_serial_fine", "shares", "sampled", "a")] == "FAIL" and s[("python_serial_fine", "overhead", "instrumented", None)] == "FAIL"
    assert s[("python_threads", "dyn_sum", "instrumented", None)] == "FAIL" and s[("python_threads", "shares", "sampled", "a")] == "FAIL"
    assert s[("python_idle", "sleeper", "sampled", "idle")] == "FAIL" and s[("python_idle", "static_wall", "sampled", "idle")] == "FAIL"
    assert rep["programs"]["python_idle"]["status"] == "FAIL"
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)


def test_missing_report_fields_are_unavailable_and_name_the_field_never_a_crash(monkeypatch):
    bare = {"success": True, "runs": [{"functions": {"mod.a": {"exclusive_pct": 70.0}, "mod.b": {"exclusive_pct": 30.0}}}]}
    docs = {"serial": bare, "threads": {"success": True}, "idle": doc({"a": 1.0, "idle": 0.0})}
    res, rep = invoke(monkeypatch, Cli(docs), "python_serial_coarse", "python_threads", "python_idle")
    un = [c for c in rep["criteria"] if c["status"] == "UNAVAILABLE"]
    assert res.exit_code == 0 and rep["success"] and rep["programs"]["python_serial_coarse"]["status"] == "UNAVAILABLE"
    by = {(c["program"], c["criterion"], c["basis"]): c["field"] for c in un if c.get("field")}
    assert by[("python_serial_coarse", "shares", "sampled")] == "sampled_self_share"
    assert by[("python_serial_coarse", "shares", "instrumented")] == "probe_excl_share_dyn/probe_excl_share_raw"
    assert by[("python_serial_coarse", "overhead", "instrumented")] == "overhead.measured_fraction" and ("python_serial_coarse", "overhead", "sampled") not in by
    assert by[("python_threads", "dyn_sum", "sampled")] == "runs.-1.functions"
    assert by[("python_idle", "static_wall", "sampled")] == "runs.-1.attribution.run.static_j"
    assert not [c for c in rep["criteria"] if c["status"] == "PASS" and c["program"] == "python_serial_coarse"]


def test_an_energy_program_is_uninformative_when_energy_equals_cpu_and_judged_when_it_differs(monkeypatch):
    same = doc({"vec": 0.25, "mem": 0.75})
    res, rep = invoke(monkeypatch, Cli({"energy": same}, alone={"vec": 10.0, "mem": 31.0}), "python_energy")
    assert {c["status"] for c in rep["criteria"]} == {"UNINFORMATIVE"} and res.exit_code == 2 and not rep["success"] and rep["programs"]["python_energy"]["status"] == "UNINFORMATIVE"
    assert rep["failure"] == {"code": "NO_CRITERION_PASSED"} and rep["error"] == "no criterion passed"
    cli = Cli({"energy": same}, alone={"vec": 30.0, "mem": 30.0})
    _, rep = invoke(monkeypatch, cli, "python_energy")
    s = statuses(rep, "energy_shares")
    assert s[("python_energy", "energy_shares", "sampled", "vec")] == "FAIL"
    _, rep = invoke(monkeypatch, Cli({"energy": doc({"vec": 0.51, "mem": 0.49})}, alone={"vec": 30.0, "mem": 30.0}), "python_energy")
    assert set(statuses(rep, "energy_shares").values()) == {"PASS"}
    assert [a[:2] for a in cli.calls if a[0] == "run"] == [["run", "--json"]] * 2


def test_failed_project_run_uncalibrated_idle_missing_toolchain_and_gpu_are_reported_not_raised(monkeypatch):
    failed = {"success": False, "error": "invalid_measurement: STALE_LIBRARY"}
    res, rep = invoke(monkeypatch, Cli({"serial": failed}), "python_serial_coarse")
    assert res.exit_code == 1 and {(c["criterion"], c["status"]) for c in rep["criteria"]} == {("project", "FAIL")} and "STALE_LIBRARY" in rep["criteria"][0]["reason"]

    class NoIdle(Cli):
        def __call__(self, args, cwd, env, timeout):
            return (0, json.dumps({"domains_split": None}), "") if args[0] == "run" else super().__call__(args, cwd, env, timeout)
    _, rep = invoke(monkeypatch, NoIdle({"energy": doc({"vec": 1, "mem": 1})}), "python_energy")
    assert [(c["status"], "domains_split" in c["reason"]) for c in rep["criteria"]] == [("UNAVAILABLE", True)]
    class FailRun(Cli):
        def __call__(self, args, cwd, env, timeout):
            return (1, json.dumps({"success": False, "error": "No energy data collected"}), "") if args[0] == "run" else super().__call__(args, cwd, env, timeout)
    _, rep = invoke(monkeypatch, FailRun({"energy": doc({"vec": 1, "mem": 1})}), "python_energy")
    assert rep["criteria"][0]["status"] == "UNAVAILABLE" and "No energy data collected" in rep["criteria"][0]["reason"]
    monkeypatch.setattr(V.shutil, "which", lambda tool: None)
    monkeypatch.setattr(V.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 9})())
    res, rep = invoke(monkeypatch, Cli({}), "java_threads", "gpu")
    assert res.exit_code == 2 and [c["reason"] for c in rep["criteria"]][0].startswith("javac not found")
    assert rep["criteria"][1]["reason"] == "no GPU (nvidia-smi -L failed)"


def test_gpu_program_is_unavailable_without_a_gpu_even_when_its_directory_exists(monkeypatch, tmp_path):
    (tmp_path / "gpu").mkdir()
    monkeypatch.setattr(V, "PROGRAMS_DIR", tmp_path)
    monkeypatch.setattr(V.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 9})())
    _, rep = invoke(monkeypatch, Cli({}), "gpu")
    assert rep["criteria"][0]["status"] == "UNAVAILABLE" and "no GPU" in rep["criteria"][0]["reason"]


def test_list_unknown_program_and_text_output(monkeypatch):
    res = CliRunner().invoke(app, ["validate", "--list"])
    assert res.exit_code == 0 and "java_energy" in res.output and "gpu" in res.output
    assert CliRunner().invoke(app, ["validate", "nope"]).exit_code == 2
    monkeypatch.setattr(V, "run_cli", Cli({"serial": doc(GOOD["serial"])}))
    res = CliRunner().invoke(app, ["validate", "python_serial_coarse"])
    assert res.exit_code == 0 and "PASS" in res.output and "shares" in res.output


def test_shipped_programs_and_config_agree():
    cfg = V.load_config()["validate"]
    for name, spec in cfg["programs"].items():
        assert spec["kind"] in cfg["kinds"] and set(cfg["kinds"][spec["kind"]]) <= set(V.CHECKS)
        d = V.PROGRAMS_DIR / spec["dir"]
        assert d.is_dir() and (d / spec["source_glob"]).is_file() and set(spec["truth"]) >= {f for g in spec.get("groups", []) for f in g}
    assert set(cfg["bases"]) == {"sampled", "instrumented"}
    pkg = Path(__file__).resolve().parents[1]
    for f in ("pyproject.toml", "setup.py", "MANIFEST.in"):
        assert "validation" in (pkg / f).read_text()


def test_the_instrumented_basis_runs_the_probe_basis_with_the_overhead_check_and_only_it_is_judged_on_overhead(monkeypatch):
    cfg = V.load_config()["validate"]
    assert cfg["bases"]["instrumented"]["project_args"] == ["--basis", "probe", "--overhead-check"] and cfg["bases"]["sampled"]["project_args"] == []
    cli = Cli({"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})})
    _, rep = invoke(monkeypatch, cli, "python_serial_coarse")
    runs = [a for a in cli.calls if a[0] == "project"]
    assert len(runs) == 2 and sum("--overhead-check" in a for a in runs) == 1 and sum("--basis" in a for a in runs) == 1
    assert {c["basis"] for c in rep["criteria"] if c["criterion"] == "overhead"} == {"instrumented"}


def test_shares_are_normalised_over_the_truth_functions_while_dyn_sum_keeps_the_raw_shares(monkeypatch):
    """A run with 7.5% of its dynamic energy in start-up outside the truth functions: raw shares 0.6938 / 0.2312 miss the
    0.75 / 0.25 truth by more than the tolerance, normalised over the truth functions they hit it; dyn_sum still reads them raw."""
    raw = {"a": 0.75 * 0.925, "b": 0.25 * 0.925}
    assert abs(raw["a"] - 0.75) > V.load_config()["validate"]["max_abs_err"]
    docs = {"serial": doc(raw, overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03}), "threads": doc({**raw, "idle": 0.0, "wait": 0.0})}
    _, rep = invoke(monkeypatch, Cli(docs), "python_serial_coarse", "python_threads")
    shares = [c for c in rep["criteria"] if c["criterion"] == "shares" and c["function"] in ("a", "b")]
    assert {c["status"] for c in shares} == {"PASS"} and {round(c["measured"], 3) for c in shares if c["function"] == "a"} == {0.75}
    assert statuses(rep, "dyn_sum")[("python_threads", "dyn_sum", "sampled", None)] == "PASS"
    inflated = {"a": 0.75 * 1.2, "b": 0.25 * 1.2, "idle": 0.0, "wait": 0.0}
    _, rep = invoke(monkeypatch, Cli({"threads": doc(inflated)}), "python_threads")
    assert {v for k, v in statuses(rep, "shares").items() if k[3] in ("a", "b")} == {"PASS"} and statuses(rep, "dyn_sum")[("python_threads", "dyn_sum", "sampled", None)] == "FAIL"


def test_program_status_is_pass_only_when_every_criterion_passes_or_is_uninformative_and_no_pass_exits_2(monkeypatch):
    assert V.program_status({"PASS", "UNINFORMATIVE"}) == "PASS" and V.program_status({"UNINFORMATIVE"}) == "UNINFORMATIVE" and V.program_status({"PASS", "UNAVAILABLE"}) == "PARTIAL"
    assert V.program_status({"PASS", "FAIL", "UNAVAILABLE"}) == "FAIL" and V.program_status({"UNAVAILABLE"}) == "UNAVAILABLE" and V.program_status(set()) == "UNAVAILABLE"
    docs = {"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03}), "idle": doc(GOOD["idle"])}
    res, rep = invoke(monkeypatch, Cli(docs), "python_serial_coarse", "python_idle")
    assert rep["programs"]["python_serial_coarse"]["status"] == "PASS" and rep["programs"]["python_idle"]["status"] == "PARTIAL" and res.exit_code == 0 and rep["success"]
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)
    res, rep = invoke(monkeypatch, Cli({"serial": doc({"a": 0.5, "b": 0.5})}), "python_serial_coarse")
    assert res.exit_code == 1 and rep["failure"] == {"code": "CRITERIA_FAILED"}
    res, rep = invoke(monkeypatch, Cli({"serial": {"success": True}}), "python_serial_coarse")
    assert res.exit_code == 2 and not rep["success"] and rep["failure"] == {"code": "NO_CRITERION_PASSED"} and rep["summary"]["PASS"] == 0
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)


def test_a_project_failure_with_a_toolchain_code_is_unavailable_any_other_failure_is_fail(monkeypatch):
    for code, status in (("NEMB_UNAVAILABLE", "UNAVAILABLE"), ("SAMPLER_UNAVAILABLE", "UNAVAILABLE"), ("TOOLCHAIN_MISSING", "UNAVAILABLE"), ("LAUNCHER_UNAVAILABLE", "UNAVAILABLE"),
                         ("BUILD_FAILED", "FAIL"), ("SOURCE_NOT_EXERCISED", "FAIL")):
        _, rep = invoke(monkeypatch, Cli({"serial": {"success": False, "error": "x", "failure": {"code": code}}}), "python_serial_coarse")
        assert {c["status"] for c in rep["criteria"]} == {status}, code
    assert set(V.load_config()["validate"]["unavailable_codes"]) == {"NEMB_UNAVAILABLE", "LAUNCHER_UNAVAILABLE", "SAMPLER_UNAVAILABLE", "TOOLCHAIN_MISSING"}


def test_alone_energy_sums_headline_cpu_domains_only_and_the_noise_comes_from_the_spread_of_the_runs(monkeypatch):
    docs = {"energy": doc({"vec": 0.25, "mem": 0.75})}
    vec = lambda rep: next(c for c in rep["criteria"] if c.get("function") == "vec")
    _, quiet = invoke(monkeypatch, Cli(docs, alone={"vec": 10.0, "mem": 31.0}, spread=0.0), "python_energy")
    _, noisy = invoke(monkeypatch, Cli(docs, alone={"vec": 10.0, "mem": 31.0}, spread=0.2), "python_energy")
    assert vec(quiet)["truth"] == pytest.approx(10.0 / 41.0) and vec(noisy)["truth"] == pytest.approx(10.0 / 41.0)
    assert vec(quiet)["noise"] == 0.0 and vec(noisy)["noise"] == pytest.approx(2.0 * (10 / 41) * (31 / 41) * 0.2 * 2 ** 0.5)
    energy = V.load_config()["validate"]["energy"]
    assert "noise_k" in energy and "noise" not in energy
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(noisy)
    one = Cli(docs, alone={"vec": 10.0, "mem": 31.0})
    run = one.__call__
    monkeypatch.setattr(V, "run_cli", lambda args, *a: (lambda r: (r[0], json.dumps({**json.loads(r[1]), "runs": {"energies_j": [1.0]}}), r[2]) if args[0] == "run" else r)(run(args, *a)))
    rep = CliRunner().invoke(app, ["validate", "--json", "python_energy"])
    assert "spread of its runs is undefined" in json.loads(rep.output)["criteria"][0]["reason"]


def test_a_measured_energy_share_outside_the_tolerance_fails_even_when_energy_and_cpu_truth_coincide(monkeypatch):
    _, rep = invoke(monkeypatch, Cli({"energy": doc({"vec": 0.25, "mem": 0.75})}, alone={"vec": 10.0, "mem": 30.0}), "python_energy")
    assert set(statuses(rep, "energy_shares").values()) == {"UNINFORMATIVE"}
    _, rep = invoke(monkeypatch, Cli({"energy": doc({"vec": -0.05, "mem": 1.05})}, alone={"vec": 10.0, "mem": 30.0}), "python_energy")
    assert set(statuses(rep, "energy_shares").values()) == {"FAIL"} and rep["programs"]["python_energy"]["status"] == "FAIL"


def test_energy_shares_are_normalised_over_the_truth_functions_like_shares(monkeypatch):
    """python_energy probe: vec 0.536 raw against an energy truth of 0.6545 failed, while normalised over {vec, mem} (the
    rule of `shares`) it read 0.644: 15 % of the run's energy outside the truth functions counted against vec."""
    raw = {"vec": 0.75 * 0.85, "mem": 0.25 * 0.85}
    assert abs(raw["vec"] - 0.75) > V.load_config()["validate"]["energy"]["tolerance"]
    _, rep = invoke(monkeypatch, Cli({"energy": doc(raw)}, alone={"vec": 30.0, "mem": 10.0}), "python_energy")
    crit = [c for c in rep["criteria"] if c["criterion"] == "energy_shares"]
    assert {c["status"] for c in crit} == {"PASS"} and {round(c["measured"], 4) for c in crit if c["function"] == "vec"} == {0.75}


def test_overhead_is_judged_by_the_log_ratio_names_its_bases_and_is_uninformative_when_flagged(monkeypatch):
    def run(m, p, **extra):
        docs = {"serial": doc(GOOD["serial"], overhead={"measured_fraction": m, "predicted_fraction": p, **extra})}
        _, rep = invoke(monkeypatch, Cli(docs), "python_serial_coarse")
        return next(c for c in rep["criteria"] if c["criterion"] == "overhead")
    assert run(0.07, 0.03)["status"] == "PASS" and run(0.09, 0.03)["status"] == "FAIL" and run(0.09, 0.03)["tolerance"] == 0.05
    big = run(5.0, 4.9, metric="cpu_time_excl_sampler", predicted_clock="cpu")
    assert big["status"] == "PASS" and big["measured_basis"] == "cpu_time_excl_sampler" and "cpu clock" in big["reason"]
    assert run(5.0, 4.0)["status"] == "FAIL" and run(-0.5, -0.4)["status"] == "FAIL"
    assert run(0.20, 0.03, flags={"OVERHEAD_UNINFORMATIVE": "wide"})["status"] == "UNINFORMATIVE" and run(0.02, 0.03, flags={})["status"] == "PASS"


def test_a_share_is_uninformative_whenever_its_sample_count_cannot_tell_at_the_truth_whatever_the_outcome(monkeypatch):
    """The power test comes before PASS/FAIL and uses the truth, not the measured share: too few samples cannot confirm a
    share any more than refute it."""
    def run(n, a):
        d = doc({"a": a, "b": 1 - a})
        for r in d["runs"][0]["functions"].values():
            r["sampled_samples"] = n
        _, rep = invoke(monkeypatch, Cli({"serial": d}), "python_serial_fine")
        sampled = next(c for c in rep["criteria"] if c["criterion"] == "shares" and c["basis"] == "sampled" and c["function"] == "a")
        assert sampled["sd"] == pytest.approx(math.sqrt(0.75 * 0.25 / (2 * n)))
        jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)
        return sampled["status"], statuses(rep, "shares", "instrumented")[("python_serial_fine", "shares", "instrumented", "a")]
    assert run(30, 0.60) == ("UNINFORMATIVE", "FAIL") and run(30, 0.75) == ("UNINFORMATIVE", "PASS")
    assert run(1280, 0.60) == ("FAIL", "FAIL") and run(1280, 0.75) == ("PASS", "PASS")


def test_a_truth_that_gives_a_nominally_busy_function_no_cpu_time_fails_instead_of_being_judged(monkeypatch):
    """python_threads: the b worker died in one probed run (the probe raised into its thread), the truth file said b 0.0 and
    the shares were judged against a = 1. Every run appends its line; one dead function in any run is a FAIL."""
    class Dead(Cli):
        def __call__(self, args, cwd, env, timeout):
            rc, so, se = super().__call__(args, cwd, env, timeout)
            with open(env[V.TRUTH_ENV], "a") as f:
                f.write("\n" + json.dumps({"weights": {"a": 3.0, "b": 0.0}, "wall_s": {}}) + "\n")
            return rc, so, se
    _, rep = invoke(monkeypatch, Dead({"threads": doc(GOOD["threads"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})}), "python_threads")
    assert {(c["criterion"], c["status"]) for c in rep["criteria"]} == {("truth", "FAIL")} and "run 1: b" in rep["criteria"][0]["reason"]
    _, rep = invoke(monkeypatch, Cli({"threads": doc(GOOD["threads"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})}), "python_threads")
    assert "truth" not in {c["criterion"] for c in rep["criteria"]}


def test_gpu_shares_are_the_kernels_dynamic_joules_summed_over_every_gpu_domain_present():
    from codegreen.cli.common import load_config
    cfg = load_config()["validate"]
    spec = cfg["programs"]["gpu"]
    rec = lambda **d: {"gpu": {k: {"dyn_self_j": v} for k, v in d.items()}}
    fns = {"k.heavy": rec(gpu0=20.0, gpu1=10.0), "k.light": rec(gpu0=6.0, gpu1=4.0), "k.overlap_a": rec(gpu1=5.0), "k.overlap_b": rec(gpu1=5.0), "k.host_sleep": {"sampled_self_share": 0.9}}
    case = V.Case("gpu", spec, cfg, V.normalise(spec["truth"], spec["groups"]), {})
    case.docs = {"sampled": {"runs": [{"functions": fns}]}}
    got = {c["function"]: c for c in V.check_shares(case, "sampled")}
    assert got["heavy"]["measured"] == pytest.approx(0.75) and got["light"]["measured"] == pytest.approx(0.25) and got["overlap_a"]["measured"] == pytest.approx(0.5)
    assert {c["status"] for c in got.values()} == {"PASS"} and got["host_sleep"]["measured"] == 0.0
    assert [c["status"] for c in V.check_sleeper(case, "sampled")] == ["PASS"]
    case.docs = {"sampled": {"runs": [{"functions": {k: {"sampled_self_share": 0.5} for k in fns}}]}}
    assert {c["status"] for c in V.check_shares(case, "sampled")} == {"UNAVAILABLE"} and V.check_shares(case, "sampled")[0]["reason"].startswith("report field gpu.*.dyn_self_j")


def test_project_reports_and_logs_are_kept_per_program_and_basis_beside_the_report(monkeypatch, tmp_path):
    docs = {"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})}
    _, rep = invoke(monkeypatch, Cli(docs), "python_serial_coarse", tmp_path=tmp_path)
    arts = rep["programs"]["python_serial_coarse"]["artifacts"]
    assert set(arts) == {"sampled", "instrumented"}
    for basis, d in arts.items():
        assert Path(d) == tmp_path / "runs" / "python_serial_coarse" / basis
        assert json.loads((Path(d) / "project.json").read_text())["success"] and (Path(d) / "project.stderr").exists() and (Path(d) / "truth.json").exists()
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)


def test_the_cli_entry_replaces_an_exported_run_id_with_a_fresh_one_that_children_inherit(monkeypatch):
    from codegreen.cli.common import child_env
    monkeypatch.setenv("CODEGREEN_RUN_ID", "harness-run")
    assert CliRunner().invoke(app, ["validate", "--list"]).exit_code == 0
    fresh = os.environ["CODEGREEN_RUN_ID"]
    assert fresh != "harness-run" and len(fresh) == 16 and child_env()["CODEGREEN_RUN_ID"] == fresh


def fine_sizes(spec, basis):
    total, call = (int(x) for x in V.run_cmd(spec, basis).split()[-2:])
    return total, call, 3 * call * (total // (4 * call)), call * (total // (4 * call))


def test_fine_programs_take_their_own_arguments_per_basis_and_the_serial_truth_ratio_is_unchanged(monkeypatch):
    cfg = V.load_config()["validate"]
    for name in ("python_serial_fine", "java_serial_fine"):
        spec = cfg["programs"][name]
        assert set(spec["args_by_basis"]) == set(cfg["bases"])
        (ts, cs, as_, bs), (ti, ci, ai, bi) = (fine_sizes(spec, b) for b in ("sampled", "instrumented"))
        assert ti < ts and cs == ci and ts % (4 * cs) == 0 and ti % (4 * ci) == 0
        assert as_ / bs == ai / bi == spec["truth"]["a"] / spec["truth"]["b"]
    py, jv = (cfg["programs"][n] for n in ("python_serial_fine", "java_serial_fine"))
    assert fine_sizes(py, "sampled")[0] == 64_000_000 and fine_sizes(py, "instrumented")[0] * 2_451_795 / 64_000_000 <= 1_000_000
    assert fine_sizes(jv, "instrumented")[0] / 4_000_000_000 * 4.808 * 183 <= 90
    cli = Cli({"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})})
    _, rep = invoke(monkeypatch, cli, "python_serial_fine")
    cmds = {("--basis" in a): a[a.index("-r") + 1] for a in cli.calls if a[0] == "project"}
    assert cmds[False].endswith(py["args_by_basis"]["sampled"]) and cmds[True].endswith(py["args_by_basis"]["instrumented"])
    assert {c["status"] for c in rep["criteria"] if c["criterion"] == "shares"} == {"PASS"}


class Hang(Cli):
    """Fake run_cli whose `project` of the instrumented basis of `bad` times out (or raises `exc`) after writing partial output."""
    def __init__(self, docs, bad, exc=None):
        super().__init__(docs)
        self.bad, self.exc = bad, exc

    def __call__(self, args, cwd, env, timeout):
        if args[0] == "project" and "--basis" in args and Path(args[2]).parent.name.startswith(f"codegreen_validate_{self.bad}_"):
            raise self.exc or V.CliTimeout(f"`codegreen project` timed out after validate.timeout_s ({timeout} s)", "partial", "probe pass 3")
        return super().__call__(args, cwd, env, timeout)


@pytest.mark.parametrize("exc", [None, RuntimeError("boom")])
def test_one_programs_timeout_or_failure_is_its_own_fail_criterion_and_the_report_is_still_written(monkeypatch, tmp_path, exc):
    docs = {"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})}
    res, rep = invoke(monkeypatch, Hang(docs, "java_serial_fine", exc), "python_serial_coarse", "java_serial_fine", "python_serial_fine", tmp_path=tmp_path)
    assert res.exit_code == 1 and not rep["success"] and json.loads((tmp_path / "r.json").read_text()) == rep
    jsonschema.Draft202012Validator(schemas.load("validate")).validate(rep)
    bad = [c for c in rep["criteria"] if c["status"] == "FAIL"]
    keep = tmp_path / "runs" / "java_serial_fine" / "instrumented"
    assert [(c["program"], c["criterion"], c["basis"]) for c in bad] == [("java_serial_fine", "project", "instrumented")]
    assert ("boom" if exc else "timed out after validate.timeout_s") in bad[0]["reason"] and str(keep) in bad[0]["reason"]
    assert (keep / "project.stderr").read_text() == ("" if exc else "probe pass 3") and (keep / "exit_code").read_text() == "-1\n"
    s = statuses(rep)
    assert s[("java_serial_fine", "shares", "sampled", "a")] == "PASS" and s[("python_serial_fine", "overhead", "instrumented", None)] == "PASS"
    assert rep["programs"]["java_serial_fine"]["status"] == "FAIL" and rep["programs"]["python_serial_coarse"]["status"] == "PASS"


def test_a_crash_outside_the_project_runs_is_that_programs_fail_criterion_not_the_reports_end(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(V, "alone_runs", boom)
    docs = {"serial": doc(GOOD["serial"], overhead={"measured_fraction": 0.02, "predicted_fraction": 0.03})}
    res, rep = invoke(monkeypatch, Cli(docs), "python_energy", "python_serial_coarse", tmp_path=tmp_path)
    assert res.exit_code == 1 and (tmp_path / "r.json").exists()
    assert [(c["program"], c["criterion"], c["status"]) for c in rep["criteria"] if c["status"] == "FAIL"] == [("python_energy", "program", "FAIL")] and "disk full" in rep["criteria"][0]["reason"]
    assert rep["programs"]["python_serial_coarse"]["status"] == "PASS"


def test_calls_programs_judge_recovered_edges_edge_shares_and_library_calls_on_the_sampled_basis():
    from codegreen.cli.common import load_config
    cfg = load_config()["validate"]
    spec = cfg["programs"]["python_calls"]
    assert cfg["kinds"]["calls"] == ["call_edges", "edge_shares", "library_calls"] and set(cfg["kinds"]["calls"]) <= set(cfg["bases"]["instrumented"]["skip"])
    def edge(a, b, share, n=100):
        return {"caller": f"truth.{a}", "callee": f"truth.{b}", "samples": n, "energy_j": share, "share": share}
    good = [edge("main", "drive", 1.0), edge("drive", "p", 1.0), edge("drive", "q", 1.0), edge("drive", "shuffler", 1.0), edge("p", "leaf", 0.74, 900), edge("q", "leaf", 0.26, 300)]
    lib = {"functions": [{"function": "truth.shuffler", "self_j": 1.0, "library_samples": 80, "library_j": 0.99, "omitted": 0,
                          "calls": [{"package": "random", "entry": "random.py:shuffle", "samples": 80, "energy_j": 0.99, "share": 0.99}]}], "packages": [], "omitted_packages": 0}

    def judged(edges):
        case = V.Case("python_calls", spec, cfg, V.normalise(dict(spec["truth"])), {})
        case.docs = {"sampled": {"runs": [{"attribution": {"call_graph": {"edges": edges}, "library_calls": lib}}]}}
        return [c for chk in cfg["kinds"]["calls"] for c in V.CHECKS[chk](case, "sampled")]
    assert {c["status"] for c in judged(good)} == {V.PASS}
    bad = judged([e for e in good if e["caller"] != "truth.q"] + [edge("p", "q", 0.1)])
    assert [c["status"] for c in bad if c["criterion"] == "call_edges"] == [V.FAIL] and "spurious [('p', 'q')]" in bad[0]["reason"] and "missing [('q', 'leaf')]" in bad[0]["reason"]
    assert [c["status"] for c in bad if c["criterion"] == "edge_shares"] == [V.FAIL, V.FAIL], "p's share of leaf is all of it without q's edge"
    few = judged([*good[:4], edge("p", "leaf", 0.75, 30), edge("q", "leaf", 0.25, 10)])
    assert {c["status"] for c in few if c["criterion"] == "edge_shares"} == {V.UNINFORMATIVE}
    case = V.Case("python_calls", spec, cfg, V.normalise(dict(spec["truth"])), {})
    case.docs = {"sampled": {"runs": [{"attribution": {}}]}}
    assert V.check_call_edges(case, "sampled")[0]["status"] == V.UNAVAILABLE
