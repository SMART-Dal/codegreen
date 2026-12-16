"""Line-level stack sampling behind registered language adapters.

A language is added by registering a LineAdapter (the `lines` component of its codegreen.analysis.languages adapter):
code for how to run and read its sampler, while its frame, library and irreducible patterns, sampler flags, passes and
features are data in config.json languages.<language>.line_sampler. Nothing in this module branches on a language. Every
result is a codegreen.analysis.metrics.MetricRecord, the schema every CodeGreen metric provider shares: key is
"file:function:line" (parts present), the structured location is in detail (file, function, line).

Samples are taken on a profiled run only, never on a measured one. Shares are time-proportional (a line's share
of the run's CPU samples), not energy.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from codegreen.analysis import languages
from codegreen.analysis.metrics import MetricRecord
from codegreen.analysis.sampling import (async_profiler_lib, java_agent_command, java_agent_option, jfr_samples, jfr_to_collapsed,
                                         parse_perf_samples, perf_record_argv, perf_script, perf_script_to_collapsed)
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config

PROVIDER = "line_sampler"


def metric(name: str, unit: str, scope: str, value: Optional[float], *, key: Optional[dict] = None, share: Optional[float] = None,
           lift: Optional[float] = None, available: bool = True, reason: str = "", detail: Optional[dict] = None) -> MetricRecord:
    """A MetricRecord whose location (file, function, line) is in detail and joined into key."""
    loc = key or {}
    return MetricRecord(name, unit, scope, ":".join(str(loc[k]) for k in ("file", "function", "line") if loc.get(k) is not None),
                        value, PROVIDER, share=share, lift=lift, detail={**loc, **(detail or {})}, available=available, reason=reason)


def unavailable(name: str, unit: str, scope: str, reason: str) -> MetricRecord:
    return metric(name, unit, scope, None, available=False, reason=reason)


def settings(language: str, options: Optional[dict] = None) -> dict:
    """config.json languages.<language>.line_sampler, overridden by the caller's options (e.g. binary)."""
    return {**load_config()["languages"][language]["line_sampler"], **(options or {})}


@dataclass(frozen=True)
class Recording:
    """Timed stack samples of one sampled run: samples are (t_ns on CLOCK_MONOTONIC or None when the sampler keeps no
    time, (pid, tid), thread name, raw frames outermost first, period_ns); roots the (pid, tid) of each process's entry
    thread."""
    samples: list
    roots: frozenset


@dataclass(frozen=True)
class LineAdapter:
    """One language's line sampler. record builds the (argv, env) of a profiled run writing to `out` (a file or a
    directory, as the sampler writes); read returns the collapsed stack files ('frame;frame;... count', outermost first)
    of that output; inspect reports the sampler's capability. Each receives the language's settings (with the caller's
    options). alloc builds (argv, env) of an allocation-tracing run, None when the language has none."""
    language: str
    record: Callable[[list[str], Path, int, list[str], dict, dict], tuple[list[str], dict]]   # (argv, out, rate_hz, flags, settings, env)
    read: Callable[[Path, dict], list[Path]]
    inspect: Callable[[dict], dict]          # settings -> {"available", "version", "flags": {feature or pass: bool}, "reason"}
    alloc: Optional[Callable[[list[str], Path, dict], tuple[list[str], dict]]] = None
    recording: Optional[Callable[[Path, dict, dict], Recording]] = None   # (out, settings, {pass, offset_ns, period_ns}) -> timed samples
    exit_code: Callable[[Path, int], int] = lambda out, rc: rc            # the workload's exit status from the sampler's output and exit

    def probe(self, options: Optional[dict] = None) -> dict:
        return self.inspect(settings(self.language, options))


def register(adapter: LineAdapter) -> LineAdapter:
    languages.add(adapter.language, lines=adapter)
    return adapter


def adapter(language: str) -> LineAdapter:
    try:
        return languages.component(language, "lines")
    except KeyError as e:
        raise ValueError(str(e)) from e


def command(language: str, argv: list[str], out: Path, rate_hz: Optional[int], options: dict, pass_name: str = "cpu",
            env: Optional[dict] = None) -> tuple[list[str], dict]:
    """(argv, env) of one profiled run: the always-on flags, the in-run features switched on in options and the flags
    of pass_name ('cpu' = none); rate_hz None takes the configured rate."""
    a, s = adapter(language), settings(language, options)
    if pass_name != "cpu" and pass_name not in s["pass_flags"]:
        raise ValueError(f"{language} sampler has no pass {pass_name!r}; known: {sorted(s['pass_flags'])}")
    flags = [*s["flags"], *(f for name, fl in s["feature_flags"].items() if s.get(name) for f in fl), *s["pass_flags"].get(pass_name, [])]
    return a.record(list(argv), Path(out), int(rate_hz or s["rate_hz"]), flags, {**s, "pass": pass_name}, dict(os.environ if env is None else env))


