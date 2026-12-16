"""Sampled-basis runs and the attribution report of project and run.

A sampled run executes the uninstrumented workload under a timed stack sampler (codegreen.analysis.line_sampling) while
the launcher records ONE NEMB time series (in this process, its sampler pinned outside the workload's CPUs). Samples are
mapped to the project's functions (`FunctionIndex`: a frame resolves by file and function name, library and native
frames collapse into the nearest project caller) and the engine (codegreen.analysis.attribution) splits every counter
interval's energy over the samples in it. `functions_report` joins the sampled basis with the probe basis of an
instrumented run (`attribution.choose_basis`) and keeps the fields ADEPT consumes (exclusive_pct, verdict, self_ratio,
calls, energy_per_call_uj, file) with their old meaning, now computed from each function's primary basis.
"""
import contextlib
import json
import math
import random
import re
import shlex
import statistics
import time
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from codegreen.analysis import attribution, line_sampling
from codegreen.analysis.sampling import monotonic_minus_realtime_ns
from codegreen.cli.backends import GpuWatch, _NEMBBackend, gpu_domains, headline_domains, headline_set, sensor_warnings, sensors_policy
from codegreen.cli.calibrate import coordinator_interval_ms
from codegreen.cli.common import load_config
from codegreen.cli.launcher import confine_parent, launch, timeout_s
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import (
    Session, _domain_topology, _merge_validity, _validity, function_quality, measurement_validity, resolution_ns, schema_version, with_headline)

NON_PROJECT = "[non-project]"
SHELL_META = re.compile(r"[|&;<>()$`\\\n]")


class SamplerUnavailable(RuntimeError):
    """The language has no usable sampler on this host (project failure code SAMPLER_UNAVAILABLE)."""


def shell_argv(cmd: str) -> List[str]:
    """A command line as an argv a sampler can wrap: its words when it is a plain command, else `sh -c`. Text in single quotes
    is literal to the shell, so a quoted argument such as a JMH regex '^a\\.B\\.' leaves the command plain: wrapping it in `sh -c` would
    hide the JVM from the sampler's launcher detection (a JMH jar then gets the agent twice and its fork cannot start)."""
    return ["sh", "-c", cmd] if SHELL_META.search(re.sub(r"'[^']*'", "''", cmd)) else shlex.split(cmd)


CALL_PATTERNS = ("anonymous_re", "api_skip_re", "package_re", "stack_root_re")
NEVER = "(?!)"


class FunctionIndex:
    """The project's functions by simple name: entries (record name, bare name, file key, declaration line). A sampled frame
    is (file, function, line): a Python path inside the project root, a Java class, or no file (native). It resolves to the
    record whose file matches (a dotted suffix of the project path, without extension and `$Inner`) and whose bare name
    equals the frame's last name component; among several records of one file the nearest declaration at or above the
    frame's line, and None when the frame has no line and more than one record could own it. `calls` holds the language's
    line_sampler patterns (CALL_PATTERNS; none of them match without it). A function name matching anonymous_re is an
    anonymous frame (a lambda, comprehension, compiler clone): with a `name` group it resolves as that name, else to the
    file's record declared nearest at or above its line; such names are never records themselves."""

    def __init__(self, entries: List[tuple], root: Path, extensions: List[str], calls: Optional[dict] = None):
        self.root, self.extensions, self.by_name, self.by_file = Path(root), tuple(extensions), defaultdict(list), defaultdict(list)
        self.patterns = {k: re.compile(calls[k] if calls is not None else NEVER) for k in CALL_PATTERNS}
        for record, bare, rel, line in entries:
            if not self.patterns["anonymous_re"].fullmatch(bare):
                self.by_name[bare].append((record, self.key(rel), line))
                self.by_file[self.key(rel)].append((record, line))

    def key(self, path: str) -> str:
        path = re.sub(r"\$.*", "", path)
        return (path[:path.rindex(".")] if path.endswith(self.extensions) else path).strip("/").replace("/", ".")

    def file_key(self, file: str) -> Optional[str]:
        """The file key of a frame's file, "" without a file, None for an absolute path outside the project."""
        p = Path(file)
        if file and p.is_absolute():
            if not p.is_relative_to(self.root):
                return None
            file = str(p.relative_to(self.root))
        return self.key(file) if file else ""

    def resolve(self, file: str, func: str, line: Optional[int]) -> Optional[str]:
        k = self.file_key(file)
        if k is None:
            return None
        anon = self.patterns["anonymous_re"].fullmatch(func)
        if anon and not anon.groupdict().get("name"):
            below = [c for f, cs in self.by_file.items() if k and (f == k or f.endswith("." + k)) for c in cs if line and c[1] is not None and c[1] <= line]
            return max(below, key=lambda c: c[1])[0] if below else None
        cands = self.by_name.get(re.split(r"::|\.", anon["name"] if anon else func)[-1], [])
        if k:
            cands = [c for c in cands if c[1] == k or c[1].endswith("." + k)]
        names = {c[0] for c in cands}
        if len(names) == 1:
            return names.pop()
        below = [c for c in cands if line and c[2] is not None and c[2] <= line]
        return max(below, key=lambda c: c[2])[0] if below else None


def frame_label(raw: Any, parsed: Optional[tuple]) -> str:
    """A frame as `contract_stack` matches it: `file:function` for a frame with a file, the function for one without, the
    raw text for a frame the language's frame_re does not parse (native)."""
    return str(raw) if parsed is None else f"{parsed[0]}:{parsed[1]}" if parsed[0] else parsed[1]


