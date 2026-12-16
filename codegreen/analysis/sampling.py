"""Stack-sampling profiles as a second, low-overhead hotspot signal.

CodeGreen's per-method attribution instruments every method entry and exit.
Probes add fixed work per call and stop the JIT from inlining the probed
method, so short methods called very often look hotter than they are; stack
sampling at an odd rate perturbs neither (Gregg, "CPU Flame Graphs").

Java uses async-profiler (AsyncGetCallTrace + perf_events; no
-XX:+PreserveFramePointer needed), one collapsed file per process (`%p`).
`java_agent_command` injects the agent: a JMH jar gets it through JMH's
-jvmArgsAppend so only the measured forks load it (through JAVA_TOOL_OPTIONS
the fork received it twice, env plus the launcher's own JVM arguments, and the
second load aborted the fork); any other JVM gets JAVA_TOOL_OPTIONS.
Source-line samples come from a JFR recording (`java_agent_option(fmt="jfr")`)
converted by `jfr_to_collapsed`; the Java line sampler (line_sampling) reads them.
Shares are time-proportional: a method's share of CPU samples, not of energy;
for a compute-bound pinned workload package power is near constant, so a
share times the run's measured energy is a time-proportional estimate.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from codegreen.analysis import languages
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config

ASYNC_PROFILER_ENV = "CODEGREEN_ASYNC_PROFILER"
TIME_EVENTS = ("cpu", "wall", "itimer")   # async-profiler events whose interval is time; any other is a perf event count
FORMATS = {"collapsed": "ann,collapsed", "jfr": "jfr"}   # async-profiler output format -> agent options
_ANNOT = re.compile(r"_\[([jiIk0-9]+)\]$")
_LINE = re.compile(r":\d+$")


def async_profiler_lib(root: str = "") -> Path:
    """libasyncProfiler.so in the async-profiler release directory `root`
    (default: $CODEGREEN_ASYNC_PROFILER)."""
    root = root or os.environ.get(ASYNC_PROFILER_ENV, "")
    if not root:
        raise RuntimeError(f"no async-profiler directory: pass one or set {ASYNC_PROFILER_ENV}")
    lib = Path(root) / "lib" / "libasyncProfiler.so"
    if not lib.is_file():
        raise FileNotFoundError(f"{lib} not found ({ASYNC_PROFILER_ENV}={root})")
    return lib


def java_agent_option(out_dir: Path, interval: int, event: str = "cpu", root: str = "", fmt: str = "collapsed") -> str:
    """-agentpath option sampling `event` into out_dir/<pid>.<fmt> (FORMATS).
    Collapsed output carries no line numbers; `ann` marks JIT-compiled (_[j])
    and inlined (_[i]) frames. JFR keeps line numbers (read them through
    `jfr_to_collapsed`) but jfrconv has no `ann`, so the inlined marks are lost;
    accurate lines inside compiled code also need -XX:+UnlockDiagnosticVMOptions
    -XX:+DebugNonSafepoints in the sampled JVM. `interval` is microseconds for
    a time event (TIME_EVENTS) and occurrences for a perf event (cache-misses,
    ...), which async-profiler's perf_events mode samples with JIT frames that
    perf alone cannot resolve. Use an interval that is not a multiple of common
    timer periods (e.g. 997 us) so samples do not lock step with periodic work.
    The profiled JVM resolves `file=` against its own working directory and does
    not create directories, so the path is made absolute here (a relative one
    silently yields no profile)."""
    if fmt not in FORMATS:
        raise ValueError(f"unknown async-profiler output {fmt!r}: use one of {sorted(FORMATS)}")
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    return (f"-agentpath:{async_profiler_lib(root)}=start,event={event},interval={int(interval)}"
            f"{'us' if event in TIME_EVENTS else ''},{FORMATS[fmt]},file={out_dir}/%p.{fmt}")


def jfr_to_collapsed(jfr_paths: list[Path], out_dir: Path, root: str = "", mode: str = "--cpu") -> list[Path]:
    """Convert JFR files to collapsed stacks with line numbers (`jfrconv <mode> --lines -o collapsed
    in.jfr out.collapsed`, jfrconv from the async-profiler release `root`; mode --cpu or --wall); one
    out_dir/<stem>.collapsed per file."""
    jfrconv = async_profiler_lib(root).parents[1] / "bin" / "jfrconv"
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    outs = []
    for jfr in jfr_paths:
        out = out_dir / f"{Path(jfr).stem}.collapsed"
        cmd = [str(jfrconv), mode, "--lines", "-o", "collapsed", str(jfr), str(out)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"{shlex.join(cmd)}: {e}") from e
        if r.returncode != 0:
            raise RuntimeError(f"{shlex.join(cmd)} exited {r.returncode}: {r.stderr.strip()}")
        outs.append(out)
    return outs


def is_jmh_jar(path: str) -> bool:
    import zipfile
    with zipfile.ZipFile(path) as z:
        return "Main-Class: org.openjdk.jmh.Main" in z.read("META-INF/MANIFEST.MF").decode(errors="replace")


def java_agent_command(argv: list[str], agent: str, env: dict) -> tuple[list[str], dict]:
    """(argv, env) running `argv` with `agent` loaded where the work runs:
    JMH (a JMH jar, or org.openjdk.jmh.Main on a classpath) forks via -jvmArgsAppend, any other JVM via JAVA_TOOL_OPTIONS.
    JAVA_TOOL_OPTIONS on JMH would load the agent in the host JVM and its fork alike, both writing one output file."""
    jar = argv[argv.index("-jar") + 1] if "-jar" in argv else ""
    if "org.openjdk.jmh.Main" in argv or (jar and is_jmh_jar(jar)):
        # JMH splits one -jvmArgsAppend value on spaces but passes a second occurrence's values unsplit, so the fork gets
        # "-Xms4g -Xmx4g" as one token, cannot start, and JMH still exits 0: merge into the existing value instead.
        if "-jvmArgsAppend" in argv:
            i = argv.index("-jvmArgsAppend") + 1
            return [*argv[:i], f"{argv[i]} {agent}", *argv[i + 1:]], dict(env)
        return [*argv, "-jvmArgsAppend", agent], dict(env)
    return list(argv), {**env, "JAVA_TOOL_OPTIONS": " ".join(x for x in (env.get("JAVA_TOOL_OPTIONS", ""), agent) if x)}


def _frame(raw: str) -> tuple[str, bool]:
    """('pkg.Class.method', inlined) from a collapsed frame; a ':LINE' suffix (jfrconv --lines) is dropped."""
    m = _ANNOT.search(raw)
    name = _LINE.sub("", raw[:m.start()] if m else raw)
    return name.replace("/", "."), bool(m and m.group(1) == "i")


def parse_collapsed(paths: list[Path], annotated: bool = True) -> dict:
    """Per-method sample shares over every collapsed file:
    {"samples": N, "methods": {name: {"self_pct", "total_pct", "inlined_pct"}}}.
    self = leaf frame; total = anywhere on the stack (counted once per stack);
    inlined_pct = share of the method's stack appearances where it ran inlined,
    None when the files carry no annotations (annotated=False: jfrconv output)."""
    if not paths:
        raise ValueError("no collapsed profile files: the agent wrote nothing "
                         "(not loaded into the measured JVM, or its file= path was not writable there)")
    self_n, total_n, seen_n, inlined_n = Counter(), Counter(), Counter(), Counter()
    samples = 0
    for p in paths:
        for line in Path(p).read_text().splitlines():
            stack, _, count = line.rpartition(" ")
            if not stack:
                continue
            n = int(count)
            samples += n
            frames = [_frame(f) for f in stack.split(";")]
            self_n[frames[-1][0]] += n
            for name in {f for f, _ in frames}:
                total_n[name] += n
            for name, inl in frames:
                seen_n[name] += n
                inlined_n[name] += n * inl
    if samples == 0:
        raise ValueError(f"no samples in {[str(p) for p in paths]}")
    return {"samples": samples, "methods": {
        name: {"self_pct": 100.0 * self_n[name] / samples, "total_pct": 100.0 * total_n[name] / samples,
               "inlined_pct": 100.0 * inlined_n[name] / seen_n[name] if annotated else None}
        for name in total_n}}


def monotonic_minus_realtime_ns() -> int:
    """CLOCK_MONOTONIC minus CLOCK_REALTIME in ns, from two sandwiched reads:
    add it to a wall-clock sample time (JFR startTime) to put the sample on
    NEMB's time-series clock (t_ns is CLOCK_MONOTONIC). Taken once per run."""
    import time
    m0 = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    r = time.time_ns()
    m1 = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    return (m0 + m1) // 2 - r


