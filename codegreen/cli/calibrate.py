"""The calibrate command: idle power per energy domain, and the dynamic/static split of a measured energy."""

import bisect
import contextlib
import json
import math
import os
import signal
import socket
import statistics
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, Tuple
from rich.console import Console
import typer
from codegreen.cli.backends import SensorType, _NEMBBackend, _select_providers
from codegreen.cli.common import _load_language_config, child_env, console, load_config
from codegreen.cli.launcher import _get_runtime_source_dir, _runtime_env
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import Session, _domain_topology, _get_nemb_client, _measurement_cfg, _own_run_id, _provider_domains, schema_version

calibrate_app = typer.Typer(help="Calibrate host constants (idle power) used to split measured energy into dynamic and static.",
                            rich_markup_mode="rich")
CPU_DIR = Path("/sys/devices/system/cpu")

def read_first(*paths: Path) -> Optional[str]:
    for p in paths:
        if p.exists():
            return p.read_text().strip()
    return None

def busy_cpu_seconds() -> float:
    """Host CPU seconds spent busy so far: user+nice+system+irq+softirq+steal of /proc/stat's aggregate line."""
    f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    return (f[0] + f[1] + f[2] + f[5] + f[6] + f[7]) / os.sysconf("SC_CLK_TCK")

def host_state() -> Dict[str, Any]:
    """Governor(s), turbo and C-state policy: the conditions an idle power is only valid under."""
    govs = sorted({p.read_text().strip() for p in CPU_DIR.glob("cpu[0-9]*/cpufreq/scaling_governor")})
    no_turbo = read_first(CPU_DIR / "intel_pstate/no_turbo")
    boost = read_first(CPU_DIR / "cpufreq/boost")
    cpuidle = [read_first(CPU_DIR / "cpuidle" / n) for n in ("current_driver", "current_governor")]
    return {"governor": ",".join(govs) or None,
            "turbo": None if no_turbo is None and boost is None else (no_turbo == "0" if no_turbo is not None else boost == "1"),
            "cstate_policy": "/".join(c for c in cpuidle if c) or None}

def coordinator_interval_ms() -> int:
    return load_config()["measurement"]["nemb"]["coordinator"]["measurement_interval_ms"]

def block_means(ts: List[Dict[str, Any]], domains: List[str], block_s: float) -> Dict[str, List[float]]:
    """Mean power (W) of each consecutive block_s-long block of a session time series (cumulative domain_j at the
    readings nearest the block boundaries), per domain. Raises when the sampler interval is too coarse for the blocks."""
    t = [r["t_ns"] for r in ts]
    n = int((t[-1] - t[0]) / (block_s * 1e9))
    idx = [min(bisect.bisect_left(t, t[0] + b * block_s * 1e9), len(t) - 1) for b in range(n + 1)]
    if len(set(idx)) != len(idx):
        raise RuntimeError(f"sampler readings are sparser than calibration.block_s ({block_s} s)")
    return {d: [(ts[j]["domain_j"][d] - ts[i]["domain_j"][d]) / ((t[j] - t[i]) / 1e9) for i, j in zip(idx, idx[1:])] for d in domains}

def trend(blocks: List[float], k: float) -> Tuple[float, float]:
    """(mean of the first half of the blocks minus the mean of the second, its k-sigma bound from the blocks' variance):
    a difference beyond the bound means the idle power drifted during the probe (not stationary)."""
    h = len(blocks) // 2
    return statistics.mean(blocks[:h]) - statistics.mean(blocks[-h:]), k * math.sqrt(statistics.variance(blocks) * (1 / h + 1 / h))

