"""GPU timeline attribution (source "gpu_kernels"): the energy of a GPU domain split over the host frames that launched
its kernels. Pure functions; the kernel timeline comes from a GPU_FRAMEWORKS adapter (torch.profiler with_stack).

Per interval of the domain's cumulative energy counter (the counter is the truth, power samples never rescale it):
dynamic = interval energy - idle power x dt, split over the kernels in the interval by their busy ns in it (kernels on
overlapping streams each count their full overlap and so share by busy time) and credited to each kernel's launching
frame; an interval with no kernel leaves its dynamic energy unattributed. Static = idle power x dt goes to the root
thread's frames by wall (timed wall samples of the root thread in the interval), unattributed where no frame is known.
Identity: dynamic + static, attributed + unattributed, equals the domain's energy. Intervals keep their sign.
`--sync-device` stays the fallback mode for workloads without a kernel trace.
"""
from __future__ import annotations

import bisect
import math
from collections import defaultdict
from typing import Callable, Iterable, Optional

from codegreen.analysis import gpu_metrics
from codegreen.analysis.attribution import ATTRIBUTION_SOURCES, NS, Series, _close, _share
from codegreen.analysis.metrics import Availability
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config

KERNELS_OUTSIDE_WINDOW = "KERNELS_OUTSIDE_WINDOW"
STATIC_RUN_LEVEL_ONLY = "STATIC_RUN_LEVEL_ONLY"
A_DYN = "dynamic energy of an interval is split over the kernels in it in proportion to their busy ns in it (overlapping kernels each count their full overlap); an interval without a kernel leaves it unattributed"
A_STATIC = "static energy (idle power x time) goes to the root thread's frames by wall samples; memcpy/memset engine time is not kernel busy time"


def gpu_kernel_energy(series: Series, kernels: Iterable[tuple], idle_w: float, *, root_samples: Optional[list] = None,
                      max_outside_fraction: float) -> dict:
    """{"run": {...}, "methods": {frame: {...}}} for one GPU domain. `series` is its cumulative energy [(t_ns, joules)],
    `kernels` are (start_ns, dur_ns, frames) with frames leaf-last launching frames ((): launcher unknown, unattributed),
    all on the series' clock; `root_samples` are the root thread's timed wall samples [(t_ns, frames)] (None: static stays
    run level, flag STATIC_RUN_LEVEL_ONLY). idle_w is the domain's calibrated idle power (required, never assumed).

    Per method: dyn_self_j (kernels whose launching leaf frame it is), dyn_total_j (every distinct frame of the launch
    stack once), static_self_j / static_total_j likewise for the root wall samples, busy_ns (kernel busy ns of its own
    kernels inside the window), kernels, self_share / total_share (of the dynamic total, None unless positive). Kernel
    time outside the series window is clipped and counted in run.kernel_ns_outside (flag KERNELS_OUTSIDE_WINDOW above
    `max_outside_fraction` of all kernel time, ValueError when none is inside: clocks not aligned). A decreasing
    series counts in negative_intervals and makes the run invalid (negative_energy); the identity is checked and
    raises AssertionError when violated."""
    if idle_w is None or not math.isfinite(idle_w) or idle_w < 0:
        raise ValueError(f"idle_w must be the calibrated idle power (W >= 0), got {idle_w!r}")
    series = sorted(series)
    if len(series) < 2:
        raise ValueError("energy series needs at least two readings")
    t0, t1 = series[0][0], series[-1][0]
    ks = sorted(((s, s + d, tuple(f)) for s, d, f in kernels if d > 0), key=lambda k: k[0])
    total_ns = sum(e - s for s, e, _ in ks)
    inside = [k for k in ks if k[1] > t0 and k[0] < t1]
    if ks and not inside:
        raise ValueError("no kernel falls inside the energy series: clocks not aligned")
    rs = sorted(root_samples, key=lambda s: s[0]) if root_samples is not None else None
    rt = [s[0] for s in rs] if rs is not None else []
    m: dict[str, dict] = defaultdict(lambda: dict.fromkeys(("dyn_self_j", "dyn_total_j", "static_self_j", "static_total_j", "busy_ns", "kernels"), 0.0))
    for s, e, fr in inside:
        if fr:
            m[fr[-1]]["kernels"] += 1
    un_dyn = un_static = dyn_total = static_total = abs_raw = abs_dyn = inside_ns = 0.0
    neg = neg_dyn = idle_intervals = nxt = 0
    active: list = []
    for (ta, ea), (tb, eb) in zip(series, series[1:]):
        raw, st = eb - ea, idle_w * (tb - ta) / NS
        d = raw - st
        abs_raw += abs(raw)
        abs_dyn += abs(d)
        dyn_total += d
        static_total += st
        neg += raw < 0
        neg_dyn += d < 0
        while nxt < len(ks) and ks[nxt][0] < tb:
            active.append(ks[nxt])
            nxt += 1
        active = [k for k in active if k[1] > ta]
        ov = [(k, min(k[1], tb) - max(k[0], ta)) for k in active]
        busy = sum(o for _, o in ov)
        inside_ns += busy
        if busy > 0:
            for (_, _, fr), o in ov:
                if not fr:
                    un_dyn += d * o / busy
                    continue
                for f in set(fr):
                    m[f]["dyn_total_j"] += d * o / busy
                m[fr[-1]]["dyn_self_j"] += d * o / busy
                m[fr[-1]]["busy_ns"] += o
        else:
            un_dyn += d
            idle_intervals += 1
        group = rs[bisect.bisect_left(rt, ta):bisect.bisect_left(rt, tb)] if rs is not None else []
        for _, fr in group:
            if not fr:
                un_static += st / len(group)
                continue
            for f in set(fr):
                m[f]["static_total_j"] += st / len(group)
            m[fr[-1]]["static_self_j"] += st / len(group)
        if not group:
            un_static += st
    energy = series[-1][1] - series[0][1]
    outside = total_ns - inside_ns
    run = {"energy_j": energy, "dyn_j": dyn_total, "static_j": static_total, "unattributed_dyn_j": un_dyn,
           "unattributed_static_j": un_static, "abs_raw_j": abs_raw, "abs_dyn_j": abs_dyn,
           "attribution_pct": 100.0 * (dyn_total - un_dyn) / dyn_total if dyn_total > 0 else None,
           "kernels": len(inside), "kernel_busy_ns": inside_ns, "kernel_ns_outside": outside, "intervals_without_kernel": idle_intervals,
           "negative_intervals": neg, "negative_dyn_intervals": neg_dyn, "valid": not neg, "invalid_reason": "negative_energy" if neg else None,
           "idle_w": idle_w, "window_ns": [t0, t1],
           "flags": ([KERNELS_OUTSIDE_WINDOW] if total_ns and outside / total_ns > max_outside_fraction else []) + ([STATIC_RUN_LEVEL_ONLY] if rs is None else []),
           "assumptions": [A_DYN, A_STATIC]}
    dyn_attr = math.fsum(v["dyn_self_j"] for v in m.values())
    static_attr = math.fsum(v["static_self_j"] for v in m.values())
    if not (_close(dyn_attr + un_dyn, dyn_total, abs_dyn) and _close(static_attr + un_static, static_total, static_total)
            and _close(dyn_total + static_total, energy, abs_raw)):
        raise AssertionError("GPU attribution identity violated")
    methods = {f: {**v, "kernels": int(v["kernels"]), "self_share": _share(v["dyn_self_j"], dyn_total), "total_share": _share(v["dyn_total_j"], dyn_total)}
               for f, v in m.items()}
    return {"run": run, "methods": methods}


