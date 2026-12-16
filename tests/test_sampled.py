"""codegreen.cli.sampled (function matching, sampled-pass report assembly), the project copy/selection/overhead helpers and the launcher registry."""
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from codegreen.analysis import attribution as at
from codegreen.analysis.line_sampling import Recording
from codegreen.cli import launcher as lc
from codegreen.cli import project as pj
from codegreen.cli import sampled as sm

S = 10**9


def index(*entries, root="/p", ext=(".py",), calls=None):
    return sm.FunctionIndex(list(entries), Path(root), list(ext), calls)


def test_frames_resolve_by_file_and_name_then_by_nearest_declaration():
    ix = index(("a.f", "f", "pkg/a.py", 3), ("b.f", "f", "pkg/b.py", 5), ("a.g", "g", "pkg/a.py", 10), ("a.g@2", "g", "pkg/a.py", 20))
    assert ix.resolve("/p/pkg/a.py", "f", 4) == "a.f" and ix.resolve("/p/pkg/b.py", "f", None) == "b.f"
    assert ix.resolve("/p/pkg/a.py", "g", 25) == "a.g@2" and ix.resolve("/p/pkg/a.py", "g", 12) == "a.g" and ix.resolve("/p/pkg/a.py", "g", None) is None
    assert ix.resolve("/usr/lib/python3/x.py", "f", 4) is None and ix.resolve("/p/pkg/a.py", "missing", 1) is None
    assert ix.resolve("/p/pkg/a.py", "Cls.f", 4) == "a.f"


def test_java_classes_resolve_by_dotted_suffix_without_inner_class_names():
    ix = index(("Busy.f", "f", "src/main/java/org/x/Busy.java", 4), root="/p", ext=(".java",))
    assert ix.resolve("org.x.Busy", "f", 9) == "Busy.f" and ix.resolve("org.x.Busy$Inner", "f", 9) == "Busy.f" and ix.resolve("org.y.Busy", "f", 9) is None


def test_non_project_frames_charge_the_nearest_project_caller_and_all_native_samples_go_to_the_pseudo_function():
    ix = index(("m", "m", "a.py", 1), ("h", "h", "a.py", 5))
    norm = lambda f: f
    out = sm.project_samples([(1, (1, 1), "t", [("/p/a.py", "m", 1), ("/p/a.py", "h", 6), None, ("/usr/lib/x.py", "y", 2)], 1), (2, (1, 1), "t", [None], 1)], norm, ix)
    assert out[0][3] == ("m", "h") and out[1][3] == (sm.NON_PROJECT,)


