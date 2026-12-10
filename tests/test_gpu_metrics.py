import json
import sys
import types
from pathlib import Path

import jsonschema
import pytest

from codegreen import schemas
from codegreen.analysis import gpu_metrics as gm
from codegreen.analysis.metrics import Availability, MetricRecord, MetricUnavailable, Registry


def test_contract_records_and_registry():
    with pytest.raises(ValueError):
        Availability("x", False)
    with pytest.raises(ValueError):
        MetricRecord("m", "pct", "socket", "", 1.0, "x")

    class P:
        def __init__(self, name, ok):
            self.name, self.ok = name, ok

        def probe(self):
            return Availability(self.name, self.ok, "" if self.ok else "absent")
    r = Registry("t")
    r.register(P("a", True))
    r.register(P("b", False))
    with pytest.raises(ValueError):
        r.register(P("a", True))
    assert [p.name for p in r.available()] == ["a"] and [a.reason for a in r.probe()] == ["", "absent"]
    assert [p.name for p in gm.GPU_SERIES.all()] == ["nvml"] and [p.name for p in gm.GPU_REPLAY.all()] == ["ncu"]


def _fake_nvml(monkeypatch, fail=False):
    util = types.SimpleNamespace(gpu=80, memory=40)
    def boom(*a):
        raise RuntimeError("driver gone")
    mod = types.SimpleNamespace(
        nvmlInit=lambda: None, nvmlDeviceGetCount=lambda: 1, nvmlDeviceGetHandleByIndex=lambda i: i,
        nvmlDeviceGetName=lambda h: b"NVIDIA RTX 5000 Ada Generation",
        nvmlDeviceGetUtilizationRates=boom if fail else (lambda h: util), nvmlDeviceGetPowerUsage=lambda h: 150000,
        nvmlDeviceGetClockInfo=lambda h, c: 2000 if c == 0 else 9000, nvmlDeviceGetTemperature=lambda h, t: 55,
        NVML_CLOCK_SM=0, NVML_CLOCK_MEM=1, NVML_TEMPERATURE_GPU=0)
    monkeypatch.setitem(sys.modules, "pynvml", mod)


def test_nvml_probe_and_sampler_rows_and_failure(monkeypatch):
    _fake_nvml(monkeypatch)
    a = gm.NvmlSeries().probe()
    assert a.available and a.device == "NVIDIA RTX 5000 Ada Generation"
    with gm.NvmlSeries().sample(0.001) as s:
        pass
    assert s.rows and {"t_ns", "sm_util_pct", "mem_util_pct", "power_w", "temp_c"} <= set(s.rows[0]) and s.rows[0]["power_w"] == 150.0
    assert s.overhead_s >= 0.0
    _fake_nvml(monkeypatch, fail=True)
    with pytest.raises(MetricUnavailable, match="driver gone"):
        with gm.NvmlSeries().sample(0.001):
            pass


def test_ncu_probe_reports_admin_only_counters(monkeypatch, tmp_path):
    monkeypatch.setattr(gm.shutil, "which", lambda n: "/usr/local/cuda/bin/ncu" if n == "ncu" else None)
    p = gm.NcuReplay()
    p.params_path = tmp_path / "params"
    p.params_path.write_text("RmProfilingAdminOnly: 1\n")
    monkeypatch.setattr(gm.os, "geteuid", lambda: 1006)
    a = p.probe()
    assert not a.available and "restricted to admin" in a.reason
    monkeypatch.setattr(gm.os, "geteuid", lambda: 0)
    assert p.probe().available
    monkeypatch.setattr(gm.shutil, "which", lambda n: None)
    assert p.probe().reason == "ncu not found"


