"""The project command: copy, sampled pass (default basis), optional probe pass, per-function attribution report."""

import os
import re
import fnmatch
import functools
import itertools
import json
import math
import shutil
import signal
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Optional, List, Dict, Any, Annotated
import psutil
import typer
from rich.markup import escape
from codegreen.analysis import attribution
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import (
    fold_probe_sums,
    probe_sums,
    _measurement_cfg,
    exclude_providers,
    window_excluded_providers,
    _validity,
    _merge_validity,
    schema_version,
    _run_reasons,
    measurement_validity,
    with_headline,
    resolution_ns,
    _poller_sampler,
    _checkpoint_events,
    _replay_checkpoint_events,
)
from codegreen.cli import sampled
from codegreen.cli.backends import GpuWatch, SensorType, _NEMBBackend, _device_sync_count, _get_energy_backend, _select_providers, gpu_domains, nemb_result_blocks, report_clock, report_meta, sensor_warnings, sensors_policy, headline_domains, headline_set, policy_gone, without_providers_probe
from codegreen.cli.calibrate import idle_split, load_idle
from codegreen.cli.common import Granularity, Language, _extract_failure_reason, _filter_main_entry_points, _load_language_config, _print_validity, console, get_config_path, load_config
from codegreen.cli.launcher import LAUNCHERS, _get_c_runtime_paths, _get_runtime_path, _get_runtime_source_dir, _runtime_env, _rewrite_instrumented_for_standalone, export_cores, launch, timeout_s

# Hotspot taxonomy. OCP-compliant: each verdict is a *rule* declared as
# data, evaluated in priority order. Adding a new category is a single
# entry in HOTSPOT_RULES (and optionally a corresponding block in
# config.json) -- no change to the dispatch logic. The current rule set
# matches the historical thresholds at the original cli.py:3424-3435
# block prior to extraction.
#
# Each rule: (verdict, priority, predicate, default-thresholds).
# Predicate is a callable taking the metrics dict + the resolved
# threshold dict; lower priority wins when multiple rules match.
HotspotMetrics = Dict[str, float]

HotspotThresholds = Dict[str, float]

HotspotRule = Dict[str, Any]

_HOTSPOT_RULES: List[HotspotRule] = [
    {
        "verdict": "wrapper",
        "priority": 10,  # filter rule: fires before any actionable type
        "thresholds": {"self_ratio_max": 0.2, "inclusive_pct_min": 5.0},
        "predicate": lambda m, t: (m["self_ratio"] < t["self_ratio_max"]
                                   and m["inc_pct"] >= t["inclusive_pct_min"]),
        "doc": "Function attributes inclusive energy but body does little work.",
    },
    {
        "verdict": "TYPE_2_INEFFICIENT",
        "priority": 20,
        "thresholds": {"exclusive_pct_min": 5.0, "efficiency_ratio_min": 3.0},
        "predicate": lambda m, t: (m["exc_pct"] >= t["exclusive_pct_min"]
                                   and m["efficiency_ratio"] > t["efficiency_ratio_min"]),
        "doc": "Energy-per-call >> median: microarchitectural inefficiency.",
    },
    {
        "verdict": "TYPE_1_DIRECT",
        "priority": 30,
        "thresholds": {"exclusive_pct_min": 10.0},
        "predicate": lambda m, t: m["exc_pct"] >= t["exclusive_pct_min"],
        "doc": "High exclusive energy: optimise the function body itself.",
    },
    {
        "verdict": "TYPE_5_FREQUENCY",
        "priority": 40,
        "thresholds": {"calls_min": 100000, "exclusive_pct_min": 3.0,
                       "efficiency_ratio_max": 1.5},
        "predicate": lambda m, t: (m["calls"] > t["calls_min"]
                                   and m["exc_pct"] >= t["exclusive_pct_min"]
                                   and m["efficiency_ratio"] < t["efficiency_ratio_max"]),
        "doc": "High call count, low per-call cost: batch or cache.",
    },
    {
        "verdict": "TYPE_1_DIRECT",
        "priority": 50,  # relaxed fallback below the strict 10% bar
        "thresholds": {"exclusive_pct_min": 3.0},
        "predicate": lambda m, t: m["exc_pct"] >= t["exclusive_pct_min"],
        "doc": "Relaxed Type-1 fallback for moderate exclusive shares.",
    },
]

def _resolved_thresholds(rule: HotspotRule, config: Optional[Dict[str, Any]]) -> HotspotThresholds:
    """Merge rule's defaults with the user's overrides under
    ``config["hotspot_taxonomy"]["<verdict>"]``. Per-verdict block keeps
    name collisions safe across rule additions."""
    base = dict(rule["thresholds"])
    if config:
        tax = config.get("hotspot_taxonomy", {}) or {}
        # Per-verdict block (preferred, OCP-friendly): tax["<verdict>"]
        per_verdict = tax.get(rule["verdict"], {})
        if isinstance(per_verdict, dict):
            base.update({k: float(v) for k, v in per_verdict.items()
                         if k in rule["thresholds"]})
    return base

def _classify_hotspot_verdict(self_ratio: float, inc_pct: float, exc_pct: float,
                               calls: int, efficiency_ratio: float,
                               config: Optional[Dict[str, Any]] = None,
                               rules: Optional[List[HotspotRule]] = None) -> str:
    """Return the verdict for the given per-function metrics. Rules are
    evaluated in ascending priority order; first match wins. CodeGreen
    detects ``wrapper`` / ``TYPE_1_DIRECT`` / ``TYPE_2_INEFFICIENT`` /
    ``TYPE_5_FREQUENCY`` / ``minor``; ``TYPE_3_INDIRECT`` and
    ``TYPE_4_STRUCTURAL`` require callgraph analysis and are agent-side.

    OCP: pass a custom ``rules`` list to extend without modifying this
    function. config[hotspot_taxonomy][<verdict>] = {threshold: value}
    overrides per-verdict thresholds without code change."""
    metrics: HotspotMetrics = {
        "self_ratio": self_ratio, "inc_pct": inc_pct, "exc_pct": exc_pct,
        "calls": calls, "efficiency_ratio": efficiency_ratio,
    }
    active_rules = sorted(rules or _HOTSPOT_RULES, key=lambda r: r["priority"])
    for rule in active_rules:
        thresholds = _resolved_thresholds(rule, config)
        try:
            if rule["predicate"](metrics, thresholds):
                return rule["verdict"]
        except (KeyError, TypeError):
            continue
    return "minor"