@contextlib.contextmanager
def child_sampler():
    """A process hosting its own NEMB sampler for the length of the block, as the child of `project` and `measure` does. It
    belongs to this process's run (this process's run id), so the probe session never sees it as a competing measurement."""
    _get_nemb_client()
    run_id = _own_run_id()
    code = ("import time\nfrom codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt\n"
            "rt._get_nemb_client().mark_checkpoint('enter:idle:a')\nprint('ready', flush=True)\ntime.sleep(3600)\n")
    root = str(Path(__file__).resolve().parent.parent.parent)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                            env=child_env({**os.environ, "PYTHONPATH": root + os.pathsep + os.environ.get("PYTHONPATH", "")}, run_id))
    try:
        if proc.stdout.readline().strip() != b"ready":
            raise RuntimeError("the child sampler process did not start")
        yield
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

JAVA_IDLE = ("public class Idle {\n    public static void main(String[] a) throws Exception {\n"
             "        codegreen.runtime.CodeGreenStandaloneRuntime.checkpoint(\"i\", \"idle\", \"enter\");\n"
             "        System.out.println(\"ready\");\n        System.out.flush();\n        Thread.sleep(Long.MAX_VALUE);\n    }\n}\n")

def java_runtime_config() -> Tuple[Dict[str, Any], Dict[str, str]]:
    """(runtime_injection, its environment) of the Java language config: the injected runtime's source and the settings
    (RAPL poll interval) its poller runs with in a `project` run."""
    proj = _load_language_config("java")["project_config"]
    return proj["runtime_injection"], _runtime_env(proj)

def poller_interval_ms() -> float:
    """The Java poller's sampling interval (measurement.java_poller.interval_ms, exported as CODEGREEN_RAPL_POLL_MS), which the
    probe pass of Java code reports as its sampler's interval."""
    return float(java_runtime_config()[1]["CODEGREEN_RAPL_POLL_MS"])

@contextlib.contextmanager
def java_poller():
    """A JVM hosting the injected Java runtime's RAPL poller, idle, for the length of the block: the load the probe pass of Java
    code puts on the host next to this process's own sampler. It belongs to this process's run, like child_sampler. Needs a JDK."""
    for tool in ("javac", "java"):
        if not shutil.which(tool):
            raise RuntimeError(f"the java_poller calibration configuration needs {tool} on PATH")
    rt, env = java_runtime_config()
    with tempfile.TemporaryDirectory(prefix="codegreen_idle_") as tmp:
        (Path(tmp) / "Idle.java").write_text(JAVA_IDLE)
        built = subprocess.run(["javac", "-d", tmp, *(str(_get_runtime_source_dir() / rt["source_dir"] / f) for f in rt["files"]), str(Path(tmp) / "Idle.java")],
                               capture_output=True, text=True)
        if built.returncode:
            raise RuntimeError(f"cannot compile the idle Java poller host: {built.stderr}")
        err = open(Path(tmp) / "stderr", "w+")
        proc = subprocess.Popen(["java", "-cp", tmp, "Idle"], stdout=subprocess.PIPE, stderr=err, start_new_session=True, env=child_env({**os.environ, **env}, _own_run_id()))
        try:
            if proc.stdout.readline().strip() != b"ready":
                err.seek(0)
                raise RuntimeError(f"the Java poller host did not start: {err.read()}")
            yield
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            err.close()

CHILD_SAMPLERS = {True: child_sampler, "java_poller": java_poller}

def configuration_interval_ms(source: str) -> int:
    """The sampler interval a command of a calibration configuration samples at: "run_path" is what `run` ends up with
    (its slow run-path interval unless a provider integrates power from the samples), "coordinator" the NEMB default."""
    if source == "run_path":
        return _NEMBBackend().slow_sampler(load_config()["measurement"]["run_path"]["sampler_interval_ms"]) or coordinator_interval_ms()
    return coordinator_interval_ms()

