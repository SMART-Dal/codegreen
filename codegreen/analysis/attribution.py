"""Energy attribution engine: pure functions, no I/O, stdlib only.

Basis 1 (default, sampled): timed on-CPU stack samples of the uninstrumented program, each counter interval's energy
split over the samples in it. Basis 2 (probe): per-frame aggregates of an instrumented run, a refinement for coarse
functions (`choose_basis`). Energies come as raw (what the counter read) and dynamic (raw minus idle power x time; None
while no idle power is calibrated). A sample is (t_ns or None, thread_id, thread_name, frames leaf-last[, period_ns[, keys]]);
times are on the clock of the cumulative energy series [(t_ns, energy_j)]. Every sampled result lists its modelling
assumptions in run.assumptions: energy is not separated between threads running in the same interval, it is split in
proportion to the sample weights (period_ns, equal when absent). Keys (`contract_stack`: call edges, library calls) are
credited the sample's energy like a frame (keyed crediting), so `call_graph` derives the call graph from the same split.
"""
from __future__ import annotations

import bisect
import math
import re
from collections import Counter, defaultdict
from itertools import accumulate
from statistics import NormalDist
from typing import Any, Iterable, Optional

from codegreen.analysis.metrics import Registry

ATTRIBUTION_SOURCES: Registry = Registry("attribution_source")   # name -> source: probe() -> Availability, attribute(...) -> result
Series = list[tuple[int, float]]
NS = 1e9
IDENTITY_RTOL, IDENTITY_ATOL = 1e-9, 1e-12
PROBE_SUMS = ("calls", "child_calls", "incl_wall_ns", "excl_wall_ns", "incl_cpu_ns", "excl_cpu_ns",
              "excl_we_j", "excl_wt_ns", "incl_we_j", "incl_wt_ns")
PROBE_COUNTS = ("cpu_unresolved_calls", "gap_spanned_calls")
BASES = ("sampled", "auto", "probe")
SAMPLES_OUTSIDE_WINDOW = "SAMPLES_OUTSIDE_WINDOW"
A_SPLIT = "interval energy is split over the samples in it in proportion to their weights (equal when no period_ns): equal energy per CPU-ns across the threads of an interval"
A_RUNTIME = "runtime threads (matched by name) are reported separately and never charged to methods"
A_UNTIMED = "untimed samples: one run-level interval, energy split over all samples"


def runtime_matcher(pattern: Optional[str]) -> re.Pattern:
    return re.compile(pattern if pattern else r"(?!)")