def _inject_project_runtime(
    proj_cfg: dict, backups: dict, project_dir: Path
) -> list:
    """Inject runtime files into project based on language config.
    Returns list of created files/dirs for cleanup."""
    rt_cfg = proj_cfg.get("runtime_injection", {})
    rt_type = rt_cfg.get("type", "")
    created = []

    if rt_type == "source_copy":
        # Copy actual runtime source files from language_runtimes/ into project
        rt_source_dir = _get_runtime_source_dir() / rt_cfg.get("source_dir", "")
        target_rel = rt_cfg.get("target_relative_path", "")
        files = rt_cfg.get("files", [])

        # Find source roots from instrumented files (config-driven markers)
        src_roots = _find_source_roots(backups.keys(), proj_cfg)
        for src_root in src_roots:
            target_dir = src_root / target_rel
            target_dir.mkdir(parents=True, exist_ok=True)
            for fname in files:
                src = rt_source_dir / fname
                dst = target_dir / fname
                if src.exists():
                    import shutil
                    inside(dst, project_dir)
                    shutil.copy2(str(src), str(dst))
                    created.append(dst)
            # Track dirs for cleanup (deepest first)
            p = target_dir
            while p != src_root:
                created.append(p)
                p = p.parent

    elif rt_type == "pythonpath":
        rt_src = _get_runtime_path()
        module = rt_cfg.get("module", "codegreen_runtime")
        if rt_src:
            rt_dest = project_dir / f"{module}.py"
            if not rt_dest.exists():
                import shutil
                inside(rt_dest, project_dir)
                shutil.copy2(str(rt_src / f"{module}.py"), str(rt_dest))
                created.append(rt_dest)

    return created

def _stderr_checkpoint_events(path: str, func_data: dict, meta: Optional[list] = None, v2: Optional[list] = None):
    """Yield `CG_CP|type|name|id|ts|energy_uj|tid` events from a checkpoint file.
    Pre-aggregated `CG_CP_SUM|<json>` records (schema cp_sum, version 2; Java standalone runtime) are appended to v2 and
    folded by `fold_probe_sums`; each process's `CG_CP_META|<json>` poller record goes to meta (see _poller_sampler)."""
    with open(path) as cf:
        for line in cf:
            parts = line.rstrip("\n").split("|")
            if parts[0] == "CG_CP_META" and meta is not None:
                meta.append(json.loads(line.split("|", 1)[1]))
            elif parts[0] == "CG_CP_SUM":
                r = json.loads(line.split("|", 1)[1])
                if v2 is not None:
                    v2.append(r)
                fold_probe_sums([r], func_data)
            elif parts[0] == "CG_CP" and len(parts) >= 6:
                yield parts[1], parts[2], parts[3], int(parts[4]), int(parts[5]), parts[6] if len(parts) > 6 else "0"

def _find_source_roots(file_paths, proj_cfg: dict) -> set:
    """Find source root directories from file paths using config-driven markers.
    Reads source_root_markers from project_config (e.g., ["src/main/java"] for Java).

    Fallback for flat single-file projects (e.g. CLBG, HeCBench kernels,
    one-off Python scripts) where no Maven/Gradle/SBT marker matches:
    use the directory containing the instrumented file as the root.
    Without this fallback, the runtime source-copy step is a no-op and
    the user's build_cmd fails with `cannot find symbol:
    variable CodeGreenStandaloneRuntime`."""
    markers = proj_cfg.get("source_root_markers", ["src"])
    roots = set()
    unmatched = []
    for f in file_paths:
        matched = False
        for marker in markers:
            marker_parts = marker.split("/")
            parts = Path(f).parts
            for i in range(len(parts) - len(marker_parts) + 1):
                if list(parts[i:i+len(marker_parts)]) == marker_parts:
                    roots.add(Path(*parts[:i+len(marker_parts)]))
                    matched = True
                    break
            if matched:
                break
        if not matched:
            unmatched.append(f)
    # Flat-layout fallback: every instrumented file whose path didn't
    # match any marker contributes its parent dir as a root. We do this
    # only when NO file matched any marker (so well-formed Maven/Gradle
    # repos that have one stray script don't accidentally get an
    # extra root).
    if not roots and unmatched:
        for f in unmatched:
            roots.add(Path(f).parent)
    return roots

def _disambiguate_records(analysis_results: dict, project_dir: Path, field: Optional[str]) -> None:
    """Project-wide record names and point ids. Functions of different files that share a record name (a C `static`
    helper in two files, anonymous-namespace functions, one `main` per binary) would merge their energy and share
    one checkpoint id: such a name becomes `name@<project-relative path>` (`name@path@line` where the file also
    repeats it) on every function_* point of the function, and ids held by several files take the file index."""
    from codegreen.instrumentation.language_engine import disambiguated_names
    rel = {f: (f.relative_to(project_dir) if f.is_relative_to(project_dir) else f).as_posix() for f in analysis_results}
    enters = [(f, p) for f, d in analysis_results.items() for p in d["points"]
              if p.type == "function_enter" and "record_base" in p.metadata]
    if field:
        names = disambiguated_names([(rel[f], p.metadata["record_base"], p.metadata["decl_line"]) for f, p in enters])
        renamed = {(f, p.metadata["function_start"]): n for (f, p), n in zip(enters, names)}
        for f, d in analysis_results.items():
            for p in d["points"]:
                n = renamed.get((f, p.metadata.get("function_start")))
                if n is not None and p.type.startswith("function_"):
                    p.metadata[field] = n
                    if p.type == "function_enter":
                        p.metadata["record_name"] = n
    held = Counter(i for d in analysis_results.values() for i in {p.id for p in d["points"]})
    for idx, d in enumerate(analysis_results.values()):
        for p in d["points"]:
            if held[p.id] > 1:
                p.id = f"{p.id}_f{idx}"


def _function_meta(point_lists) -> Dict[str, dict]:
    """Emitted function name -> {line, signature?, merged_declarations?} from function_enter points. A name emitted
    by declarations in more than one file gets line None rather than one declaration's line."""
    meta: Dict[str, dict] = {}
    for points in point_lists:
        for p in points:
            if p.type != "function_enter" or not p.name:
                continue
            m = {"line": p.metadata.get("decl_line"),
                 **{k: p.metadata[k] for k in ("signature", "merged_declarations") if k in p.metadata}}
            name = p.metadata.get("record_name", p.name)
            meta[name] = m if meta.get(name, m) == m else {"line": None}
    return meta


ENERGY_NOTE = ("total_energy_j spans the whole process (start-up, class loading, JIT and teardown included) of the uninstrumented sampled run; "
               "attributed_energy_j is the project functions' summed primary self energy (dynamic when idle power is calibrated, raw otherwise: "
               "energy_unit), summed over the run each function's primary basis measured (the probe run's for a probe primary), and "
               "attribution_pct the sum of each such self energy's share of its own run's energy in that unit (one run's value when every "
               "primary comes from one run); exclusive_pct and energy_pct are shares of that run's attributed energy; attribution.run.energy_j "
               "covers the headline CPU domains between the first and last counter reading")
FICLONE = 0x40049409


def reflink_copy(src: Path, dst: Path) -> None:
    """Copy-on-write clone of a file where the filesystem supports it (the copy shares no writable state), else a plain copy."""
    with open(src, "rb") as s, open(dst, "wb") as d:
        try:
            import fcntl
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
        except (ImportError, OSError):
            shutil.copyfileobj(s, d)
    shutil.copystat(src, dst)


def copy_ignore(proj_cfg: dict, copy_cfg: dict):
    """ignore(dir, names) of the copy: names matching project.copy.exclude, and the language's declared build_outputs (a
    directory name pattern, and only beside one of `sibling` when given: a Gradle `build` beside build.gradle, not a package)."""
    rules = proj_cfg.get("build_outputs", [])

    def ignore(dirpath: str, names: List[str]) -> set:
        d = Path(dirpath)
        return {n for n in names if any(fnmatch.fnmatch(n, x) for x in copy_cfg["exclude"])
                or any(fnmatch.fnmatch(n, r["dir"]) and (d / n).is_dir() and (not r.get("sibling") or any((d / s).exists() for s in r["sibling"]))
                       for r in rules)}
    return ignore