def measure_idle(duration_s: float, interval_ms: int, child: Any = False) -> Dict[str, Any]:
    """One calibration entry: idle power per top-level energy domain over duration_s from a session time series at
    interval_ms (with a second process hosting a sampler when child: True a NEMB sampler, "java_poller" a JVM running the
    injected runtime's poller, whose interval the entry is keyed by, as the probe pass of Java code reports it). Per domain: mean_w (mean of the block means, the one
    source of the split and the noise test), boundary_mean_w (energy / duration, kept for the consistency check), std_w
    over the sampler intervals, the long-run variance rate var_rate_w2s = Var(block-mean power) * block_s (batch means
    over calibration.block_s blocks) and the stationarity and consistency statistics. Raises when the probe has fewer
    than calibration.min_blocks blocks or the library gives no time series."""
    cfg = load_config()
    cal = cfg["calibration"]
    own0, busy0, t0 = time.process_time(), busy_cpu_seconds(), time.monotonic()
    with warnings.catch_warnings():  # the session's noise and GPU-in-total notes describe a workload, not an idle probe
        warnings.simplefilter("ignore", RuntimeWarning)
        with CHILD_SAMPLERS[child]() if child else contextlib.nullcontext():
            s = Session("idle", save_to_file=False, record_time_series=True, sample_interval_ms=interval_ms).start()
            with s.task("idle"):
                time.sleep(duration_s)
            report = s.stop()
    task = report["tasks"][0]
    wall = time.monotonic() - t0
    observed = max(0.0, (busy_cpu_seconds() - busy0 - (time.process_time() - own0)) / wall)
    ts = task["timeseries"] or []
    if len(ts) < 3:
        raise RuntimeError(f"idle probe recorded {len(ts)} sampler readings (needs a NEMB library with a time series, ABI >= 3)")
    topo = _domain_topology(task["domains"])
    top = [d for d in task["domains"] if topo[d]["top_level"]]
    block_s, k = cal["block_s"], cal["noise_k"]
    blocks = block_means(ts, top, block_s)
    n = len(next(iter(blocks.values())))
    if n < cal["min_blocks"]:
        raise RuntimeError(f"idle probe of {task['duration_s']:.0f} s has {n} blocks of {block_s} s; calibration.min_blocks is "
                           f"{cal['min_blocks']}: use --duration >= {math.ceil(cal['min_blocks'] * block_s + 2 * interval_ms / 1e3)} "
                           "(the blocks span the readings, which lose up to one sampler interval at each boundary)")
    summed = [sum(x) for x in zip(*blocks.values())]
    domains = {}
    for d in top:
        p = [(b["domain_j"][d] - a["domain_j"][d]) / ((b["t_ns"] - a["t_ns"]) / 1e9) for a, b in zip(ts, ts[1:])]
        mean = statistics.mean(blocks[d])
        boundary = task["domains"][d] / task["duration_s"]
        half, half_bound = trend(blocks[d], k)
        domains[d] = {"mean_w": mean, "boundary_mean_w": boundary, "std_w": statistics.stdev(p), "duration_s": task["duration_s"],
                      "samples": len(p), "span_s": n * block_s, "var_rate_w2s": statistics.variance(blocks[d]) * block_s, "block_s": block_s,
                      "n_blocks": n, "block_means_w": blocks[d], "half_diff_w": half, "half_bound_w": half_bound,
                      "boundary_diff_w": boundary - mean, "boundary_bound_w": k * math.sqrt(statistics.variance(blocks[d]) / n)}
    half, half_bound = trend(summed, k)
    limit = cal["idle"]["max_host_busy_cpus"]
    return {"sampler_interval_ms": poller_interval_ms() if child == "java_poller" else report["sampler"]["interval_ms"],
            "samplers": f"parent+{child}" if child == "java_poller" else "parent+child" if child else "parent",
            "providers": sorted(p["name"] for p in report["sampler"]["providers"]), "domains": domains,
            "summed": {"domains": top, "var_rate_w2s": statistics.variance(summed) * block_s, "block_s": block_s, "n_blocks": n,
                       "half_diff_w": half, "half_bound_w": half_bound},
            "quiet_check": {"max_busy_cpus": limit, "observed": round(observed, 4), "quiet": observed <= limit}}

def configuration_key(interval_ms: float, samplers: str) -> str:
    return f"{int(round(interval_ms))}ms/{samplers}"