def test_ncu_parse_skips_the_units_row(tmp_path):
    m = gm.config()["ncu"]["metrics"]
    head = ["ID", "Kernel Name", *m.values()]
    rows = [head, ["", "", "%", "%", "%", "nsecond"], ["0", "gemm_k", "80.5", "20.0", "60.0", "1,200"],
            ["1", "elementwise_k", "10.0", "5.0", "30.0", "300"]]
    out = tmp_path / "ncu.csv"
    out.write_text("==PROF== noise\n" + "\n".join(",".join(f'"{c}"' for c in r) for r in rows) + "\n")
    got = gm.NcuReplay().parse(out)
    assert [g["kernel"] for g in got] == ["gemm_k", "elementwise_k"] and got[0]["dram_pct"] == 80.5 and got[0]["duration_ns"] == 1200.0
    cmd = gm.NcuReplay().command(["python", "x.py"], out)
    assert cmd[:2] == ["ncu", "--csv"] and cmd[-2:] == ["python", "x.py"] and m["dram_pct"] in cmd[cmd.index("--metrics") + 1]


def test_torch_trace_links_kernels_to_ops_and_annotations():
    doc = {"traceEvents": [
        {"ph": "X", "cat": "user_annotation", "name": "adept:L12", "ts": 0, "dur": 100},
        {"ph": "X", "cat": "cpu_op", "name": "aten::mm", "ts": 10, "dur": 5, "args": {"External id": 7}},
        {"ph": "X", "cat": "kernel", "name": "gemm_k", "ts": 20, "dur": 30, "args": {"External id": 7}},
        {"ph": "X", "cat": "kernel", "name": "orphan_k", "ts": 200, "dur": 10, "args": {"External id": 99}}]}
    k = gm.TorchTrace().kernels(doc, offset_ns=1000)
    assert k[0] == gm.Kernel("gemm_k", 21000, 30000, "aten::mm", ("adept:L12",)) and k[1].op == "" and k[1].annotations == ()
    with pytest.raises(ValueError):
        gm.TorchTrace().kernels({})


def test_series_attribution_aggregate_and_roofline():
    rows = [{"t_ns": 0, "mem_util_pct": 0.0}, {"t_ns": 100, "mem_util_pct": 80.0}, {"t_ns": 200, "mem_util_pct": 20.0}]
    ks = [gm.Kernel("a", 50, 100, "aten::mm"), gm.Kernel("b", 300, 10, "aten::add")]
    per = gm.series_per_kernel(rows, ks, ["mem_util_pct"])
    assert per[0]["mem_util_pct"] == pytest.approx(50.0) and per[0]["n_windows"] == 2 and "mem_util_pct" not in per[1]
    recs = gm.aggregate(per + [{"kernel": gm.Kernel("c", 0, 100, "aten::add"), "n_windows": 1, "mem_util_pct": 25.0}],
                        lambda k: k.op, {"mem_util_pct": "pct"}, "nvml", "op")
    by = {r.key: r for r in recs}
    assert by["aten::mm"].share == pytest.approx(50.0) and by["aten::mm"].lift == pytest.approx(50.0 / 37.5)
    assert gm.roofline_class(80, 20) == "memory_bound" and gm.roofline_class(20, 80) == "compute_bound" and gm.roofline_class(10, 20) == "latency_bound"



def test_series_per_kernel_matches_a_scan_of_every_window():
    import random
    rng = random.Random(7)
    rows = [{"t_ns": t, "m": rng.random()} for t in sorted(rng.sample(range(10_000), 300))]
    ks = [gm.Kernel(str(i), rng.randrange(-500, 10_500), rng.randrange(0, 400), "") for i in range(200)]
    for k, got in zip(ks, gm.series_per_kernel(rows, ks, ["m"])):
        s, e = k.start_ns, k.start_ns + max(k.dur_ns, 1)
        win = [(min(e, b["t_ns"]) - max(s, a["t_ns"]), b["m"]) for a, b in zip(rows, rows[1:])]
        win = [(ov, v) for ov, v in win if ov > 0]
        assert got["n_windows"] == len(win)
        if win:
            assert got["m"] == pytest.approx(sum(ov * v for ov, v in win) / sum(ov for ov, _ in win))


