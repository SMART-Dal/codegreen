import pytest


def _energy_backend_available() -> bool:
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _get_nemb_client

    return _get_nemb_client().lib is not None


def pytest_configure(config):
    config.addinivalue_line("markers", "needs_energy: requires a working NEMB energy backend (RAPL/MSR/NVML/IOReport)")


def pytest_collection_modifyitems(config, items):
    marked = [i for i in items if i.get_closest_marker("needs_energy")]
    if marked and not _energy_backend_available():
        skip = pytest.mark.skip(reason="no usable NEMB energy backend on this host")
        for i in marked:
            i.add_marker(skip)


@pytest.fixture
def fake_sampled(monkeypatch):
    """Replaces the sampled pass of `codegreen project` by a recorded run: 4 s of one process whose samples sit in the
    functions `samples` (name -> sample count, frames (file, name, line) as the Python sampler reports them) over a flat
    10 W series; a test calls it as fake_sampled({"w.py": ...}) before invoking the command."""
    from types import SimpleNamespace
    from codegreen.analysis.line_sampling import Recording
    from codegreen.cli import sampled

    def install(samples=(), cpu_domains=("package-0",), wall=4.0):
        def run_sampled(language, cmd, *, cwd, **kw):
            t = [int(i * 1e9 * wall / 40) for i in range(41)]
            smp = [(t[i % 40] + 1, (1, 1), "MainThread", tuple(f"{n} ({cwd}/{f}:{ln})" for f, n, ln in stack), int(1e9 * wall / max(len(samples), 1)))
                   for i, stack in enumerate(samples)]
            from test_report_audit import _vprov, _vsampler
            sampler = _vsampler(interval_ms=100, interval_ms_min=100, interval_ms_max=100, readings=41, last_ns=t[-1], first_ns=0, median_gap_ns=1e8, max_gap_ns=1e8,
                                gap_threshold_ns=2e8, providers=[_vprov(readings=41, last_ns=t[-1])])
            return {"series": [(x, 10.0 * x / 1e9) for x in t], "cpu_domains": list(cpu_domains), "gpu_domains": [], "gpu_series": {}, "gpu_trace": None,
                    "cpu": Recording(smp, frozenset({(1, 1)})), "wall": None, "domains": {d: 10.0 * wall for d in cpu_domains}, "headline": list(cpu_domains),
                    "policy": {"mode": "explicit", "gpu_excluded": [], "gpu_unverified": [], "gpu_evidence": {"source": "unavailable", "polls": 0, "usable": False, "error": None, "devices_seen": [], "domains_used": {}}},
                    "sampler": sampler, "wall_s": wall, "returncode": 0, "launch": SimpleNamespace(returncode=0, cpu_ns=int(wall * 1e9), launcher="local", path_map={}, pid_map={}), "meta": {}, "outputs": {}, "launch_warnings": {}}
        monkeypatch.setattr(sampled, "run_sampled", run_sampled)
    return install


def replay_probe_events(events):
    """The probe runtimes' aggregation rule applied to a per-event stream: events are (kind, name, t_ns, thread_cpu_ns,
    process_cpu_ns, energy_uj, raw_uj, tid) in arrival order ("enter" / "exit"; other kinds ignored) and the result is
    {(tid, name): sums} with the in-process aggregate's fields (calls, child_calls, incl/excl wall and CPU ns, incl/excl
    W_E in J and W_T in ns, incl/excl raw uJ, cpu_unresolved_calls) computed by the same operations in the same order, so
    a legacy event log (Java -Dcodegreen.standalone.legacy=true) reproduces the runtime's aggregate. A segment is the
    stretch of one thread between its consecutive events, owned by the frame on top of its stack; a frame's exclusive
    energy and wall time are weighted at its exit by r = min(dc, dC)/dC (dc thread CPU, dC process CPU over its window: the
    clock's own in NEMB, the integral of the poller's process CPU rate in the Java runtime),
    the outermost activation of a name adds the window's own to the inclusive sums, and an exit unwinds the frames
    above its match (an exit without a match only ends the segment)."""
    stacks: dict = {}
    aggs: dict = {}
    last: dict = {}
    for kind, name, t, c, p, e, raw, tid in events:
        if kind not in ("enter", "exit"):
            continue
        stack = stacks.setdefault(tid, [])
        lt, lc, le, lraw = last.get(tid, (t, c, e, raw))
        if stack:
            f = stack[-1]
            a = f["agg"]
            a["excl_wall_ns"] += t - lt
            a["excl_cpu_ns"] += c - lc
            a["excl_uj_raw"] += raw - lraw
            f["ex_e"] += e - le
            f["ex_t"] += t - lt
        last[tid] = (t, c, e, raw)
        if kind == "enter":
            if stack:
                stack[-1]["agg"]["child_calls"] += 1
            a = aggs.setdefault((tid, name), {"name": name, "calls": 0, "child_calls": 0, "incl_wall_ns": 0, "excl_wall_ns": 0, "incl_cpu_ns": 0, "excl_cpu_ns": 0,
                                              "excl_we_j": 0.0, "excl_wt_ns": 0.0, "incl_we_j": 0.0, "incl_wt_ns": 0.0, "incl_uj_raw": 0, "excl_uj_raw": 0,
                                              "cpu_unresolved_calls": 0, "active": 0})
            a["calls"] += 1
            a["active"] += 1
            stack.append({"agg": a, "t0": t, "c0": c, "p0": p, "e0": e, "raw0": raw, "ex_e": 0.0, "ex_t": 0, "outer": a["active"] == 1})
            continue
        i = next((k for k in range(len(stack) - 1, -1, -1) if stack[k]["agg"]["name"] == name), None)
        if i is None:
            continue
        for g in stack[i + 1:]:
            g["agg"]["active"] -= 1
        f = stack[i]
        a = f["agg"]
        a["active"] -= 1
        dc, dp = c - f["c0"], p - f["p0"]
        r = min(dc, dp) / dp if dp > 0 else 0.0
        a["cpu_unresolved_calls"] += dp <= 0
        a["excl_we_j"] += r * f["ex_e"]
        a["excl_wt_ns"] += r * f["ex_t"]
        if f["outer"]:
            a["incl_wall_ns"] += t - f["t0"]
            a["incl_cpu_ns"] += dc
            a["incl_uj_raw"] += raw - f["raw0"]
            a["incl_we_j"] += r * (e - f["e0"])
            a["incl_wt_ns"] += r * (t - f["t0"])
        del stack[i:]
    for a in aggs.values():
        del a["active"]
        a["excl_we_j"] /= 1e6
        a["incl_we_j"] /= 1e6
    return aggs