def project_samples(samples: list, norm: Callable[[str], Any], index: FunctionIndex) -> list:
    """Samples whose frames are project record names, innermost last, and whose sixth element holds the sample's
    `attribution.contract_stack` keys (call edges, library calls): frames that are not a project function (library,
    native, interpreter) are dropped, so their energy is charged to the nearest project caller; a sample with no project
    frame keeps the one frame NON_PROJECT."""
    p, seen = index.patterns, {}
    out = []

    def frame(raw: Any) -> tuple:
        if raw not in seen:
            q = norm(raw)
            seen[raw] = (index.resolve(*q) if q is not None else None, frame_label(raw, q))
        return seen[raw]
    for t, tid, name, frames, period in samples:
        names, keys = attribution.contract_stack([frame(f) for f in frames], p["api_skip_re"], p["stack_root_re"], p["package_re"])
        out.append((t, tid, name, names or (NON_PROJECT,), period, keys))
    return out


def attribute(cpu: line_sampling.Recording, wall: Optional[line_sampling.Recording], series: list, idle_w: Optional[float],
              norm: Callable, index: FunctionIndex) -> Dict[str, Any]:
    """Engine results of a sampled run: {"sampled": sampled_energy, "static": static_energy or None, "flags", "warnings",
    "root_wall": the wall pass's root-thread samples [(t_ns, project frames)] for the GPU static split, None without them}.
    Static (idle) energy needs a wall pass, the idle power, one process and every on-CPU sample in the root thread
    (attribution.static.root_thread_only); the wall pass is a second run of the workload, so its root thread (another
    pid and tid) stands for the on-CPU run's root thread; otherwise the run keeps its static energy and the per-function static is
    null (STATIC_RUN_LEVEL_ONLY), with the reason in warnings."""
    cfg = load_config()["attribution"]
    samples = project_samples(cpu.samples, norm, index)
    res = attribution.sampled_energy(series, samples, idle_w=idle_w, runtime_thread_pattern=cfg["runtime_thread_pattern"],
                                     ci_blocks=cfg["ci_blocks"], ci_level=cfg["ci_level"], max_outside_fraction=cfg["max_outside_fraction"])
    root = next(iter(wall.roots)) if wall is not None and len(wall.roots) == 1 else None
    root_wall = [(t, tuple(f for f in fr if f != NON_PROJECT)) for t, k, _, fr, *_ in project_samples(wall.samples, norm, index) if k == root and t is not None] if root is not None else []
    out: Dict[str, Any] = {"sampled": res, "static": None, "flags": list(res["run"]["flags"]), "warnings": {}, "root_wall": root_wall or None}
    pids = {s[1][0] for s in samples}
    why = ("IDLE_UNCALIBRATED: no idle power" if idle_w is None else "no wall pass for this language" if wall is None else
           "a pass took no sample" if not samples or not wall.samples else f"{len(pids)} processes sampled" if len(pids) > 1 else "no root thread sampled" if len(cpu.roots) != 1 else None)
    if why is None:
        try:
            twin = {k: next(iter(cpu.roots)) for k in wall.roots} if len(wall.roots) == 1 else {}
            out["static"] = attribution.static_energy(
                project_samples([(t, twin.get(k, k), *rest) for t, k, *rest in wall.samples], norm, index), samples, res["run"], next(iter(cpu.roots)), wall.samples[0][4], samples[0][4],
                runtime_thread_pattern=cfg["runtime_thread_pattern"], require_root_only=cfg["static"]["root_thread_only"])
            why = "an on-CPU sample came from a thread other than the root thread" if "STATIC_RUN_LEVEL_ONLY" in out["static"]["flags"] else None
        except ValueError as e:
            why = str(e)
    for n in ((out["static"] or {}).get("methods", {}).keys() - res["methods"].keys() - {NON_PROJECT}):
        res["methods"][n] = {**attribution._new_method(), "self_share": 0.0, "total_share": 0.0, "self_share_ci": None}  # wall samples only: measured zero on-CPU energy
    if why is not None:
        out["flags"].append("STATIC_RUN_LEVEL_ONLY")
        out["warnings"]["STATIC_RUN_LEVEL_ONLY"] = f"per-function static energy not attributable: {why}"
    return out


def probe_records(func_data: Dict[str, dict], v2: Optional[List[dict]] = None) -> List[dict]:
    """Probe records (attribution.PROBE_SUMS plus name) of an instrumented run: the CG_CP_SUM v2 records when the
    runtimes wrote them, else the legacy per-name replay (energy of the call windows, wall time and calls only: no
    thread CPU, so such a frame is never primary under the auto rule)."""
    if v2:
        return [{**r, "name": r["name"]} for r in v2]
    return [{"name": n, "calls": d["calls"], "child_calls": None, "incl_wall_ns": d["time_ns"], "excl_wall_ns": None, "incl_cpu_ns": None,
             "excl_cpu_ns": None, "excl_we_j": d["exclusive_uj"] / 1e6, "excl_wt_ns": None, "incl_we_j": d["inclusive_uj"] / 1e6, "incl_wt_ns": None}
            for n, d in func_data.items()]