def test_peaks_are_host_data_and_fail_loud_when_undeclared(monkeypatch):
    with pytest.raises(MetricUnavailable, match="no peaks declared"):
        gm.peaks("NVIDIA RTX 5000 Ada Generation")
    monkeypatch.setattr(gm, "config", lambda: {"peaks": {"G": {"dram_gbps": 1.0, "source": "datasheet"}}})
    assert gm.peaks("G")["source"] == "datasheet"


S = 10**9
GA = pytest.importorskip("codegreen.analysis.gpu_attribution")


def attr(series, kernels, idle_w=10.0, **kw):
    return GA.gpu_kernel_energy(series, kernels, idle_w, **{"max_outside_fraction": 0.1, **kw})


def test_gpu_energy_splits_dynamic_by_busy_ns_static_by_root_wall_and_closes_the_identity():
    series = [(0, 0.0), (S, 30.0), (2 * S, 100.0), (3 * S, 120.0), (4 * S, 130.0)]
    kernels = [(0, S, ("main", "a")), (S, S // 2, ("main", "b")), (S, S // 4, ("main", "c")), (3 * S, S, ())]
    root = [(S // 2, ("main", "a")), (3 * S // 2, ("main", "b")), (5 * S // 2, ("main",)), (7 * S // 2, ())]
    r = attr(series, kernels, root_samples=root)
    run, m = r["run"], r["methods"]
    assert (run["energy_j"], run["dyn_j"], run["static_j"]) == (130.0, 90.0, 40.0) and run["intervals_without_kernel"] == 1
    assert (m["a"]["dyn_self_j"], m["b"]["dyn_self_j"], m["c"]["dyn_self_j"]) == pytest.approx((20.0, 40.0, 20.0))
    assert m["main"]["dyn_self_j"] == 0.0 and m["main"]["dyn_total_j"] == pytest.approx(80.0) and m["main"]["busy_ns"] == 0
    assert m["b"]["busy_ns"] == S // 2 and m["c"]["kernels"] == 1 and m["a"]["self_share"] == pytest.approx(20 / 90)
    assert run["unattributed_dyn_j"] == pytest.approx(10.0) and run["unattributed_static_j"] == pytest.approx(10.0)
    assert (m["a"]["static_self_j"], m["main"]["static_self_j"], m["main"]["static_total_j"]) == pytest.approx((10.0, 10.0, 30.0))
    assert run["attribution_pct"] == pytest.approx(100 * 80 / 90) and run["valid"] and run["flags"] == []
    assert jsonschema.Draft202012Validator(schemas.load("gpu_attribution")).is_valid(json.loads(json.dumps(r)))


def test_gpu_kernel_crossing_intervals_gets_each_overlap_and_overlapping_kernels_share_by_busy_time():
    series = [(0, 0.0), (S, 20.0), (2 * S, 60.0)]
    r = attr(series, [(S // 2, S, ("k",))], idle_w=0.0)
    assert r["methods"]["k"]["dyn_self_j"] == pytest.approx(60.0) and r["methods"]["k"]["busy_ns"] == S
    r = attr(series, [(0, 2 * S, ("x",)), (S, S, ("y",)), (S, S // 3, ("z",))], idle_w=0.0)
    m = r["methods"]
    assert m["x"]["dyn_self_j"] == pytest.approx(20.0 + 40.0 * 3 / 7) and m["y"]["dyn_self_j"] == pytest.approx(40.0 * 3 / 7)
    assert m["z"]["dyn_self_j"] == pytest.approx(40.0 / 7) and sum(v["dyn_self_j"] for v in m.values()) == pytest.approx(60.0)
    assert r["run"]["flags"] == [GA.STATIC_RUN_LEVEL_ONLY] and r["run"]["unattributed_static_j"] == 0.0


def test_gpu_no_sample_or_kernel_leaves_energy_unattributed_and_negative_intervals_stay_signed():
    series = [(0, 0.0), (S, 5.0), (2 * S, 3.0), (3 * S, 13.0)]
    r = attr(series, [(2 * S, S, ("k",))], idle_w=2.0, root_samples=[(2 * S + 1, ("m",))])
    run = r["run"]
    assert run["negative_intervals"] == 1 and run["negative_dyn_intervals"] == 1 and not run["valid"] and run["invalid_reason"] == "negative_energy"
    assert run["unattributed_dyn_j"] == pytest.approx(3.0 + -4.0) and r["methods"]["k"]["dyn_self_j"] == pytest.approx(8.0)
    assert run["unattributed_static_j"] == pytest.approx(4.0) and r["methods"]["m"]["static_self_j"] == pytest.approx(2.0)
    assert run["dyn_j"] + run["static_j"] == pytest.approx(run["energy_j"])


def test_gpu_attribution_refuses_missing_idle_unaligned_clocks_and_flags_clipped_kernels():
    series = [(0, 0.0), (S, 10.0)]
    with pytest.raises(ValueError, match="idle_w"):
        attr(series, [], idle_w=None)
    with pytest.raises(ValueError, match="clocks not aligned"):
        attr(series, [(5 * S, S, ("k",))])
    with pytest.raises(ValueError, match="at least two"):
        attr(series[:1], [])
    r = attr(series, [(S // 2, S, ("k",))], root_samples=[])
    assert r["run"]["flags"] == [GA.KERNELS_OUTSIDE_WINDOW] and r["run"]["kernel_ns_outside"] == S // 2 and r["run"]["unattributed_static_j"] == 10.0
    assert attr(series, [], root_samples=[])["run"]["unattributed_dyn_j"] == 0.0


def _trace_doc():
    def x(cat, name, ts, dur, tid=1, **args):
        return {"ph": "X", "cat": cat, "name": name, "ts": ts, "dur": dur, "tid": tid, "args": args}
    def py(i, p, n, ts, dur):
        return x("python_function", n, ts, dur, **{"Python id": i, "Python parent id": p})
    return {"traceEvents": [
        x("user_annotation", gm.config()["clock_marker"], 1000.0, 10.0),
        py(1, None, "a.py(3): outer", 1500, 1500), py(2, 1, "a.py(9): inner", 1800, 700), py(3, 1, "<built-in method mm>", 2600, 100),
        x("cuda_runtime", "cudaLaunchKernel", 2000, 4, correlation=11), x("cuda_runtime", "cudaLaunchKernel", 2800, 4, correlation=12),
        x("cpu_op", "aten::mm", 1990, 20, **{"External id": 5}),
        x("kernel", "k1", 5000, 30, tid=7, correlation=11, **{"External id": 5}), x("kernel", "k2", 6000, 10, tid=7, correlation=12),
        x("kernel", "k3", 7000, 10, tid=7, **{"External id": 5}), x("kernel", "k4", 8000, 10, tid=7)],
        "codegreen_clock_sync": {"marker": gm.config()["clock_marker"], "mono_start_ns": 5 * S, "mono_end_ns": 5 * S + 40_000}}


def test_torch_trace_maps_kernels_to_the_launching_host_frame_and_aligns_the_clock():
    doc, fw = _trace_doc(), gm.TorchTrace()
    off, unc = fw.offset_ns(doc)
    assert (off, unc) == (5 * S + 15_000 - 1_000_000, 15_000)
    k = fw.kernels(doc, off)
    assert k[0].stack == (("outer", "a.py", 3), ("inner", "a.py", 9)) and k[0].start_ns == 5000 * 1000 + off
    assert k[1].stack == (("outer", "a.py", 3),) and k[2].stack == (("outer", "a.py", 3), ("inner", "a.py", 9)) and k[3].stack == ()
    bad = {**doc, "codegreen_clock_sync": {**doc["codegreen_clock_sync"], "mono_end_ns": 5 * S + 5_000}}
    with pytest.raises(ValueError, match="longer than its monotonic bracket"):
        fw.offset_ns(bad)
    with pytest.raises(ValueError, match="no codegreen_clock_sync"):
        fw.offset_ns({"traceEvents": []})


def test_gpu_domain_attribution_filters_frames_and_registers_the_gpu_kernels_source(monkeypatch):
    doc = _trace_doc()
    off = gm.TorchTrace().offset_ns(doc)[0]
    def t(us):
        return int(us * 1000) + off
    series = [(t(4000), 0.0), (t(5000), 1.0), (t(9000), 9.0)]
    def keep(f):
        return f[0] if f[1] == "a.py" else None
    r = GA.gpu_domain_attribution(series, doc, 1.0, frame_key=keep)
    assert r["clock"] == {"framework": "torch", "offset_ns": off, "uncertainty_ns": 15_000} and r["run"]["kernels"] == 4
    assert r["methods"]["inner"]["kernels"] == 2 and r["methods"]["outer"]["kernels"] == 1 and r["run"]["unattributed_dyn_j"] > 0
    assert jsonschema.Draft202012Validator(schemas.load("gpu_attribution")).is_valid(json.loads(json.dumps(r)))
    from codegreen.analysis.attribution import ATTRIBUTION_SOURCES
    src = ATTRIBUTION_SOURCES.get("gpu_kernels")
    assert src.attribute is GA.gpu_domain_attribution
    monkeypatch.setattr(gm.NvmlSeries, "probe", lambda self: Availability("nvml", False, "no driver"))
    assert not src.probe().available and "no driver" in src.probe().reason


@pytest.mark.needs_energy
def test_real_gpu_kernel_shares_follow_the_validation_program_work_ratio(tmp_path, monkeypatch):
    import importlib.util
    import os
    import threading
    import time
    torch = pytest.importorskip("torch")
    pynvml = pytest.importorskip("pynvml")
    if not torch.cuda.is_available() or os.getloadavg()[0] >= 2:
        pytest.skip("needs a CUDA GPU and a host load below 2")
    pynvml.nvmlInit()
    h = pynvml.nvmlDeviceGetHandleByIndex(0)
    rows, stop = [], threading.Event()

    def poll():
        while not stop.is_set():
            rows.append((time.monotonic_ns(), pynvml.nvmlDeviceGetTotalEnergyConsumption(h) / 1000.0))
            stop.wait(gm.config()["series_interval_ms"] / 1000)
    path = Path(__file__).parents[1] / "codegreen/validation/programs/gpu/gpu_kernels.py"
    spec = importlib.util.spec_from_file_location("gpu_kernels", path)
    prog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prog)
    cfg, trace = prog.CFG, tmp_path / "trace.json"
    monkeypatch.setenv("CODEGREEN_GPU_TRACE", str(trace))
    torch.zeros(1, device="cuda")
    th = threading.Thread(target=poll)
    th.start()
    time.sleep(2.0)
    idle_w = (rows[-1][1] - rows[0][1]) / ((rows[-1][0] - rows[0][0]) / S)
    prog.main()
    stop.set()
    th.join()
    def keep(f):
        return f[0] if Path(f[1]).name == path.name and f[0] in cfg["truth"] else None
    r = GA.gpu_domain_attribution(rows, json.loads(trace.read_text()), idle_w, frame_key=keep)
    m, run = r["methods"], r["run"]
    assert run["flags"] == [GA.STATIC_RUN_LEVEL_ONLY] and run["kernels"] > 0 and run["kernel_ns_outside"] == 0
    for group in cfg["groups"]:
        total, work = sum(m[f]["dyn_self_j"] for f in group), sum(cfg["truth"][f] for f in group)
        for f in group:
            assert abs(m[f]["dyn_self_j"] / total - cfg["truth"][f] / work) <= prog.load_config()["validate"]["max_abs_err"], (f, m)
    assert all(f not in m or m[f]["dyn_self_j"] == 0 for f, w in cfg["truth"].items() if w == 0)