def timed(language: str, out: Path, pass_name: str, offset_ns: int, rate_hz: Optional[int] = None, options: Optional[dict] = None) -> Recording:
    """The timed samples of a sampled run's output for one pass (cpu: on-CPU samples, or the language's wall pass)."""
    a, s = adapter(language), settings(language, options)
    if a.recording is None:
        raise ValueError(f"{language} sampler records no timed samples")
    return a.recording(Path(out), s, {"pass": pass_name, "offset_ns": offset_ns, "period_ns": 1e9 / int(rate_hz or s["rate_hz"])})


def read(language: str, out: Path, options: Optional[dict] = None) -> list[Path]:
    """The collapsed stack files of a profiled run's output."""
    return adapter(language).read(Path(out), settings(language, options))


def capabilities(language: str, options: dict) -> dict:
    """The adapter's probe plus one unavailability record per requested feature or pass the sampler lacks."""
    s = settings(language, options)
    cap = adapter(language).probe(options)
    wanted = [n for n in s["feature_flags"] if options.get(n)] + [p for p in options.get("passes", []) if p != "cpu"]
    flags = {**s["feature_flags"], **s["pass_flags"]}
    cap["unavailable"] = {n: ("sampler not available: " + cap["reason"]) if not cap["available"] else f"sampler lacks {' '.join(flags.get(n, [n]))}"
                          for n in wanted if not cap["available"] or not cap["flags"].get(n)}
    return cap


def frame_parser(language: str) -> Callable[[str], Optional[tuple[str, str, Optional[int]]]]:
    """Collapsed frame -> (file, function, line) by the language's frame_re (groups file, func, optional line; line 0
    is None), file rewritten by file_replace; None for a frame frame_re does not match (native)."""
    s = settings(language)
    fr, rewrite = re.compile(s["frame_re"]), s.get("file_replace", {})

    def parse_frame(raw: str):
        m = fr.fullmatch(raw)
        if not m:
            return None
        path = m["file"]
        for a, b in rewrite.items():
            path = path.replace(a, b)
        return path, m["func"], int(m["line"] or 0) or None
    return parse_frame


Frame = tuple[str, str, str, Optional[int]]   # (kind project|library|native, file, function, line)


def parse(language: str, text: str, project_root: str) -> list[tuple[list[Frame], int]]:
    """Collapsed stacks ('frame;frame;... count', outermost first) as classified frames."""
    frame, lib = frame_parser(language), re.compile(settings(language)["library_re"])
    root = str(Path(project_root).resolve())
    out = []
    for row in text.splitlines():
        stack, _, count = row.rpartition(" ")
        if not stack:
            continue
        frames: list[Frame] = []
        for raw in stack.split(";"):
            f = frame(raw)
            if f is None:
                frames.append(("native", "", raw, None))
                continue
            inside = str(Path(root, f[0]).resolve()).startswith(root + "/")
            frames.append(("library" if lib.search(f[0]) or not inside else "project", *f))
        out.append((frames, int(count)))
    return out