def functions_report(sampled: Optional[dict], probe: Optional[dict], static: Optional[dict], *, default_basis: str, update_ns: float,
                     probe_cost: Optional[tuple], meta: Dict[str, dict], files: Dict[str, str], classify: Callable, quality: Callable,
                     probed: Optional[set] = None) -> Dict[str, dict]:
    """{record name: function record}: both bases side by side (sampled_*, probe_*, static_self_j, wait_ns, primary_basis,
    basis_reason, basis_disagreement) and the ADEPT fields from the primary basis. Energies are dynamic (raw while no
    idle power is calibrated, `energy_unit` says which). exclusive_pct and energy_pct are shares of the attributed energy
    of the run the primary basis measured, in the report's unit: the project functions' summed self energy of the sampled
    run (sampled primary) or exclusive energy of the probe run (probe primary), so numerator and denominator always come
    from one run, also under `auto` and for a forced-probe function without a probe record. self_ratio = self / total
    energy. calls and energy_per_call_uj come from the probe basis; both are None (unknown, never 0) for a function the
    probe pass did not instrument (`probed`: the record names it instrumented, None without a probe pass), and a probed
    function with no probe record has 0 calls. A function with no primary basis (`choose_basis`: no record on the chosen
    basis, or a forced probe record without energy in this unit) reports None for every energy field and the verdict
    "unmeasured"; it is never reported as 0 J. Functions come ordered by primary self energy (unmeasured last); the pseudo
    function NON_PROJECT is left out (see `run_block`)."""
    empty = {"methods": {}, "run": {"energy_j": 0.0, "dyn_j": None, "idle_w": None}}
    run = (sampled or empty)["run"]
    dyn = run["idle_w"] is not None
    both = attribution.choose_basis(sampled or empty, probe, update_ns, load_config()["attribution"]["basis_rule"],
                                    default_basis=default_basis, probe_cost_ns=probe_cost)
    keys = {"probe": ("probe_excl_dyn_j", "probe_incl_dyn_j") if dyn else ("probe_excl_we_j", "probe_incl_we_j"),
            "sampled": ("sampled_self_dyn_j", "sampled_total_dyn_j") if dyn else ("sampled_self_raw_j", "sampled_total_raw_j")}
    project = [r for name, r in both.items() if name != NON_PROJECT]
    attributed = {b: sum(r[k[0]] for r in project if r.get(k[0]) is not None) for b, k in keys.items()}
    rows: Dict[str, tuple] = {}
    for name, r in both.items():
        if name == NON_PROJECT:
            continue
        own = tot = None
        if (basis := r["primary_basis"]) is not None:
            own, tot = r[keys[basis][0]], r[keys[basis][1]]
            assert own is not None and tot is not None, f"{name}: primary basis {basis} holds no energy in {'dyn_j' if dyn else 'raw_j'}"
        rows[name] = (r, own, tot)
    measured = [(r, o, t) for r, o, t in rows.values() if o is not None]
    epc = sorted(t / r["probe_calls"] for r, _, t in measured if r.get("probe_calls") and t > 0)
    median = epc[len(epc) // 2] if epc else 1.0
    st = (static or {}).get("methods", {})
    out: Dict[str, dict] = {}
    for name, (r, own, tot) in sorted(rows.items(), key=lambda kv: (kv[1][1] is None, -(kv[1][1] or 0.0))):
        calls = r.get("probe_calls", 0 if probed is not None and name in probed else None)
        wall_ns = r.get("probe_incl_wall_ns")
        if own is None:
            energy = dict.fromkeys(("energy_j", "energy_pct", "exclusive_energy_j", "exclusive_pct", "self_ratio", "avg_power_w", "energy_per_call_uj"))
            verdict = "unmeasured"
        else:
            base = attributed[r["primary_basis"]]
            exc_pct, inc_pct, ratio = (own / base * 100 if base > 0 else 0.0), (tot / base * 100 if base > 0 else 0.0), (own / tot if tot > 0 else 0.0)
            energy = {"energy_j": round(tot, 6), "energy_pct": round(inc_pct, 2), "exclusive_energy_j": round(own, 6), "exclusive_pct": round(exc_pct, 2),
                      "self_ratio": round(ratio, 3), "avg_power_w": round(tot / (wall_ns / 1e9), 2) if wall_ns else None,
                      "energy_per_call_uj": round(tot * 1e6 / calls, 2) if calls else None}
            verdict = classify(ratio, inc_pct, exc_pct, calls or 0, tot / calls / median if calls else 0.0)
        out[name] = {
            **energy, "energy_unit": "dyn_j" if dyn else "raw_j", "verdict": verdict, "file": files.get(name, ""), **meta.get(name, {"line": None}),
            "wall_time_s": round(wall_ns / 1e9, 6) if wall_ns else None, "calls": calls, "quality": quality(name) if calls else None,
            "primary_basis": r["primary_basis"], "basis_reason": r["basis_reason"], "basis_disagreement": r["basis_disagreement"],
            **{k: v for k, v in r.items() if k.startswith(("sampled_", "probe_"))},
            "static_self_j": st.get(name, {}).get("static_self_j"), "static_total_j": st.get(name, {}).get("static_total_j"),
            "wait_ns": st.get(name, {}).get("wait_ns")}
    return out


def run_block(sampled: dict, static: Optional[dict], functions: Dict[str, dict], flags: List[str]) -> Dict[str, Any]:
    """The report's `attribution` block: the engine's run record (energy, dynamic and static totals, runtime threads,
    unattributed energy, assumptions), the non-project and static results, the concentration of the project functions'
    primary dynamic (raw without idle) self energy, and the checked identity: methods + runtime threads + unattributed =
    total, for raw energy and for dynamic energy."""
    run, m = sampled["run"], sampled["methods"]
    dyn = run["idle_w"] is not None
    shares = [f["exclusive_energy_j"] for f in functions.values() if f["exclusive_energy_j"] is not None]
    res = {}
    for key, tot, parts in (("raw", run["energy_j"], ("self_raw_j", "raw_j", "unattributed_j")), ("dyn", run["dyn_j"], ("self_dyn_j", "dyn_j", "unattributed_dyn_j"))):
        if tot is not None:
            res[key] = tot - (sum(x[parts[0]] for x in m.values()) + sum(v[parts[1]] for v in run["runtime_threads"].values()) + run[parts[2]])
            if abs(res[key]) > attribution.IDENTITY_RTOL * run["abs_raw_j" if key == "raw" else "abs_dyn_j"] + attribution.IDENTITY_ATOL:
                raise AssertionError(f"attribution identity violated ({key}): residual {res[key]}")
    return {"schema_version": schema_version("attribution"), "run": run, "flags": flags, "non_project": m.get(NON_PROJECT),
            "static": None if static is None else {"schema_version": schema_version("static"), **{k: v for k, v in static.items() if k != "methods"}},
            "concentration": attribution.concentration(shares) if any(x > 0 for x in shares) else None, "identity_residual_j": res,
            "unit": "dyn_j" if dyn else "raw_j"}


def _esc(text: str, table: Dict[str, str]) -> str:
    return "".join(table.get(c, c) for c in text)


def render_callgraph(doc: Dict[str, Any], fmt: str, run: int = -1) -> str:
    """The call graph of one run (index `run`, the last by default) of a `codegreen project` report: json (the run's
    call_graph and library_calls blocks), dot (Graphviz) or mermaid (flowchart). Nodes are the project functions with
    their self and total energy, edges carry their energy and share of the callee's total energy. ValueError for a report
    without a call graph (a failure document, or one written before attribution schema 3) or an unknown format."""
    try:
        att = doc["runs"][run]["attribution"]
        g, lib = att["call_graph"], att["library_calls"]
    except (KeyError, IndexError, TypeError) as e:
        raise ValueError(f"run {run} of the report has no call graph (a failed run, or a report written before attribution schema 3): missing {e}") from e
    if fmt == "json":
        return json.dumps({"call_graph": g, "library_calls": lib}, indent=2)
    unit = "J" if g["unit"] == "raw_j" else "J dyn"
    ids = {n["function"]: f"n{i}" for i, n in enumerate(g["nodes"])}
    nodes = [(ids[n["function"]], n["function"], f"self {n['self_j']:.4g} {unit}, total {n['total_j']:.4g} {unit}") for n in g["nodes"]]
    edges = [(ids[e["caller"]], ids[e["callee"]], f"{e['energy_j']:.4g} {unit}" + ("" if e["share"] is None else f" ({100 * e['share']:.1f}%)")) for e in g["edges"]]
    if fmt == "dot":
        def q(*parts: str) -> str:
            return '"' + "\\n".join(_esc(t, {'"': '\\"', "\\": "\\\\"}) for t in parts) + '"'
        return "\n".join(["digraph callgraph {", "  rankdir=LR;", "  node [shape=box];", *(f"  {i} [label={q(n, t)}];" for i, n, t in nodes),
                          *(f"  {a} -> {b} [label={q(t)}];" for a, b, t in edges), "}"]) + "\n"
    if fmt == "mermaid":
        def q(*parts: str) -> str:
            return '"' + "<br/>".join(_esc(t, {'"': "#quot;", "<": "#lt;", ">": "#gt;"}) for t in parts) + '"'
        return "\n".join(["flowchart LR", *(f"  {i}[{q(n, t)}]" for i, n, t in nodes), *(f"  {a} -->|{q(t)}| {b}" for a, b, t in edges)]) + "\n"
    raise ValueError(f"unknown call graph format {fmt!r}: json, dot or mermaid")


def remap_launch(rec: line_sampling.Recording, res) -> line_sampling.Recording:
    """The recording as the host sees the run: pids of a container's namespace replaced by the host's (launcher pid_map) so
    every process has one key, and container paths of mounted directories in frames replaced by their host paths
    (launcher path_map, {path in the workload: host path}; the working directory is mounted at the same path)."""
    key = lambda k: (res.pid_map.get(k[0], k[0]), k[1])
    paths = [(re.compile(re.escape(c.rstrip("/")) + r"(?=/)"), h.rstrip("/")) for c, h in res.path_map.items()]

    def frame(f):
        for pat, host in paths:
            f = pat.sub(lambda _: host, f) if isinstance(f, str) else f
        return f
    return line_sampling.Recording([(t, key(k), name, tuple(map(frame, frames)), *rest) for t, k, name, frames, *rest in rec.samples], frozenset(map(key, rec.roots)))


def sampled_series(task: dict, domains: List[str]) -> list:
    """The cumulative energy [(t_ns, joules)] of `domains` from a session task's time series."""
    ts = task["timeseries"] or []
    if len(ts) < 2:
        raise RuntimeError(f"the sampled run recorded {len(ts)} energy reading(s): the workload is shorter than the sampler interval, or the library has no time series (ABI >= 3)")
    return [(r["t_ns"], sum(r["domain_j"][d] for d in domains)) for r in ts]


def run_sampled(language: str, cmd: str, *, cwd: str, env: Dict[str, str], out_dir: Path, cores: str = "", sensors=None, launcher: str = "local",
                timeout: Optional[float] = None, log_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Run `cmd` under the language's timed sampler with one NEMB series recorded by this process, then (when the language
    has a wall pass and it needs its own run) once more for the wall samples. Returns the series, both recordings, the
    run's domains, sampler block, sensor policy and launch facts; a failing workload or sampler raises RuntimeError. The
    series is the cumulative energy of the headline CPU domains (cpu_domains): a GPU domain's energy is not split by CPU
    samples (gpu_domains lists the headline ones for the GPU attribution).
    The wall run's sample times are moved onto the first run's clock by the difference of the two launch times."""
    s = line_sampling.settings(language)
    features = {f: True for f in s["sample_features"]}
    cap = line_sampling.capabilities(language, features)
    if not cap["available"]:
        raise SamplerUnavailable(f"no {language} sampler: {cap['reason']}")
    out_dir.mkdir(parents=True, exist_ok=True)
    argv = shell_argv(cmd)
    outputs = {p: out_dir / (f"{p}.raw" if s.get("output") == "file" else p) for p in ("cpu", s["wall_pass"] or "cpu")}

    def sampled_launch(pass_name: str, **kw):
        # the GPU trace must come from the run the energy series covers: a later wall run writes its own file
        pe = env if pass_name == "cpu" else {**env, gpu_cfg["trace_env"]: str(out_dir / f"gpu_trace_{pass_name}.json")}
        c, e = line_sampling.command(language, argv, outputs[pass_name if pass_name != "cpu" else "cpu"], None, features, pass_name, pe)
        wrap = c.index("--") + 1 if "--" in c and c[0] != argv[0] else 0
        t0 = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        res = launch(c, cwd=cwd, env=e, timeout=timeout, cores=cores, log_dir=log_dir, tag=f"sampled_{pass_name}", launcher=launcher, unpinned_argc=wrap, **kw)
        code = line_sampling.adapter(language).exit_code(outputs[pass_name], res.returncode)
        if res.timed_out or code != 0:
            raise RuntimeError(f"sampled {pass_name} run of {cmd!r} {'timed out' if res.timed_out else f'exited {code}'}\n{res.tail()}")
        return res, t0, code

    gpu_cfg = load_config()["attribution"]["gpu"]
    trace_file = out_dir / "gpu_trace.json"
    env = {**env, gpu_cfg["trace_env"]: str(trace_file)}
    backend = _NEMBBackend()
    watch = GpuWatch(backend._load())
    session = Session("sampled", save_to_file=False, record_time_series=True, sample_interval_ms=coordinator_interval_ms()).start()
    if cores:
        confine_parent(cores)
    try:
        with session.task("sampled"):
            res, t0, code = sampled_launch("cpu", poll_s=watch.poll_s, on_poll=watch)
        with warnings.catch_warnings():  # the session total is not reported: the headline energy comes from the sensors policy and the per-domain series
            warnings.simplefilter("ignore", RuntimeWarning)
            report = session.stop()
    except BaseException:
        with contextlib.suppress(Exception):
            session.stop()
        raise
    task = report["tasks"][0]
    policy = sensors_policy(sensors, watch, gpu_domains(task["domains"]))
    topo = _domain_topology(task["domains"])
    headline = [d for d in headline_domains(task["domains"], policy) if topo[d]["top_level"]]
    cpu_domains = [d for d in headline if topo[d]["kind"] != "gpu"]
    offset = monotonic_minus_realtime_ns()
    cpu = line_sampling.timed(language, outputs["cpu"], "cpu", offset)
    wall = None
    if s["wall_pass"]:
        if s["wall_run"]:
            wres, wt0, _ = sampled_launch(s["wall_pass"])
            offset = monotonic_minus_realtime_ns()
            rec, shift = line_sampling.timed(language, outputs[s["wall_pass"]], s["wall_pass"], offset), t0 - wt0
            wall = line_sampling.Recording([(None if x[0] is None else x[0] + shift, *x[1:]) for x in rec.samples], rec.roots)
            wall = remap_launch(wall, wres)
        else:
            wall = remap_launch(line_sampling.timed(language, outputs["cpu"], s["wall_pass"], offset), res)
    cpu = remap_launch(cpu, res)
    return {"series": sampled_series(task, cpu_domains), "cpu_domains": cpu_domains, "gpu_series": {d: sampled_series(task, [d]) for d in headline if topo[d]["kind"] == "gpu"},
            "gpu_trace": json.loads(trace_file.read_text()) if trace_file.exists() else None, "gpu_domains": [d for d in headline if topo[d]["kind"] == "gpu"], "cpu": cpu, "wall": wall, "domains": task["domains"], "headline": headline, "policy": policy,
            "sampler": report["sampler"], "wall_s": task["duration_s"], "launch": res, "returncode": code, "meta": report["meta"], "outputs": {k: str(v) for k, v in outputs.items()},
            "launch_warnings": res.warnings}


def jmh_json(path: Path) -> float:
    """Work per operation of a JMH `-rf json` file, comparable between runs: the median primary score as its reciprocal for
    throughput results (ops per unit time), as itself for time results. Mixed modes raise."""
    rows = json.loads(path.read_text())
    modes = {r["mode"] for r in rows}
    if len(modes) != 1:
        raise ValueError(f"{path}: JMH results of several modes {sorted(modes)}")
    score = statistics.median(r["primaryMetric"]["score"] for r in rows)
    return 1 / score if modes == {"thrpt"} else score


REPORT_PARSERS = {"jmh_json": jmh_json}


def complete_probes(probe: Optional[dict]) -> dict:
    """The probe aggregates a runtime's own sums produced: a legacy per-name replay has no child calls and no exclusive wall
    time, so `probe_basis_inputs`, `probe_corrected`, `probe_quality` and `predicted_overhead` (which need both) skip it."""
    return {n: a for n, a in (probe or {}).items() if a["child_calls"] is not None and a["excl_wall_ns"] is not None}


def overhead_block(base: dict, probed: dict, probe: dict, wall_cost: Optional[tuple], cpu_cost: Optional[tuple], cfg: dict, pinned: bool, tol: float) -> Dict[str, Any]:
    """Measured vs predicted probe overhead as fractions of the uninstrumented work. The probe pass runs CodeGreen's own
    sampler threads inside the workload's processes and the plain run has none, so the measured overhead compares like with
    like. Measured: the harness score when the run command matches a project.overhead.harnesses entry (their result files)
    and the workload was pinned (--cores: the sampler runs outside its CPUs, else it competes with the score), else the
    workload CPU time (launcher rusage) of the probe pass less `own_cpu_ns` (`own_cpu`: the CPU time of each process's
    in-process sampler threads, `codegreen_cpu_ns`, plus its startup calibration, `calibration_cpu_ns`), over the plain run's.
    Only processes that load a CodeGreen sampler or probe count: a process without probes has no sampler CPU to leave out,
    and one that loads them but reports no CPU time of its own makes the overhead OVERHEAD_UNMEASURED. Predicted:
    `attribution.predicted_overhead` from the probe aggregates and the runtimes' calibrated per-call cost (c_self, c_child): on
    the CPU clock over the uninstrumented CPU time when both exist, else on the wall clock over the uninstrumented wall time.
    Flags: OVERHEAD_HIGH (predicted > max_overhead_pct), OVERHEAD_MISPREDICTED (|ln((1 + measured) / (1 + predicted))| > tol,
    validate.overhead_log_tol, the rule of validate's overhead criterion),
    OVERHEAD_UNMEASURED (either is unavailable, with the reason). `overhead_runs` combines several such blocks."""
    flags: Dict[str, str] = {}
    if pinned and base.get("score") is not None and probed.get("score") is not None:
        measured, metric = probed["score"] / base["score"] - 1, "harness_score"
    elif base["cpu_ns"] and probed["cpu_ns"] and probed.get("own_cpu_ns") is not None:
        measured, metric = (probed["cpu_ns"] - probed["own_cpu_ns"]) / base["cpu_ns"] - 1, "cpu_time_excl_sampler"
    else:
        measured, metric = None, None
        flags["OVERHEAD_UNMEASURED"] = ("no pinned harness score, and the launcher or the probe runtime reports no workload CPU time or no CPU time of its own sampler threads and calibration, "
                                        "or a process that loaded the probe runtime emitted no record (they would count as probe overhead)")
    clock, cost, workload = ("cpu", cpu_cost, base["cpu_ns"]) if cpu_cost and base["cpu_ns"] else ("wall", wall_cost, base["wall_s"] * 1e9)
    predicted = attribution.predicted_overhead(probe, cost, workload) if cost else None
    pf = predicted["predicted_frac"] if predicted else None
    if pf is None:
        flags.setdefault("OVERHEAD_UNMEASURED", "the runtime published no probe calibration (CG_CP_META calibration, NEMB probe.calibration): the overhead is not predicted")
    else:
        flags.update(overhead_flags(measured, pf, cfg, tol))
    return {"measured_fraction": measured, "predicted_fraction": pf, "metric": metric, "predicted_clock": clock, "probe_pairs": predicted and predicted["probe_pairs"], "flags": flags}


def overhead_flags(measured: Optional[float], pf: float, cfg: dict, tol: float) -> Dict[str, str]:
    flags: Dict[str, str] = {}
    if pf * 100 > cfg["max_overhead_pct"]:
        flags["OVERHEAD_HIGH"] = f"predicted probe overhead {pf * 100:.1f}% exceeds {cfg['max_overhead_pct']}%: select fewer functions (--select sampled, --functions)"
    if measured is not None and abs(ratio := math.log((1 + measured) / (1 + pf))) > tol:
        flags["OVERHEAD_MISPREDICTED"] = f"measured {measured * 100:.1f}% vs predicted {pf * 100:.1f}%: log ratio {ratio:.3f} beyond {tol}"
    return flags


def overhead_runs(blocks: List[Dict[str, Any]], cfg: dict, level: float, tol: float) -> Dict[str, Any]:
    """The overhead of interleaved plain/probed pairs (one `overhead_block` each): the medians of the measured and the predicted
    fraction over the pairs that have both, the log ratio ln((1 + measured) / (1 + predicted)) of the medians and its bootstrap
    percentile interval at `level` (cfg.bootstrap resamples of the pairs, cfg.seed). OVERHEAD_UNINFORMATIVE when the interval's
    half-width exceeds `tol` (validate.overhead_log_tol): the pairs are too noisy to tell the overhead from its prediction. No
    usable pair: the last block, with its OVERHEAD_UNMEASURED."""
    usable = [b for b in blocks if b["measured_fraction"] is not None and b["predicted_fraction"] is not None]
    if not usable:
        return {**blocks[-1], "runs": 0}
    def med(rows: List[dict], k: str) -> float:
        return statistics.median(b[k] for b in rows)

    def ratio(rows: List[dict]) -> float:
        return math.log((1 + med(rows, "measured_fraction")) / (1 + med(rows, "predicted_fraction")))
    rng = random.Random(cfg["seed"])
    boot = sorted(ratio(rng.choices(usable, k=len(usable))) for _ in range(cfg["bootstrap"]))
    lo, hi = (boot[round(q * (len(boot) - 1))] for q in ((1 - level) / 2, (1 + level) / 2))
    m, pf = med(usable, "measured_fraction"), med(usable, "predicted_fraction")
    flags = overhead_flags(m, pf, cfg, tol)
    if (hi - lo) / 2 > tol:
        flags["OVERHEAD_UNINFORMATIVE"] = f"the bootstrap interval of ln((1 + measured) / (1 + predicted)) over {len(usable)} pairs is [{lo:.3f}, {hi:.3f}], half-width above {tol}: the overhead is not measured precisely enough to judge"
    return {**usable[-1], "measured_fraction": m, "predicted_fraction": pf, "runs": len(usable), "log_ratio": ratio(usable), "log_ratio_ci": [lo, hi], "flags": flags}


def pair_overhead(plain: dict, p: dict, cfg: dict, pinned: bool, tol: float) -> Dict[str, Any]:
    probe = attribution.probe_energy(probe_records(p["func_data"], p["v2"]), p["idle_w"], run_energy_j=p["total_energy_j"], run_duration_ns=p["wall_s"] * 1e9)
    wall_cost, cpu_cost = (attribution.probe_cost_ns(p["calibrations"], c) for c in ("wall", "cpu"))
    return overhead_block(plain, p, complete_probes(probe), wall_cost, cpu_cost, cfg, pinned, tol)


def own_cpu_ns(meta_recs: List[dict], blocks: List[dict], loaded: Set[int]) -> Optional[int]:
    """CPU time (ns) the probe pass's own machinery used inside the workload's processes: per process the sampler thread's
    `codegreen_cpu_ns` plus the startup calibration's `calibration_cpu_ns` (a CG_CP_META record, or an NEMB result block's
    sampler and probe blocks). None when no process reports, any process lacks either figure, or fewer processes report
    than `loaded`, the pids that show they loaded the probe runtime (a cap progress file or a probe record): such a process
    spent CPU on CodeGreen that cannot be left out."""
    parts = [(m.get("codegreen_cpu_ns"), m.get("calibration_cpu_ns")) for m in meta_recs] + [
        ((b.get("sampler") or {}).get("codegreen_cpu_ns"), (b.get("probe") or {}).get("calibration_cpu_ns")) for b in blocks]
    return None if len(parts) < max(len(loaded), 1) or any(x is None for part in parts for x in part) else sum(sum(part) for part in parts)


def harness_for(cmd: str, harnesses: dict) -> Optional[str]:
    return next((n for n, h in harnesses.items() if re.search(h["detect"], cmd)), None)


def harnessed(cmd: str, plain: Optional[dict], harnesses: dict, file: Path) -> str:
    """`cmd` with its harness's result-file arguments appended (the harness `plain` found), else unchanged."""
    return f"{cmd} {harnesses[plain['harness']]['append'].format(file=file)}" if plain and plain["harness"] else cmd


def harness_score(plain: Optional[dict], harnesses: dict, file: Path) -> Optional[float]:
    return REPORT_PARSERS[harnesses[plain["harness"]]["parser"]](file) if plain and plain["harness"] else None


def plain_run(cmd: str, cwd: Path, env: dict, pin: str, logs: Optional[Path], harnesses: dict, out_dir: Path) -> dict:
    """One uninstrumented, unsampled run (the work baseline of --overhead-check): its CPU time and wall time and, when the
    command matches a harness, its score."""
    name = harness_for(cmd, harnesses)
    file = out_dir / "harness_plain.json"
    res = launch(harnessed(cmd, {"harness": name}, harnesses, file), shell=True, cwd=str(cwd), env=env, timeout=timeout_s("project", "run_timeout_s"), cores=pin, log_dir=logs, tag="plain")
    if res.timed_out or res.returncode:
        raise RuntimeError(f"plain run of {cmd!r} {'timed out' if res.timed_out else f'exited {res.returncode}'}\n{res.tail()}")
    return {"cpu_ns": res.cpu_ns, "wall_s": res.wall_s, "harness": name, "score": harness_score({"harness": name}, harnesses, file)}


def extra_sources(s: dict, index: FunctionIndex, idle: Optional[dict]) -> Dict[str, dict]:
    """The report's one hook for attribution beyond CPU samples: {gpu domain: gpu_domain_attribution result}. The sampled
    pass exports attribution.gpu.trace_env (a file path); a framework profiler trace the workload writes there (with its
    clock bracket, see codegreen.analysis.gpu_attribution) is attributed per GPU domain from that domain's own energy series
    and idle power, its launching frames mapped to project functions. Empty without a trace, a GPU headline domain or the
    domain's idle power; --sync-device (probe pass) stays the fallback. The wall pass's root-thread samples (`attribute`)
    split each domain's static energy per function; without a wall pass it stays run level."""
    if s["gpu_trace"] is None or not idle:
        return {}
    import codegreen.analysis.gpu_attribution  # noqa: F401  (registers the gpu_kernels source)
    source = attribution.ATTRIBUTION_SOURCES.get("gpu_kernels")
    return {d: source.attribute(series, s["gpu_trace"], idle[d]["mean_w"], frame_key=lambda f: index.resolve(f[1], f[0], f[2]),
                                      root_samples=s["att"]["root_wall"], framework=load_config()["attribution"]["gpu"]["framework"])
            for d, series in s["gpu_series"].items() if d in idle}


def run_report(run_idx: int, s: dict, p: Optional[dict], plains: Optional[List[dict]], pruns: Optional[List[dict]], *, basis: str, index: FunctionIndex, rec_file: dict, func_meta: dict,
               analysed: set, min_attribution_pct: float, classify: Callable, vcfg: dict, iso_warn: dict, pcfg: dict, launcher: str, sync_device: str, pinned: bool,
               probed: Optional[set] = None) -> Dict[str, Any]:
    """One run's report record from its sampled pass `s` (run_sampled plus attribute and idle) and probe pass `p` (None
    without one): per-function records (functions_report), the attribution block (run_block, with the call graph and
    library calls of the sampled pass, attribution.call_graph, and the GPU domains' results under `gpu`), validity (the sampled run's, the probe run's tagged `probe pass`, sensor, idle, isolation and
    SOURCE_NOT_EXERCISED notes) and the overhead check."""
    att = s["att"]
    res = att["sampled"]
    dyn = res["run"]["idle_w"] is not None
    validity = with_headline(measurement_validity(None, s["sampler"], {"returncode": s["returncode"], "failure": ""}, vcfg), None, s["sampler"], vcfg, headline_set(s["sampler"], s["policy"]))
    sensor_warnings(validity, s["policy"], s["launch_warnings"])
    validity["warnings"].update({**iso_warn, **s["idle_warn"], **att["warnings"]})
    probe, wall_cost, cpu_cost = None, None, None
    if p:
        probe = attribution.probe_energy(probe_records(p["func_data"], p["v2"]), p["idle_w"], run_energy_j=p["total_energy_j"], run_duration_ns=p["wall_s"] * 1e9)
        wall_cost, cpu_cost = (attribution.probe_cost_ns(p["calibrations"], c) for c in ("wall", "cpu"))
        validity["warnings"].update({"CAP_CHECK_UNAVAILABLE": "the probe runtime wrote no cap progress file: the checkpoint-cap projection did not run"} if p["cap_check"] == "unavailable" else {})
        validity = _merge_validity(validity, {"detail": {k: f"probe pass: {v}" for k, v in p["validity"]["detail"].items()},
                                              "warnings": {k: f"probe pass: {v}" for k, v in {**p["validity"]["warnings"], **p["idle_warn"]}.items()}})
    update_ns = attribution.probe_resolution_ns(resolution_ns(s["sampler"]), p["cpu_resolutions"] if p else [])
    functions = functions_report(res, probe, att["static"], default_basis=basis, update_ns=update_ns, probe_cost=wall_cost, meta=func_meta, files=rec_file, classify=classify, probed=probed if p else None,
                                 quality=lambda n: function_quality(p["func_data"][n], p["res_ns"], vcfg) if p and p["res_ns"] and n in p["func_data"] else None)
    full = complete_probes(probe)
    if full:
        inputs = attribution.probe_basis_inputs(full, update_ns, wall_cost, load_config()["attribution"]["basis_rule"])
        for n, agg in full.items():
            if n in functions:
                functions[n].update(probe_corrected=attribution.probe_corrected(agg, wall_cost, cpu_cost),
                                    probe_quality=attribution.probe_quality(agg, wall_cost, load_config()["attribution"]["basis_rule"], max((r for r in p["cpu_resolutions"] if r), default=None)),
                                    probe_inputs=inputs[n])
    gpu = extra_sources(s, index, s["idle"])
    for d, g in gpu.items():
        for n, m in g["methods"].items():
            if n in functions:
                functions[n].setdefault("gpu", {})[d] = m
    block = run_block(res, att["static"], functions, att["flags"])
    calls = load_config()["attribution"]["calls"]
    block.update(attribution.call_graph(res, min_samples=calls["min_samples"], limits=calls["limits"]))
    block["gpu"] = {d: {"schema_version": schema_version("gpu_attribution"), **g} for d, g in gpu.items()}
    attributed = sum(f["exclusive_energy_j"] for f in functions.values() if f["exclusive_energy_j"] is not None)
    share = {"sampled": "sampled_self_share", "probe": "probe_excl_share_dyn" if dyn else "probe_excl_share_raw"}
    pct = round(100 * sum(f[share[f["primary_basis"]]] or 0.0 for f in functions.values() if f["primary_basis"]), 1)
    exercised = {f["file"] for f in functions.values() if f.get("sampled_total_samples") or f["calls"]}
    if not exercised:
        validity = _merge_validity(validity, _validity({"SOURCE_NOT_EXERCISED": "no function of the instrumented copy appears in any sampled stack or probe record: the workload ran code outside it (an installed or editable copy of the original?)"}, {}))
    elif not any(f["primary_basis"] for f in functions.values()):
        validity = _merge_validity(validity, _validity({"NO_ENERGY_BASIS": "the probe pass called project functions but no function has an energy basis: the sampled run never sampled the project (did its workload or a forked process fail?)"}))
    elif analysed - exercised:
        validity["warnings"]["SOURCE_NOT_EXERCISED"] = f"{len(analysed - exercised)} analysed file(s) appear in no sampled stack and have no probe call, e.g. {sorted(analysed - exercised)[:3]}"
    overhead = None
    if plains and p:
        tol = load_config()["validate"]["overhead_log_tol"]
        overhead = overhead_runs([pair_overhead(a, b, pcfg["overhead"], pinned, tol) for a, b in zip(plains, pruns)], pcfg["overhead"], load_config()["attribution"]["ci_level"], tol)
        validity["warnings"].update(overhead["flags"])
    total = sum(s["domains"][d] for d in s["headline"])
    return {"run_idx": run_idx, "total_energy_j": round(total, 4), "window_energy_j": round(attributed, 4), "wall_time_s": round(s["wall_s"], 3),
            "avg_power_w": round(total / s["wall_s"], 2) if s["wall_s"] > 0 else 0, "attributed_energy_j": round(attributed, 4), "exclusive_energy_j": round(attributed, 4),
            "energy_unit": "dyn_j" if dyn else "raw_j", "attribution_pct": pct,
            "attribution_warning": None if pct >= min_attribution_pct else {
                "code": "LOW_ATTRIBUTION", "attribution_pct": pct, "floor_pct": min_attribution_pct, "sync_device": sync_device,
                "message": f"project functions cover {pct}% of run energy (floor {min_attribution_pct}%); per-function shares are relative to the attributed energy only"},
            "sensors": s["policy"], "domains_split": s["split"], "functions": functions, "attribution": block, "overhead": overhead,
            "total_checkpoints": sum(d["calls"] * 2 for d in p["func_data"].values()) if p else 0, "sampler": s["sampler"], "validity": validity, "resolution_ns": resolution_ns(s["sampler"]),
            "launcher": {"name": launcher, "path_map": s["launch"].path_map, "pid_map": s["launch"].pid_map}, "probe_run": None if p is None else {k: p[k] for k in ("total_energy_j", "wall_s", "processes", "returncode", "cpu_ns", "own_cpu_ns", "score", "cap_check")},
            "overlapping_threads": None}