def t_cdf(t: float, df: int) -> float:
    """Student t distribution function for integer df >= 1 and t >= 0, the closed forms of Abramowitz & Stegun 26.7.3-4."""
    th = math.atan(t / math.sqrt(df))
    c, s = math.cos(th), math.sin(th)
    if df == 1:
        return 0.5 + th / math.pi
    if df % 2 == 0:
        term = total = 1.0
        for j in range(1, df // 2):
            term *= (2 * j - 1) / (2 * j) * c * c
            total += term
        return 0.5 + 0.5 * s * total
    term = total = c
    for j in range(1, (df - 1) // 2):
        term *= (2 * j) / (2 * j + 1) * c * c
        total += term
    return 0.5 + (th + s * total) / math.pi


def t_quantile(p: float, df: int) -> float:
    """The t quantile for 0.5 < p < 1 and integer df >= 1 by bisection of `t_cdf` (exact to float precision)."""
    if not 0.5 < p < 1 or df < 1 or df != int(df):
        raise ValueError(f"t_quantile needs 0.5 < p < 1 and an integer df >= 1, got p={p}, df={df}")
    lo, hi = 0.0, 1.0
    while t_cdf(hi, df) < p:
        lo, hi = hi, hi * 2
    while True:
        mid = (lo + hi) / 2
        if mid <= lo or mid >= hi:
            return mid
        lo, hi = (mid, hi) if t_cdf(mid, df) < p else (lo, mid)


def _close(a: float, b: float, scale: float) -> bool:
    return abs(a - b) <= IDENTITY_RTOL * scale + IDENTITY_ATOL


def _share(x: Optional[float], base: Optional[float]) -> Optional[float]:
    return x / base if x is not None and base is not None and base > 0 else None


def _new_method() -> dict:
    return {"self_raw_j": 0.0, "self_dyn_j": 0.0, "total_raw_j": 0.0, "total_dyn_j": 0.0, "samples": 0, "total_samples": 0}


def _credit(m: dict, raw: float, dyn: float, leaf: bool) -> None:
    m["total_raw_j"] += raw
    m["total_dyn_j"] += dyn
    m["total_samples"] += 1
    if leaf:
        m["self_raw_j"] += raw
        m["self_dyn_j"] += dyn
        m["samples"] += 1


def _finalize(methods: dict, runtime: dict, run: dict) -> dict:
    """Shares over the dynamic total (raw total while idle is None) and the identity self + runtime threads +
    unattributed == total for raw and dynamic energy, within IDENTITY_RTOL of the summed magnitudes of the interval
    energies (signed intervals may cancel to near zero)."""
    dyn = run["idle_w"] is not None
    out = {}
    for n, r in methods.items():
        d = dict(r)
        if not dyn:
            d["self_dyn_j"] = d["total_dyn_j"] = None
        base = run["dyn_j"] if dyn else run["energy_j"]
        d["self_share"] = _share(r["self_dyn_j" if dyn else "self_raw_j"], base)
        d["total_share"] = _share(r["total_dyn_j" if dyn else "total_raw_j"], base)
        out[n] = d
    attributed = sum(m["self_raw_j"] for m in methods.values()) + sum(v["raw_j"] for v in runtime.values())
    if not _close(attributed + run["unattributed_j"], run["energy_j"], run["abs_raw_j"]):
        raise AssertionError("raw attribution identity violated")
    if dyn:
        attributed = sum(m["self_dyn_j"] for m in methods.values()) + sum(v["dyn_j"] for v in runtime.values())
        if not _close(attributed + run["unattributed_dyn_j"], run["dyn_j"], run["abs_dyn_j"]):
            raise AssertionError("dynamic attribution identity violated")
    return out


def sampled_energy(series: Series, samples: list, *, idle_w: Optional[float] = None, runtime_thread_pattern: Optional[str] = None,
                   ci_blocks: int, ci_level: float, max_outside_fraction: float) -> dict:
    """Per-method energy from stack samples and a cumulative energy series -> {"run": {...}, "methods": {...}}.

    Per series interval k: raw_k = dE_k, dyn_k = dE_k - idle_w*dt_k, split over the samples falling in [t_k, t_k+1) in
    proportion to their period_ns (all samples carry one or none; equal weights when none). Self energy goes to the leaf
    frame, total energy once to every distinct frame of the stack (recursion-safe), and the sample's energy once to every
    distinct key it carries (result "keyed": {key: {raw_j, dyn_j, samples}}, {} without keys). Samples of threads whose name matches
    `runtime_thread_pattern` (GC/JIT threads) are summed per thread name in run.runtime_threads, never to methods. An
    interval without samples is unattributed (no division by zero). Intervals keep their sign: a decreasing series is
    counted in negative_intervals and sets valid False (invalid_reason "negative_energy"). Samples without timestamps
    (all of them) use one run-level interval and set run.untimed. Samples outside [first, last) reading are counted in
    samples_outside, flagged SAMPLES_OUTSIDE_WINDOW above `max_outside_fraction` of all samples, an error when none is
    inside. Shares are over the dynamic total (raw total while idle_w is None, dyn fields None).

    self_share is the pooled share R = sum x_b / sum y_b over `ci_blocks` contiguous blocks of intervals (x_b the method's
    self energy in block b, y_b the block's energy). self_share_ci = R +- t * se at `ci_level`, se = sqrt(sum (x_b - R*y_b)^2
    / (B*(B-1))) / mean(y), t the exact Student quantile with B-1 degrees of freedom: the batch-means ratio estimator,
    valid when blocks are much longer than the autocorrelation of the samples and conservative under phase structure.
    None when the run has fewer intervals than blocks or no block energy. A run with no timed intervals (untimed) has one
    interval, so its self_share_ci is the binomial interval p +- z * sqrt(p (1 - p) / n) of the share p over the n samples
    used, z the normal quantile at `ci_level`."""
    if ci_blocks < 2:
        raise ValueError("ci_blocks must be >= 2")
    series = sorted(series)
    if len(series) < 2:
        raise ValueError("energy series needs at least two readings")
    t0, t1 = series[0][0], series[-1][0]
    untimed = bool(samples) and all(s[0] is None for s in samples)
    if not untimed and any(s[0] is None for s in samples):
        raise ValueError("samples mix timed and untimed")
    weighted = bool(samples) and all(len(s) > 4 for s in samples)
    if any(len(s) > 4 for s in samples) and not weighted:
        raise ValueError("samples mix weighted and unweighted")
    if weighted and any(s[4] <= 0 for s in samples):
        raise ValueError("sample weights must be positive")
    if untimed:
        series, inside = [series[0], series[-1]], list(samples)
    else:
        inside = sorted((s for s in samples if t0 <= s[0] < t1), key=lambda s: s[0])
        if samples and not inside:
            raise ValueError("no sample falls inside the energy series: clocks not aligned")
    rt, dyn = runtime_matcher(runtime_thread_pattern), idle_w is not None
    n_int = len(series) - 1
    methods: dict[str, dict] = defaultdict(_new_method)
    runtime: dict[str, dict] = defaultdict(lambda: {"raw_j": 0.0, "dyn_j": 0.0})
    keyed: dict = defaultdict(lambda: {"raw_j": 0.0, "dyn_j": 0.0, "samples": 0})
    blocks = [defaultdict(float) for _ in range(ci_blocks)]
    block_base = [0.0] * ci_blocks
    un_raw = un_dyn = dyn_total = abs_raw = abs_dyn = 0.0
    neg = neg_dyn = i = 0
    for k in range(n_int):
        (ta, ea), (tb, eb) = series[k], series[k + 1]
        raw = eb - ea
        d = raw - idle_w * (tb - ta) / NS if dyn else 0.0
        abs_raw += abs(raw)
        abs_dyn += abs(d)
        dyn_total += d
        if raw < 0:
            neg += 1
        if dyn and d < 0:
            neg_dyn += 1
        j = i
        while j < len(inside) and (untimed or inside[j][0] < tb):
            j += 1
        b = k * ci_blocks // n_int
        block_base[b] += d if dyn else raw
        group = inside[i:j]
        i = j
        if not group:
            un_raw += raw
            un_dyn += d
            continue
        total_w = sum(s[4] for s in group) if weighted else len(group)
        for s in group:
            w = s[4] if weighted else 1.0
            sr, sd = raw * w / total_w, d * w / total_w
            name, frames = s[2], s[3]
            if rt.match(name):
                runtime[name]["raw_j"] += sr
                runtime[name]["dyn_j"] += sd
                continue
            if not frames:
                raise ValueError("a sample without frames")
            for f in set(frames):
                _credit(methods[f], sr, sd, f == frames[-1])
            for key in set(s[5] if len(s) > 5 else ()):
                k = keyed[key]
                k["raw_j"], k["dyn_j"], k["samples"] = k["raw_j"] + sr, k["dyn_j"] + sd, k["samples"] + 1
            blocks[b][frames[-1]] += sd if dyn else sr
    energy = series[-1][1] - series[0][1]
    outside = len(samples) - len(inside)
    run = {"energy_j": energy, "dyn_j": dyn_total if dyn else None, "static_j": idle_w * (t1 - t0) / NS if dyn else None,
           "unattributed_j": un_raw, "unattributed_dyn_j": un_dyn if dyn else None,
           "abs_raw_j": abs_raw, "abs_dyn_j": abs_dyn if dyn else None,
           "runtime_threads": {n: {"raw_j": v["raw_j"], "dyn_j": v["dyn_j"] if dyn else None} for n, v in runtime.items()},
           "samples_used": len(inside), "samples_outside": outside, "negative_intervals": neg,
           "negative_dyn_intervals": neg_dyn, "valid": not neg, "invalid_reason": "negative_energy" if neg else None,
           "untimed": untimed, "idle_w": idle_w, "window_ns": [t0, t1],
           "flags": [SAMPLES_OUTSIDE_WINDOW] if samples and outside / len(samples) > max_outside_fraction else [],
           "assumptions": [A_SPLIT, A_RUNTIME] + ([A_UNTIMED] if untimed else [])}
    out = _finalize(methods, runtime, run)
    y_sum = sum(block_base)
    ci = n_int >= ci_blocks and y_sum > 0
    q = t_quantile((1 + ci_level) / 2, ci_blocks - 1) if ci else 0.0
    z = NormalDist().inv_cdf((1 + ci_level) / 2)
    for n, m in out.items():
        m["self_share_ci"] = None
        if untimed and inside and m["self_share"] is not None:
            p = min(max(m["self_share"], 0.0), 1.0)  # a share of a dynamic total can lie outside [0, 1]
            h = z * math.sqrt(p * (1 - p) / len(inside))
            m["self_share_ci"] = (m["self_share"] - h, m["self_share"] + h)
        elif ci:
            x = [blocks[b].get(n, 0.0) for b in range(ci_blocks)]
            ratio = sum(x) / y_sum
            se = math.sqrt(sum((x[b] - ratio * block_base[b]) ** 2 for b in range(ci_blocks)) / (ci_blocks * (ci_blocks - 1))) / (y_sum / ci_blocks)
            m["self_share_ci"] = (ratio - q * se, ratio + q * se)
    return {"run": run, "methods": out, "keyed": {k: {**v, "dyn_j": v["dyn_j"] if dyn else None} for k, v in keyed.items()}}


def contract_stack(frames: list, skip: re.Pattern, root: re.Pattern, package: re.Pattern) -> tuple[tuple, tuple]:
    """A raw stack, outermost first, one (project record or None, label) per frame -> (project frames, keys). Frames that
    are no project record (library, native, runtime) are contracted: consecutive project frames, with or without such
    frames between them, are caller and callee, and a record next to itself (an anonymous frame resolved to its enclosing
    function, a callback re-entering its caller) is one frame. The keys, distinct within the sample:
    ("edge", caller, callee) at the callee's outermost occurrence, or ("root", f) when that occurrence is the first
    project frame (recursion below the outermost occurrence adds no edge); for the innermost project frame f,
    ("lib", f, package, entry) when the frames beneath it reach one whose label does not match `skip` (runtime plumbing),
    the library entry point f called (entry = its label from the `package` match on, package that match's group; the
    whole label and None without a match), else ("own", f); ("truncated",) when the outermost label does not match `root`
    (the sampler cut the stack, so the first project frame's caller is unknown)."""
    names: list = []
    last = 0
    for i, (rec, _) in enumerate(frames):
        if rec is not None:
            if not names or names[-1] != rec:
                names.append(rec)
            last = i
    keys: list = [] if frames and root.search(frames[0][1]) else [("truncated",)]
    if not names:
        return (), tuple(keys)
    seen: set = set()
    for j, n in enumerate(names):
        if n not in seen:
            seen.add(n)
            keys.append(("edge", names[j - 1], n) if j else ("root", n))
    entry = next((lab for _, lab in frames[last + 1:] if not skip.search(lab)), None)
    m = package.search(entry) if entry is not None else None
    keys.append(("own", names[-1]) if entry is None else ("lib", names[-1], m["package"] if m else None, entry[m.start("package"):] if m else entry))
    return tuple(names), tuple(keys)


def _cap(rows: list, group, per_group: int, total: int) -> list:
    """Ranked rows keeping at most `per_group` of each group(row) and `total` overall."""
    seen: Counter = Counter()
    kept = []
    for r in rows:
        seen[group(r)] += 1
        if seen[group(r)] <= per_group and len(kept) < total:
            kept.append(r)
    return kept


def call_graph(res: dict, *, min_samples: int, limits: dict) -> dict:
    """{"call_graph", "library_calls"} report blocks from a `sampled_energy` result whose samples carried `contract_stack`
    keys, energies in the run's unit (dynamic, raw while idle_w is None). Invariants, checked on the full data before any
    cap (AssertionError naming the one broken), per function f of the graph, for samples exactly and for raw and dynamic
    energy within IDENTITY_RTOL of the run's summed interval magnitudes:
      I1 sum over callers of edge samples(caller -> f) + root samples(f) == f's total samples, so the edges into f never
         exceed its inclusive samples;
      I2 the same identity in energy: the edges into f split its inclusive (total) energy;
      I3 every edge joins two functions of the graph, each a record of res["methods"]: no edge reaches a non-project frame;
      I4 own(f) + sum over entries of lib(f, entry) == f's self samples and energy: library calls sit on project functions
         and split their self energy.
    Edges and library calls under `min_samples` samples are left out, then the ranked rows (energy, samples, names) are
    capped by `limits` (callers_per_function, edges, library_calls_per_function, packages); omitted_* count what either
    dropped. Edge share = energy / callee total energy, library call share = energy / the function's self energy, package
    share = energy / the summed self energy of the graph's functions (None where the base is not positive). Rows are
    ordered by energy, samples and names, so a fixed sample list gives one output."""
    run, methods = res["run"], res["methods"]
    dyn = run["idle_w"] is not None
    u, e = ("dyn_j", "dyn") if dyn else ("raw_j", "raw")
    into: dict = defaultdict(dict)
    leaf: dict = defaultdict(dict)
    truncated = {"samples": 0, u: 0.0}
    for k, v in res["keyed"].items():
        if k[0] in ("edge", "root"):
            into[k[-1]][k[1] if k[0] == "edge" else None] = v
        elif k[0] in ("lib", "own"):
            leaf[k[1]][k[2:] if k[0] == "lib" else None] = v
        else:
            truncated = v
    for f in into:
        m = methods.get(f)
        if m is None or any(c is not None and c not in into for c in into[f]):
            raise AssertionError(f"I3: call graph edge into {f} joins a function without a record")
        for parts, whole, n, inv in ((into[f], "total", "total_samples", "I1/I2"), (leaf[f], "self", "samples", "I4")):
            if sum(v["samples"] for v in parts.values()) != m[n]:
                raise AssertionError(f"{inv}: samples of {f} do not add up to its {whole} samples")
            for x in ("raw", "dyn") if dyn else ("raw",):
                if not _close(math.fsum(v[f"{x}_j"] for v in parts.values()), m[f"{whole}_{x}_j"], run[f"abs_{x}_j"]):
                    raise AssertionError(f"{inv}: {x} energy of {f} does not add up to its {whole} energy")
    if leaf.keys() - into.keys():
        raise AssertionError("I4: a library call on a function outside the call graph")
    edges = sorted(((c, f, v) for f, cs in into.items() for c, v in cs.items() if c is not None), key=lambda r: (-r[2][u], -r[2]["samples"], r[0], r[1]))
    kept = _cap([r for r in edges if r[2]["samples"] >= min_samples], lambda r: r[1], limits["callers_per_function"], limits["edges"])
    calls = sorted(((f, pe, v) for f, ps in leaf.items() for pe, v in ps.items() if pe is not None), key=lambda r: (-r[2][u], -r[2]["samples"], r[0], r[1][0] or "", r[1][1]))
    shown = _cap([r for r in calls if r[2]["samples"] >= min_samples], lambda r: r[0], limits["library_calls_per_function"], len(calls))
    per: dict = defaultdict(list)
    for f, (p, entry), v in shown:
        per[f].append({"package": p, "entry": entry, "samples": v["samples"], "energy_j": v[u], "share": _share(v[u], methods[f][f"self_{e}_j"])})
    lib: dict = defaultdict(lambda: {"samples": 0, "energy_j": 0.0, "n": 0})
    pkg: dict = defaultdict(lambda: {"samples": 0, "energy_j": 0.0, "functions": set()})
    for f, (p, _), v in calls:
        for acc in (lib[f], pkg[p]):
            acc["samples"] += v["samples"]
            acc["energy_j"] += v[u]
        lib[f]["n"] += 1
        pkg[p]["functions"].add(f)
    base = math.fsum(methods[f][f"self_{e}_j"] for f in sorted(into))
    packages = sorted(pkg.items(), key=lambda kv: (-kv[1]["energy_j"], -kv[1]["samples"], kv[0] or ""))

    def node(f: str) -> dict:
        return {"function": f, "self_j": methods[f][f"self_{e}_j"], "total_j": methods[f][f"total_{e}_j"], "samples": methods[f]["samples"],
                "total_samples": methods[f]["total_samples"], "root_samples": into[f].get(None, {}).get("samples", 0), "root_j": into[f].get(None, {}).get(u, 0.0)}
    return {"call_graph": {"unit": u, "min_samples": min_samples, "nodes": sorted(map(node, into), key=lambda n: (-n["total_j"], n["function"])),
                           "edges": [{"caller": c, "callee": f, "samples": v["samples"], "energy_j": v[u], "share": _share(v[u], methods[f][f"total_{e}_j"])} for c, f, v in kept],
                           "omitted_edges": len(edges) - len(kept), "truncated": {"samples": truncated["samples"], "energy_j": truncated[u]}},
            "library_calls": {"unit": u, "functions": [{"function": f, "self_j": methods[f][f"self_{e}_j"], "library_samples": a["samples"], "library_j": a["energy_j"],
                                                        "calls": per[f], "omitted": a["n"] - len(per[f])} for f, a in sorted(lib.items(), key=lambda kv: (-kv[1]["energy_j"], kv[0]))],
                              "packages": [{"package": p, "samples": a["samples"], "energy_j": a["energy_j"], "share": _share(a["energy_j"], base), "functions": len(a["functions"])}
                                           for p, a in packages[:limits["packages"]]],
                              "omitted_packages": max(len(packages) - limits["packages"], 0)}}


def static_energy(wall_samples: list, cpu_samples: list, sampled_run: dict, root_thread_id: Any, wall_period_ns: float,
                  cpu_period_ns: float, *, runtime_thread_pattern: Optional[str] = None, require_root_only: bool = True) -> dict:
    """Static (idle) energy per method and wait time, from a wall-clock sampling mode and the on-CPU mode of the same run.
    `sampled_run` is the `run` of the `sampled_energy` result of that run: it supplies idle_w (required, else
    ValueError), the window [t0, t1) and static_j = idle_w*(t1-t0), so dyn_j + static_j == energy_j. Samples are
    (t_ns, thread_id, thread_name, frames leaf-last); only those inside the window are used (all when the run is untimed),
    runtime threads are ignored. Wall samples cover every thread whether running or waiting (frames may be empty outside
    any method), cpu samples only running ones. A wall-mode sampler that caps the threads it samples per tick (async-
    profiler's wall mode does) undercounts waiting threads, so wait_ns is a lower bound there.

    static_self_j[f] = static_j * (root-thread wall samples whose leaf is f) / (all root-thread wall samples);
    static_total_j counts each distinct frame of the stack once; root-thread samples outside any frame give
    unattributed_static_j, so self + unattributed == static_j. The per-method split is made only when every cpu sample
    came from the root thread (or require_root_only is False): idle energy then belongs to the root thread's critical path.
    Otherwise per-method static is None and flags carries STATIC_RUN_LEVEL_ONLY; static_j stays.

    wait_ns[f] = sum over threads of max(0, wall_samples(thread, leaf f) * wall_period_ns - cpu_samples(thread, leaf f) *
    cpu_period_ns): the leaf-time a thread spent off-CPU in f (each thread is sampled once per wall period). The clamped
    negative remainder (sampling noise, summed over (thread, method) pairs) is wait_clamped_ns."""
    if sampled_run.get("processes", 1) > 1:
        raise ValueError("static energy needs one process window: apply static_energy to each process's run before merging")
    idle_w = sampled_run["idle_w"]
    if idle_w is None:
        raise ValueError("static energy needs the idle power of the sampled run")
    t0, t1 = sampled_run["window_ns"]
    rt = runtime_matcher(runtime_thread_pattern)

    def keep(samples: list) -> list:
        return [s for s in samples if not rt.match(s[2]) and (sampled_run["untimed"] or t0 <= s[0] < t1)]

    wall, cpu = keep(wall_samples), keep(cpu_samples)
    w, c = (Counter((s[1], s[3][-1]) for s in ss if s[3]) for ss in (wall, cpu))
    wait: dict[str, float] = defaultdict(float)
    clamped = 0.0
    for key in w.keys() | c.keys():
        v = w[key] * wall_period_ns - c[key] * cpu_period_ns
        wait[key[1]] += max(v, 0.0)
        clamped += max(-v, 0.0)
    names = {f for s in wall + cpu for f in s[3]} | wait.keys()
    methods = {n: {"static_self_j": None, "static_total_j": None, "wait_ns": wait.get(n, 0.0)} for n in names}
    static = sampled_run["static_j"]
    out = {"flags": [], "static_j": static, "unattributed_static_j": None, "methods": methods, "wait_clamped_ns": clamped}
    if require_root_only and not {s[1] for s in cpu} <= {root_thread_id}:
        out["flags"].append("STATIC_RUN_LEVEL_ONLY")
        return out
    root = [s for s in wall if s[1] == root_thread_id]
    if not root:
        raise ValueError("no wall sample of the root thread")
    per = static / len(root)
    for rec in methods.values():
        rec["static_self_j"] = rec["static_total_j"] = 0.0
    for s in root:
        for f in set(s[3]):
            methods[f]["static_total_j"] += per
        if s[3]:
            methods[s[3][-1]]["static_self_j"] += per
    out["unattributed_static_j"] = per * sum(not s[3] for s in root)
    return out


def probe_energy(records: Iterable[dict], idle_w: Optional[float], *, run_energy_j: float, run_duration_ns: float) -> dict:
    """Probe-basis energy per frame name from CG_CP_SUM records (one per pid, thread and frame; units in key names).
    Records of one name are summed (a None field, e.g. thread CPU unavailable, keeps the sum None). W_E = sum
    dc*dE/dC and W_T = sum dc*dt/dC over the call windows (dC = process CPU), so per frame
    dyn_j = we_j - idle_w * wt_ns / 1e9 for exclusive and inclusive values; None while idle_w is None or a sum is None.
    {excl,incl}_share_raw = we_j / run_energy_j and {excl,incl}_share_dyn = dyn_j / (run_energy_j - idle_w*run_duration)
    are the frame's shares of the probe run itself (None when the base is not positive or a value is None).
    cpu_unresolved_calls and gap_spanned_calls (optional in a record, 0 when absent) are summed beside."""
    agg: dict[str, dict] = {}
    for r in records:
        a = agg.setdefault(r["name"], {**dict.fromkeys(PROBE_SUMS, 0), **dict.fromkeys(PROBE_COUNTS, 0)})
        for k in PROBE_SUMS:
            a[k] = None if a[k] is None or r[k] is None else a[k] + r[k]
        for k in PROBE_COUNTS:
            a[k] += r.get(k, 0)
    base_dyn = run_energy_j - idle_w * run_duration_ns / NS if idle_w is not None else None
    for a in agg.values():
        for p in ("excl", "incl"):
            ok = idle_w is not None and a[f"{p}_we_j"] is not None and a[f"{p}_wt_ns"] is not None
            a[f"{p}_dyn_j"] = a[f"{p}_we_j"] - idle_w * a[f"{p}_wt_ns"] / NS if ok else None
            a[f"{p}_share_raw"] = _share(a[f"{p}_we_j"], run_energy_j)
            a[f"{p}_share_dyn"] = _share(a[f"{p}_dyn_j"], base_dyn)
    return agg


def probe_fraction(p: dict, cost_ns: tuple[float, float]) -> Optional[float]:
    """calls*c_self + child_calls*c_child over the frame's exclusive wall (the share of its own time the probes took);
    None while the exclusive wall is 0."""
    return (p["calls"] * cost_ns[0] + p["child_calls"] * cost_ns[1]) / p["excl_wall_ns"] if p["excl_wall_ns"] else None


def probe_unmeasurable(p: dict, dynamic: bool) -> Optional[str]:
    """Why a probe record has no energy to report in the report's unit, else None: "no_thread_cpu" (no W_E, so no raw energy
    either) or, when the report is dynamic (the sampled run's idle power is calibrated), "no_probe_idle" (the probe run
    has no idle power, so its dynamic energy is None)."""
    if p["excl_we_j"] is None or p["incl_we_j"] is None:
        return "no_thread_cpu"
    return "no_probe_idle" if dynamic and (p["excl_dyn_j"] is None or p["incl_dyn_j"] is None) else None


def probe_ineligibility(p: Optional[dict], provider_update_ns: float, rule: dict, probe_cost_ns: Optional[tuple[float, float]], *, dynamic: bool = False) -> Optional[str]:
    """None when the probe basis may be primary for a frame, else the first failed condition of the rule. Thread CPU
    time (what a probe can read) stands in for process CPU: it is never larger, so the CPU-utilisation test is
    conservative. Mean call wall = incl_wall/calls and the exclusive pieces between child calls number calls + child_calls
    (a call with k child calls has k+1 pieces); both must span rule counter updates. `calls` counts every activation, a
    recursive one included, while inclusive wall accrues at the outermost activation only, so recursion shortens the
    mean call and pushes the frame to the sampled basis (the conservative direction). cpu_unresolved: a call window in
    which the runtime's process CPU did not advance carries no W (cpu_unresolved_calls > 0), so W undercounts. The scale
    `provider_update_ns` is the coarsest clock the probe basis relies on (`probe_resolution_ns`). `dynamic`: the report is
    in dynamic energy, so a frame whose probe run has no idle power is "no_probe_idle" (see `probe_unmeasurable`)."""
    if p is None or not p["calls"]:
        return "no_probe"
    if p["incl_cpu_ns"] is None:
        return "no_thread_cpu"
    if (why := probe_unmeasurable(p, dynamic)):
        return why
    if p["incl_wall_ns"] / p["calls"] < rule["min_updates_per_call"] * provider_update_ns:
        return "short_calls"
    if p["excl_wall_ns"] / (p["calls"] + p["child_calls"]) < rule["min_excl_segment_updates"] * provider_update_ns:
        return "short_segments"
    if probe_cost_ns is None:
        return "no_probe_cost"
    fraction = probe_fraction(p, probe_cost_ns)
    if fraction is None or fraction > rule["max_probe_fraction"]:
        return "probe_dominated"
    if p.get("cpu_unresolved_calls"):
        return "cpu_unresolved"
    if p["incl_cpu_ns"] < rule["min_cpu_util"] * p["incl_wall_ns"]:
        return "low_cpu_util"
    return None


def _disagreement(s: dict, p: dict, run: dict) -> Optional[float]:
    sd, pd = _share(s["self_dyn_j"], run["dyn_j"]), p["excl_share_dyn"]
    if sd is not None and pd is not None:
        return abs(pd - sd)
    sr, pr = _share(s["self_raw_j"], run["energy_j"]), p["excl_share_raw"]
    return None if sr is None or pr is None else abs(pr - sr)


def choose_basis(sampled: dict, probe: Optional[dict], provider_update_ns: float, rule: dict, *, default_basis: str,
                 probe_cost_ns: Optional[tuple[float, float]] = None) -> dict:
    """Per function (names shared by both inputs: sampled = sampled_energy result, probe = probe_energy result):
    sampled_* and probe_* fields side by side, primary_basis, basis_reason and basis_disagreement.

    default_basis "sampled": sampled is primary. "auto": probe is primary iff `probe_ineligibility` finds nothing, else
    sampled. "probe": probe is primary for every function that has a probe record (reason forced_probe), else sampled. primary_basis is None when the chosen basis has no record for the function. basis_disagreement is the
    absolute difference of the function's exclusive share of its own run under the two bases: dynamic shares when both
    exist, else raw shares of both; None without both records or a positive base."""
    if default_basis not in BASES:
        raise ValueError(f"default_basis must be one of {BASES}")
    sm, probe, out = sampled["methods"], probe or {}, {}
    dynamic = sampled["run"]["idle_w"] is not None
    for name in sorted(sm.keys() | probe.keys()):
        s, p = sm.get(name), probe.get(name)
        why = probe_ineligibility(p, provider_update_ns, rule, probe_cost_ns, dynamic=dynamic) if default_basis != "sampled" else None
        forced = default_basis == "probe" and p is not None and bool(p["calls"])
        lost = probe_unmeasurable(p, dynamic) if forced else None
        basis = "probe" if forced or (default_basis == "auto" and why is None) else "sampled"
        reason = "default_sampled" if default_basis == "sampled" else lost or ("forced_probe" if forced else "rule_probe" if basis == "probe" else why)
        rec = {**{f"sampled_{k}": v for k, v in (s or {}).items()}, **{f"probe_{k}": v for k, v in (p or {}).items()}}
        rec.update(primary_basis=None if lost or (s if basis == "sampled" else p) is None else basis, basis_reason=reason,
                   basis_disagreement=_disagreement(s, p, sampled["run"]) if s is not None and p is not None else None)
        out[name] = rec
    return out


def concentration(shares: Iterable[float]) -> dict:
    """Concentration of the positive `shares` (normalised to sum 1): n_functions, top1, top3, k50, k80, k90 (the fewest
    functions holding that share), hhi (sum of squares) and n_eff = 1/hhi. Negative shares (signed dynamic energy below
    idle) are excluded from the result and reported in excluded_negative {count, mass} (mass = their signed sum, before
    normalisation); zero shares are dropped."""
    values = list(shares)
    negative = [x for x in values if x < 0]
    s = sorted((x for x in values if x > 0), reverse=True)
    if not s:
        raise ValueError("concentration of no positive share")
    tot = math.fsum(s)
    s = [x / tot for x in s]
    c, hhi = list(accumulate(s)), math.fsum(x * x for x in s)
    return {"n_functions": len(s), "top1": s[0], "top3": math.fsum(s[:3]),
            **{f"k{q}": bisect.bisect_left(c, q / 100 - 1e-9) + 1 for q in (50, 80, 90)}, "hhi": hhi, "n_eff": 1 / hhi,
            "excluded_negative": {"count": len(negative), "mass": math.fsum(negative)}}


def _median(values: list[float]) -> float:
    v = sorted(values)
    return v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2


def probe_cost_ns(calibrations: Iterable[Optional[dict]], clock: str = "wall") -> Optional[tuple[float, float]]:
    """(c_self, c_child) in ns of the probe path on `clock` ("wall" or "cpu"): the median over the processes that
    published a calibration (each runtime's `calibration` meta: c_self_<clock>_ns, c_child_<clock>_ns, themselves medians
    over the calibration blocks). c_self is charged to the frame, c_child to its caller per child call. None without a
    published value."""
    cs = [(c[f"c_self_{clock}_ns"], c[f"c_child_{clock}_ns"]) for c in calibrations if c and c.get(f"c_self_{clock}_ns") is not None]
    return (_median([c[0] for c in cs]), _median([c[1] for c in cs])) if cs else None


def probe_resolution_ns(update_ns: float, process_cpu_resolutions: Iterable[Optional[int]]) -> float:
    """The scale a probe window must span many times: the provider's update interval or, when coarser, the process CPU
    clock's step (a JVM's ticks at 10 ms: the Java runtime gives a call window shorter than that the process CPU rate of
    the poller (instrumentation.probe.cpu_slope_ms), not a share of its own)."""
    return max([update_ns, *(r for r in process_cpu_resolutions if r)])


def probe_corrected(p: dict, wall_cost_ns: Optional[tuple[float, float]], cpu_cost_ns: Optional[tuple[float, float]]) -> dict:
    """Report-only overhead correction of one frame's `probe_energy` aggregate (the raw fields stay): exclusive wall and
    CPU minus calls*c_self + child_calls*c_child on the matching clock, floored at 0 (a cost above the frame's own time
    makes it probe_dominated), and the exclusive W_E / W_T scaled by corrected / raw exclusive CPU. Every value None
    where an input is None (no calibration, no thread CPU) or the raw exclusive CPU is 0. Probe cost inside a window
    (JIT inlining, cache effects) is not subtractable: see `probe_quality`."""
    def sub(raw: Optional[int], cost: Optional[tuple[float, float]]) -> Optional[float]:
        return None if raw is None or cost is None else max(raw - p["calls"] * cost[0] - p["child_calls"] * cost[1], 0.0)
    wall, cpu = sub(p["excl_wall_ns"], wall_cost_ns), sub(p["excl_cpu_ns"], cpu_cost_ns)
    scale = cpu / p["excl_cpu_ns"] if cpu is not None and p["excl_cpu_ns"] else None
    return {"excl_wall_ns_corrected": wall, "excl_cpu_ns_corrected": cpu,
            "excl_we_j_corrected": None if scale is None or p["excl_we_j"] is None else p["excl_we_j"] * scale,
            "excl_wt_ns_corrected": None if scale is None or p["excl_wt_ns"] is None else p["excl_wt_ns"] * scale}


def probe_quality(p: dict, wall_cost_ns: Optional[tuple[float, float]], rule: dict, cpu_resolution_ns: Optional[float] = None) -> Optional[str]:
    """Quality verdict of a frame's probe aggregate, None when nothing is wrong: "probe_dominated" when
    calls*c_self + child_calls*c_child over the exclusive wall exceeds rule max_probe_fraction (the probes are the
    frame's own time; perturbation is not subtractable), else "ratio_quantized" when the mean call window (inclusive wall
    over calls, shorter under recursion) spans fewer than rule min_ratio_ticks steps of the process CPU clock: each
    activation's energy is scaled by its CPU share dc/dC, and below a coarse tick (a JVM's 10 ms) dC is the poller's rate
    over its last polls, not the window's own, so the share is that span's; else "gap_spanned" when a call's
    window spans a sampler gap (its extrapolated energy crosses missing readings). Without a calibration probe_dominated
    cannot be judged, without a process CPU resolution ratio_quantized cannot."""
    if wall_cost_ns is not None:
        f = probe_fraction(p, wall_cost_ns)
        if f is None or f > rule["max_probe_fraction"]:
            return "probe_dominated"
    if cpu_resolution_ns and p["calls"] and p["incl_wall_ns"] / p["calls"] < rule["min_ratio_ticks"] * cpu_resolution_ns:
        return "ratio_quantized"
    return "gap_spanned" if p.get("gap_spanned_calls") else None


def predicted_overhead(probes: dict[str, dict], cost_ns: tuple[float, float], workload_ns: float) -> dict:
    """Predicted probe overhead of an instrumented run from its `probe_energy` aggregates: probe_pairs = sum of calls,
    probe_cost_ns = sum(calls) * (c_self + c_child) (every call pays c_self in the frame and c_child in its caller; the
    caller of a root call is uninstrumented, but the child cost is still charged: the conservative direction), predicted_frac = probe_cost_ns / workload_ns (the
    workload's CPU time when cost_ns is the CPU-clock cost, else its wall time). `codegreen project` compares it with
    the measured overhead of the uninstrumented build."""
    if workload_ns <= 0:
        raise ValueError("workload time must be positive")
    pairs = sum(p["calls"] for p in probes.values())
    cost = pairs * (cost_ns[0] + cost_ns[1])
    return {"probe_pairs": pairs, "probe_cost_ns": cost, "predicted_frac": cost / workload_ns}


def probe_basis_inputs(probes: dict[str, dict], update_ns: float, wall_cost_ns: Optional[tuple[float, float]], rule: dict) -> dict[str, dict]:
    """Per frame, the inputs of `choose_basis`' probe rule computed from the aggregates, and its verdict:
    mean_call_wall_updates (mean call wall / update_ns), mean_excl_segment_updates, probe_fraction (None without a
    calibration), cpu_util (thread CPU / wall over the inclusive windows, None without thread CPU), calls_cpu_unresolved,
    and ineligible (`probe_ineligibility`, None when the probe basis may be primary). update_ns is
    `probe_resolution_ns`."""
    out = {}
    for n, p in probes.items():
        c = p["calls"]
        out[n] = {"mean_call_wall_updates": p["incl_wall_ns"] / c / update_ns if c else None,
                  "mean_excl_segment_updates": p["excl_wall_ns"] / (c + p["child_calls"]) / update_ns if c else None,
                  "probe_fraction": probe_fraction(p, wall_cost_ns) if wall_cost_ns is not None and c else None,
                  "cpu_util": p["incl_cpu_ns"] / p["incl_wall_ns"] if p["incl_cpu_ns"] is not None and p["incl_wall_ns"] else None,
                  "calls_cpu_unresolved": p.get("cpu_unresolved_calls", 0),
                  "ineligible": probe_ineligibility(p, update_ns, rule, wall_cost_ns)}
    return out


def exclude_probe_providers(records: Iterable[dict], providers: Iterable[str]) -> list[dict]:
    """CG_CP_SUM v2 records with the named providers left out: incl_uj_raw, excl_uj_raw and the four W_E fields lose each
    provider's share from `provider_uj` ({provider: {incl, excl, incl_we_j, excl_we_j}}, the per-provider split of the
    totals), which then lists only the remaining providers; a null W_E stays null. Wall and CPU time and the counts do
    not depend on a provider and stay. A record without `provider_uj` cannot be split: that raises when any provider is
    to be excluded (a window's markers take `codegreen_runtime.exclude_providers`, their joules being per provider too)."""
    gone = set(providers)
    out = []
    for r in records:
        if not gone:
            out.append(r)
            continue
        pu = r["provider_uj"]
        out.append({**r, "incl_uj_raw": r["incl_uj_raw"] - sum(v["incl"] for p, v in pu.items() if p in gone),
                    "excl_uj_raw": r["excl_uj_raw"] - sum(v["excl"] for p, v in pu.items() if p in gone),
                    **{k: None if r[k] is None else r[k] - sum(v[k] for p, v in pu.items() if p in gone) for k in ("incl_we_j", "excl_we_j")},
                    "provider_uj": {p: v for p, v in pu.items() if p not in gone}})
    return out