def line_profile(language: str, paths: list[Path], project_root: str) -> dict:
    """Per-line and per-function CPU samples of the project's frames over every recording, as common-schema records:
    {"samples": N, "lines": [...], "functions": [...], "run": [...], "call_sites": [...]}.
    A line or function record's value is its self samples (leaf frame), detail.total_samples its inclusive samples
    (once per stack). Run records split the samples by leaf kind (project, library, native) and give the irreducible
    share (leaf frame matching the language's irreducible_re; unavailable when it declares none). A call site is a
    project frame whose direct callee is a frame of another function, its samples all those beneath the call."""
    if not paths:
        raise ValueError("no line-sampler recording: the sampler wrote nothing")
    pattern = settings(language).get("irreducible_re")
    irr = re.compile(pattern) if pattern else None
    own, total, fself, ftotal, sites, kinds = Counter(), Counter(), Counter(), Counter(), Counter(), Counter()
    irreducible = samples = 0
    for p in paths:
        for frames, n in parse(language, Path(p).read_text(), project_root):
            samples += n
            leaf = frames[-1]
            kinds[leaf[0]] += n
            irreducible += n * bool(irr and leaf[0] != "project" and irr.search(f"{leaf[2]} {leaf[1]}"))
            proj = [f for f in frames if f[0] == "project"]
            if leaf[0] == "project":
                own[leaf[1:]] += n
                fself[leaf[1:3]] += n
            for k in {f[1:] for f in proj}:
                total[k] += n
            for k in {f[1:3] for f in proj}:
                ftotal[k] += n
            for k in {(a[1], a[2], a[3], b[1], b[2]) for a, b in zip(frames, frames[1:]) if a[0] == "project" and a[1:3] != b[1:3]}:
                sites[k] += n
    if samples == 0:
        raise ValueError(f"no samples in {[str(p) for p in paths]}")

    def pct(n: int) -> float:
        return round(100.0 * n / samples, 3)
    return {"samples": samples,
            "lines": [metric("cpu_samples", "samples", "line", own[k], key={"file": k[0], "function": k[1], "line": k[2]}, share=pct(own[k]),
                             detail={"total_samples": total[k]}) for k in sorted(total, key=lambda k: (-own[k], -total[k], k[0], k[1], k[2] or 0))],
            "functions": [metric("cpu_samples", "samples", "function", fself[k], key={"file": k[0], "function": k[1]}, share=pct(fself[k]),
                                 detail={"total_samples": ftotal[k]}) for k in sorted(ftotal, key=lambda k: (-fself[k], k))],
            "run": [*(metric(f"{kind}_leaf_samples", "samples", "run", kinds[kind], share=pct(kinds[kind])) for kind in ("project", "library", "native")),
                    metric("irreducible_leaf_samples", "samples", "run", irreducible, share=pct(irreducible)) if irr else
                    unavailable("irreducible_leaf_samples", "samples", "run", f"no irreducible_re declared for {language}")],
            "call_sites": [{"file": k[0], "function": k[1], "line": k[2], "callee_file": k[3], "callee_function": k[4], "samples": n}
                           for k, n in sorted(sites.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1], kv[0][2] or 0))]}


def pass_ratio(language: str, num: list[Path], num_s: float, den: list[Path], den_s: float, project_root: str, name: str) -> list[MetricRecord]:
    """Per function, the rate of its inclusive samples in a numerator pass over the rate in a denominator pass, each per
    second of that pass's run (two separate profiled runs; e.g. on-CPU over on-stack-including-idle = on-CPU fraction).
    The value is the raw ratio: sampling noise between the runs can put it above 1, which detail.above_one flags (a
    consumer bounding a fraction clips it itself). A function absent from the denominator pass has no record."""
    if num_s <= 0 or den_s <= 0:
        raise ValueError(f"pass durations must be positive, got {num_s}, {den_s}")
    a = {(r.detail["file"], r.detail["function"]): r.detail["total_samples"] for r in line_profile(language, num, project_root)["functions"]}
    b = {(r.detail["file"], r.detail["function"]): r.detail["total_samples"] for r in line_profile(language, den, project_root)["functions"]}
    out = []
    for k, n in sorted(b.items()):
        if n:
            ratio = (a.get(k, 0) / num_s) / (n / den_s)
            out.append(metric(name, "ratio", "function", round(ratio, 4), key={"file": k[0], "function": k[1]},
                              detail={"numerator_samples": a.get(k, 0), "denominator_samples": n, "above_one": ratio > 1.0}))
    return out


def read_alloc(path: Path) -> list[MetricRecord]:
    """Line records of an allocation-tracing run's JSON ({"top": [{file, line, size_b, count}], "total_b"}): value = the line's
    peak live bytes over the run's snapshots, share = its part of the sum of per-line peaks."""
    data = json.loads(Path(path).read_text())
    total = data["total_b"]
    return [metric("alloc_bytes", "bytes", "line", t["size_b"], key={"file": t["file"], "line": t["line"]},
                   share=round(100.0 * t["size_b"] / total, 3) if total else None, detail={"blocks": t["count"]}) for t in data["top"]]