# --- Event samplers (the `events` component of a language adapter, codegreen.analysis.languages) ---------------------
# How to sample an event (a CPU timer or a hardware event) with call stacks, where the collapsed stacks land, and how a
# collapsed frame normalizes to (scope, name, line). Metric providers (metrics.py) attribute their events through these,
# so a language gets every provider's function shares by registering one event sampler.

_OFFSET = re.compile(r"\+0x[0-9a-f]+$")
_PYPERF = re.compile(r"py::(?P<func>[^:]+):(?P<file>.+)")
Frame = Optional[tuple[str, str, Optional[int]]]


NEMB_CLOCK = "CLOCK_MONOTONIC"   # perf stamps samples on the clock of the NEMB time series


def perf_record_argv(argv: list[str], event: str, period: int, out: Path, perf: str) -> list[str]:
    """`perf record` sampling `event` every `period` occurrences with call stacks into `out`, stamped on NEMB's clock."""
    return [perf, "record", "-e", event, "-c", str(int(period)), "-g", "-k", NEMB_CLOCK, "-o", str(out), "--", *argv]


_PERF_HEAD = re.compile(r"(?P<comm>.+?)\s+(?:(?P<pid>\d+)/(?P<tid>\d+)\s+)?(?:(?P<sec>\d+)\.(?P<frac>\d+):\s+)?(?P<period>\d+)\s+\S+:\s*")