def calibrate(duration_s: Optional[float] = None) -> Dict[str, Any]:
    """Measure idle power in every configuration calibration.configurations names (the sampler interval and the samplers
    a command runs with) and write one document to calibration.path; it is written even when the host was not quiet
    (load_idle then refuses it)."""
    cal = load_config()["calibration"]
    entries = {}
    for name, conf in cal["configurations"].items():
        if conf["child_sampler"] == "java_poller" and not all(shutil.which(t) for t in ("javac", "java")):
            Console(stderr=True).print(f"[yellow]Skipping calibration configuration {name}: it needs javac and java on PATH (reports of Java code have no idle split)[/yellow]")
            continue
        entry = measure_idle(duration_s if duration_s is not None else cal["idle"]["duration_s"],
                             configuration_interval_ms(conf["interval_source"]), conf["child_sampler"])
        key = configuration_key(entry["sampler_interval_ms"], entry["samplers"])
        if key in entries:
            raise ValueError(f"calibration configurations {name!r} and another both calibrate {key}: give them different sampler intervals or samplers")
        entries[key] = entry
    quiet = [e["quiet_check"] for e in entries.values()]
    doc = {"schema_version": schema_version("calibration"), "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "host": socket.gethostname(), **host_state(), "configurations": entries,
           "quiet_check": {"max_busy_cpus": quiet[0]["max_busy_cpus"], "observed": max(q["observed"] for q in quiet), "quiet": all(q["quiet"] for q in quiet)}}
    path = Path(cal["path"]).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n")
    return doc

def load_idle(max_age_h: Optional[float] = None, sampler: Optional[Dict[str, Any]] = None, samplers: str = "parent", headline: Optional[List[str]] = None) -> Tuple[Optional[Dict[str, Dict[str, Any]]], Optional[str]]:
    """(per-domain idle {domain: {mean_w, var_rate_w2s, block_means_w, ...}}, None) of the calibration entry for this
    measurement's configuration (the report's sampler interval_ms, default the coordinator's, and the samplers it ran
    with), or (None, "<status>: <detail>") when the calibration is missing, stale (older than max_age_h, default
    calibration.idle.max_age_h), from another host, taken under another governor/turbo/C-state policy, has no entry for
    the configuration or one for other providers, was unquiet (the host was busier than calibration.idle.max_host_busy_cpus),
    lacks calibration.min_blocks blocks of variance data, drifted (nonstationary: the halves of the probe differ beyond
    k sigma) or is inconsistent (the boundary mean differs from the block-mean beyond k sigma). Idle power is never assumed.
    headline lists the domains the measurement's headline energy rests on: these checks (the provider match included: the
    providers of the headline domains must be among those calibrated) judge only them, and a domain outside it that fails
    one is left out of the result (its split is then null with a warning), never invalidating the rest."""
    cfg = load_config()["calibration"]
    path = Path(cfg["path"]).expanduser()
    if not path.exists():
        return None, f"missing: no calibration at {path}; run `codegreen calibrate idle` or `codegreen run --idle-probe`"
    doc = json.loads(path.read_text())
    age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(doc["timestamp"])).total_seconds() / 3600
    limit = max_age_h if max_age_h is not None else cfg["idle"]["max_age_h"]
    if age_h > limit:
        return None, f"stale: calibration is {age_h:.1f} h old (limit {limit} h)"
    if doc["host"] != socket.gethostname():
        return None, f"host_mismatch: calibrated on {doc['host']}, running on {socket.gethostname()}"
    now = host_state()
    changed = {k: (doc[k], now[k]) for k in now if doc[k] != now[k]}
    if changed:
        return None, f"policy_mismatch: governor/turbo/C-state changed since the calibration {changed}"
    interval = sampler["interval_ms"] if sampler else coordinator_interval_ms()
    key = configuration_key(interval, samplers)
    entry = doc["configurations"].get(key)
    if entry is None:
        return None, f"configuration_missing: no calibration for {key} (has {sorted(doc['configurations'])}); run `codegreen calibrate idle`"
    if sampler and "providers" in sampler:
        run = sorted(p["name"] for p in sampler["providers"] if headline is None or set(_provider_domains(p)) & set(headline))
        if not set(run) <= set(entry["providers"]):  # the providers of the headline energy must have been calibrated; others may differ
            return None, f"provider_mismatch: calibrated with {entry['providers']}, this run's headline energy rests on {run}"
    if entry["quiet_check"]["observed"] > cfg["idle"]["max_host_busy_cpus"]:
        return None, f"unquiet: {entry['quiet_check']['observed']:.2f} CPUs busy during calibration (limit {cfg['idle']['max_host_busy_cpus']})"
    doms = {d: v for d, v in entry["domains"].items() if headline is None or d in headline}
    if any(v["n_blocks"] < cfg["min_blocks"] for v in doms.values()):
        return None, f"insufficient: the calibration has fewer than {cfg['min_blocks']} blocks; run `codegreen calibrate idle` again"
    drift = {d: round(v["half_diff_w"], 4) for d, v in doms.items() if abs(v["half_diff_w"]) > v["half_bound_w"]}
    if drift:
        return None, f"nonstationary: the idle power drifted between the halves of the calibration probe (W): {drift}"
    off = {d: round(v["boundary_diff_w"], 4) for d, v in doms.items() if abs(v["boundary_diff_w"]) > v["boundary_bound_w"]}
    if off:
        return None, f"inconsistent: boundary mean and block-mean power differ beyond the noise bound (W): {off}"
    return {d: v for d, v in entry["domains"].items() if d in doms or (v["n_blocks"] >= cfg["min_blocks"] and abs(v["half_diff_w"]) <= v["half_bound_w"] and abs(v["boundary_diff_w"]) <= v["boundary_bound_w"])}, None