# Python: py-spy (record --format raw: 'func (file:line);... count'). Allocation hot spots come from a tracemalloc run
# (codegreen.analysis.pyalloc) of the same command.
# py-spy's own exit status says nothing about its child (0 whatever the child does, and sometimes 1, "No child process",
# after a complete recording), so a workload that is a plain Python invocation runs in-process through this driver, which
# writes its exit status to a file (-1 until it ends, so a workload killed before the end is a failure).
PY_EXIT_DRIVER = """import os, runpy, sys
rc, mode, target, args = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
sys.argv = [target, *args]
code = 1
try:
    if mode == "-m":
        runpy.run_module(target, run_name="__main__", alter_sys=True)
    else:
        sys.path.insert(0, os.path.dirname(os.path.abspath(target)))
        runpy.run_path(target, run_name="__main__")
    code = 0
except SystemExit as e:
    code = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
finally:
    open(rc, "w").write(str(code))
sys.exit(code)
"""


def rc_file(out: Path) -> Path:
    return Path(out).with_suffix(".rc")


def _drive(argv: list[str], out: Path, s: dict) -> list[str]:
    """argv with a `python script args` or `python -m module args` workload wrapped in PY_EXIT_DRIVER; any other command
    unchanged (its exit status is then py-spy's)."""
    py = re.compile(s["interpreter_re"])
    i = next((i for i, w in enumerate(argv) if py.fullmatch(Path(w).name)), None)
    rest = argv[i + 1:] if i is not None else []
    if not rest or not (rest[0] == "-m" and len(rest) > 1 or not rest[0].startswith("-")):
        return argv
    mode, target, args = ("-m", rest[1], rest[2:]) if rest[0] == "-m" else ("-", rest[0], rest[1:])
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    rc_file(out).write_text("-1")
    driver = Path(out).with_suffix(".driver.py")   # a file, not -c: the driver's source would fill py-spy's process frame
    driver.write_text(PY_EXIT_DRIVER)
    return [*argv[:i + 1], str(driver), str(rc_file(out)), mode, target, *args]


def _pyspy_record(argv: list[str], out: Path, rate_hz: int, flags: list[str], s: dict, env: dict) -> tuple[list[str], dict]:
    return [os.path.expanduser(s["binary"]), *s["record"], "--rate", str(rate_hz), *flags, "-o", str(out), "--", *_drive(argv, out, s)], env


def _pyspy_exit(out: Path, rc: int) -> int:
    return int(rc_file(out).read_text()) if rc_file(out).exists() else rc


_PYSPY_HEAD = re.compile(r'(?:process (?P<pid>\d+):"(?:[^"\\]|\\.)*";)?thread \((?P<tid>\d+)\)(?:: (?P<name>[^;]*))?(?:;(?P<rest>.*))?')


def _pyspy_recording(out: Path, s: dict, ctx: dict) -> Recording:
    """py-spy keeps no sample times (its chrometrace format merges consecutive identical stacks across the samples it
    skipped as idle, so it cannot say when a thread ran): samples are untimed, each one period. Needs the threads and
    subprocesses features (`thread (tid): name` and `process pid:` frames); a thread's tid is its OS thread id."""
    samples, roots = [], set()
    for line in Path(out).read_text().splitlines():
        stack, _, n = line.rpartition(" ")
        m = _PYSPY_HEAD.fullmatch(stack)
        if not m or not m["pid"]:
            raise ValueError(f"py-spy line without process and thread frames (record with the threads and subprocesses features): {line[:80]!r}")
        pid, tid = int(m["pid"]), int(m["tid"])
        roots.add((pid, pid))
        frames = tuple(m["rest"].split(";")) if m["rest"] else ()
        samples += [(None, (pid, tid), m["name"] or "", frames, ctx["period_ns"])] * int(n)
    return Recording(samples, frozenset(roots))


def _pyspy_read(out: Path, s: dict) -> list[Path]:
    if not out.is_file():
        raise FileNotFoundError(f"{out}: py-spy wrote no recording")
    return [out]


def _pyspy_inspect(s: dict) -> dict:
    binary = shutil.which(os.path.expanduser(s["binary"]))
    if not binary:
        return {"available": False, "version": "", "flags": {}, "reason": f"py-spy binary {s['binary']!r} not on PATH"}
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    help_text = subprocess.run([binary, "record", "--help"], capture_output=True, text=True, timeout=30).stdout
    return {"available": True, "version": version, "reason": "",
            "flags": {n: all(f in help_text for f in fl) for n, fl in {**s["feature_flags"], **s["pass_flags"]}.items()}}