def gpu_domain_attribution(series: Series, trace: dict, idle_w: float, *, frame_key: Callable[[tuple], Optional[str]],
                           root_samples: Optional[list] = None, framework: str = "torch") -> dict:
    """The call the project/run report makes for each GPU domain: `series` is the domain's cumulative energy (the session
    time series' domain_j with t_ns on CLOCK_MONOTONIC), `trace` the framework trace recorded with its clock bracket
    (TorchTrace.capture), `idle_w` the domain's idle power from the calibration entry of the run's configuration
    (idle["p_idle_w"][domain]). frame_key maps a launching host frame (func, file, line) to the report's frame name, or
    None to skip it (frames outside the project, library frames): the launching frame is the innermost one kept, and a
    kernel with none is unattributed. root_samples use the same frame names. Returns gpu_kernel_energy's result plus
    "clock": {framework, offset_ns, uncertainty_ns} (the Kineto-to-monotonic alignment and its bound)."""
    fw = gpu_metrics.GPU_FRAMEWORKS.get(framework)
    offset, uncertainty = fw.offset_ns(trace)
    kernels = [(k.start_ns, k.dur_ns, tuple(n for n in map(frame_key, k.stack) if n is not None)) for k in fw.kernels(trace, offset)]
    out = gpu_kernel_energy(series, kernels, idle_w, root_samples=root_samples,
                            max_outside_fraction=load_config()["attribution"]["max_outside_fraction"])
    out["clock"] = {"framework": framework, "offset_ns": offset, "uncertainty_ns": uncertainty}
    return out


class GpuKernels:
    name = "gpu_kernels"
    attribute = staticmethod(gpu_domain_attribution)

    def probe(self) -> Availability:
        nvml = gpu_metrics.GPU_SERIES.get("nvml").probe()
        return Availability(self.name, True, device=nvml.device) if nvml.available else Availability(self.name, False, f"no GPU counter: {nvml.reason}")


ATTRIBUTION_SOURCES.register(GpuKernels())