def synthetic(idle_w=None, wall=None, roots=((1, 1),), procs=(1,), n=40):
    series = [(i * S // 10, i * 1.0) for i in range(n + 1)]
    smp = [(i * S // 10 + 1, (procs[i % len(procs)], 1), "main", [("/p/a.py", "f" if i % 4 else "g", 2 if i % 4 else 6)], S // 10) for i in range(n)]
    ix = index(("f", "f", "a.py", 1), ("g", "g", "a.py", 5))
    return sm.attribute(Recording(smp, frozenset(roots)), wall, series, idle_w, lambda f: f, ix), ix


def test_attribute_splits_energy_and_holds_the_identity_without_idle_power():
    att, _ = synthetic()
    res = att["sampled"]
    assert res["run"]["energy_j"] == pytest.approx(40.0) and set(res["methods"]) == {"f", "g"}
    assert res["methods"]["f"]["self_raw_j"] == pytest.approx(30.0) and "STATIC_RUN_LEVEL_ONLY" in att["flags"] and "IDLE_UNCALIBRATED" in att["warnings"]["STATIC_RUN_LEVEL_ONLY"]
    block = sm.run_block(res, att["static"], {"f": {"exclusive_energy_j": 30.0}, "g": {"exclusive_energy_j": 10.0}}, att["flags"])
    assert abs(block["identity_residual_j"]["raw"]) < 1e-9 and block["concentration"]["top1"] == pytest.approx(0.75) and block["unit"] == "raw_j"
    res["methods"]["f"]["self_raw_j"] += 1.0
    with pytest.raises(AssertionError, match="identity"):
        sm.run_block(res, None, {"f": {"exclusive_energy_j": 1.0}}, [])


def test_static_energy_needs_one_process_one_root_a_wall_pass_and_idle_power():
    wall = Recording([(i * S // 10 + 2, (1, 1), "main", [("/p/a.py", "f", 2)], S // 10) for i in range(40)], frozenset({(1, 1)}))
    att, _ = synthetic(idle_w=2.0, wall=wall)
    assert att["static"] is not None and att["static"]["static_j"] == pytest.approx(2.0 * 4.0) and "STATIC_RUN_LEVEL_ONLY" not in att["flags"]
    other = Recording([(t, (7, 7), *rest) for t, _, *rest in wall.samples], frozenset({(7, 7)}))
    assert synthetic(idle_w=2.0, wall=other)[0]["static"]["methods"]["f"]["static_self_j"] == pytest.approx(att["static"]["methods"]["f"]["static_self_j"])
    assert "2 processes" in synthetic(idle_w=2.0, wall=wall, procs=(1, 2))[0]["warnings"]["STATIC_RUN_LEVEL_ONLY"]
    assert "no wall pass" in synthetic(idle_w=2.0)[0]["warnings"]["STATIC_RUN_LEVEL_ONLY"]
    assert "no root thread" in synthetic(idle_w=2.0, wall=wall, roots=())[0]["warnings"]["STATIC_RUN_LEVEL_ONLY"]
    assert "took no sample" in synthetic(idle_w=2.0, wall=Recording([], frozenset({(1, 1)})))[0]["warnings"]["STATIC_RUN_LEVEL_ONLY"], "a workload shorter than the wall pass's period raised IndexError"


def test_functions_report_keeps_the_adept_fields_and_marks_the_primary_basis():
    att, _ = synthetic()
    rec = {"calls": 10, "child_calls": 0, "incl_wall_ns": S, "excl_wall_ns": S, "incl_cpu_ns": S, "excl_cpu_ns": S, "excl_we_j": 20.0, "excl_wt_ns": S, "incl_we_j": 20.0, "incl_wt_ns": S}
    probe = at.probe_energy([{"name": "f", **rec}], None, run_energy_j=40.0, run_duration_ns=4 * S)
    for basis, primary in (("sampled", "sampled"), ("probe", "probe")):
        out = sm.functions_report(att["sampled"], probe, None, default_basis=basis, update_ns=1e6, probe_cost=(100.0, 100.0), meta={"f": {"line": 2}}, files={"f": "/o/a.py"},
                                  classify=lambda r, i, e, c, ef: "V", quality=lambda n: "measured")
        f = out["f"]
        assert list(out) == ["f", "g"] and f["primary_basis"] == primary and f["file"] == "/o/a.py" and f["line"] == 2 and f["verdict"] == "V" and f["calls"] == 10
        assert f["exclusive_pct"] == pytest.approx(75.0 if primary == "sampled" else 100.0, abs=0.01) and out["g"]["exclusive_pct"] == pytest.approx(25.0) and f["energy_per_call_uj"] == pytest.approx(f["energy_j"] * 1e6 / 10)
        assert f["sampled_self_share"] == pytest.approx(0.75) and f["probe_excl_we_j"] == 20.0 and out["g"]["calls"] is None and out["g"]["energy_per_call_uj"] is None


def make_tree(root: Path) -> Path:
    for rel, body in {"pom.xml": "", "target/classes/A.class": "x", "src/main/java/org/x/build/B.java": "class B {}", "build.gradle": "", "build/out.o": "x",
                      "mod/pom.xml": "", "mod/target/t": "x", ".codegreen_backup/z": "x", ".git/HEAD": "ref", "empty/.keep": ""}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    (root / "empty/.keep").unlink()
    os.symlink("pom.xml", root / "link")
    return root


def test_copy_leaves_out_only_excluded_names_and_declared_build_outputs(tmp_path):
    from codegreen.cli.common import _load_language_config, load_config
    src = make_tree(tmp_path / "o")
    copy = pj.make_copy(src, tmp_path / "w", _load_language_config("java")["project_config"], load_config()["measurement"]["project"]["copy"])
    got = {p.relative_to(copy).as_posix() for p in copy.rglob("*")}
    assert {"pom.xml", "build.gradle", "src/main/java/org/x/build/B.java", ".git/HEAD", "empty", "link", "mod/pom.xml"} <= got
    assert not {"target", "build", "mod/target", ".codegreen_backup"} & got and os.readlink(copy / "link") == "pom.xml"
    (copy / "pom.xml").write_text("changed")
    assert (src / "pom.xml").read_text() == ""


def test_copy_refuses_a_non_empty_workdir_and_too_little_free_space(tmp_path, monkeypatch):
    from codegreen.cli.common import _load_language_config, load_config
    src = make_tree(tmp_path / "o")
    cfg = (_load_language_config("java")["project_config"], load_config()["measurement"]["project"]["copy"])
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "x").write_text("")
    with pytest.raises(RuntimeError, match="not empty"):
        pj.make_copy(src, tmp_path / "w", *cfg)
    monkeypatch.setattr(pj.shutil, "disk_usage", lambda p: SimpleNamespace(free=1))
    with pytest.raises(RuntimeError, match="GB free"):
        pj.make_copy(src, tmp_path / "w2", *cfg)


def test_isolation_prepends_to_the_callers_value_and_warns_about_existing_shared_caches(tmp_path, monkeypatch):
    cfg = {"build_isolation": {"env": {"GRADLE_OPTS": "-Dx=1"}, "shared_caches": [str(tmp_path), str(tmp_path / "none")]}}
    env, warn = pj.isolation(cfg, {"GRADLE_OPTS": "-Xmx1g"})
    assert env["GRADLE_OPTS"] == "-Dx=1 -Xmx1g" and list(warn) == ["BUILD_CACHE_SHARED"] and str(tmp_path / "none") not in warn["BUILD_CACHE_SHARED"]
    assert pj.isolation({}, {"A": "1"}) == ({"A": "1"}, {})


def test_selection_follows_sampled_self_energy_and_function_points_filter_by_record_name():
    methods = {n: {"self_raw_j": v} for n, v in {"a": 60.0, "b": 30.0, "c": 9.5, "d": 0.5, sm.NON_PROJECT: 50.0}.items()}
    run = {"idle_w": None}
    assert pj.select_sampled({"run": run, "methods": methods}, {"cumulative_share": 0.9, "min_self_share": 0.01}) == {"a", "b"}
    assert pj.select_sampled({"run": run, "methods": methods}, {"cumulative_share": 1.0, "min_self_share": 0.01}) == {"a", "b", "c"}
    pt = lambda t, name, start: SimpleNamespace(type=t, name=name, metadata={"function_start": start, "record_name": name})
    pts = [pt("function_enter", "a", 1), pt("function_exit", "a", 1), pt("function_enter", "b", 2), pt("function_exit", "b", 2), SimpleNamespace(type="loop_enter", name="", metadata={})]
    assert [(p.type, p.name) for p in pj.keep_functions(pts, {"b"})] == [("function_enter", "b"), ("function_exit", "b"), ("loop_enter", "")]


def test_overhead_check_compares_measured_and_predicted_fractions():
    cfg = {"max_overhead_pct": 10.0}
    probe = lambda calls: {"f": {"calls": calls, "child_calls": 0}}
    base = {"cpu_ns": S, "wall_s": 1.0, "score": None}
    ok = sm.overhead_block(base, {"cpu_ns": int(1.04 * S), "own_cpu_ns": 0, "score": None}, probe(200_000), None, (100.0, 100.0), cfg, True, 0.10)
    assert ok["measured_fraction"] == pytest.approx(0.04) and ok["predicted_fraction"] == pytest.approx(0.04) and ok["flags"] == {} and ok["metric"] == "cpu_time_excl_sampler"
    bad = sm.overhead_block(base, {"cpu_ns": int(1.3 * S), "own_cpu_ns": 0, "score": None}, probe(750_000), None, (100.0, 100.0), cfg, True, 0.10)
    assert set(bad["flags"]) == {"OVERHEAD_HIGH", "OVERHEAD_MISPREDICTED"}
    assert sm.overhead_flags(142.95, 145.14, cfg, 0.10) == {"OVERHEAD_HIGH": sm.overhead_flags(None, 145.14, cfg, 0.10)["OVERHEAD_HIGH"]}, \
        "java_serial_fine: 14295 % vs 14514 % is a log ratio of -0.015, within validate's tolerance, not 219 points off"
    wall = sm.overhead_block({"cpu_ns": None, "wall_s": 2.0, "score": 2.0}, {"cpu_ns": None, "score": 2.16}, probe(1_000_000), (100.0, 0.0), None, cfg, True, 0.10)
    assert wall["measured_fraction"] == pytest.approx(0.08) and wall["metric"] == "harness_score" and wall["predicted_fraction"] == pytest.approx(0.05) and wall["flags"] == {}
    both = sm.overhead_block(base, {"cpu_ns": int(1.04 * S), "own_cpu_ns": 0, "score": None}, {"f": {"calls": 100_000, "child_calls": 100_000}}, None, (100.0, 100.0), cfg, True, 0.10)
    assert both["predicted_fraction"] == pytest.approx(0.02) and both["probe_pairs"] == 100_000
    none = sm.overhead_block({"cpu_ns": None, "wall_s": 1.0, "score": None}, {"cpu_ns": None, "score": None}, probe(1), None, None, cfg, True, 0.10)
    assert "OVERHEAD_UNMEASURED" in none["flags"] and none["predicted_fraction"] is None


def test_overhead_check_leaves_the_probe_pass_samplers_cpu_out_of_the_measured_overhead():
    cfg = {"max_overhead_pct": 10.0}
    probe = {"f": {"calls": 200_000, "child_calls": 0}}
    base = {"cpu_ns": S, "wall_s": 1.0, "score": None}
    probed = {"cpu_ns": int(1.34 * S), "own_cpu_ns": int(0.3 * S), "score": None}
    out = sm.overhead_block(base, probed, probe, None, (100.0, 100.0), cfg, True, 0.10)
    assert out["measured_fraction"] == pytest.approx(0.04) and out["flags"] == {}
    unknown = sm.overhead_block(base, {**probed, "own_cpu_ns": None}, probe, None, (100.0, 100.0), cfg, True, 0.10)
    assert unknown["measured_fraction"] is None and "OVERHEAD_UNMEASURED" in unknown["flags"]
    unpinned = sm.overhead_block({**base, "score": 1.0}, {**probed, "score": 1.3}, probe, None, (100.0, 100.0), cfg, False, 0.10)
    assert unpinned["metric"] == "cpu_time_excl_sampler" and unpinned["measured_fraction"] == pytest.approx(0.04)


def test_overhead_pairs_report_medians_a_bootstrap_interval_and_flag_noise_beyond_the_tolerance():
    cfg = {"max_overhead_pct": 10.0, "seed": 0, "bootstrap": 200}
    pair = lambda m, p=0.04: {"measured_fraction": m, "predicted_fraction": p, "metric": "cpu_time_excl_sampler", "predicted_clock": "cpu", "probe_pairs": 1, "flags": {}}
    tight = sm.overhead_runs([pair(m) for m in (0.040, 0.041, 0.039, 0.040, 0.042)], cfg, 0.95, 0.10)
    assert tight["measured_fraction"] == pytest.approx(0.040) and tight["runs"] == 5 and tight["flags"] == {} and abs(tight["log_ratio"]) < 0.01
    lo, hi = tight["log_ratio_ci"]
    assert lo <= tight["log_ratio"] <= hi and hi - lo < 0.02
    assert tight == sm.overhead_runs([pair(m) for m in (0.040, 0.041, 0.039, 0.040, 0.042)], cfg, 0.95, 0.10)
    noisy = sm.overhead_runs([pair(m) for m in (-0.3, 0.5, 0.04, 0.9, -0.2)], cfg, 0.95, 0.10)
    assert "OVERHEAD_UNINFORMATIVE" in noisy["flags"] and noisy["measured_fraction"] == pytest.approx(0.04)
    missing = {**pair(None), "predicted_fraction": None, "flags": {"OVERHEAD_UNMEASURED": "x"}}
    assert sm.overhead_runs([pair(0.04), missing][1:], cfg, 0.95, 0.10)["flags"] == {"OVERHEAD_UNMEASURED": "x"}
    assert sm.overhead_runs([pair(0.2), missing], cfg, 0.95, 0.10)["runs"] == 1


def test_jmh_scores_become_work_per_operation_and_harness_arguments_come_from_config(tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps([{"mode": "thrpt", "primaryMetric": {"score": 4.0}}, {"mode": "thrpt", "primaryMetric": {"score": 2.0}}, {"mode": "thrpt", "primaryMetric": {"score": 8.0}}]))
    assert sm.jmh_json(f) == pytest.approx(0.25)
    f.write_text(json.dumps([{"mode": "thrpt", "primaryMetric": {"score": 1}}, {"mode": "avgt", "primaryMetric": {"score": 1}}]))
    with pytest.raises(ValueError, match="several modes"):
        sm.jmh_json(f)
    from codegreen.cli.common import load_config
    h = load_config()["measurement"]["project"]["overhead"]["harnesses"]
    cmd = "java -jar target/benchmarks.jar Foo"
    assert sm.harness_for(cmd, h) == "jmh" and sm.harness_for("python main.py", h) is None
    assert sm.harnessed(cmd, {"harness": "jmh"}, h, Path("/t/x.json")) == cmd + " -rf json -rff /t/x.json" and sm.harnessed("python m.py", {"harness": None}, h, Path("/t")) == "python m.py"


def test_cap_watch_stops_the_run_only_after_the_early_check_and_when_the_projection_exceeds_the_cap(tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(pj.os, "killpg", lambda pgid, sig: killed.append(sig))
    monkeypatch.setattr(pj.os, "getpgid", lambda pid: pid)
    prog = tmp_path / "p.json"
    gpu_calls = []
    pid = lambda n: tmp_path / f"p.json.{n}"
    watch = pj.CapWatch(type("G", (), {"poll_s": 1.0, "__call__": lambda self, pid: gpu_calls.append(pid)})(), prog, 100.0, 5.0, 10.0)
    watch(1)
    pid(7).write_text(json.dumps({"checkpoints": 100, "elapsed_s": 2.0, "cap": 1000}))
    watch(1)
    assert not killed and not watch.tripped
    pid(7).write_text(json.dumps({"checkpoints": 600, "elapsed_s": 6.0, "cap": 5000}))
    watch(1)
    assert watch.tripped["projected"] == pytest.approx(10000.0) and len(killed) == 1 and len(gpu_calls) == 3
    pid(7).write_text(json.dumps({"checkpoints": 10, "elapsed_s": 6.0, "cap": 5000}))
    watch(1)
    assert len(killed) == 1


def test_cap_watch_stops_a_run_without_progress_files_past_the_wall_bound(tmp_path, monkeypatch):
    """A Java or native probe run writes no progress file: the wall bound alone stops it, at max_wall_factor x the sampled wall time."""
    killed, now = [], [0.0]
    monkeypatch.setattr(pj.os, "killpg", lambda pgid, sig: killed.append(sig))
    monkeypatch.setattr(pj.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(pj.time, "monotonic", lambda: now[0])
    watch = pj.CapWatch(type("G", (), {"poll_s": 1.0, "__call__": lambda self, pid: None})(), tmp_path / "p.json", 30.0, 5.0, 10.0)
    now[0] = 299.0
    watch(1)
    assert not killed and not watch.tripped and not watch.seen
    now[0] = 301.0
    watch(1)
    assert watch.tripped == {"wall_s": 301.0, "expected_wall_s": 30.0, "max_wall_factor": 10.0} and len(killed) == 1
    short = pj.CapWatch(type("G", (), {"poll_s": 1.0, "__call__": lambda self, pid: None})(), tmp_path / "q.json", 0.05, 5.0, 10.0)
    now[0] += 4.0
    short(2)
    assert not short.tripped, "a short run's start-up is not an overrun before early_check_s"


def test_probe_buffer_holds_every_reading_until_the_probe_run_is_stopped():
    """3232 s sampled run (kafka JMH), 10 ms readings, stop at 10x: 3.23 M readings; a short run keeps the configured size."""
    cfg = {"measurement": {"nemb": {"coordinator": {"measurement_buffer_size": 100000, "measurement_interval_ms": 10}},
                           "project": {"cap": {"early_check_s": 5, "max_wall_factor": 10}}}}
    assert pj.probe_buffer(3232.0, cfg) == 3232001
    assert pj.probe_buffer(0.05, cfg) == 100000


def test_cap_watch_sums_the_progress_files_of_every_process_and_ignores_a_file_being_replaced(tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(pj.os, "killpg", lambda pgid, sig: killed.append(sig))
    monkeypatch.setattr(pj.os, "getpgid", lambda pid: pid)
    watch = pj.CapWatch(type("G", (), {"poll_s": 1.0, "__call__": lambda self, pid: None})(), tmp_path / "p.json", 10.0, 5.0, 10.0)
    for n, c in ((1, 300), (2, 300)):
        (tmp_path / f"p.json.{n}").write_text(json.dumps({"checkpoints": c, "elapsed_s": 6.0, "cap": 1000}))
    (tmp_path / "p.json.3").write_text("{")
    (tmp_path / "p.json").write_text(json.dumps({"checkpoints": 10**9, "elapsed_s": 6.0, "cap": 1000}))
    watch(1)
    assert watch.seen and not killed
    (tmp_path / "p.json.4").write_text(json.dumps({"checkpoints": 300, "elapsed_s": 6.0, "cap": 1000}))
    watch(1)
    assert watch.tripped["checkpoints"] == 900 and watch.tripped["projected"] == pytest.approx(1500.0) and len(killed) == 1


def test_v2_probe_records_fold_into_the_legacy_totals_and_keep_their_fields(tmp_path):
    rec = {"schema_version": "2", "pid": 7, "os_tid": 8, "thread_name": "main", "name": "f", "file": "a.py", "line": 1, "calls": 3, "child_calls": 1, "incl_wall_ns": 30, "excl_wall_ns": 20,
           "incl_cpu_ns": 30, "excl_cpu_ns": 20, "excl_we_j": 0.5, "excl_wt_ns": 20, "incl_we_j": 0.75, "incl_wt_ns": 30, "incl_uj_raw": 750000, "excl_uj_raw": 500000}
    f = tmp_path / "cp.sum"
    f.write_text(f"CG_CP_SUM|{json.dumps(rec)}\nCG_CP_META|{json.dumps({'interval_ms': 1, 'calibration': {'c_self_wall_ns': 10}})}\n")
    data, meta, v2 = {}, [], []
    assert list(pj._stderr_checkpoint_events(str(f), data, meta, v2)) == [] and v2 == [rec] and meta[0]["calibration"]["c_self_wall_ns"] == 10
    assert data["f"] == {"inclusive_uj": 750000, "exclusive_uj": 500000, "time_ns": 30, "calls": 3}


def test_result_blocks_are_all_returned_once_each():
    from codegreen.cli.backends import _NEMB_RESULT_END, _NEMB_RESULT_START, nemb_result_blocks
    blk = lambda d: f"{_NEMB_RESULT_START}\n{json.dumps(d)}\n{_NEMB_RESULT_END}\n"
    a, b = {"measurements": [1], "sampler": {"x": 1}}, {"measurements": [2], "sampler": {"x": 1}}
    assert nemb_result_blocks("out\n" + blk(a) + blk(b) + blk(a)) == [a, b] and nemb_result_blocks("none") == []


class FakeDocker:
    def __init__(self, monkeypatch, *, present=True, daemon=True, image=True):
        self.calls = []
        monkeypatch.setattr(lc.shutil, "which", lambda b: "/usr/bin/docker" if present else None)

        def run(argv, **kw):
            self.calls.append(argv)
            rc = 0 if (argv[1] != "info" or daemon) and (argv[1] != "image" or image) else 1
            return subprocess.CompletedProcess(argv, rc, "", "")
        monkeypatch.setattr(lc.subprocess, "run", run)


def docker_cfg(monkeypatch, **kw):
    real = lc.load_config()
    cfg = {**real, "launchers": {**real["launchers"], "docker": {**real["launchers"]["docker"], **kw}}}
    monkeypatch.setattr(lc, "load_config", lambda *a, **k: cfg)


def test_docker_probe_names_the_first_missing_requirement(monkeypatch):
    d = lc.DockerLauncher()
    docker_cfg(monkeypatch, image="img:1", mounts=["/opt/tools"])
    FakeDocker(monkeypatch, present=False)
    assert "not on PATH" in d.probe().reason
    FakeDocker(monkeypatch, daemon=False)
    assert "daemon" in d.probe().reason
    FakeDocker(monkeypatch, image=False)
    assert "img:1" in d.probe().reason
    FakeDocker(monkeypatch)
    assert d.probe().available and "not mounted" in d.probe(["/home/u/py-spy"]).reason and d.probe(["/opt/tools/py-spy"]).available
    docker_cfg(monkeypatch, image="")
    assert "image is empty" in d.probe().reason


def test_docker_prepares_a_pinned_run_with_same_path_mounts_and_a_path_map(monkeypatch, tmp_path):
    docker_cfg(monkeypatch, image="img:1", mounts=["/opt/tools", "/data:/mnt/data:rw"], cap_add=["SYS_PTRACE"], network="none", user="host")
    p = lc.DockerLauncher().prepare(["python", "w.py"], False, str(tmp_path), {"A": "1", "PATH": os.environ["PATH"]}, "2-3", "cg-1")
    argv = p.cmd
    assert p.pinned and argv[:3] == ["docker", "run", "--rm"] and argv[argv.index("--cpuset-cpus") + 1] == "2,3" and argv[argv.index("--cap-add") + 1] == "SYS_PTRACE"
    assert "/opt/tools:/opt/tools:ro" in argv and "/data:/mnt/data:rw" in argv and f"{tmp_path}:{tmp_path}:rw" in argv and "A=1" in argv
    assert argv[argv.index("-w") + 1] == str(tmp_path) and argv[-3:] == ["img:1", "python", "w.py"]
    assert p.path_map == {"/mnt/data": "/data"} and argv[argv.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    sh = lc.DockerLauncher().prepare("echo a | cat", True, None, {}, "", "cg-2")
    assert sh.cmd[-3:] == ["sh", "-c", "echo a | cat"] and "--cpuset-cpus" not in sh.cmd


def test_local_launch_reports_cpu_time_launcher_and_empty_maps(tmp_path):
    res = lc.launch(["python3", "-c", "x = sum(i * i for i in range(2_000_000))"], timeout=60)
    assert res.returncode == 0 and res.launcher == "local" and res.cpu_ns > 5 * 10**7 and res.path_map == {} and res.pid_map == {}
    assert lc.LAUNCHERS.get("local").probe().available and lc.LAUNCHERS.get("docker").name == "docker"
    with pytest.raises(KeyError):
        lc.LAUNCHERS.get("podman")


def test_a_provider_outside_the_headline_only_warns():
    from test_report_audit import _vprov, _vsampler
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _measurement_cfg, measurement_validity, with_headline
    vcfg = _measurement_cfg()
    bad = lambda name, hw: _vprov(name, hw, counter_check={f"{name}.d": {"reads": 1, "span_ns": 5 * 10**8, "counter_j": 1.0, "integral_j": 10.0}})
    both = _vsampler(providers=[_vprov(), bad("nvidia_gpu", "gpu")])
    raw = measurement_validity(None, both, {}, vcfg)
    assert raw["reasons"] == ["COUNTER_INTEGRAL_DIVERGED"]
    out = with_headline(raw, None, both, vcfg, {"package-0"})
    assert out["status"] == "valid" and "outside the headline" in out["warnings"]["COUNTER_INTEGRAL_DIVERGED"]
    cpu_bad = _vsampler(providers=[bad("intel_rapl", "cpu"), bad("nvidia_gpu", "gpu")])
    assert with_headline(measurement_validity(None, cpu_bad, {}, vcfg), None, cpu_bad, vcfg, {"package-0"})["status"] == "invalid"
    assert with_headline(raw, None, both, vcfg, {"package-0", "gpu0"})["status"] == "invalid"


def test_launcher_path_map_and_pid_map_rewrite_frames_and_keys():
    rec = Recording([(1, (5, 5), "t", ("f (/mnt/data/pkg/a.py:3)", "g (/mnt/database/b.py:1)", "sin"), 10)], frozenset({(5, 5)}))
    out = sm.remap_launch(rec, SimpleNamespace(pid_map={5: 4242}, path_map={"/mnt/data": "/data/"}))
    assert out.samples[0][1] == (4242, 5) and out.samples[0][3] == ("f (/data/pkg/a.py:3)", "g (/mnt/database/b.py:1)", "sin") and out.roots == {(4242, 5)}
    assert sm.remap_launch(rec, SimpleNamespace(pid_map={}, path_map={})).samples == rec.samples


def test_python_runtime_writes_cap_progress_atomically_and_rate_limited(tmp_path, monkeypatch):
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    from codegreen.cli.common import load_config
    cap = load_config()["measurement"]["project"]["cap"]
    path = tmp_path / "p.json"
    monkeypatch.setenv(cap["progress_file_env"], str(path))
    monkeypatch.setattr(rt, "_progress", {"init": False, "path": None, "n": 0, "t0": 0.0, "last": 0.0, "every": 0.0, "cap": 0})
    clock = iter([100.0, 100.1, 100.2, 101.0, 101.1])
    monkeypatch.setattr(rt.time, "monotonic", lambda: next(clock))
    rt._progress_init()
    for _ in range(3):
        rt._progress_tick()
    mine = tmp_path / f"p.json.{os.getpid()}"
    got = json.loads(mine.read_text())
    assert got["cap"] == load_config()["measurement"]["report"]["max_checkpoints"] and got["checkpoints"] == 3 and got["elapsed_s"] == pytest.approx(1.0) and list(tmp_path.iterdir()) == [mine]


def test_python_runtime_progress_writes_from_concurrent_threads_never_raise_into_them(tmp_path, monkeypatch):
    """python_threads lost a worker (truth b = 0 CPU-s): threads passing the write interval together shared the temporary
    file and the second os.replace raised FileNotFoundError out of the probe, ending the thread."""
    import threading
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    from codegreen.cli.common import load_config
    monkeypatch.setenv(load_config()["measurement"]["project"]["cap"]["progress_file_env"], str(tmp_path / "p.json"))
    monkeypatch.setattr(rt, "_progress", {"init": False, "path": None, "n": 0, "t0": 0.0, "last": 0.0, "every": 0.0, "cap": 0})
    rt._progress_init()
    rt._progress["every"], errors = 0.0, []

    def tick():
        try:
            for _ in range(500):
                rt._progress_tick()
        except Exception as e:
            errors.append(e)
    ts = [threading.Thread(target=tick) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == [] and json.loads((tmp_path / f"p.json.{os.getpid()}").read_text())["checkpoints"] > 0


def test_a_forked_child_restarts_its_probe_count_and_elapsed_time(monkeypatch):
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    monkeypatch.setitem(rt._progress, "n", 500)
    monkeypatch.setitem(rt._progress, "t0", 1.0)
    pid = os.fork()
    if pid == 0:
        os._exit(0 if rt._progress["n"] == 0 and rt._progress["t0"] > 1.0 else 1)
    assert os.waitpid(pid, 0)[1] == 0 and rt._progress["n"] == 500


def test_cap_check_is_unavailable_for_a_runtime_that_writes_no_progress(tmp_path):
    watch = pj.CapWatch(type("G", (), {"poll_s": 1.0, "__call__": lambda self, pid: None})(), tmp_path / "none.json", 10.0, 1.0, 10.0)
    watch(1)
    assert not watch.seen
    (tmp_path / "none.json.9").write_text(json.dumps({"checkpoints": 1, "elapsed_s": 0.1, "cap": 9}))
    watch(1)
    assert watch.seen


def test_the_run_is_judged_by_the_workloads_exit_status_not_the_samplers(tmp_path, fake_sampled, monkeypatch):
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    from codegreen.cli import backends
    (tmp_path / "w.py").write_text("def main():\n    return 1\n\n\nmain()\n")
    fake_sampled([[("w.py", "main", 1)]])
    inner = sm.run_sampled
    monkeypatch.setattr(sm, "run_sampled", lambda *a, **k: (lambda r: {**r, "launch": SimpleNamespace(**{**vars(r["launch"]), "returncode": 1})})(inner(*a, **k)))
    monkeypatch.setattr(backends._NEMBBackend, "is_available", lambda self: True)
    r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "true", "--json"])
    assert r.exit_code == 0 and json.loads(r.stdout[r.stdout.index("{"):])["runs"][0]["validity"]["status"] == "valid", r.output


def test_the_sampler_wrapper_runs_outside_the_pin_and_the_workload_behind_it(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sm.line_sampling, "capabilities", lambda *a, **k: {"available": True})
    monkeypatch.setattr(sm, "_NEMBBackend", lambda: SimpleNamespace(_load=lambda: None))
    monkeypatch.setattr(sm, "GpuWatch", type("W", (), {"__init__": lambda self, lib: None, "poll_s": 1, "__call__": lambda self, pid: None}))
    monkeypatch.setattr(sm, "Session", lambda *a, **k: SimpleNamespace(start=lambda: SimpleNamespace(task=lambda n: __import__("contextlib").nullcontext(), stop=lambda: None)))
    monkeypatch.setattr(sm, "confine_parent", lambda cores: None)
    monkeypatch.setattr(sm, "coordinator_interval_ms", lambda: 100)

    def popen(cmd, **kw):
        seen.append(cmd)
        raise RuntimeError("stop")
    monkeypatch.setattr(lc.subprocess, "Popen", popen)
    with pytest.raises(RuntimeError, match="stop"):
        sm.run_sampled("python", "python w.py", cwd=str(tmp_path), env={}, out_dir=tmp_path / "o", cores="2,3")
    c = seen[0]
    i = c.index("--")
    assert c[0].endswith("py-spy") and c[i + 1:i + 4] == ["taskset", "-c", "2,3"] and "taskset" not in c[:i] and c[i + 4] == "python", c


def test_the_sampler_note_needs_a_sampler_in_this_process_and_no_library_is_loaded_to_find_out(monkeypatch):
    import shutil
    from codegreen.cli import backends
    rt = lc.runtime
    monkeypatch.setattr(rt, "load_nemb_library", lambda: (_ for _ in ()).throw(AssertionError("loaded a library")))
    monkeypatch.setattr(backends, "_ENERGY_BACKENDS", [])
    monkeypatch.setattr(rt, "_nemb_client", None)
    assert lc.own_sampler_tid() == -1
    monkeypatch.setattr(rt, "_nemb_client", SimpleNamespace(lib=SimpleNamespace(nemb_sampler_tid=lambda: 4242)))
    assert lc.own_sampler_tid() == 4242
    if not shutil.which("taskset"):
        return
    cpu = str(sorted(os.sched_getaffinity(0))[0])
    monkeypatch.setattr(lc, "_SAMPLER_NOTE", "no CPU left for it")
    assert "SAMPLER_SHARES_WORKLOAD_CPUS" in lc.launch(["true"], cores=cpu).warnings
    monkeypatch.setattr(rt, "_nemb_client", None)
    assert "SAMPLER_SHARES_WORKLOAD_CPUS" not in lc.launch(["true"], cores=cpu).warnings


def copy_cfg():
    from codegreen.cli.common import _load_language_config, load_config
    return _load_language_config("java")["project_config"], load_config()["measurement"]["project"]["copy"]


def test_copy_repoints_absolute_symlinks_into_the_copy_so_no_write_reaches_the_original(tmp_path):
    src = make_tree(tmp_path / "o")
    (src / "real.txt").write_text("orig")
    os.symlink(src / "real.txt", src / "abs_in")
    os.symlink(tmp_path / "o" / "mod", src / "abs_dir")
    os.symlink(tmp_path / "elsewhere", src / "abs_out")
    os.symlink(src / "abs_in", src / "chain")
    link = tmp_path / "viewed"
    os.symlink(src, link)
    os.symlink(link / "real.txt", src / "abs_via_symlinked_root")
    copy = pj.make_copy(src, tmp_path / "w", *copy_cfg())
    for n in ("abs_in", "chain", "abs_via_symlinked_root"):
        assert (copy / n).resolve() == (copy / "real.txt").resolve(), n
    assert (copy / "abs_dir").resolve() == (copy / "mod").resolve() and os.readlink(copy / "abs_out") == str(tmp_path / "elsewhere")
    (copy / "abs_in").write_text("changed through the link")
    assert (src / "real.txt").read_text() == "orig"
    pj.inside(copy / "abs_in", copy)
    with pytest.raises(pj.ProjectFailure, match="outside the copy") as e:
        pj.inside(src / "real.txt", copy)
    assert e.value.code == "WRITE_OUTSIDE_COPY"
    (tmp_path / "elsewhere").write_text("x")
    with pytest.raises(pj.ProjectFailure, match="outside the copy"):
        pj.inside(copy / "abs_out", copy)


def test_copy_refuses_a_workdir_or_workdir_root_inside_the_project(tmp_path):
    src = make_tree(tmp_path / "o")
    java, cfg = copy_cfg()
    for inner in (src / "copy", src, src / "a" / "b"):
        with pytest.raises(RuntimeError, match="inside the project"):
            pj.make_copy(src, inner, java, cfg)
    assert not (src / "copy").exists()
    link = tmp_path / "viewed"
    os.symlink(src, link)
    with pytest.raises(RuntimeError, match="inside the project"):
        pj.make_copy(src, link / "copy", java, cfg)
    with pytest.raises(RuntimeError, match="inside the project"):
        pj.make_copy(src, None, java, {**cfg, "workdir_root": str(src)})


def test_path_rewrites_keep_prefix_sharing_paths_and_cover_a_symlinked_root():
    roots = ["/data/proj", "/data/proj-link", "/real/proj"]
    rw = lambda t: pj.rewrite_paths(t, roots, "/tmp/copy")
    assert rw("cd /data/proj && ls /data/proj/src /data/proj2/x /data/proj-link/y") == "cd /tmp/copy && ls /tmp/copy/src /data/proj2/x /tmp/copy/y"
    assert rw("-Dp=/data/proj;--cp='/real/proj':/real/projx \"/data/proj\"") == "-Dp=/tmp/copy;--cp='/tmp/copy':/real/projx \"/tmp/copy\""
    assert rw("/real/proj") == "/tmp/copy" and rw("/data/projx/a /data/pro") == "/data/projx/a /data/pro"
    assert pj.rewrite_paths("/tmp/copy-x/f /tmp/copy/f", ["/tmp/copy"], "/data/proj") == "/tmp/copy-x/f /data/proj/f"
    d = lambda t: pj.rewrite_paths(t, ["/data/proj"], "/c")
    assert d("(cd /data/proj)") == "(cd /c)" and d("x /data/proj|y") == "x /c|y" and d("a=/data/proj,/data/proj/b") == "a=/c,/c/b"
    assert d("/mnt/data/proj ~/data/proj x/data/proj") == "/mnt/data/proj ~/data/proj x/data/proj"


def test_functions_report_marks_an_unmeasurable_function_not_zero_and_calls_unknown_without_a_probe():
    att, _ = synthetic(idle_w=1.0)
    rec = {"calls": 10, "child_calls": 0, "incl_wall_ns": S, "excl_wall_ns": S, "incl_cpu_ns": S, "excl_cpu_ns": S, "excl_we_j": 20.0, "excl_wt_ns": S, "incl_we_j": 20.0, "incl_wt_ns": S}
    probe = at.probe_energy([{"name": "f", **rec}], None, run_energy_j=40.0, run_duration_ns=4 * S)
    kw = dict(update_ns=1e6, probe_cost=(100.0, 100.0), meta={}, files={}, classify=lambda r, i, e, c, ef: "V", quality=lambda n: None)
    out = sm.functions_report(att["sampled"], probe, None, default_basis="probe", **kw)
    assert out["f"]["primary_basis"] is None and out["f"]["basis_reason"] == "no_probe_idle" and out["f"]["verdict"] == "unmeasured" and list(out) == ["g", "f"]
    assert all(out["f"][k] is None for k in ("energy_j", "energy_pct", "exclusive_energy_j", "exclusive_pct", "self_ratio", "energy_per_call_uj")) and out["f"]["calls"] == 10
    assert out["g"]["exclusive_pct"] == pytest.approx(25.0) and out["g"]["calls"] is None
    auto = sm.functions_report(att["sampled"], probe, None, default_basis="auto", **kw)
    assert auto["f"]["primary_basis"] == "sampled" and auto["f"]["basis_reason"] == "no_probe_idle"
    only = sm.functions_report(att["sampled"], None, None, default_basis="sampled", probed=None, **kw)
    assert all(f["calls"] is None and f["energy_per_call_uj"] is None for f in only.values())
    probed = sm.functions_report(att["sampled"], probe, None, default_basis="sampled", probed={"f", "g"}, **kw)
    assert probed["f"]["calls"] == 10 and probed["g"]["calls"] == 0 and probed["g"]["energy_per_call_uj"] is None
    assert sm.functions_report(att["sampled"], probe, None, default_basis="sampled", probed={"f"}, **kw)["g"]["calls"] is None


def test_every_pct_is_a_share_of_the_attributed_energy_of_the_run_its_primary_basis_measured():
    """A probe-primary function over the sampled run's total mixed two runs (java_serial_fine forced probe: attribution_pct
    4289 %, the 80 s probe run's energy over the 0.9 s sampled run's)."""
    att, _ = synthetic(idle_w=1.0)
    rec = {"calls": 10, "child_calls": 0, "incl_wall_ns": S, "excl_wall_ns": S, "incl_cpu_ns": S, "excl_cpu_ns": S, "excl_we_j": 20.0, "excl_wt_ns": S, "incl_we_j": 20.0, "incl_wt_ns": S}
    probe = at.probe_energy([{"name": "f", **rec}], 1.0, run_energy_j=40.0, run_duration_ns=4 * S)
    kw = dict(update_ns=1e5, probe_cost=(100.0, 100.0), meta={}, files={}, classify=lambda r, i, e, c, ef: "V", quality=lambda n: None, probed={"f"})
    sampled_dyn = sum(m["self_dyn_j"] for m in att["sampled"]["methods"].values())
    for basis in ("auto", "probe"):
        out = sm.functions_report(att["sampled"], probe, None, default_basis=basis, **kw)
        assert out["f"]["primary_basis"] == "probe" and out["f"]["exclusive_pct"] == pytest.approx(100.0) and out["f"]["energy_pct"] == pytest.approx(100.0)
        assert out["g"]["primary_basis"] == "sampled" and out["g"]["exclusive_pct"] == pytest.approx(out["g"]["exclusive_energy_j"] / sampled_dyn * 100, abs=0.01)


def test_the_gpu_source_receives_the_wall_passs_root_thread_samples(monkeypatch):
    wall = Recording([(i * S // 10 + 2, (1, 1), "main", [("/p/a.py", "f", 2)], S // 10) for i in range(40)] + [(S // 2, (1, 2), "w", [("/p/a.py", "g", 6)], S // 10)], frozenset({(1, 1)}))
    att, ix = synthetic(idle_w=2.0, wall=wall)
    assert len(att["root_wall"]) == 40 and att["root_wall"][0] == (2, ("f",)) and synthetic(idle_w=2.0)[0]["root_wall"] is None
    seen = {}
    import codegreen.analysis.gpu_attribution  # noqa: F401
    monkeypatch.setitem(at.ATTRIBUTION_SOURCES._items, "gpu_kernels", type("S", (), {"attribute": staticmethod(lambda series, trace, idle_w, **kw: seen.update(kw) or {"methods": {}})})())
    out = sm.extra_sources({"gpu_trace": {}, "gpu_series": {"gpu0": [(0, 0.0), (S, 1.0)]}, "att": att}, ix, {"gpu0": {"mean_w": 1.0}})
    assert seen["root_samples"] == att["root_wall"] and "gpu0" in out


def test_overhead_leaves_out_the_calibration_cpu_counts_only_processes_with_a_sampler_and_is_unmeasured_without_their_cpu_time():
    cfg = {"max_overhead_pct": 10.0}
    meta = [{"codegreen_cpu_ns": 100, "calibration_cpu_ns": 40}, {"codegreen_cpu_ns": 10, "calibration_cpu_ns": 5}]
    blocks = [{"sampler": {"codegreen_cpu_ns": 7}, "probe": {"calibration_cpu_ns": 3}}]
    assert sm.own_cpu_ns(meta, blocks, {1, 2, 3}) == 165 and sm.own_cpu_ns([], blocks, set()) == 10 and sm.own_cpu_ns([], [], set()) is None
    assert sm.own_cpu_ns([{"codegreen_cpu_ns": 1, "calibration_cpu_ns": None}], [], set()) is None and sm.own_cpu_ns([{"codegreen_cpu_ns": 1}], [], set()) is None
    assert sm.own_cpu_ns(meta, blocks, {1, 2, 3, 4}) is None, "a process that loaded the probe runtime but reported nothing: its CodeGreen CPU is unknown"
    probe = {"f": {"calls": 200_000, "child_calls": 0}}
    base = {"cpu_ns": S, "wall_s": 1.0, "score": None}
    probed = {"cpu_ns": int(1.34 * S), "own_cpu_ns": int(0.3 * S), "score": None, "processes": 1, "sampled_processes": 3}
    assert sm.overhead_block(base, probed, probe, None, (100.0, 100.0), cfg, True, 0.10)["measured_fraction"] == pytest.approx(0.04)
    unknown = sm.overhead_block(base, {**probed, "own_cpu_ns": None}, probe, None, (100.0, 100.0), cfg, True, 0.10)
    assert unknown["measured_fraction"] is None and "OVERHEAD_UNMEASURED" in unknown["flags"] and unknown["predicted_fraction"] == pytest.approx(0.04)


def run_project(tmp_path, monkeypatch, *args):
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    from codegreen.cli import backends
    monkeypatch.setattr(backends._NEMBBackend, "is_available", lambda self: True)
    r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "true", "--json", *args])
    return r, json.loads(r.stdout[r.stdout.index("{"):])


def test_every_project_failure_is_json_with_a_structured_code_under_json(tmp_path, monkeypatch, fake_sampled):
    from codegreen import schemas
    import jsonschema
    (tmp_path / "w.py").write_text("def main():\n    return 1\n\n\nmain()\n")
    fake_sampled([[("w.py", "main", 1)]])
    cases = [(("--basis", "nope"), "INVALID_ARGUMENT"), (("--select", "x"), "INVALID_ARGUMENT"), (("--select", "sampled"), "INVALID_ARGUMENT"),
             (("--sync-device", "cuda"), "INVALID_ARGUMENT"), (("--launcher", "nolauncher"), None), (("--source-glob", "zzz.py"), "NO_SOURCE_FILES"),
             (("--workdir", str(tmp_path / "w")), "COPY_FAILED"), (("--build-cmd", "exit 127"), "TOOLCHAIN_MISSING"), (("--build-cmd", "exit 3"), "BUILD_FAILED")]
    for args, code in cases:
        if code is None:
            continue
        r, doc = run_project(tmp_path, monkeypatch, *args)
        assert r.exit_code == 1 and doc["success"] is False and doc["error"] and doc["failure"]["code"] == code, (args, r.output)
        jsonschema.Draft202012Validator(schemas.load("project")).validate(doc)
    r, doc = run_project(tmp_path / "missing", monkeypatch)
    assert doc["failure"]["code"] == "PROJECT_NOT_FOUND" and r.exit_code == 1
    out = tmp_path / "out" / "nested"
    r, doc = run_project(tmp_path / "missing", monkeypatch, "-o", str(out))
    assert r.exit_code == 1 and json.loads((out / "project_results.json").read_text()) == doc
    monkeypatch.setattr(sm, "run_sampled", lambda *a, **k: (_ for _ in ()).throw(sm.SamplerUnavailable("no python sampler: py-spy missing")))
    r, doc = run_project(tmp_path, monkeypatch)
    assert doc["failure"]["code"] == "SAMPLER_UNAVAILABLE" and r.exit_code == 1


def test_the_output_file_is_the_json_document_and_validates_against_the_schema(tmp_path, monkeypatch, fake_sampled):
    import jsonschema
    from codegreen import schemas
    (tmp_path / "w.py").write_text("def main():\n    return 1\n\n\nmain()\n")
    fake_sampled([[("w.py", "main", 1)]])
    out = tmp_path / "out"
    r, doc = run_project(tmp_path, monkeypatch, "-o", str(out))
    saved = json.loads((out / "project_results.json").read_text())
    assert r.exit_code == 0 and saved == doc and doc["success"] is True and doc["schema_version"] == "2"
    jsonschema.Draft202012Validator(schemas.load("project")).validate(saved)
    assert doc["runs"][0]["attribution"]["schema_version"] == "3" and doc["runs"][0]["functions"]["main"]["calls"] is None and doc["runs"][0]["functions"]["main"]["energy_per_call_uj"] is None
    assert all(doc["meta"]["path_rewrites"][k] == doc["meta"]["copy"] for k in doc["meta"]["path_rewrites"]) and str(tmp_path.resolve()) in doc["meta"]["path_rewrites"]


def test_overhead_check_pairs_plain_and_probe_runs_in_abba_order_in_a_second_copy(tmp_path, monkeypatch, fake_sampled):
    import types
    from codegreen.cli import backends
    from test_report_audit import _vcp, _vsampler
    (tmp_path / "w.py").write_text("def heavy():\n    return 1\n\n\ndef main():\n    return heavy()\n\n\nmain()\n")
    cps = [_vcp("enter:main:a", 0, 0.0, 1), _vcp("enter:heavy:b", 10, 4.0, 11), _vcp("exit:heavy:c", 70, 10.0, 71), _vcp("exit:main:d", 10**9, 10.0, 101)]
    events = []

    class Fake(backends._EnergyBackend):
        name = "fake"

        def is_available(self):
            return True

        def run_project(self, cmd, cwd, checkpoint_file, env, timeout=None):
            events.append(("probe", cwd))
            out = f"{backends._NEMB_RESULT_START}\n{json.dumps({'measurements': cps, 'sampler': _vsampler()})}\n{backends._NEMB_RESULT_END}\n"
            return types.SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"", cpu_ns=None, warnings={}), 100.0, 1.0

    fake_sampled([[("w.py", "main", 5), ("w.py", "heavy", 1)]])
    monkeypatch.setattr(pj, "_get_energy_backend", lambda: Fake())
    monkeypatch.setattr(pj.time, "sleep", lambda s: None)
    monkeypatch.setattr(sm, "plain_run", lambda cmd, cwd, *a: events.append(("plain", str(cwd))) or {"cpu_ns": S, "wall_s": 1.0, "harness": None, "score": None})
    r, doc = run_project(tmp_path, monkeypatch, "--overhead-check", "--build-cmd", "true")
    runs = pj.load_config()["measurement"]["project"]["overhead"]["runs"]
    assert [k for k, _ in events] == [k for i in range(runs) for k in ("plain", "probe")[::1 - 2 * (i % 2)]] and len({d for k, d in events if k == "plain"}) == 1 and len({d for k, d in events if k == "probe"}) == 1
    plain_dir, probe_dir = events[0][1], events[1][1]
    assert plain_dir != probe_dir and not Path(plain_dir).exists() and len(doc["runs"]) == 1 and "OVERHEAD_UNMEASURED" in doc["runs"][0]["overhead"]["flags"]


def test_weighted_probe_energies_above_the_run_are_invalid_and_raw_wall_windows_only_warn():
    v2 = [{"excl_we_j": 3.0}, {"excl_we_j": 1.0}]
    bad = pj.probe_excess(v2, {}, 3.0)
    assert "PROBE_ENERGY_EXCEEDS_RUN" in bad["detail"] and not bad["warnings"]
    assert pj.probe_excess(v2, {}, 4.0) == {"detail": {}, "warnings": {}}
    legacy = {"f": {"exclusive_uj": 8_000_000}, "g": {"exclusive_uj": 8_000_000}}
    assert list(pj.probe_excess([], legacy, 10.0)["warnings"]) == ["OVERLAPPING_THREADS"] and not pj.probe_excess([], legacy, 10.0)["detail"]
    assert list(pj.probe_excess([{"excl_we_j": None}], legacy, 10.0)["warnings"]) == ["OVERLAPPING_THREADS"]


def test_source_not_exercised_is_a_structured_failure_and_an_inclusive_appearance_counts(tmp_path, monkeypatch, fake_sampled):
    (tmp_path / "a.py").write_text("def outer():\n    return 1\n")
    (tmp_path / "b.py").write_text("def inner():\n    return 1\n")
    fake_sampled([[("a.py", "outer", 1), ("b.py", "inner", 1)]])
    r, doc = run_project(tmp_path, monkeypatch)
    assert doc["success"] is True and "SOURCE_NOT_EXERCISED" not in doc["validity"]["warnings"] and doc["runs"][0]["functions"]["outer"]["sampled_samples"] == 0
    fake_sampled([[("/usr/lib/x.py", "y", 1)]])
    r, doc = run_project(tmp_path, monkeypatch)
    assert doc["success"] is False and doc["failure"] == {"code": "SOURCE_NOT_EXERCISED", "reasons": ["SOURCE_NOT_EXERCISED"]} and doc["error"].startswith("invalid_measurement")
    assert r.exit_code == 3 or r.exit_code == 0


def test_a_single_quoted_argument_keeps_a_command_plain_and_shell_syntax_still_uses_sh():
    from codegreen.cli.sampled import shell_argv
    assert shell_argv("java -jar b.jar '^org\\.a\\.B\\.' -f 1") == ["java", "-jar", "b.jar", "^org\\.a\\.B\\.", "-f", "1"]
    assert shell_argv("a | b") == ["sh", "-c", "a | b"] and shell_argv("echo 'x' && y")[:2] == ["sh", "-c"] and shell_argv('echo "$X"')[:2] == ["sh", "-c"]


def test_probe_calls_without_any_sampled_project_frame_are_an_invalid_run(tmp_path, monkeypatch, fake_sampled):
    """A workload whose sampled run never reaches the project (a forked JVM that failed to start) while the probe pass ran it
    has no energy basis for any function: NO_ENERGY_BASIS, never a valid report with zero attribution."""
    import types
    from codegreen.cli import backends
    from test_report_audit import _vcp, _vsampler
    (tmp_path / "w.py").write_text("def heavy():\n    return 1\n\n\ndef main():\n    return heavy()\n\n\nmain()\n")
    cps = [_vcp("enter:main:a", 0, 0.0, 1), _vcp("enter:heavy:b", 10, 4.0, 11), _vcp("exit:heavy:c", 70, 10.0, 71), _vcp("exit:main:d", 10**9, 10.0, 101)]

    class Fake(backends._EnergyBackend):
        name = "fake"

        def is_available(self):
            return True

        def run_project(self, cmd, cwd, checkpoint_file, env, timeout=None):
            out = f"{backends._NEMB_RESULT_START}\n{json.dumps({'measurements': cps, 'sampler': _vsampler()})}\n{backends._NEMB_RESULT_END}\n"
            return types.SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"", cpu_ns=None, warnings={}), 100.0, 1.0

    fake_sampled([[("/usr/lib/x.py", "y", 1)]])
    monkeypatch.setattr(pj, "_get_energy_backend", lambda: Fake())
    monkeypatch.setattr(pj.time, "sleep", lambda s: None)
    r, doc = run_project(tmp_path, monkeypatch, "--basis", "auto", "--build-cmd", "true")
    assert doc["success"] is False and doc["failure"]["code"] == "NO_ENERGY_BASIS"


def test_the_single_process_probe_energy_check_and_the_probe_pass_write_guard(tmp_path, monkeypatch, fake_sampled):
    import types
    from codegreen.cli import backends
    from test_report_audit import _vcp, _vsampler
    (tmp_path / "w.py").write_text("def heavy():\n    return 1\n\n\ndef main():\n    return heavy()\n\n\nmain()\n")
    cps = [_vcp("enter:main:a", 0, 0.0, 1), _vcp("enter:heavy:b", 10, 4.0, 11), _vcp("exit:heavy:c", 70, 10.0, 71), _vcp("exit:main:d", 10**9, 10.0, 101)]

    class Fake(backends._EnergyBackend):
        name = "fake"
        total = 1.0

        def is_available(self):
            return True

        def run_project(self, cmd, cwd, checkpoint_file, env, timeout=None):
            out = f"{backends._NEMB_RESULT_START}\n{json.dumps({'measurements': cps, 'sampler': _vsampler()})}\n{backends._NEMB_RESULT_END}\n"
            return types.SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"", cpu_ns=None, warnings={}), self.total, 1.0

    fake_sampled([[("w.py", "main", 5), ("w.py", "heavy", 1)]] * 3 + [[("w.py", "main", 5)]] * 2)
    monkeypatch.setattr(pj, "_get_energy_backend", lambda: Fake())
    r, doc = run_project(tmp_path, monkeypatch, "--basis", "probe")
    assert "OVERLAPPING_THREADS" in doc["validity"]["warnings"] and "PROBE_ENERGY_EXCEEDS_RUN" not in doc["validity"]["detail"] and doc["success"] is True
    Fake.total = 12.0
    real_copy = pj.make_copy

    def leaking_copy(*a):
        root = real_copy(*a)
        (root / "w.py").unlink()
        os.symlink(tmp_path / "w.py", root / "w.py")
        return root
    monkeypatch.setattr(pj, "make_copy", leaking_copy)
    r, doc = run_project(tmp_path, monkeypatch, "--basis", "probe")
    assert doc["success"] is False and doc["failure"]["code"] == "WRITE_OUTSIDE_COPY" and "w.py" in doc["error"] and "heavy" in (tmp_path / "w.py").read_text() and "codegreen" not in (tmp_path / "w.py").read_text()


def test_anonymous_frames_resolve_to_their_enclosing_function_and_are_never_records():
    py = index(("t.q", "q", "t.py", 3), ("t.p", "p", "t.py", 9), ("t.x", "<lambda>", "t.py", 4), calls=pj.load_config()["languages"]["python"]["line_sampler"])
    assert py.resolve("/p/t.py", "<lambda>", 5) == "t.q" and py.resolve("/p/t.py", "<genexpr>", 10) == "t.p" and py.resolve("/p/t.py", "<lambda>", 2) is None
    assert py.resolve("/p/t.py", "<lambda>", None) is None and "<lambda>" not in py.by_name and py.resolve("/usr/lib/x.py", "<lambda>", 5) is None
    java = index(("Truth.main", "main", "Truth.java", 30), calls=pj.load_config()["languages"]["java"]["line_sampler"], ext=(".java",))
    assert java.resolve("Truth", "lambda$main$0", 31) == "Truth.main" and java.resolve("Truth", "lambda$spawn$1", 31) is None
    c = index(("work", "work", "w.c", 3), calls=pj.load_config()["languages"]["c"]["line_sampler"], ext=(".c",))
    assert c.resolve("", "work.constprop.0", None) == c.resolve("", "work.isra.0.part.1", None) == c.resolve("", "work", None) == "work"
    assert index(("t.q", "q", "t.py", 3)).resolve("/p/t.py", "<lambda>", 5) is None, "without call patterns nothing is anonymous"


def test_project_samples_carry_the_contracted_stack_keys_from_parsed_frame_labels():
    from codegreen.analysis.line_sampling import frame_parser
    ix = index(("t.q", "q", "t.py", 3), ("t.leaf", "leaf", "t.py", 9), calls=pj.load_config()["languages"]["python"]["line_sampler"])
    raw = ("<module> (/p/d.py:1)", "q (/p/t.py:4)", "run (/usr/lib/python3.11/sched.py:151)", "<lambda> (/p/t.py:5)", "leaf (/p/t.py:10)", "shuffle (/usr/lib/python3.11/random.py:360)")
    (out,) = sm.project_samples([(None, (1, 1), "t", raw, 1)], frame_parser("python"), ix)
    assert out[3] == ("t.q", "t.leaf") and out[5] == (("root", "t.q"), ("edge", "t.q", "t.leaf"), ("lib", "t.leaf", "random", "random.py:shuffle"))


def test_project_reports_carry_the_call_graph_and_the_callgraph_command_renders_it(tmp_path, monkeypatch, fake_sampled):
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    (tmp_path / "w.py").write_text('import random\n\n\ndef main():\n    q()\n\n\ndef q():\n    (lambda: leaf())()\n\n\ndef leaf():\n    random.shuffle([1, 2])\n\n\nmain()\n')
    fake_sampled([[("w.py", "main", 5), ("w.py", "q", 9), ("w.py", "<lambda>", 9), ("w.py", "leaf", 13)]] * 4)
    out = tmp_path / "out"
    r, doc = run_project(tmp_path, monkeypatch, "-o", str(out))
    att = doc["runs"][0]["attribution"]
    assert [(e["caller"], e["callee"]) for e in att["call_graph"]["edges"]] == [("main", "q"), ("q", "leaf")] and att["library_calls"]["functions"] == []
    assert {n["function"] for n in att["call_graph"]["nodes"]} == {"main", "q", "leaf"} and att["call_graph"]["edges"][1]["share"] == pytest.approx(1.0)
    report = out / "project_results.json"
    js = CliRunner().invoke(cli.app, ["callgraph", str(report)])
    assert js.exit_code == 0 and json.loads(js.stdout)["call_graph"] == att["call_graph"]
    dot = CliRunner().invoke(cli.app, ["callgraph", str(report), "--format", "dot"]).stdout
    assert dot.startswith("digraph callgraph {") and '  n2 -> n0 [label="' in dot and dot.count("->") == 2 and '\\nself ' in dot
    mm = CliRunner().invoke(cli.app, ["callgraph", str(report), "-f", "mermaid"]).stdout
    assert mm.startswith("flowchart LR") and mm.count("-->|") == 2 and "<br/>self " in mm
    assert CliRunner().invoke(cli.app, ["callgraph", str(report), "-f", "svg"]).exit_code == 1
    (tmp_path / "failed.json").write_text(json.dumps({"success": False, "error": "x", "failure": {"code": "X"}}))
    assert CliRunner().invoke(cli.app, ["callgraph", str(tmp_path / "failed.json")]).exit_code == 1