def _pyalloc(argv: list[str], out: Path, options: dict) -> tuple[list[str], dict]:
    """The workload's own interpreter (the first argv word matching interpreter_re, so launchers such as `uv run` or
    `taskset` stay in front) runs the rest under tracemalloc; codegreen is put on its path."""
    s = settings("python", options)
    py = re.compile(s["interpreter_re"])
    i = next((i for i, w in enumerate(argv) if py.fullmatch(Path(w).name)), None)
    if i is None:
        raise ValueError(f"allocation tracing needs a Python interpreter in the workload command (interpreter_re "
                         f"{s['interpreter_re']!r}), got {argv}")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(x for x in (str(Path(__file__).resolve().parents[2]), os.environ.get("PYTHONPATH", "")) if x)}
    return [*argv[:i + 1], "-m", "codegreen.analysis.pyalloc", "--out", str(out), "--frames", str(int(s["alloc_frames"])),
            "--top", str(int(s["alloc_top"])), "--interval", str(float(s["alloc_interval_s"])), "--", *argv[i + 1:]], env


register(LineAdapter("python", _pyspy_record, _pyspy_read, _pyspy_inspect, _pyalloc, _pyspy_recording, _pyspy_exit))


# Java: async-profiler in JFR format (line numbers), converted by jfrconv --lines; JVM options of flags and features
# go with the agent. async_profiler names the release directory ("" = $CODEGREEN_ASYNC_PROFILER).
def _jfr_record(argv: list[str], out: Path, rate_hz: int, flags: list[str], s: dict, env: dict) -> tuple[list[str], dict]:
    agent = java_agent_option(out, round(1e6 / rate_hz), s["pass_events"].get(s["pass"], "cpu"), root=os.path.expanduser(s["async_profiler"]), fmt="jfr")
    agent = ",".join([agent, *s["pass_agent_options"].get(s["pass"], [])])
    return java_agent_command(argv, " ".join([agent, *flags]), env)


def _jfr_read(out: Path, s: dict) -> list[Path]:
    jfrs = sorted(out.glob("*.jfr"))
    if not jfrs:
        raise FileNotFoundError(f"{out}: no JFR recording (agent not loaded into the sampled JVM?)")
    return jfr_to_collapsed(jfrs, out, os.path.expanduser(s["async_profiler"]))


def _jfr_inspect(s: dict) -> dict:
    try:
        jfrconv = async_profiler_lib(os.path.expanduser(s["async_profiler"])).parents[1] / "bin" / "jfrconv"
    except (RuntimeError, FileNotFoundError) as e:
        return {"available": False, "version": "", "flags": {}, "reason": str(e)}
    if not jfrconv.is_file():
        return {"available": False, "version": "", "flags": {}, "reason": f"{jfrconv} not found"}
    return {"available": True, "version": "", "reason": "", "flags": dict.fromkeys({**s["feature_flags"], **s["pass_flags"]}, True)}


def _jfr_recording(out: Path, s: dict, ctx: dict) -> Recording:
    jfrs = sorted(out.glob("*.jfr"))
    if not jfrs:
        raise FileNotFoundError(f"{out}: no JFR recording (agent not loaded into the sampled JVM?)")
    got = [jfr_samples(j, s["jfr_events"][ctx["pass"]], os.path.expanduser(s["jfr"]), ctx["offset_ns"], ctx["period_ns"], s["root_thread_re"], s["jfr_stack_depth"]) for j in jfrs]
    return Recording([x for smp, _ in got for x in smp], frozenset(r for _, roots in got for r in roots))


register(LineAdapter("java", _jfr_record, _jfr_read, _jfr_inspect, None, _jfr_recording))


# Native (C, C++): perf on CLOCK_MONOTONIC; frames are bare function names.
def _perf_bin() -> str:
    return load_config()["hw_counters"]["perf"]


def _perf_line_record(argv: list[str], out: Path, rate_hz: int, flags: list[str], s: dict, env: dict) -> tuple[list[str], dict]:
    Path(out).mkdir(parents=True, exist_ok=True)
    cmd = perf_record_argv(argv, s["event"], round(1e9 / rate_hz), Path(out) / "perf.data", _perf_bin())
    return [*cmd[:cmd.index("--")], *flags, *cmd[cmd.index("--"):]], env


def _perf_line_read(out: Path, s: dict) -> list[Path]:
    return [perf_script_to_collapsed(Path(out) / "perf.data", Path(out) / "perf.collapsed", _perf_bin())]


def _perf_line_inspect(s: dict) -> dict:
    binary = shutil.which(_perf_bin())
    return {"available": bool(binary), "version": "", "flags": {}, "reason": "" if binary else f"perf binary {_perf_bin()!r} not on PATH"}