def parse_perf_samples(text: str) -> list[tuple]:
    """[(t_ns or None, pid or None, tid or None, comm, period, frames root first)] of `perf script -F
    comm,pid,tid,time,period,event,ip,sym` (pid/tid and time are optional): a header line per sample then its frames
    leaf first ('ip sym+0xoff'), a blank line between samples. A header without an integer period means the output is
    not in the requested format and raises; a sample without frames is kept as an [unknown] stack, so no sample's
    weight is lost."""
    out, head, frames = [], None, []
    for line in [*text.splitlines(), ""]:
        if not line.strip():
            if head is not None:
                t = int(head["sec"]) * 10**9 + int(head["frac"].ljust(9, "0")[:9]) if head["sec"] else None
                pid, tid = (int(head["pid"]), int(head["tid"])) if head["pid"] else (None, None)
                out.append((t, pid, tid, head["comm"], int(head["period"]), tuple(reversed(frames)) or ("[unknown]",)))
            head, frames = None, []
        elif line[0].isspace():
            frames.append(_OFFSET.sub("", line.strip().partition(" ")[2].strip() or "[unknown]"))
        else:
            head = _PERF_HEAD.fullmatch(line)
            if head is None:
                raise ValueError(f"perf script sample header without an integer period: {line!r}")
    return out


def parse_perf_script(text: str) -> Counter:
    """{root-first frame tuple: samples}: weights are sample counts, as in async-profiler's collapsed output, so every
    backend's stacks share one unit (each sample stands for the recording's fixed period of events)."""
    return Counter(s[5] for s in parse_perf_samples(text))