def tree(origin: Path, ignore):
    stack = [origin]
    while stack:
        d = stack.pop()
        names = sorted(os.listdir(d))
        skip = ignore(str(d), names)
        for p in (d / n for n in names if n not in skip):
            if p.is_dir() and not p.is_symlink():
                stack.append(p)
            yield p


def make_copy(origin: Path, workdir: Optional[Path], proj_cfg: dict, copy_cfg: dict) -> Path:
    """The project copied (reflink where supported, .git included, only excluded names and declared build outputs left out)
    into `workdir` (must not exist or be empty, and not lie inside the project) or a new temporary directory; refuses when
    the free space is below project.copy.min_free_factor x the copied size. A symlink whose target lies inside the project is
    re-pointed to the same path inside the copy (an absolute one would otherwise write through into the original), one
    whose target lies outside stays as it is: `inside` refuses a write through it."""
    origin = origin.resolve()
    parent = workdir or Path(copy_cfg["workdir_root"] or tempfile.gettempdir())
    if parent.resolve().is_relative_to(origin):
        raise RuntimeError(f"{parent} lies inside the project {origin}: the copy would be copied into itself; use a directory outside it")
    files = list(tree(origin, copy_ignore(proj_cfg, copy_cfg)))
    size = sum(f.lstat().st_size for f in files)
    if workdir is not None and workdir.exists() and any(workdir.iterdir()):
        raise RuntimeError(f"--workdir {workdir} is not empty")
    root = workdir or Path(tempfile.mkdtemp(prefix=f"codegreen-{origin.name}-", dir=copy_cfg["workdir_root"] or None))
    root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(root).free
    if free < size * copy_cfg["min_free_factor"]:
        raise RuntimeError(f"{root}: {free / 1e9:.2f} GB free, the copy needs {size * copy_cfg['min_free_factor'] / 1e9:.2f} GB "
                           f"({size / 1e9:.2f} GB x project.copy.min_free_factor {copy_cfg['min_free_factor']}); use --workdir on a larger filesystem")
    for f in files:
        dst = root / f.relative_to(origin)
        if f.is_symlink():
            target = f.resolve()
            os.symlink(root / target.relative_to(origin) if Path(os.readlink(f)).is_absolute() and target.is_relative_to(origin) else os.readlink(f), dst)
        elif f.is_dir():
            dst.mkdir(exist_ok=True)
        else:
            reflink_copy(f, dst)
    return root


def inside(path: Path, root: Path) -> None:
    """Raises ProjectFailure WRITE_OUTSIDE_COPY unless `path` (symlinks resolved) lies under `root`: a symlink of the copy that
    leaves it would write into the original project."""
    if not path.resolve().is_relative_to(root.resolve()):
        raise ProjectFailure("WRITE_OUTSIDE_COPY", f"{path} resolves to {path.resolve()}, outside the copy {root}: refusing to write through it (the original project is never written)")


def rewrite_paths(text: str, roots, dest: str) -> str:
    """`text` with every occurrence of a root path (longest first, so a root that prefixes another never shortens it) replaced
    by `dest`; a root only matches as a whole path: not after a path or word character (/mnt/data/proj) and not before a
    word, dot, tilde, @, + or - (/data/proj2, /data/proj.bak), so delimiters such as ( ) | , ; : = quotes and spaces end it."""
    roots = sorted(set(roots), key=len, reverse=True)
    return re.sub(r"(?<![\w.~@+/-])(?:" + "|".join(map(re.escape, roots)) + r")(?![\w.~@+-])", lambda _: dest, text)


def probe_excess(v2: List[dict], func_data: Dict[str, dict], run_j: float) -> Dict[str, Any]:
    """Validity fragment of the probe energies against the run's: the CPU-weighted exclusive energies (W_E, CG_CP_SUM v2) of
    the frames sum to at most the run's energy, so exceeding it is PROBE_ENERGY_EXCEEDS_RUN (invalid); the raw wall-window
    energies of a legacy record share one counter between concurrent threads, so they only warn (OVERLAPPING_THREADS)."""
    weighted = bool(v2) and all(r.get("excl_we_j") is not None for r in v2)
    window_j = sum(r["excl_we_j"] for r in v2) if weighted else sum(d["exclusive_uj"] for d in func_data.values()) / 1e6
    if window_j <= run_j * (1 + attribution.IDENTITY_RTOL) + attribution.IDENTITY_ATOL:
        return {"detail": {}, "warnings": {}}
    msg = f"probe {'CPU-weighted (W_E)' if weighted else 'raw wall-window'} energies sum to {window_j:.4g} J > the run's {run_j:.4g} J"
    return _validity({"PROBE_ENERGY_EXCEEDS_RUN": msg}, {}) if weighted else {"detail": {}, "warnings": {"OVERLAPPING_THREADS": msg + " (concurrent threads' raw windows share one counter)"}}


def isolation(proj_cfg: dict, env: Dict[str, str]) -> tuple:
    """(env with the language's build_isolation.env prepended to any value the caller set, warnings): BUILD_CACHE_SHARED
    names the declared shared caches that exist (a build may reuse or install into them across the copy and the origin)."""
    iso = proj_cfg.get("build_isolation", {"env": {}, "shared_caches": []})
    env = {**env, **{k: f"{v} {env[k]}" if env.get(k) else v for k, v in iso["env"].items()}}
    shared = [c for c in iso["shared_caches"] if Path(c).expanduser().exists()]
    return env, ({"BUILD_CACHE_SHARED": f"the build may reuse or write the shared cache(s) {shared}: a stale artifact of the original project could be used instead of the copy's"} if shared else {})


def keep_functions(points: list, names: set) -> list:
    """The points of the functions named `names` (record names) and every non-function point."""
    starts = {p.metadata["function_start"]: p.metadata.get("record_name", p.name) for p in points if p.type == "function_enter" and "function_start" in p.metadata}
    return [p for p in points if not p.type.startswith("function_") or starts.get(p.metadata.get("function_start")) in names]


def select_sampled(result: dict, cfg: dict) -> set:
    """Functions of a sampled result in descending self energy until their cumulative share reaches
    project.selection.cumulative_share; those below min_self_share of the project functions' total are never selected."""
    key = "self_dyn_j" if result["run"]["idle_w"] is not None else "self_raw_j"
    m = {n: x[key] for n, x in result["methods"].items() if n != sampled.NON_PROJECT}
    total, out, acc = sum(m.values()), set(), 0.0
    for n, v in sorted(m.items(), key=lambda kv: -kv[1]):
        if acc >= cfg["cumulative_share"] * total or v < cfg["min_self_share"] * total:
            break
        out.add(n)
        acc += v
    return out