def _perf_recording(out: Path, s: dict, ctx: dict) -> Recording:
    samples = [(t, (pid, tid), comm, frames, float(period)) for t, pid, tid, comm, period, frames in parse_perf_samples(perf_script(Path(out) / "perf.data", _perf_bin()))]
    return Recording(samples, frozenset((pid, pid) for _, (pid, _), *_ in samples))


for _lang in ("c", "cpp"):
    register(LineAdapter(_lang, _perf_line_record, _perf_line_read, _perf_line_inspect, None, _perf_recording))


# JavaScript: node's own profiler through NODE_OPTIONS (reaches every node process of the workload).
_CPUPROFILE = re.compile(r"CPU\.[\d.]+?\.(?P<pid>\d+)\.(?P<tid>\d+)\.\d+\.cpuprofile")


def _node_record(argv: list[str], out: Path, rate_hz: int, flags: list[str], s: dict, env: dict) -> tuple[list[str], dict]:
    Path(out).mkdir(parents=True, exist_ok=True)
    opts = f"--cpu-prof --cpu-prof-dir={Path(out).resolve()} --cpu-prof-interval={round(1e6 / rate_hz)}"
    return list(argv), {**env, "NODE_OPTIONS": " ".join(x for x in (env.get("NODE_OPTIONS", ""), opts, *flags) if x)}


def _node_read(out: Path, s: dict) -> list[Path]:
    profiles = sorted(Path(out).glob("*.cpuprofile"))
    if not profiles:
        raise FileNotFoundError(f"{out}: no .cpuprofile (node not started, or the workload is not a node process)")
    collapsed = []
    for p in profiles:
        stacks = Counter(";".join(st) for _, _, st in _node_stacks(p))
        collapsed.append(p.with_suffix(".collapsed"))
        collapsed[-1].write_text("".join(f"{k} {n}\n" for k, n in stacks.items() if k))
    return collapsed


def _node_frame(cf: dict) -> str:
    url = cf["url"].removeprefix("file://")
    return f"{cf['functionName'] or '(anonymous)'} ({url}:{cf['lineNumber'] + 1})" if url else cf["functionName"]


def _node_stacks(path: Path) -> list[tuple[int, int, tuple]]:
    """[(t_ns, node id, frames outermost first)] of a .cpuprofile: V8's startTime and timeDeltas are CLOCK_MONOTONIC
    microseconds."""
    d = json.loads(Path(path).read_text())
    nodes = {n["id"]: n for n in d["nodes"]}
    parent = {c: n["id"] for n in d["nodes"] for c in n.get("children", [])}
    cache: dict = {}

    def stack(i: int) -> tuple:
        if i not in cache:
            cache[i] = (stack(parent[i]) if i in parent else ()) + ((_node_frame(nodes[i]["callFrame"]),) if i in parent else ())
        return cache[i]
    out, t = [], d["startTime"]
    for i, dt in zip(d["samples"], d["timeDeltas"]):
        t += dt
        out.append((t * 1000, i, stack(i)))
    return out


def _node_recording(out: Path, s: dict, ctx: dict) -> Recording:
    idle, samples, roots = re.compile(s["idle_re"]), [], set()
    for p in sorted(Path(out).glob("*.cpuprofile")):
        m = _CPUPROFILE.fullmatch(p.name)
        pid, tid = int(m["pid"]), int(m["tid"])
        if tid == 0:
            roots.add((pid, 0))
        samples += [(t, (pid, tid), "main" if tid == 0 else f"worker-{tid}", st, ctx["period_ns"]) for t, _, st in _node_stacks(p)
                    if st and (ctx["pass"] == "wall" or not idle.match(st[-1]))]
    if not samples and not any(Path(out).glob("*.cpuprofile")):
        raise FileNotFoundError(f"{out}: no .cpuprofile")
    return Recording(samples, frozenset(roots))


def _node_inspect(s: dict) -> dict:
    binary = shutil.which(os.path.expanduser(s["binary"]))
    if not binary:
        return {"available": False, "version": "", "flags": {}, "reason": f"node binary {s['binary']!r} not on PATH"}
    return {"available": True, "version": subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30).stdout.strip(), "reason": "", "flags": {}}


register(LineAdapter("javascript", _node_record, _node_read, _node_inspect, None, _node_recording))


if __name__ == "__main__":   # capability probe: python -m codegreen.analysis.line_sampling <language>
    lang = sys.argv[1] if len(sys.argv) > 1 else "python"
    s = settings(lang)
    print(json.dumps(capabilities(lang, {**dict.fromkeys(s["feature_flags"], True), "passes": list(s["pass_flags"])}), indent=1))