def idle_split(idle: Optional[Dict[str, Dict[str, Any]]], reason: Optional[str], domain_j: Dict[str, float], wall_s: float,
               headline: Optional[List[str]] = None) -> Tuple[Optional[Dict[str, Dict[str, Optional[float]]]], Dict[str, str]]:
    """Per top-level domain {dynamic_j, static_j} = (E - P_idle*T, P_idle*T) of the measured domain energies over wall_s,
    and the warnings: IDLE_UNCALIBRATED (no usable idle, or a domain it lacks: the split is null, never an assumed
    idle; IDLE_NONSTATIONARY when the probe drifted) and DYNAMIC_BELOW_NOISE: the dynamic energy of the headline
    domains (default all) is below noise_k * sqrt(s2 * (T + T^2/T_cal)), s2 the long-run variance rate of their summed
    idle power (batch means over the calibration) and T_cal the span of its blocks: the variance of E - P_idle_hat*T,
    whose two terms are the run's own idle fluctuation and the error of the idle mean."""
    if idle is None:
        return None, {("IDLE_NONSTATIONARY" if reason.startswith("nonstationary") else "IDLE_UNCALIBRATED"): reason}
    topo, split, missing = _domain_topology(domain_j), {}, []
    for d, e in domain_j.items():
        if not topo[d]["top_level"]:
            continue
        if d not in idle:
            split[d], missing = {"dynamic_j": None, "static_j": None}, missing + [d]
            continue
        split[d] = {"dynamic_j": e - idle[d]["mean_w"] * wall_s, "static_j": idle[d]["mean_w"] * wall_s}
    missing = [d for d in missing if headline is None or d in headline]  # a domain outside the headline energy (a GPU left out) needs no idle power
    warnings = ({"IDLE_UNCALIBRATED": f"the calibration has no idle power for headline domain(s) {missing} (it measured {sorted(idle)}): "
                                      "run `codegreen calibrate idle` with the sensors the measurement used (--sensors)"} if missing else {})
    known = [d for d in split if d not in missing and (headline is None or d in headline)]
    if known:
        dyn = sum(split[d]["dynamic_j"] for d in known)
        s2 = statistics.variance([sum(x) for x in zip(*(idle[d]["block_means_w"] for d in known))]) * idle[known[0]]["block_s"]
        noise = load_config()["calibration"]["noise_k"] * math.sqrt(s2 * (wall_s + wall_s ** 2 / idle[known[0]]["span_s"]))
        if abs(dyn) < noise:
            warnings["DYNAMIC_BELOW_NOISE"] = (f"|dynamic energy| {abs(dyn):.4g} J is below {noise:.4g} J "
                                               "(noise_k x sqrt(idle variance rate x (T + T^2/T_cal)))")
    return split, warnings