class ProjectFailure(Exception):
    """A failure of `codegreen project` with the structured code of its JSON report (failure.code)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def reports_failures(command):
    """Prints a ProjectFailure as {"success": false, "error", "failure": {"code"}} on stdout under --json (else in red), writes the same
    document to <-o>/project_results.json when -o is given (also before the run started) and exits 1."""
    @functools.wraps(command)
    def run(*args, **kw):
        try:
            return command(*args, **kw)
        except ProjectFailure as e:
            text = json.dumps({"success": False, "error": str(e), "failure": {"code": e.code}}, indent=2)
            if kw.get("output_dir"):
                Path(kw["output_dir"]).mkdir(parents=True, exist_ok=True)
                (Path(kw["output_dir"]) / "project_results.json").write_text(text)
            if kw.get("json_output"):
                print(text)
            else:
                console.print(f"[red]{escape(str(e))}[/red]")
            raise typer.Exit(1)
    return run


def probe_buffer(expected_wall_s: float, cfg: dict) -> int:
    """NEMB ring-buffer capacity of one probe run: every reading up to the run's stop (CapWatch: max_wall_factor x the sampled
    wall time, never before early_check_s) at the configured interval, so the buffer never wraps; never below the configured size.
    Readings are appended as they come, so an unused capacity costs no memory."""
    nemb, cap = cfg["measurement"]["nemb"]["coordinator"], cfg["measurement"]["project"]["cap"]
    span_s = max(cap["early_check_s"], cap["max_wall_factor"] * expected_wall_s)
    return max(int(nemb["measurement_buffer_size"]), math.ceil(span_s * 1000 / nemb["measurement_interval_ms"]) + 1)


class CapWatch:
    """The launcher's per-poll callback of a probe run: the GPU watch, plus the checkpoint-cap projection. Every process of the
    run writes {checkpoints, elapsed_s, cap} as JSON to its own file `<progress file>.<pid>`; the checkpoints of all of them
    are summed (a file being replaced is skipped for that poll), and once the longest elapsed_s >= project.cap.early_check_s the
    run is terminated when checkpoints / elapsed_s x the uninstrumented wall time projects beyond the cap. A runtime that never
    writes a file leaves `seen` False: the report says cap_check unavailable, it is never taken as a pass. Whatever the runtime
    writes, a run whose wall time passes max_wall_factor x the uninstrumented wall time, and early_check_s, is terminated (tripped with wall_s): its
    probe overhead would dominate any attribution, and a runtime without progress files (Java, native) is otherwise unbounded."""

    def __init__(self, gpu: GpuWatch, progress: Path, expected_wall_s: Optional[float], early_s: float, max_wall_factor: float):
        self.gpu, self.progress, self.expected, self.early, self.tripped, self.seen = gpu, progress, expected_wall_s, early_s, None, False
        self.poll_s, self.factor, self.start = gpu.poll_s, max_wall_factor, time.monotonic()

    def stop(self, pid: int, why: dict) -> None:
        self.tripped = why
        psutil.Process(pid).terminate() if sys.platform == "win32" else os.killpg(os.getpgid(pid), signal.SIGTERM)

    def __call__(self, pid: int) -> None:
        self.gpu(pid)
        if self.tripped or self.expected is None:
            return
        if (wall := time.monotonic() - self.start) > max(self.early, self.factor * self.expected):   # never before early_check_s: start-up dominates short runs
            return self.stop(pid, {"wall_s": round(wall, 1), "expected_wall_s": self.expected, "max_wall_factor": self.factor})
        files = []
        for f in self.progress.parent.glob(f"{self.progress.name}.*"):
            try:
                files.append(json.loads(f.read_text()))
            except (ValueError, FileNotFoundError):
                continue
        if not files:
            return
        self.seen = True
        p = {"checkpoints": sum(x["checkpoints"] for x in files), "elapsed_s": max(x["elapsed_s"] for x in files), "cap": max(x["cap"] for x in files)}
        if p["elapsed_s"] >= self.early and p["cap"] and p["checkpoints"] / p["elapsed_s"] * self.expected > p["cap"]:
            self.stop(pid, {"checkpoints": p["checkpoints"], "elapsed_s": p["elapsed_s"], "cap": p["cap"], "projected": p["checkpoints"] / p["elapsed_s"] * self.expected})

    def __getattr__(self, name: str):
        return getattr(self.gpu, name)


def build(cmd: str, cwd: Path, env: dict, logs: Optional[Path], tag: str) -> None:
    res = launch(cmd, shell=True, cwd=str(cwd), env=env, timeout=timeout_s("project", "build_timeout_s"), merge=True, log_dir=logs, tag=tag)
    if res.timed_out or res.returncode != 0:
        raise ProjectFailure("BUILD_TIMEOUT" if res.timed_out else "TOOLCHAIN_MISSING" if res.returncode == 127 else "BUILD_FAILED", f"Build {'timed out' if res.timed_out else 'failed'} ({tag}):\n{res.tail()}")


@reports_failures
def project_energy(
    language: Annotated[Language, typer.Argument(help="Project language")],
    project_dir: Annotated[Path, typer.Argument(help="Project root directory")],
    build_cmd: Annotated[str, typer.Option("--build-cmd", "-b", help="Build command (e.g., 'mvn package -DskipTests')")] = "",
    run_cmd: Annotated[str, typer.Option("--run-cmd", "-r", help="Run command (e.g., 'java -jar target/benchmarks.jar')")] = "",
    source_glob: Annotated[Optional[List[str]], typer.Option("--source-glob", "-s", help="Source file glob pattern (repeatable)")] = None,
    granularity: Annotated[Granularity, typer.Option("--granularity", "-g", help="Instrumentation level of the probe pass")] = Granularity.fine,
    cores: Annotated[str, typer.Option("--cores", help="CPUs the workload is pinned to (e.g. '0-7'); NEMB's sampler runs outside them. The run command must not pin CPUs itself")] = "",
    repeat: Annotated[int, typer.Option("--repeat", "-n", help="Measurement repetitions")] = 1,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    no_cleanup: Annotated[bool, typer.Option("--no-cleanup", help="Keep the temporary instrumented copy (a --workdir is always kept)")] = False,
    output_dir: Annotated[Optional[Path], typer.Option("--output", "-o", help="Output directory for results and logs/")] = None,
    sync_device: Annotated[str, typer.Option("--sync-device", help=(
        "Accelerator to synchronise at every probe of the probe pass (python: cuda). Kernel launches are asynchronous, so without this "
        "a frame's interval covers launch time only and GPU energy lands outside every function. With it, "
        "torch.cuda.synchronize() runs before each enter/exit timestamp, so a frame owns the device work it launched. "
        "Costs one device drain per probe (no CPU/GPU overlap): wall time and total energy of the profiled run differ "
        "from an unsynchronised run. Fails if no synchronisation ran. Off by default."))] = "",
    min_attribution_pct: Annotated[float, typer.Option("--min-attribution-pct", help=(
        "Floor for attribution_pct (project functions' self energy / run energy). Below it the result carries an "
        "attribution_warning: per-function shares are relative to the attributed energy only and are not meaningful."))] = 25.0,
    sensors: Annotated[Optional[List[SensorType]], typer.Option("--sensors", help="Sensors summed into the energy (default: measurement.default_sensors)")] = None,
    workdir: Annotated[Optional[Path], typer.Option("--workdir", help="Directory for the instrumented copy (must be empty or absent; kept afterwards). Default: a temporary directory under project.copy.workdir_root")] = None,
    select: Annotated[str, typer.Option("--select", help="Functions the probe pass instruments: all, or sampled (those the sampled pass found, down to project.selection)")] = "all",
    functions_file: Annotated[Optional[Path], typer.Option("--functions", help="File of record names (one per line) the probe pass instruments (with --select sampled: their intersection)")] = None,
    basis: Annotated[str, typer.Option("--basis", help="Primary basis per function: sampled, probe (every probed function) or auto (the attribution.basis_rule); default attribution.default_basis. probe and auto add an instrumented probe pass")] = "",
    launcher: Annotated[str, typer.Option("--launcher", help="Where the workload runs: local or docker (launchers.*); default launchers.default")] = "",
    overhead_check: Annotated[bool, typer.Option("--overhead-check", help="Add a probe pass and compare its measured overhead with the predicted one (OVERHEAD_* flags)")] = False,
):
    """Profile a project's energy consumption with per-function attribution.

    The project is copied (reflink where possible) and everything runs in the copy; the original is never written.
    1. DISCOVER: find and analyze the copy's source files.
    2. SAMPLED PASS (always): build, run the uninstrumented workload under a timed stack sampler while one NEMB series is
       recorded, split each counter interval's energy over the samples in it.
    3. PROBE PASS (--basis probe|auto, --overhead-check): instrument the selected functions, rebuild, run.
    Every function reports both bases and the primary one (--basis).

    Examples:
    - codegreen project java ./my-project --build-cmd "mvn package -DskipTests"
      --run-cmd "java -jar target/benchmarks.jar" --cores 0-7
    - codegreen project python ./src --run-cmd "python main.py" --basis auto --select sampled
    """
    from codegreen.analysis import line_sampling
    from codegreen.instrumentation.language_engine import LanguageEngine

    def fail(code: str, msg: str):
        raise ProjectFailure(code, msg)

    clock = report_clock()
    given, origin = project_dir.absolute(), project_dir.resolve()
    if not origin.exists():
        fail("PROJECT_NOT_FOUND", f"Project directory not found: {origin}")
    cfg, vcfg = load_config(), _measurement_cfg()
    pcfg, acfg = cfg["measurement"]["project"], cfg["attribution"]
    basis, launcher = basis or acfg["default_basis"], launcher or cfg["launchers"]["default"]
    if basis not in attribution.BASES:
        fail("INVALID_ARGUMENT", f"--basis must be one of {attribution.BASES}")
    if select not in ("all", "sampled"):
        fail("INVALID_ARGUMENT", "--select must be all or sampled")
    avail = LAUNCHERS.get(launcher).probe()
    if not avail.available:
        fail("LAUNCHER_UNAVAILABLE", f"launcher {launcher} unavailable: {avail.reason}")
    probing = basis != "sampled" or overhead_check
    if (select != "all" or functions_file) and not probing:
        fail("INVALID_ARGUMENT", "--select sampled and --functions choose what the probe pass instruments: add --basis auto|probe or --overhead-check")
    if probing and launcher != "local":
        fail("INVALID_ARGUMENT", f"the probe pass runs the NEMB library inside the workload and is not supported with launcher {launcher}; use --basis sampled")
    if not run_cmd:
        fail("INVALID_ARGUMENT", "--run-cmd is required (the command to execute the benchmark)")
    lang_cfg = _load_language_config(language.value)
    proj_cfg = lang_cfg.get("project_config", {})
    if sync_device and sync_device not in proj_cfg.get("device_sync", []):
        fail("INVALID_ARGUMENT", f"--sync-device {sync_device!r} unsupported for {language.value}; supported: {proj_cfg.get('device_sync', [])}")
    if sync_device and not probing:
        fail("INVALID_ARGUMENT", "--sync-device synchronises at probes: add --basis auto|probe")
    if not _NEMBBackend().is_available():
        fail("NEMB_UNAVAILABLE", "codegreen project needs the NEMB native measurement library, which this install lacks (a source build without cmake and a C++ "
             "compiler installs Python-only). Install a prebuilt wheel or reinstall with cmake and a compiler available.")
    if output_dir:
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
    logs = output_dir / "logs" if output_dir else None
    if logs:
        logs.mkdir(exist_ok=True)
    art = output_dir or Path(tempfile.mkdtemp(prefix="codegreen-out-"))
    pin = export_cores(cores, run_cmd) if cores else ""
    _select_providers(os.environ, sensors, vcfg)
    try:
        project_dir = make_copy(origin, workdir.resolve() if workdir else None, proj_cfg, pcfg["copy"])
    except RuntimeError as e:
        fail("COPY_FAILED", str(e))
    plain_dir = None
    roots = {str(given), str(origin)}
    path_rewrites = {r: str(project_dir) for r in sorted(roots)}
    build_cmd, run_cmd = (rewrite_paths(t, roots, str(project_dir)) for t in (build_cmd, run_cmd))
    source_glob = [rewrite_paths(g, roots, str(project_dir)) for g in source_glob] if source_glob else None
    wanted = {ln.strip() for ln in functions_file.read_text().splitlines() if ln.strip()} if functions_file else None
    if not json_output:
        console.print(f"  Instrumenting a copy: {project_dir} (the original is not written)")
    prev = {s: signal.signal(s, lambda n, f: (_ for _ in ()).throw(SystemExit(128 + n))) for s in (signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM))}
    try:
        extensions = set(lang_cfg.get("extensions", []))
        source_patterns = list(source_glob) if source_glob else proj_cfg.get("source_patterns", [f"**/*{lang_cfg['extensions'][0]}"])
        if not build_cmd:
            for bs_name, bs_cfg in proj_cfg.get("build_systems", {}).items():
                if bs_cfg.get("detect") and (project_dir / bs_cfg["detect"]).exists():
                    build_cmd = bs_cfg.get("build_cmd", "")
                    if bs_cfg.get("wrapper") and (project_dir / bs_cfg["wrapper"]).exists():
                        build_cmd = build_cmd.replace(bs_name, f"./{bs_cfg['wrapper']}")
                    if not json_output:
                        console.print(f"  Auto-detected build system: {bs_name} ({build_cmd})")
                    break

        # ---- DISCOVER
        if not json_output:
            console.print("\n[bold cyan]Phase 1: Discovering source files...[/bold cyan]")
        found = set()
        for pattern in source_patterns:
            if Path(pattern).is_absolute():
                if not Path(pattern).is_relative_to(project_dir):
                    fail("INVALID_ARGUMENT", f"--source-glob {pattern} is outside {origin}")
                pattern = str(Path(pattern).relative_to(project_dir))
            found.update(f for f in project_dir.rglob(pattern.removeprefix("**/")) if f.is_file() and f.suffix in extensions)
        if not found and source_glob:
            fail("NO_SOURCE_FILES", f"--source-glob {list(source_glob)} matched no {language.value} files in {origin}")
        if not found:
            found = {f for ext in extensions for f in project_dir.rglob(f"*{ext}")}
        excluded = [[s for s in pat.replace("**", "").strip("/").split("/") if s and "*" not in s] for pat in proj_cfg.get("exclude_patterns", [])]

        def excluded_path(f: Path) -> bool:
            parts = f.relative_to(project_dir).parts
            return any(seg and any(list(parts[i:i + len(seg)]) == seg for i in range(len(parts) - len(seg) + 1)) for seg in excluded)
        guard = set(lang_cfg.get("instrumentation_config", {}).get("runtime_guard_files", []))
        source_files = sorted(f for f in found if f.is_file() and not excluded_path(f) and f.name not in guard)
        if not source_files:
            fail("NO_SOURCE_FILES", f"No {language.value} source files found matching {source_patterns}")
        if not json_output:
            console.print(f"  Found {len(source_files)} source files")
        engine = LanguageEngine()
        analysis_results, skipped_files, skipped_functions, total_points = {}, [], [], 0
        for src_file in source_files:
            try:
                code = src_file.read_text(encoding="utf-8", errors="replace")
                result = engine.analyze_code(code, language.value, filename=str(src_file))
                skipped_functions += [{"file": str(src_file), **s} for s in result.metadata.get("skipped_functions", [])]
                if not result.success:
                    skipped_files.append({"file": str(src_file), "reason": result.error})
                elif result.instrumentation_points:
                    pts = result.instrumentation_points
                    analysis_results[src_file] = {"code": code, "all": list(pts), "points": _filter_main_entry_points(pts, language.value) if granularity == Granularity.coarse else pts, "result": result}
                    total_points += len(analysis_results[src_file]["points"])
            except Exception as e:
                skipped_files.append({"file": str(src_file), "reason": f"{type(e).__name__}: {e}"})
        if not json_output:
            console.print(f"  Instrumentable files: {len(analysis_results)}/{len(source_files)}; points: {total_points}")
            if skipped_files:
                console.print(f"  [yellow]Analysis failed for {len(skipped_files)} files (first: {skipped_files[0]['file']}: {skipped_files[0]['reason']})[/yellow]")
            if skipped_functions:
                console.print(f"  [yellow]Not instrumented: {len(skipped_functions)} functions cannot hold a frame (first: {skipped_functions[0]['function']}: {skipped_functions[0]['reason']})[/yellow]")
        for d in (*skipped_files, *skipped_functions):
            d["file"] = rewrite_paths(d["file"], [str(project_dir)], str(origin))
        if not analysis_results:
            fail("NO_INSTRUMENTABLE_CODE", "No instrumentable code found")
        _disambiguate_records(analysis_results, project_dir, lang_cfg["instrumentation_config"].get("record_name_field"))
        func_meta = _function_meta(d["all"] for d in analysis_results.values())
        entries, rec_file, checkpoint_id_to_file = [], {}, {}
        for src_file, d in analysis_results.items():
            rel = src_file.relative_to(project_dir).as_posix()
            for p in d["all"]:
                if p.type == "function_enter" and p.name:
                    name = p.metadata.get("record_name", p.name)
                    entries.append((name, p.name, rel, p.metadata.get("decl_line")))
                    rec_file[name] = str(origin / rel)
                    checkpoint_id_to_file[p.id] = str(src_file)
        index = sampled.FunctionIndex(entries, project_dir, lang_cfg["extensions"], line_sampling.settings(language.value))
        if wanted and (unknown := wanted - set(rec_file)):
            fail("INVALID_ARGUMENT", f"--functions names unknown record(s): {sorted(unknown)[:5]}")
        base_env, iso_warn = isolation(proj_cfg, dict(os.environ))
        norm = line_sampling.frame_parser(language.value)

        # ---- SAMPLED PASS
        if not json_output:
            console.print("\n[bold cyan]Phase 2: Sampled pass (uninstrumented)...[/bold cyan]")
        if build_cmd:
            build(build_cmd, project_dir, base_env, logs, "build_plain")
        sruns = []
        for run_idx in range(repeat):
            try:
                rec = sampled.run_sampled(language.value, run_cmd, cwd=str(project_dir), env=base_env, out_dir=(art if launcher == "local" else project_dir / ".codegreen_out") / f"sampled_{run_idx}",
                                          cores=pin, sensors=sensors, launcher=launcher, timeout=timeout_s("project", "run_timeout_s"), log_dir=logs)
            except RuntimeError as e:
                fail("SAMPLER_UNAVAILABLE" if isinstance(e, sampled.SamplerUnavailable) else "SAMPLED_RUN_FAILED", str(e))
            idle, reason = load_idle(sampler=rec["sampler"], samplers="parent", headline=rec["cpu_domains"])
            idle_w = sum(idle[d]["mean_w"] for d in rec["cpu_domains"]) if idle and all(d in idle for d in rec["cpu_domains"]) else None
            split, idle_warn = idle_split(idle, reason, rec["domains"], rec["wall_s"], rec["headline"])
            att = sampled.attribute(rec["cpu"], rec["wall"], rec["series"], idle_w, norm, index)
            sruns.append({**rec, "att": att, "idle": idle, "idle_w": idle_w, "split": split, "idle_warn": idle_warn})
            if run_idx < repeat - 1:
                time.sleep(pcfg["cooldown_s"])
        picked = select_sampled(sruns[0]["att"]["sampled"], pcfg["selection"]) if select == "sampled" else None
        chosen = (picked & wanted if wanted is not None else picked) if picked is not None else wanted

        # ---- PROBE PASS
        pruns, instrumented_count, plains, probed, overrun = [], 0, [], set(), None
        if probing:
            if overhead_check:
                try:
                    plain_dir = make_copy(origin, None, proj_cfg, {**pcfg["copy"], "workdir_root": str(project_dir.parent)} if workdir else pcfg["copy"])
                except RuntimeError as e:
                    fail("COPY_FAILED", str(e))
                plain_build, plain_cmd = (rewrite_paths(t, {str(project_dir)}, str(plain_dir)) for t in (build_cmd, run_cmd))
                if build_cmd:
                    build(plain_build, plain_dir, base_env, logs, "build_overhead_plain")
            if not json_output:
                console.print("\n[bold cyan]Phase 3: Probe pass (instrumented)...[/bold cyan]")
            injected, probed = {}, set()
            for src_file, d in analysis_results.items():
                pts = d["points"] if chosen is None else keep_functions(d["all"], chosen)
                if not any(p.type == "function_enter" for p in pts):
                    continue
                ns = d["result"].metadata.get("normalised_source", d["code"])
                text = engine.instrument_code(ns, pts, language.value, pre_normalised_source=ns)
                if text and text != ns:
                    inside(src_file, project_dir)
                    src_file.write_text(_rewrite_instrumented_for_standalone(text, proj_cfg.get("runtime_injection", {})), encoding="utf-8")
                    injected[src_file] = d["code"]
                    probed |= {p.metadata.get("record_name", p.name) for p in pts if p.type == "function_enter"}
            instrumented_count = len(injected)
            if not injected:
                fail("NO_PROBED_FUNCTIONS", "the probe pass instruments no function (selection empty)")
            _inject_project_runtime(proj_cfg, injected, project_dir)
            if build_cmd:
                build(build_cmd, project_dir, base_env, logs, "build_probe")
            _, nemb_lib_dir = _get_c_runtime_paths()
            run_env = {**_runtime_env(proj_cfg), **base_env}
            run_env.setdefault("CODEGREEN_INSTALL_DIR", str(Path(__file__).resolve().parents[2]))
            run_env.setdefault("CODEGREEN_CONFIG", str(get_config_path()))
            run_env.update(CODEGREEN_EMIT_RESULT="1", CODEGREEN_LIB_PATH=str(nemb_lib_dir))
            run_env.pop("CODEGREEN_SYNC_DEVICE", None)
            if sync_device:
                run_env["CODEGREEN_SYNC_DEVICE"] = sync_device
            run_env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(nemb_lib_dir), os.environ.get("LD_LIBRARY_PATH")]))
            n_pairs = max(repeat, pcfg["overhead"]["runs"]) if overhead_check else repeat
            def plain() -> None:
                try:
                    plains.append(sampled.plain_run(plain_cmd, plain_dir, base_env, pin, logs, pcfg["overhead"]["harnesses"], art))
                except RuntimeError as e:
                    fail("PLAIN_RUN_FAILED", str(e))
            for run_idx in range(n_pairs):
                if overhead_check and run_idx % 2 == 0:
                    plain()
                backend = _get_energy_backend()
                backend.cores, backend.log_dir, backend.launcher = pin, logs, launcher
                gpu = GpuWatch(backend._load() if isinstance(backend, _NEMBBackend) else None)
                scratch = Path(tempfile.mkdtemp(prefix="codegreen-probe-"))
                checkpoint_file, sum_file, progress = scratch / "cp.txt", scratch / "cp.sum", scratch / "progress.json"
                checkpoint_file.touch()
                sum_file.touch()
                expected = sruns[min(run_idx, repeat - 1)]["wall_s"]
                backend.watch = CapWatch(gpu, progress, expected, pcfg["cap"]["early_check_s"], pcfg["cap"]["max_wall_factor"])
                if expected is not None:
                    run_env["CODEGREEN_BUFFER_SIZE"] = str(probe_buffer(expected, cfg))
                try:
                    run_result, total_energy_j, wall_time = backend.run_project(
                        sampled.harnessed(run_cmd, plains[-1] if plains else None, pcfg["overhead"]["harnesses"], scratch / "harness.json"), str(project_dir), str(checkpoint_file),
                        {**run_env, "CG_CP_CHECKPOINT_FILE": str(sum_file), pcfg["cap"]["progress_file_env"]: str(progress)}, timeout=timeout_s("project", "run_timeout_s"))
                except RuntimeError as e:
                    if not backend.watch.tripped:
                        fail("PROBE_RUN_FAILED", str(e))
                if (trip := backend.watch.tripped) and "wall_s" in trip:
                    if basis == "auto" and not overhead_check:   # the sampled basis stands alone, the report says why
                        overrun, pruns, probed = trip, [], set()
                        break
                    fail("PROBE_OVERRUN", f"PROBE_OVERRUN: {trip}; the probe run was stopped. Instrument fewer functions (--select sampled, --functions)")
                if trip:
                    fail("CHECKPOINT_CAP_PREDICTED", f"CHECKPOINT_CAP_PREDICTED: {trip}; the run was stopped. Instrument fewer functions (--select sampled, --functions)")
                domains = backend.get_last_domain_breakdown()
                policy = sensors_policy(sensors, gpu, gpu_domains(domains))
                out_text, err_text = (b.decode("utf-8", errors="replace") if isinstance(b, bytes) else (b or "") for b in (run_result.stdout, run_result.stderr))
                func_data, meta_recs, v2 = {}, [], []
                blocks = nemb_result_blocks(out_text)
                seen = _replay_checkpoint_events(itertools.chain(_stderr_checkpoint_events(str(checkpoint_file), func_data, meta_recs, v2),
                                                                _stderr_checkpoint_events(str(sum_file), func_data, meta_recs, v2)), func_data)
                sampler, validities, nemb_cps, peak = None, [], None, 0
                calibrations = [m.get("calibration") for m in meta_recs]
                cpu_res = [(m.get("probe") or {}).get("process_cpu_resolution_ns") for m in meta_recs]
                run = {"returncode": run_result.returncode}
                stderr_tail = checkpoint_file.read_text(errors="replace")[-500:]
                if func_data:
                    sampler = _poller_sampler(meta_recs) if meta_recs else None
                    processes = len({r["pid"] for r in v2}) or len(meta_recs) or 1
                    validities.append(with_headline(measurement_validity(None, sampler, {**run, "failure": _extract_failure_reason(stderr_tail) if run_result.returncode else ""}, vcfg),
                                                     None, sampler, vcfg, headline_set(sampler, policy)))
                else:
                    for b in sorted(blocks, key=lambda b: -len(b.get("measurements", [])) - len((b.get("probe") or {}).get("sums", []))):
                        bs, own, bpeak = b.get("sampler"), {}, 0
                        gone = policy_gone(bs, policy)
                        if b.get("probe"):
                            cps, bpeak = b["probe"]["window"] or [], b["probe"]["peak_threads"]
                            lost = {p["name"] for p in (bs or {}).get("providers", []) if p["lost"]}
                            pb = without_providers_probe(b["probe"], gone | lost | set(window_excluded_providers(cps, bs, vcfg, headline_set(bs, policy))))
                            sums = probe_sums(pb["sums"], checkpoint_id_to_file)
                            fold_probe_sums(sums, own)
                            v2 += sums
                            seen |= {(r["name"], r["checkpoint_id"]) for r in sums}
                            calibrations.append(pb.get("calibration"))
                        else:
                            cps = b.get("measurements", [])
                            drop = gone | set(window_excluded_providers(cps, bs, vcfg, headline_set(bs, policy)))
                            seen |= _replay_checkpoint_events(_checkpoint_events(exclude_providers(cps, drop), checkpoint_id_to_file), own, (bs or {}).get("gap_indices", ()))
                        for n, d in own.items():
                            m = func_data.setdefault(n, {k: v if isinstance(v, bool) else 0 for k, v in d.items()})
                            for k, v in d.items():
                                m[k] = (m[k] or v) if isinstance(v, bool) else min(m[k], v) if k == "min_window_samples" and k in m else m[k] + v
                        nemb_cps = nemb_cps if nemb_cps is not None else cps
                        sampler, peak = sampler or b.get("sampler"), max(peak, bpeak)
                        validities.append(with_headline(b.get("validity") or measurement_validity(cps, bs, {**run, "failure": ""}, vcfg, bpeak), cps, bs, vcfg, headline_set(bs, policy)))
                    processes = len(blocks)
                if not func_data:
                    fail("NO_CHECKPOINTS", f"No checkpoint records captured from {total_points} instrumented points (exit {run_result.returncode}).\n{stderr_tail}")
                score = sampled.harness_score(plains[-1] if plains else None, pcfg["overhead"]["harnesses"], scratch / "harness.json")
                loaded = {int(f.name.rsplit(".", 1)[1]) for f in scratch.glob(f"{progress.name}.*")} | {r["pid"] for r in v2}
                if output_dir and no_cleanup:
                    shutil.copy2(checkpoint_file, output_dir / f"checkpoints_run{run_idx}.txt")
                    shutil.copy2(sum_file, output_dir / f"checkpoints_run{run_idx}.sum")
                shutil.rmtree(scratch, ignore_errors=True)
                if sync_device and not _device_sync_count(out_text):
                    fail("SYNC_DEVICE_UNUSED", f"--sync-device {sync_device}: no device synchronisation ran in the profiled run (the workload never initialised {sync_device}); attribution would be unsynchronised.")
                total_energy_j -= sum(domains.get(d, 0.0) for d in policy["gpu_excluded"])
                validity = _merge_validity(*validities, _validity(_run_reasons({**run, "failure": _extract_failure_reason(stderr_tail) if run_result.returncode else ""}), {}))
                validity = _merge_validity(validity, probe_excess(v2, func_data, total_energy_j))
                sensor_warnings(validity, policy, backend.launch_warnings)
                pids = {s[1][0] for s in sruns[min(run_idx, repeat - 1)]["cpu"].samples}
                if len(pids) > processes:
                    validity["warnings"]["CHILDREN_WITHOUT_PROBES"] = f"{len(pids)} processes ran in the sampled pass but {processes} reported probes: the others' functions have no probe record"
                idle, reason = load_idle(sampler=sampler, samplers="parent+java_poller" if meta_recs else "parent+child", headline=headline_domains(domains, policy))
                pruns.append({"func_data": func_data, "v2": v2, "meta": meta_recs, "sampler": sampler, "validity": validity, "seen": seen, "total_energy_j": total_energy_j,
                              "wall_s": wall_time, "domains": domains, "policy": policy, "nemb_cps": nemb_cps, "stderr_tail": stderr_tail, "returncode": run_result.returncode,
                              "res_ns": resolution_ns(sampler, validity) if sampler else None, "cpu_ns": run_result.cpu_ns, "score": score,
                              "idle_w": sum(idle[d]["mean_w"] for d in headline_domains(domains, policy) if d in idle) if idle else None, "idle_warn": idle_split(idle, reason, domains, wall_time, headline_domains(domains, policy))[1],
                              "processes": processes, "own_cpu_ns": sampled.own_cpu_ns(meta_recs, blocks, loaded), "sampled_processes": len(pids), "calibrations": calibrations, "cpu_resolutions": cpu_res, "cap_check": "checked" if backend.watch.seen else "unavailable"})
                if overhead_check and run_idx % 2 == 1:
                    plain()
                if run_idx < n_pairs - 1:
                    time.sleep(pcfg["cooldown_s"])
            for name, cp_id in {x for p in pruns for x in p["seen"]}:
                if cp_id in checkpoint_id_to_file:
                    rec_file[name] = str(origin / Path(checkpoint_id_to_file[cp_id]).relative_to(project_dir))

        # ---- REPORT
        if overrun:
            basis = "sampled"
        all_runs = []
        for run_idx, s in enumerate(sruns):
            all_runs.append(sampled.run_report(run_idx, s, pruns[run_idx] if pruns else None, plains, pruns, basis=basis, index=index, rec_file=rec_file,
                                                func_meta=func_meta, analysed={str(origin / f.relative_to(project_dir)) for f in analysis_results}, min_attribution_pct=min_attribution_pct,
                                                classify=lambda r, i, e, c, ef: _classify_hotspot_verdict(self_ratio=r, inc_pct=i, exc_pct=e, calls=c, efficiency_ratio=ef, config=cfg),
                                                vcfg=vcfg, iso_warn=iso_warn, pcfg=pcfg, launcher=launcher, sync_device=sync_device, pinned=bool(pin), probed=probed))
        def tag(r: Dict, key: str) -> Dict[str, str]:
            return {k: f"run {r['run_idx']}: {t}" for k, t in r["validity"][key].items()}
        validity = _merge_validity(*({"detail": tag(r, "detail"), "warnings": tag(r, "warnings")} for r in all_runs),
                                   *([_validity({}, {"PROBE_OVERRUN": f"the probe run passed {overrun['max_wall_factor']}x the sampled run's {overrun['expected_wall_s']:.1f} s and was stopped; every function has the sampled basis"})] if overrun else []))
        last = all_runs[-1]
        hotspots = list(last["functions"].items())
        meta = report_meta("project", clock, "ok" if validity["status"] == "valid" else "failed", extras={
            "build_cmd": build_cmd, "run_cmd": run_cmd, "cores": cores or None, "log_dir": str(logs) if logs else None, "launcher": launcher,
            "copy": str(project_dir), "copy_kept": workdir is not None or no_cleanup, "path_rewrites": path_rewrites})
        avg_energy = sum(r["total_energy_j"] for r in all_runs) / len(all_runs)
        ok = validity["status"] == "valid"
        reasons = validity["reasons"]
        document = {"schema_version": schema_version("project"), "meta": meta, "validity": validity, "basis": basis, "runs": all_runs,
                    "hotspots": [{"rank": i + 1, "function": n, **d} for i, (n, d) in enumerate(hotspots)]}
        full = {"success": ok,
                **({} if ok else {"error": f"invalid_measurement: {','.join(reasons)}", "failure": {"code": "SOURCE_NOT_EXERCISED" if "SOURCE_NOT_EXERCISED" in reasons else reasons[0], "reasons": reasons}}),
                "project": str(origin), "language": language.value, "source_files": len(source_files), "instrumented_files": instrumented_count, "total_points": total_points,
                "skipped_functions": skipped_functions, "skipped_files": skipped_files, "sync_device": sync_device, "total_energy_j": round(avg_energy, 4),
                "window_energy_j": round(sum(r["window_energy_j"] for r in all_runs) / len(all_runs), 4), "energy_note": ENERGY_NOTE,
                "attribution_pct": last["attribution_pct"], "attribution_warning": last["attribution_warning"], "overhead": last.get("overhead"), **document}
        if json_output:
            print(json.dumps(full, indent=2))
        else:
            console.print("\n[bold green]Results[/bold green]")
            console.print(f"  Total energy: {avg_energy:.2f} J (avg over {len(all_runs)} runs); attributed: {last['attributed_energy_j']:.2f} J{'' if last['energy_unit'] == 'dyn_j' else ' (idle not subtracted)'} ({last['attribution_pct']}%); basis {basis}")
            if last["attribution_warning"]:
                console.print(f"  [yellow]WARNING {last['attribution_warning']['message']}[/yellow]")
            console.print("\n[bold]Top hotspots by self energy:[/bold]")
            console.print(f"  {'Rank':<5} {'Function':<35} {'Self%':>7} {'Incl%':>7} {'Self':>6} {'Verdict':>8} {'Basis':>8} {'Calls':>8}")
            console.print("  " + "-" * 100)
            dash = lambda v, f: f.format(v) if v is not None else "-"
            for i, (n, d) in enumerate(hotspots[:pcfg["console_top_n"]]):
                console.print(f"  {i + 1:<5} {n:<35} {dash(d['exclusive_pct'], '{:.1f}%'):>7} {dash(d['energy_pct'], '{:.1f}%'):>7} {dash(d['self_ratio'], '{:.2f}'):>6} {d['verdict']:>8} {d['primary_basis'] or '-':>8} {dash(d['calls'], '{}'):>8}")
            _print_validity(validity)
        if output_dir:
            (output_dir / "project_results.json").write_text(json.dumps(full, indent=2))
            if not json_output:
                console.print(f"\n  Results saved to: {output_dir / 'project_results.json'}")
        if validity["status"] != "valid" and vcfg["fail_on_invalid"]:
            raise typer.Exit(3)
    finally:
        for s, h in prev.items():
            signal.signal(s, h)
        if output_dir is None:
            shutil.rmtree(art, ignore_errors=True)
        if plain_dir is not None:
            shutil.rmtree(plain_dir, ignore_errors=True)
        if workdir is None and not no_cleanup:
            shutil.rmtree(project_dir, ignore_errors=True)
        elif not json_output:
            console.print(f"\n  [yellow]Instrumented copy kept: {project_dir}[/yellow]")