def perf_script(perf_data: Path, perf: str) -> str:
    argv = [perf, "script", "-F", "comm,pid,tid,time,period,event,ip,sym", "-i", str(perf_data)]
    p = subprocess.run(argv, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{shlex.join(argv)} exited {p.returncode}: {p.stderr.strip()[-300:]}")
    return p.stdout


def perf_script_to_collapsed(perf_data: Path, out: Path, perf: str) -> Path:
    """`perf script` of a recording written as collapsed stacks (root first, sample counts) to `out`."""
    stacks = parse_perf_script(perf_script(perf_data, perf))
    if not stacks:
        raise ValueError(f"{perf_data}: perf recorded no samples")
    Path(out).write_text("".join(f"{';'.join(fr)} {n}\n" for fr, n in stacks.items()))
    return Path(out)


def jfr_events(jfr: Path, event: str, tool: str, stack_depth: int) -> list[dict]:
    """The `event` records of a JFR file (`jfr print --json --events <event>`, the JDK's tool) with stack traces of up to
    `stack_depth` frames (the tool's own default, 5, cuts every deeper stack at its outermost frames)."""
    argv = [tool, "print", "--json", "--stack-depth", str(int(stack_depth)), "--events", event, str(jfr)]
    try:
        p = subprocess.run(argv, capture_output=True, text=True)
    except FileNotFoundError as e:
        raise FileNotFoundError(f"{shlex.join(argv)}: {e}") from e
    if p.returncode != 0:
        raise RuntimeError(f"{shlex.join(argv)} exited {p.returncode}: {p.stderr.strip()[-300:]}")
    return json.loads(p.stdout)["recording"]["events"]


def jfr_frame(f: dict) -> str:
    """'pkg.Class.method:line' of a JFR frame (a shared-object frame is its bare function name), the collapsed-frame
    grammar of jfrconv --lines so one frame_re reads both."""
    m = f["method"]
    cls = (m["type"]["name"] or "") if m.get("type") else ""
    return m["name"] if not cls or ".so" in cls else f"{cls}.{m['name']}:{f.get('lineNumber') or 0}"


def jfr_samples(jfr: Path, event: str, tool: str, offset_ns: int, period_ns: float, root_re: str, stack_depth: int) -> tuple[list[tuple], set]:
    """(timed samples [(t_ns, (pid, os_tid), thread_name, frames root first, period_ns)], root threads) of one <pid>.jfr:
    startTime (wall clock) is moved onto CLOCK_MONOTONIC by `offset_ns` (monotonic_minus_realtime_ns); the root thread is
    a thread whose name matches `root_re` (the JVM renames the `main` thread DestroyJavaVM when main() returns, and the
    recording keeps the last name)."""
    from codegreen.analysis.timeline import _wall_ns
    pid, out, roots, root = int(jfr.stem), [], set(), re.compile(root_re)
    for ev in jfr_events(jfr, event, tool, stack_depth):
        v = ev["values"]
        th = v["sampledThread"] or {}
        key = (pid, th.get("osThreadId"))
        name = th.get("javaName") or th.get("osName") or ""
        if root.fullmatch(name):
            roots.add(key)
        t, frames = _wall_ns(v["startTime"]) + offset_ns, tuple(jfr_frame(f) for f in reversed((v.get("stackTrace") or {}).get("frames", [])))
        out += [(t + round(i * period_ns), key, name, frames, period_ns) for i in range(int(v.get("samples") or 1))]  # async-profiler batches an unchanged idle thread's wall samples into one event stamped at its first sample (4.5: a 2 s sleep gives 1000- and 999-sample events 1 s apart from its start)
    return out, roots


@dataclass(frozen=True)
class EventSampler:
    command: Callable[[list[str], dict, Path, str, int], tuple[list[str], dict]]   # (argv, env, out_dir, event, period)
    read: Callable[[Path], list[Path]]                                             # out_dir -> collapsed files
    frames: Callable[[], Callable[[str], Frame]]                                   # -> collapsed frame -> (scope, name, line)


def register_backend(language: str, backend: EventSampler) -> EventSampler:
    languages.add(language, events=backend)
    return backend


def backend_for(language: str) -> EventSampler:
    return languages.component(language, "events")


def event_languages() -> list[str]:
    """Languages with a registered event sampler."""
    return languages.supporting("events")


def sampled_stacks(language: str, files: list[Path]) -> list[tuple[tuple, float]]:
    """Normalized stacks [(frames root first, weight)] of a backend's collapsed files; frames the backend does not
    recognize are kept as ("", raw, None) so a stack's weight is never lost."""
    norm = backend_for(language).frames()
    out = []
    for p in files:
        for line in Path(p).read_text().splitlines():
            stack, _, count = line.rpartition(" ")
            if stack:
                out.append((tuple(norm(f) or ("", f, None) for f in stack.split(";")), float(count)))
    return out


def _perf_backend(env_extra: dict, frame: Callable[[str], Frame]) -> EventSampler:
    """perf record with call stacks, through the perf binary of config hw_counters.perf."""
    def command(argv, env, out_dir, event, period):
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        return perf_record_argv(argv, event, period, Path(out_dir) / "perf.data", load_config()["hw_counters"]["perf"]), {**env, **env_extra}

    def read(out_dir):
        return [perf_script_to_collapsed(Path(out_dir) / "perf.data", Path(out_dir) / "perf.collapsed", load_config()["hw_counters"]["perf"])]
    return EventSampler(command, read, lambda: frame)


def _python_perf_frame(raw: str) -> Frame:
    m = _PYPERF.fullmatch(raw)
    return (m["file"], m["func"], None) if m else None


def _java_frames() -> Callable[[str], Frame]:
    from codegreen.analysis import line_sampling   # the Java frame grammar is data of its line sampler (config.json)
    return line_sampling.frame_parser("java")


register_backend("java", EventSampler(
    lambda argv, env, out_dir, event, period: java_agent_command(
        argv, java_agent_option(out_dir, period, event, root=env.get(ASYNC_PROFILER_ENV, "")), env),
    lambda out_dir: sorted(Path(out_dir).glob("*.collapsed")), _java_frames))
register_backend("python", _perf_backend({"PYTHONPERFSUPPORT": "1"}, _python_perf_frame))   # CPython >= 3.12 perf trampoline
register_backend("native", _perf_backend({}, lambda raw: ("", raw, None)))