def idle_fields(domain_j: Dict[str, float], wall_s: float, validity: Optional[Dict[str, Any]], headline: Optional[List[str]] = None,
                sampler: Optional[Dict[str, Any]] = None, samplers: str = "parent") -> Dict[str, Any]:
    """The dynamic/static report fields of one measurement (domains_split and the idle verdict), its warnings merged
    into validity["warnings"] when a validity block is given. headline lists the domains of the headline energy (GPU
    domains left out of it drop out of the noise test); sampler is the report's sampler block and samplers the samplers
    the measurement ran with ("parent" or "parent+child"): they select the calibration entry."""
    idle, reason = load_idle(sampler=sampler, samplers=samplers, headline=headline)
    split, warnings = idle_split(idle, reason, domain_j, wall_s, headline)
    if validity is not None:
        validity["warnings"].update(warnings)
    return {"domains_split": split, "idle": {"status": "ok" if idle else reason.split(":")[0], "detail": reason,
            "p_idle_w": {d: v["mean_w"] for d, v in idle.items()} if idle else None}}

@calibrate_app.command("idle")
def calibrate_idle(
    duration: Annotated[Optional[float], typer.Option("--duration", "-d", help="Probe seconds per configuration (default: calibration.idle.duration_s)")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print only the calibration document on stdout")] = False,
    sensors: Annotated[Optional[List[SensorType]], typer.Option("--sensors", "-s", help="Sensors the probe samples (default: measurement.default_sensors): calibrate the ones your measurements use")] = None,
):
    """Measure idle power per energy domain on a quiet host, in every configuration commands run in, and write ~/.codegreen/calibration.json.

    One probe per entry of calibration.configurations (sampler interval and samplers: `run` samples at its run-path
    interval with the library in this process, `project` at the coordinator interval with a second sampler in the
    workload). Run it with nothing else active: the host's busy CPUs during each probe are recorded (quiet_check) and a
    busier host than calibration.idle.max_host_busy_cpus makes the calibration unusable (exit 3). Reports split energy
    into dynamic (E - P_idle*T) and static (P_idle*T) from the entry of their own configuration."""
    _select_providers(os.environ, sensors, _measurement_cfg())  # before the library initializes
    doc = calibrate(duration)
    out = Console(stderr=True) if json_output else console
    if json_output:
        print(json.dumps(doc, indent=2))
    else:
        for key, entry in doc["configurations"].items():
            first = next(iter(entry["domains"].values()))
            out.print(f"[bold]{key}[/bold]: idle power ({first['duration_s']:.1f} s, {first['n_blocks']} blocks of {first['block_s']} s, "
                      f"providers {', '.join(entry['providers'])}):")
            for d, v in entry["domains"].items():
                out.print(f"  {d:<12} {v['mean_w']:>8.3f} W  std {v['std_w']:.3f} W  variance rate {v['var_rate_w2s']:.4g} W^2 s")
        out.print(f"governor {doc['governor']}, turbo {doc['turbo']}, C-states {doc['cstate_policy']}; host busy CPUs during the probes: "
                  f"{doc['quiet_check']['observed']:.2f} (limit {doc['quiet_check']['max_busy_cpus']})")
        out.print(f"Saved to {Path(load_config()['calibration']['path']).expanduser()}")
    if not doc["quiet_check"]["quiet"]:
        Console(stderr=True).print("[red]UNQUIET: the host was busier than the limit; this calibration will not be used.[/red]")
        raise typer.Exit(3)
