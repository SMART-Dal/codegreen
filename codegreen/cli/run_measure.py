"""The run and measure commands."""

import os
import sys
import shlex
import shutil
import json
from pathlib import Path
from typing import Optional, List, Dict, Any, Annotated
from datetime import datetime
import typer
from rich.markup import escape
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import (
    NEMB_ABI_VERSION,
    exclude_providers,
    window_excluded_providers,
    expected_nemb_version,
    _measurement_cfg,
    _validity,
    _merge_validity,
    _run_reasons,
    _thread_overlap,
    measurement_validity,
    run_validity,
    with_headline,
    resolution_ns,
    function_quality,
    _checkpoint_events,
    _replay_checkpoint_events,
    fold_probe_sums,
    probe_sums,
)
from codegreen.cli.backends import GpuWatch, SensorType, _NEMBBackend, report_clock, report_meta, sensor_warnings, sensors_policy, headline_domains, headline_set, policy_gone, without_providers_probe, gpu_domains, gpu_provider_domains, nemb_abi_version, _NEMB_RESULT_END, _PerfBackend, _PowermetricsBackend, _TimeOnlyBackend, _get_energy_backend, _nemb_result_block, _select_providers, check_energy_permissions
from codegreen.cli.common import Granularity, Language, _extract_failure_reason, load_config, _filter_main_entry_points, _load_language_config, _output_has_error, _print_validity, console, get_config_path
from codegreen.cli.calibrate import calibrate, idle_fields
from codegreen.cli.launcher import _cpuset_size, _get_c_runtime_paths, _get_runtime_path, _get_runtime_source_dir, confine_parent, export_cores, launch, timeout_s

def measure_energy(
    language: Annotated[Language, typer.Argument(help="Programming language to analyze")],
    script: Annotated[Path, typer.Argument(help="Path to the script file to measure")],
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Output file for results")] = None,
    sensors: Annotated[Optional[List[SensorType]], typer.Option("--sensors", "-s", help="Sensors to use for measurement")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", help="Verbose output")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output results in JSON format")] = False,
    timeout: Annotated[Optional[int], typer.Option("--timeout", "-t", help="Run limit in seconds (default: measurement.measure.timeout_s)")] = None,
    cores: Annotated[str, typer.Option("--cores", help="CPUs the workload is pinned to (e.g. 0-7); NEMB's sampler runs outside them")] = "",
    log_dir: Annotated[Optional[Path], typer.Option("--log-dir", help="Keep the workload's full stdout/stderr here")] = None,
    compiler_flags: Annotated[Optional[str], typer.Option("--compiler-flags", help="C/C++ compiler flags (default: languages.<lang>.compiler_flags); recorded in meta")] = None,
    no_cleanup: Annotated[bool, typer.Option("--no-cleanup", help="Keep temporary files")] = False,
    is_instrumented: Annotated[bool, typer.Option("--instrumented", help="Script is already instrumented")] = False,
    granularity: Annotated[Granularity, typer.Option("--granularity", "-g", help="Instrumentation level: coarse (main only) or fine (all functions)")] = Granularity.coarse,
    export_plot: Annotated[Optional[Path], typer.Option("--export-plot", help="Export energy timeline (HTML default, or PNG/PDF)")] = None,
    args: Annotated[Optional[List[str]], typer.Argument(help="Arguments to pass to the script")] = None,
):
    """
    [bold]Measure energy consumption[/bold] of a script with detailed analysis.

    This command analyzes your code structure, instruments it with measurement
    points, and measures energy consumption using available hardware sensors
    (Intel RAPL, NVIDIA NVML, AMD ROCm).

    [bold]Granularity:[/bold]
    - [cyan]coarse[/cyan] (default): Instruments only main entry/exit - minimal overhead, total program energy
    - [cyan]fine[/cyan]: Instruments all functions/methods per language config - per-function energy breakdown

    [bold]Examples:[/bold]
    - [cyan]codegreen measure python fibonacci.py[/cyan]
    - [cyan]codegreen measure python script.py --granularity fine[/cyan]
    - [cyan]codegreen measure python script.py -s rapl -s nvidia[/cyan]
    - [cyan]codegreen measure python main.py --timeout 60 --output results.json[/cyan]
    - [cyan]codegreen measure python main.py --json[/cyan]

    [bold]Sensor Types:[/bold] rapl, nvidia, amd_gpu, amd_cpu
    """
    if export_plot and load_config()["measurement"]["nemb"]["probe_mode"] != "events":
        _use_events_config()  # a timeline needs every marker, so this run records them
        if not json_output:
            console.print("[yellow]--export-plot: this run is recorded in measurement.nemb.probe_mode events[/yellow]")
    clock, watch = report_clock(), GpuWatch(_NEMBBackend()._load() or None)
    pin = export_cores(cores) if cores else ""

    if not script.exists():
        if not json_output:
            console.print(f"[red]Error: Script file not found: {script}[/red]")
        else:
            print(json.dumps({"success": False, "error": f"Script file not found: {script}"}))
        raise typer.Exit(1)

    try:
        # Step 1: Analyze code (always do this for suggestions and metadata)
        with open(script, 'r', encoding='utf-8') as f:
            source_code = f.read()

        if not json_output:
            console.print(f"[green]Analyzing code structure...[/green]")
            console.print(f"Language: [cyan]{language.value}[/cyan]")
            console.print(f"Script: [cyan]{script}[/cyan]")

        from ..instrumentation.language_engine import LanguageEngine
        engine = LanguageEngine()
        result = engine.analyze_code(source_code, language.value)

        if not result.success:
            if not json_output:
                console.print(f"[red]Analysis failed: {result.error}[/red]")
            else:
                print(json.dumps({"success": False, "error": result.error}))
            raise typer.Exit(1)

        if not json_output:
            console.print(f"[green]\\[ok] Analysis completed![/green]")
            console.print(f"Instrumentation points found: [cyan]{result.checkpoint_count}[/cyan]")

        # Apply granularity filter
        points = result.instrumentation_points
        if granularity == Granularity.coarse:
            points = _filter_main_entry_points(points, language.value)
            if not json_output:
                console.print(f"Granularity: coarse (main entry/exit) -> [cyan]{len(points)}[/cyan] points")
        else:
            if not json_output:
                console.print(f"Granularity: fine (config-driven) -> [cyan]{len(points)}[/cyan] points")

        # Step 2: Handle Instrumentation
        run_path = script
        temp_dir = None
        main_class = _main_class(engine, source_code, language.value) if "launch_config" in _load_language_config(language.value) else (None, None)

        if not is_instrumented:
            if not json_output:
                console.print(f"\n[green]Instrumenting {language.value} code...[/green]")
            _ns = result.metadata.get('normalised_source', source_code)
            instrumented_code = engine.instrument_code(_ns, points, language.value, pre_normalised_source=_ns)

            ext = _load_language_config(language.value)["extensions"][0]
            if language == Language.java:
                # Java requires the filename to match the public class name
                import tempfile
                temp_dir = Path(tempfile.mkdtemp(prefix="codegreen_java_"))
                run_path = temp_dir / f'{main_class[0]}{ext}'
            else:
                run_path = script.with_name(f'{script.stem}_instrumented{ext}')
            with open(run_path, 'w', encoding='utf-8') as f:
                f.write(instrumented_code)

        # Step 3: Run the measurement
        try:
            measurement_result = None
            if _should_run_actual_measurement():
                if not json_output:
                    console.print(f"\n[green]Running energy measurement...[/green]")
                measurement_result = _run_energy_measurement(
                    run_path, language, sensors, verbose and not json_output, timeout, args, json_output,
                    main_class=main_class[1], cores=pin, log_dir=log_dir, watch=watch,
                    flags=shlex.split(compiler_flags) if compiler_flags is not None else None)

                # Graceful degradation: fine granularity produced a clean run but
                # no usable per-function checkpoints (work ran at module level or in
                # child processes we cannot attribute). Re-measure at coarse
                # (main/module enter-exit) so we still report whole-program total
                # energy instead of a silent 0 J. A crashed run (no 'success') is
                # left alone so its real error is surfaced. Best-effort: any failure
                # here keeps the original fine result.
                fine_checkpoint_count = _checkpoint_count(measurement_result)
                n_prospects = len(result.instrumentation_points)
                run_crashed = _output_has_error((measurement_result or {}).get('output', '') or '')
                # Flag (never silence): prospects were detected but runtime capture
                # fell short. Either legitimate (module-level/child-process work) or
                # an instrumentation bug -- surface it so bugs are caught even when
                # the coarse fallback below provides a usable total.
                instrumentation_warning = None
                if (measurement_result and not is_instrumented
                        and n_prospects >= 2 and fine_checkpoint_count < 2):
                    cause = ("the instrumented program crashed (see error)" if run_crashed
                             else "work runs at module level or in child processes; "
                                  "reporting whole-program energy via coarse fallback")
                    instrumentation_warning = (
                        f"{n_prospects} instrumentation prospects detected but only "
                        f"{fine_checkpoint_count} runtime checkpoint(s) captured; per-function "
                        f"attribution unavailable -- {cause}. If functions were expected to run, "
                        f"treat as a possible instrumentation bug.")
                    # JSON consumers get this in instrumentation_audit.warning; only
                    # humans get the console line (never pollute stdout in JSON mode).
                    if not json_output:
                        console.print(f"[yellow]INSTRUMENTATION WARNING: {instrumentation_warning}[/yellow]")

                # Fall back to coarse only for a CLEAN run (a crash keeps its error).
                fallback_used = False
                if (granularity != Granularity.coarse and not is_instrumented
                        and measurement_result and not run_crashed
                        and fine_checkpoint_count < 2):
                    coarse_points = _filter_main_entry_points(
                        result.instrumentation_points, language.value)
                    if coarse_points:
                        _ns = result.metadata.get('normalised_source', source_code)
                        c_path = script.with_name(f'{script.stem}_coarse{ext}')
                        c_path.write_text(
                            engine.instrument_code(_ns, coarse_points, language.value,
                                                   pre_normalised_source=_ns),
                            encoding='utf-8')
                        try:
                            c_res = _run_energy_measurement(
                                c_path, language, sensors, False, timeout, args, json_output,
                                main_class=main_class[1], cores=pin, log_dir=log_dir, watch=watch,
                                flags=shlex.split(compiler_flags) if compiler_flags is not None else None)
                            if c_res and _checkpoint_count(c_res) >= 2:
                                measurement_result = c_res
                                granularity = Granularity.coarse
                                fallback_used = True
                        finally:
                            if not no_cleanup and c_path.exists() and c_path != script:
                                os.remove(c_path)

            else:
                if not json_output:
                    console.print(f"\n[yellow]Note: No energy sensors available. Code analysis completed.[/yellow]")

            sampler = (measurement_result or {}).get("sampler")
            policy = sensors_policy(sensors, watch, [d for doms in gpu_provider_domains(sampler).values() for d in doms])
            if sampler:
                probe = measurement_result.get("probe")
                measurement_result["validity"] = with_headline(measurement_result["validity"], (probe["window"] or []) if probe else measurement_result["checkpoints"], sampler,
                                                               _measurement_cfg(), headline_set(sampler, policy))
            validity = (measurement_result or {}).get("validity")
            invalid = validity is not None and validity["status"] != "valid"
            if json_output or measurement_result is not None:
                combined_results = _build_comprehensive_json(
                    result, measurement_result, source_code, script, language.value, granularity.value, sensors, clock, cores, policy)
                combined_results["instrumentation_audit"] = {
                    "prospects_detected": n_prospects,
                    "fine_runtime_checkpoints": fine_checkpoint_count,
                    "fallback_to_coarse": fallback_used,
                    **({"warning": instrumentation_warning} if instrumentation_warning else {}),
                }
                if invalid:
                    combined_results.update(success=False, error=f"invalid_measurement: {','.join(validity['reasons'])}")
                report = json.dumps(combined_results, indent=2)
                if output and measurement_result is not None:
                    output.write_text(report, encoding="utf-8")
                    if not json_output:
                        console.print(f"[green]\\[ok] Results saved to: {output}[/green]")
                if json_output:
                    print(report)
                else:
                    _print_measure_report(combined_results)
            if invalid and _measurement_cfg()["fail_on_invalid"]:
                raise typer.Exit(3)
            if not json_output:
                if measurement_result and measurement_result.get('success'):
                    console.print(f"\n[green]\\[ok] CodeGreen measurement completed successfully![/green]")
            if export_plot and measurement_result and measurement_result.get('checkpoints'):
                from ..analyzer.plot import export_plot as do_export
                do_export(measurement_result['checkpoints'], export_plot)
                if not json_output:
                    console.print(f"[green]Energy plot: {export_plot}[/green]")
            elif export_plot and measurement_result and measurement_result.get('probe'):
                print(f"WARNING: no energy plot written to {export_plot}: {TIMELINE_NEEDS_EVENTS}", file=sys.stderr)
        finally:
            # Cleanup
            if not no_cleanup and run_path != script:
                if temp_dir and temp_dir.exists():
                    import shutil
                    shutil.rmtree(temp_dir, ignore_errors=True)
                elif run_path.exists():
                    os.remove(run_path)

    except typer.Exit:
        raise
    except FileNotFoundError as e:
        if not json_output:
            console.print(f"[red]Error: File not found: {e}[/red]")
        else:
            print(json.dumps({"success": False, "error": str(e)}))
        raise typer.Exit(1)
    except Exception as e:
        if not json_output:
            console.print(f"[red]Unexpected error: {e}[/red]")
            if verbose:
                import traceback
                console.print(f"[red]Traceback: {traceback.format_exc()}[/red]")
        else:
            print(json.dumps({"success": False, "error": str(e)}))
        raise typer.Exit(1)

def _main_class(engine, source: str, language: str) -> tuple:
    """(file stem, qualified entry type) of a file from its AST, by the language's launch_config: the entry type is the
    first top-level type declaring the entry method (static main), qualified by the package declaration; the file is
    named after the top-level public type when there is one (the compiler requires it), else after the entry type."""
    cfg = _load_language_config(language)
    lc = cfg["launch_config"]
    root = engine._get_parser(language).parse(source.encode("utf-8")).root_node
    has_modifier = lambda n, kind: any(c.type == lc["modifiers_type"] and any(m.type == kind for m in c.children) for c in n.children)
    declares_entry = lambda t: any(
        m.type == lc["method_type"] and m.child_by_field_name(lc["name_field"]).text.decode() == lc["entry_method"] and has_modifier(m, lc["entry_modifier"])
        for m in (t.child_by_field_name(cfg["ast_config"]["body_field"]) or t).children)
    types = [n for n in root.children if n.type in cfg["ast_config"]["class_types"]]
    entry = next((t for t in types if declares_entry(t)), None)
    if entry is None:
        raise ValueError(f"no top-level type of the {language} source declares a {lc['entry_modifier']} {lc['entry_method']} method: the entry class cannot be derived")
    name = lambda t: t.child_by_field_name(lc["name_field"]).text.decode()
    public = next((t for t in types if has_modifier(t, lc["public_type"])), entry)
    pkg = next((c.text.decode() for n in root.children if n.type == lc["package_type"] for c in n.children
                if c.type in lc["package_name_types"]), None)
    return name(public), f"{pkg}.{name(entry)}" if pkg else name(entry)

def _print_measure_report(report: Dict[str, Any]) -> None:
    """Text form of the `measure --json` document: total energy, per-function energy (by exclusive energy) and the
    verdict."""
    s, funcs = report["summary"], report["per_function_energy"]
    console.print(f"\n[bold]Energy:[/bold] {s['total_energy_j']:.4f} J")
    console.print(f"[bold]Time:[/bold]   {s['wall_time_s']:.4f} s")
    console.print(f"[bold]Power:[/bold]  {s['avg_power_w']:.2f} W")
    if funcs:
        console.print(f"\n  {'Function':<28} {'Excl J':>10} {'Incl J':>10} {'Calls':>8}  Quality")
        for name, d in sorted(funcs.items(), key=lambda x: -x[1]["exclusive_j"]):
            console.print(f"  {escape(name):<28} {d['exclusive_j']:>10.4f} {d['inclusive_j']:>10.4f} {d['calls']:>8}  {d['quality']}")
    if report["validity"] is not None:
        _print_validity(report["validity"])

TIMELINE_NEEDS_EVENTS = ("the run was recorded in measurement.nemb.probe_mode aggregate, which keeps per-frame sums and no marker "
                         "list; a timeline needs measurement.nemb.probe_mode: events")

def _use_events_config() -> None:
    """Point CODEGREEN_CONFIG, read by this CLI, the measured runtime and the native library, at a copy of the active
    config with measurement.nemb.probe_mode events for the rest of this process."""
    import atexit
    import tempfile
    cfg = load_config()
    cfg["measurement"]["nemb"]["probe_mode"] = "events"
    fd, path = tempfile.mkstemp(prefix="codegreen_events_", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f)
    atexit.register(os.unlink, path)
    os.environ["CODEGREEN_CONFIG"] = path

def _checkpoint_count(mr: Optional[Dict[str, Any]]) -> int:
    """Markers a measurement recorded: the stored list, or for an aggregate (probe) run the enter and exit of every call."""
    mr = mr or {}
    return len(mr.get('checkpoints') or []) or 2 * sum(r['calls'] for r in (mr.get('probe') or {}).get('sums', []))

def _build_comprehensive_json(
    analysis_result, measurement_result, source_code: str,
    script: Path, language: str, granularity: str, sensors: Optional[List["SensorType"]] = None,
    clock: Optional[tuple] = None, cores: str = "", policy: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Build comprehensive JSON output as single source of truth."""
    import hashlib, platform
    source_hash = hashlib.sha256(source_code.encode('utf-8')).hexdigest()
    points_map = {}
    for pt in analysis_result.instrumentation_points:
        content_around = source_code.splitlines()[pt.line - 1].strip() if 0 < pt.line <= len(source_code.splitlines()) else ""
        content_hash = hashlib.md5(f"{pt.name}:{content_around}".encode()).hexdigest()[:12]
        points_map[pt.id] = {
            "type": pt.type, "name": pt.name, "line": pt.line,
            "column": pt.column, "context": pt.context,
            "stable_id": f"{pt.name}@{content_hash}",
            "insertion_mode": pt.insertion_mode,
        }
    mr = measurement_result or {}
    checkpoints, sampler = mr.get('checkpoints') or [], mr.get('sampler')
    if policy:
        sensor_warnings(mr.get("validity"), policy, mr.get("launch_warnings", {}))
    probe = mr.get("probe")
    vcfg = _measurement_cfg()
    res_ns = resolution_ns(sampler, mr.get("validity")) if sampler else None
    gone = policy_gone(sampler, policy) if policy else set()
    lost = {p["name"] for p in (sampler or {}).get("providers", []) if p["lost"]}
    window = (probe["window"] or []) if probe else checkpoints
    window_excluded = window_excluded_providers(window, sampler, vcfg, headline_set(sampler, policy) if policy else None)
    drop = gone | lost | set(window_excluded)  # GPUs no process used, lost providers, providers the window is too short for
    if probe:
        probe = without_providers_probe(probe, drop)
        headline = probe["window"] or []
    else:
        headline = exclude_providers(checkpoints, drop)
        checkpoints = exclude_providers(checkpoints, window_excluded)
    func_data: Dict[str, dict] = {}
    if probe:
        fold_probe_sums(probe_sums(probe["sums"], set(points_map)), func_data)
    else:
        _replay_checkpoint_events(_checkpoint_events(headline, set(points_map)), func_data, (sampler or {}).get("gap_indices", ()))
    n_checkpoints = _checkpoint_count(mr)
    func_energy = {}
    for fname, d in func_data.items():
        if not d["calls"]:
            continue
        inc, wall_s = d["inclusive_uj"] / 1e6, d["time_ns"] / 1e9
        func_energy[fname] = {
            "energy_j": round(inc, 6), "inclusive_j": round(inc, 6), "exclusive_j": round(d["exclusive_uj"] / 1e6, 6),
            "wall_time_s": round(wall_s, 9),
            "avg_power_w": round(inc / wall_s, 2) if wall_s > 0 else 0.0,
            "calls": d["calls"],
            "quality": function_quality(d, res_ns, vcfg) if res_ns else None,
        }
    system = {"kernel": platform.release(), "cpu_model": "", "governor": ""}
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    system["cpu_model"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    try:
        with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor") as f:
            system["governor"] = f.read().strip()
    except OSError:
        pass
    cps = sorted(headline, key=lambda m: m["timestamp"])
    total_energy = cps[-1]["joules"] - cps[0]["joules"] if len(cps) >= 2 else 0.0
    wall_time = (cps[-1]["timestamp"] - cps[0]["timestamp"]) / 1e9 if len(cps) >= 2 else 0.0
    by_provider = ({p: round(cps[-1]["provider_j"][p] - cps[0]["provider_j"][p], 6) for p in cps[-1]["provider_j"]}
                   if sampler is not None and len(cps) >= 2 else {})
    exclusive_sum = sum(d["exclusive_uj"] for d in func_data.values()) / 1e6
    success = bool(mr.get('success'))
    result = {
        "success": success,
        "file": str(script), "language": language, "granularity": granularity,
        "source_fingerprint": source_hash,
        "system": system,
        "summary": {"total_energy_j": total_energy, "wall_time_s": wall_time,
                    "avg_power_w": total_energy / wall_time if wall_time > 0 else 0.0,
                    "checkpoint_count": n_checkpoints,
                    "energy_by_provider": by_provider,
                    "providers": [p["name"] for p in sampler["providers"]] if sampler is not None else [],
                    "sensors_requested": [s.value for s in sensors] if sensors else None,
                    "exclusive_sum_j": round(exclusive_sum, 6),
                    "exclusive_sum_ratio": round(exclusive_sum / total_energy, 4) if total_energy else None,
                    "overlapping_threads": max(_thread_overlap(cps), probe["peak_threads"] if probe else 0)},
        "instrumentation_points": points_map,
        "per_function_energy": func_energy,
        "checkpoints": checkpoints,
        "checkpoint_mode": "aggregate" if probe else "events",
        "timeline": {"available": not probe, "reason": TIMELINE_NEEDS_EVENTS if probe else None},
        "sampler": sampler,
        "excluded_domains": sorted(set(mr.get("excluded_domains", [])) |
                                   {d for p in (sampler or {}).get("providers", []) if p["name"] in window_excluded for d in p["domains"]}),
        "validity": mr.get("validity"),
        "optimization_suggestions": analysis_result.optimization_suggestions,
        "sensors": policy,
        "domains_split": None,
        "idle": {"status": "domains_unavailable", "detail": "the measured process reports energy per provider, not per domain; use `codegreen run` or `codegreen project` for the dynamic/static split"},
    }
    if clock:
        result["meta"] = report_meta("measure", clock, "ok" if success else "failed", extras={
            "build": mr.get("build", {}), "cores": cores or None, "log_dir": mr.get("log_dir")})
    # Never report a silent 0 J: when the run recorded no usable checkpoints,
    # surface WHY -- a real crash (traceback) vs a clean run that produced no
    # measurement markers -- so callers can distinguish "measured 0" from "failed".
    if not success or n_checkpoints < 2:
        out = mr.get('output', '') or ''
        result["error"] = (_extract_failure_reason(out) if _output_has_error(out)
                            else "no runtime checkpoints captured (per-function "
                                 "attribution unavailable; see instrumentation_audit)")
    return result

def _should_run_actual_measurement() -> bool:
    """True when a real energy backend (not time-only) is available."""
    return not isinstance(_get_energy_backend(), _TimeOnlyBackend)

def _toolchain_compiler(language: str) -> str:
    """C/C++ compiler: env CC/CXX, else measurement.toolchain.<language>; resolved in toolchain.prefer_dirs before PATH,
    so a PATH-first toolchain (linuxbrew binutils against an older system glibc) is not picked up by accident."""
    tc = _measurement_cfg()["toolchain"]
    name = os.environ.get({"c": "CC", "cpp": "CXX"}[language]) or tc[language]
    return shutil.which(name, path=os.pathsep.join(tc["prefer_dirs"])) or shutil.which(name) or name

def _compile_flags(language: Language, flags: Optional[List[str]]) -> List[str]:
    """The compiler flags of a language: the user's, else languages.<lang>.compiler_flags (none when unset)."""
    return flags if flags is not None else load_config()["languages"].get(language.value, {}).get("compiler_flags", [])

def _compile_instrumented(instrumented_path: Path, language: Language, flags: Optional[List[str]] = None) -> tuple:
    """Compile instrumented C/C++/Java code: (binary, None, cmd) on success, (None, compiler diagnostics, cmd) on failure.
    flags are the compiler flags (default languages.<lang>.compiler_flags, empty: the compiler's own default); the
    command is returned so the flags used are recorded in the report."""
    build_dir = instrumented_path.parent
    stem = instrumented_path.stem
    flags = _compile_flags(language, flags)
    if language == Language.c:
        include_path, lib_path = _get_c_runtime_paths("c")
        binary = build_dir / f"{stem}.out"
        cmd = [_toolchain_compiler("c"), *flags, f"-I{include_path}", str(instrumented_path),
               f"-L{lib_path}", "-lcodegreen-nemb", "-lm", "-lpthread", "-o", str(binary)]
    elif language == Language.cpp:
        include_path, lib_path = _get_c_runtime_paths("cpp")
        binary = build_dir / f"{stem}.out"
        cmd = [_toolchain_compiler("cpp"), *flags, f"-I{include_path}", str(instrumented_path),
               f"-L{lib_path}", "-lcodegreen-nemb", "-lpthread", "-o", str(binary)]
    elif language == Language.java:
        java_runtime = _get_runtime_source_dir() / "java"
        cmd = ["javac", *flags, "-cp", str(java_runtime), "-d", str(build_dir), str(instrumented_path)]
        binary = build_dir / f"{stem}.class"
    else:
        return None, f"no compiler for {language.value}", []
    # The driver finds `ld` and `as` on PATH: search the compiler's own directory first so they match it.
    env = ({**os.environ, "PATH": os.pathsep.join([str(Path(cmd[0]).parent), os.environ.get("PATH", "")])}
           if os.path.isabs(cmd[0]) else None)
    try:
        result = launch(cmd, env=env, timeout=timeout_s("measure", "compile_timeout_s"), merge=True, tag="compile")
    except OSError as e:
        return None, f"{' '.join(cmd)}: {e}", cmd
    if result.timed_out or result.returncode != 0:
        why = f"timed out after {timeout_s('measure', 'compile_timeout_s')}s" if result.timed_out else f"exited {result.returncode}"
        return None, f"{' '.join(cmd)} {why}:\n{result.stdout.decode('utf-8', errors='replace').strip()}", cmd
    return binary, None, cmd

def _run_energy_measurement(
    instrumented_path: Path,
    language: Language,
    sensors: Optional[List[SensorType]],
    verbose: bool,
    timeout: Optional[int],
    args: Optional[List[str]],
    json_output: bool = False,
    no_cleanup: bool = False,
    main_class: Optional[str] = None,
    cores: str = "",
    log_dir: Optional[Path] = None,
    flags: Optional[List[str]] = None,
    watch: Optional[GpuWatch] = None,
) -> Dict[str, Any]:
    """Run actual energy measurement on instrumented code.

    Unified approach for all languages:
    - Python: run directly with runtime module
    - C/C++: compile instrumented code, run binary
    - Java: compile with javac, run with java
    --sensors selects NEMB providers in the child through CODEGREEN_PROVIDERS (measurement.sensor_providers).
    """
    env = dict(os.environ)
    runtime_path = _get_runtime_path()
    binary_to_cleanup = None
    instrumented_path = instrumented_path.resolve()
    vcfg = _measurement_cfg()

    build: Dict[str, Any] = {}

    def _not_run(code: str, detail: str) -> Dict[str, Any]:
        if not json_output:
            console.print(f"[red]{code}: {detail}[/red]")
        return {'success': False, 'error': code, 'output': detail, 'checkpoints': [], 'sampler': None,
                'validity': _validity({code: detail}), 'build': build}
    _select_providers(env, sensors, vcfg)
    env.setdefault("CODEGREEN_CONFIG", str(get_config_path()))
    env["CODEGREEN_EMIT_RESULT"] = "1"

    if runtime_path:
        pythonpath = str(runtime_path)
        if 'PYTHONPATH' in env:
            pythonpath = f"{pythonpath}:{env['PYTHONPATH']}"
        env['PYTHONPATH'] = pythonpath

    if language == Language.python:
        cmd = ['python3', str(instrumented_path)]
        if args:
            cmd.extend(args)
    elif language in (Language.c, Language.cpp):
        binary, diag, compile_cmd = _compile_instrumented(instrumented_path, language, flags)
        build.update(compiler=compile_cmd[0], compiler_flags=_compile_flags(language, flags))
        if binary is None:
            return _not_run("COMPILE_FAILED", diag)
        binary_to_cleanup = binary
        # Set LD_LIBRARY_PATH for NEMB library
        _, lib_path = _get_c_runtime_paths(language.value)
        ld_path = str(lib_path)
        if 'LD_LIBRARY_PATH' in env:
            ld_path = f"{ld_path}:{env['LD_LIBRARY_PATH']}"
        env['LD_LIBRARY_PATH'] = ld_path
        cmd = [str(binary)]
        if args:
            cmd.extend(args)
    elif language == Language.java:
        binary, diag, compile_cmd = _compile_instrumented(instrumented_path, language, flags)
        build.update(compiler=compile_cmd[0], compiler_flags=_compile_flags(language, flags), main_class=main_class)
        if binary is None:
            return _not_run("COMPILE_FAILED", diag)
        class_name = main_class
        build_dir = instrumented_path.parent
        java_runtime = _get_runtime_source_dir() / "java"
        _, lib_path = _get_c_runtime_paths("java")
        cp = f"{build_dir}:{java_runtime}"
        cmd = ['java', '-cp', cp,
               f'-Djava.library.path={lib_path}',
               f'-Dcodegreen.lib.path={lib_path / "libcodegreen-nemb.so"}',
               f'-Dcodegreen.expected.abi={NEMB_ABI_VERSION}', f'-Dcodegreen.expected.nemb={expected_nemb_version()}',
               class_name]
        if args:
            cmd.extend(args)
    else:
        return {'success': False, 'error': f'Unsupported language: {language}'}

    timeout_run = timeout_s("measure", "timeout_s", timeout)
    try:
        if verbose and not json_output:
            console.print(f"Command: [dim]{' '.join(cmd)}[/dim]")
        # No spinner/progress bar during measurement - avoid CPU noise
        try:
            # Bytes, not text: workloads may write binary stdout (mandelbrot's PBM image).
            res = launch(cmd, env={**env, "PYTHONUNBUFFERED": "1"}, timeout=timeout_run, cores=cores, sampler_in_child=True, merge=True,
                         log_dir=log_dir, tag="measure", poll_s=watch.poll_s if watch else None, on_poll=watch)
        except OSError as e:
            return _not_run("INCOMPLETE_CRASH", f"could not launch {cmd[0]}: {e}")
        output, returncode, timed_out = res.stdout.decode("utf-8", errors="replace"), res.returncode, res.timed_out
        block = _nemb_result_block(output)
        measurements, sampler, probe = block.get("measurements", []), block.get("sampler"), block.get("probe")
        init_failed = next((ln.strip() for ln in output.splitlines() if "NEMB init failed" in ln), None)
        run = {"timed_out": timed_out, "timeout_s": timeout_run, "returncode": returncode,
               "failure": _extract_failure_reason(output) if returncode else "", "init_failed": init_failed}
        # The Python runtime embeds its verdict; NEMB's own block (C/C++/Java) carries facts only.
        validity = (_merge_validity(block["validity"], _validity(_run_reasons(run))) if "validity" in block
                    else measurement_validity(probe["window"] or [] if probe else measurements, sampler, run, vcfg,
                                              probe["peak_threads"] if probe else 0))
        success = _NEMB_RESULT_END in output
        if not success and not json_output:
            console.print("[yellow]Warning: Measurement may be incomplete[/yellow]")
        return {'success': success, 'output': output, 'error': None if success else 'incomplete',
                'checkpoints': measurements, 'probe': probe, 'sampler': sampler, 'validity': validity, 'returncode': returncode,
                'build': build, 'log_dir': str(log_dir) if log_dir else None, 'launch_warnings': res.warnings,
                'excluded_domains': block.get("excluded_domains", [])}
    finally:
        if not no_cleanup and binary_to_cleanup and binary_to_cleanup.exists():
            try:
                binary_to_cleanup.unlink()
            except OSError:
                pass

def run_command(
    command: Annotated[List[str], typer.Argument(help="Command to measure energy for")],
    repeat: Annotated[int, typer.Option("--repeat", "-n", help="Number of repetitions")] = 10,
    warmup: Annotated[int, typer.Option("--warmup", "-w", help="Warmup runs")] = 1,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    budget: Annotated[Optional[float], typer.Option("--budget", help="Energy budget in Joules (fail if exceeded)")] = None,
    stdin_file: Annotated[Optional[str], typer.Option("--stdin", help="Bind file as stdin (avoids unsafe bash -c '... < file' wrapping)")] = None,
    validate: Annotated[bool, typer.Option("--validate/--no-validate", help="Execute the command once, unmeasured, before measuring (a failing command is also caught by the first measured run)")] = True,
    validate_timeout: Annotated[Optional[int], typer.Option("--validate-timeout", help="Seconds allowed for the validation and warmup runs (default: measurement.run_path.unmeasured_timeout_s)")] = None,
    timeout: Annotated[Optional[int], typer.Option("--timeout", help="Per-run limit in seconds (default: measurement.run_path.timeout_s, none)")] = None,
    cores: Annotated[str, typer.Option("--cores", help="CPUs the workload is pinned to (e.g. 0-7); NEMB's sampler runs outside them")] = "",
    log_dir: Annotated[Optional[Path], typer.Option("--log-dir", help="Keep every run's full stdout/stderr here")] = None,
    idle_probe: Annotated[bool, typer.Option("--idle-probe", help="Measure idle power first (codegreen calibrate idle) and split the energy with it")] = False,
    sensors: Annotated[Optional[List[SensorType]], typer.Option("--sensors", "-s", help="Sensors summed into the energy (default: measurement.default_sensors)")] = None,
):
    """[bold]Measure energy[/bold] of any shell command with hardware-level precision.

    [bold]Important:[/bold] Use [cyan]--[/cyan] before commands that have their own flags.
    Without it, flags like -c or -jar are parsed as codegreen options and will fail.

    [bold]Examples:[/bold]
    - [cyan]codegreen run python3 script.py[/cyan]
    - [cyan]codegreen run -- python3 -c "sum(range(10**7))"[/cyan]
    - [cyan]codegreen run --repeat 20 -- ./my_binary -v arg1[/cyan]
    - [cyan]codegreen run --budget 10.0 --json -- python train.py[/cyan]
    - [cyan]codegreen run -- java -cp build MyClass[/cyan]
    """
    import time
    from statistics import fmean
    from benchmark.results import StatisticalAnalysis

    if repeat < 1:
        console.print("[red]--repeat must be >= 1[/red]")
        raise typer.Exit(1)
    if warmup < 0:
        console.print("[red]--warmup must be >= 0[/red]")
        raise typer.Exit(1)

    # Resolve the executable: check it exists before doing anything
    exe = command[0]
    ext = Path(exe).suffix.lower()
    _SCRIPT_INTERPRETERS = {".py": "python3", ".js": "node", ".rb": "ruby", ".sh": "bash", ".pl": "perl"}
    def _run_error(msg: str):
        if json_output:
            print(json.dumps({"success": False, "error": msg}))
        else:
            console.print(f"[red]{msg}[/red]")
        raise typer.Exit(1)

    if ext in _SCRIPT_INTERPRETERS and not shutil.which(exe):
        if not Path(exe).is_file():
            _run_error(f"File not found: {exe}")
        else:
            interp = _SCRIPT_INTERPRETERS[ext]
            if json_output:
                _run_error(f"'{exe}' is a script. Use: codegreen run {interp} {' '.join(command)}")
            else:
                console.print(f"[red]'{exe}' is a script, not an executable.[/red]")
                console.print(f"[dim]Try: codegreen run {interp} {' '.join(command)}[/dim]")
                raise typer.Exit(1)
    if not shutil.which(exe) and not Path(exe).is_file():
        hint = " (try 'python3' on macOS)" if exe == "python" else ""
        _run_error(f"Command not found: {exe}{hint}")

    pin = export_cores(cores, " ".join(command)) if cores else ""  # before the library initializes: it pins its sampler outside these CPUs
    vcfg = _measurement_cfg()
    _select_providers(os.environ, sensors, vcfg)  # the in-process backend reads it when it initializes
    if idle_probe:
        calibrate()
    backend = _get_energy_backend()
    backend.cores, backend.log_dir = pin, log_dir
    backend.watch = GpuWatch(backend._load()) if isinstance(backend, _NEMBBackend) else None

    # Refuse to run without real energy data -- no silent fallbacks
    if isinstance(backend, _TimeOnlyBackend):
        err_lines = ["No energy measurement backend available."]
        fix_lines = []
        if sys.platform == "linux":
            perms = check_energy_permissions()
            rapl = perms.get("rapl_cpu", {})
            if rapl.get("denied_files"):
                err_lines.append(rapl.get("details", "RAPL permission denied"))
                fix_lines = rapl.get("fix_instructions", [])
            else:
                err_lines.append("NEMB library not found and no RAPL access.")
                fix_lines = ["Install NEMB: pip install --force-reinstall --no-cache-dir codegreen",
                             "Or install perf: sudo apt install linux-tools-common linux-tools-$(uname -r)"]
        elif sys.platform == "darwin":
            err_lines.append("NEMB native library not built.")
            fix_lines = ["Install cmake: brew install cmake",
                         "Rebuild: pip install --force-reinstall --no-cache-dir codegreen",
                         "Or run with sudo for powermetrics: sudo codegreen run ..."]
        elif sys.platform == "win32":
            err_lines.append("NEMB native library not found.")
            fix_lines = ["Reinstall with cmake: pip install --force-reinstall --no-cache-dir codegreen"]
        if json_output:
            print(json.dumps({"success": False, "error": " ".join(err_lines), "fix": fix_lines}))
        else:
            for line in err_lines:
                console.print(f"[red]{line}[/red]")
            for hint in fix_lines:
                console.print(f"  [yellow]{hint}[/yellow]")
            console.print(f"\n  Run [cyan]codegreen doctor[/cyan] for full diagnostics.")
        raise typer.Exit(1)

    # Warn if using a lower-priority backend (perf instead of NEMB)
    if not json_output:
        if isinstance(backend, _PerfBackend):
            console.print(f"[yellow]Energy backend: {backend.name} (perf stat wrapper)[/yellow]")
            console.print(f"  [dim]For per-domain breakdown + GPU energy, install NEMB: pip install --force-reinstall codegreen[/dim]")
        elif isinstance(backend, _PowermetricsBackend):
            console.print(f"[yellow]Energy backend: {backend.name} (estimated from power samples)[/yellow]")
            console.print(f"  [dim]For direct measurement, install NEMB: pip install --force-reinstall codegreen[/dim]")
        else:
            console.print(f"[dim]Energy backend: {backend.name}[/dim]")

    # Linux RAPL permission check even for NEMB (partial access scenario)
    if sys.platform == "linux" and isinstance(backend, _PerfBackend):
        perms = check_energy_permissions()
        rapl = perms.get("rapl_cpu", {})
        if not rapl.get("accessible", False) and rapl.get("denied_files"):
            err = rapl.get("details", "RAPL permission denied")
            if json_output:
                print(json.dumps({"success": False, "error": err,
                                  "fix": rapl.get("fix_instructions", [])}))
            else:
                console.print(f"[red]{err}[/red]")
                for hint in rapl.get("fix_instructions", []):
                    console.print(f"  [yellow]{hint}[/yellow]")
            raise typer.Exit(1)

    # Always capture output during measurement for consistent timing (B1 fix).
    # Display captured output afterward in human mode.
    backend._quiet = True
    # stdin file (if any) is attached after the dry-run validator opens it.

    # --stdin: open once, rewind on every invocation. Surface a structured
    # failure_reason when the file is missing rather than letting subprocess
    # raise an opaque FileNotFoundError downstream.
    stdin_fh = None
    if stdin_file is not None:
        if not Path(stdin_file).is_file():
            msg = f"stdin_file_missing: {stdin_file}"
            if json_output:
                print(json.dumps({"success": False, "error": msg}))
            else:
                console.print(f"[red]{msg}[/red]")
            raise typer.Exit(1)
        stdin_fh = open(stdin_file, "rb")
        backend._stdin_fh = stdin_fh

    def _stdin():
        if stdin_fh is None:
            return None
        stdin_fh.seek(0)
        return stdin_fh

    # Dry run: validate command executes successfully before measuring energy.
    # Optional: it doubles wall time for long workloads, and a failing command
    # also fails the first measured run.
    unmeasured_s = timeout_s("run_path", "unmeasured_timeout_s", validate_timeout)
    check = None
    try:
        if validate:
            check = launch(command, timeout=unmeasured_s, stdin=_stdin(), cores=pin, tail_only=True, log_dir=log_dir, tag="validate")
    except FileNotFoundError:
        _run_error(f"Command not found: {exe}")
    if check is not None and (check.timed_out or check.returncode != 0):
        msg = (f"Command timed out during validation (>{unmeasured_s}s)" if check.timed_out
               else f"Command failed (exit {check.returncode})")
        if json_output:
            print(json.dumps({"success": False, "error": msg, "stderr": check.tail(), "log": str(check.stderr_path or "") or None}))
        else:
            console.print(f"[red]{msg}:[/red]")
            console.print(f"[red]{escape(check.tail())}[/red]")
        raise typer.Exit(1)

    import socket as _socket
    import uuid as _uuid
    from datetime import timezone as _tz
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import (
        build_meta_block as _build_meta,
        _iso_local_now,
    )

    _meta_started_at = datetime.now(_tz.utc).isoformat(timespec="microseconds")
    _meta_started_at_local = _iso_local_now()
    _meta_t0_mono = time.monotonic()
    try:
        _meta_hostname = _socket.gethostname()
    except Exception:
        _meta_hostname = "unknown"
    _meta_run_id = _uuid.uuid4().hex[:12]

    def _backend_descriptor() -> Dict[str, Any]:
        """Structured backend identity. Open for extension: a new backend type
        slots in by adding an isinstance branch returning the same shape."""
        nm = backend.name
        domains_seen: List[str] = []
        if isinstance(backend, _NEMBBackend):
            try:
                domains_seen = list(backend.get_last_domain_breakdown().keys())
            except Exception:
                domains_seen = []
            driver = "nemb_native"
        elif "perf" in nm.lower():
            driver = "perf_rapl"
        elif "powermetrics" in nm.lower():
            driver = "powermetrics_ioreport"
        elif isinstance(backend, _TimeOnlyBackend):
            driver = "time_only"
        else:
            driver = "unknown"
        return {"name": nm, "driver": driver, "domains_seen": domains_seen}

    def _emit_failure_meta(error_msg: str, **extra) -> str:
        """Always include meta on failure paths so log-correlation works."""
        meta = _build_meta(
            run_id=_meta_run_id,
            started_at_iso=_meta_started_at,
            ended_at_iso=datetime.now(_tz.utc).isoformat(timespec="microseconds"),
            started_at_local_iso=_meta_started_at_local,
            ended_at_local_iso=_iso_local_now(),
            duration_total_s=time.monotonic() - _meta_t0_mono,
            hostname=_meta_hostname,
            session_name=None,
            measurement_quality="failed",
            domain_support="none",
            domains={},
            record_time_series=False,
            nemb_abi_version=nemb_abi_version(),
        )
        payload = {"success": False, "error": error_msg, "meta": meta,
                   "command": command, "backend": _backend_descriptor()}
        payload.update(extra)
        return json.dumps(payload, indent=2)

    run_sampler_ms = (backend.slow_sampler(vcfg["run_sampler_interval_ms"])
                      if isinstance(backend, _NEMBBackend) else None)
    if pin:
        confine_parent(pin)  # the library is up (its sampler thread keeps the CPU native gave it): keep this process's own work off the workload CPUs
    measurement_pairs: List[tuple] = []
    run_domains: List[Dict[str, float]] = []  # per measured run, aligned with measurement_pairs
    run_providers: List[Dict[str, Dict[str, Any]]] = []  # per measured run: {provider: {energy_j or None (lost), domains}}

    warmups_done = 0
    for i in range(warmup):  # unmeasured: a measured warmup in the statistics is a run (--warmup 0, more --repeat)
        if not json_output:
            console.print(f"[dim]Warmup {i+1}/{warmup}[/dim]")
        if launch(command, timeout=unmeasured_s, stdin=_stdin(), cores=pin, tail_only=True, log_dir=log_dir, tag=f"warmup{i + 1}").timed_out:
            if json_output: print(_emit_failure_meta("Warmup timed out"))
            else: console.print(f"[red]Warmup timed out[/red]")
            raise typer.Exit(1)
        warmups_done += 1

    for i in range(repeat):
        if not json_output:
            console.print(f"[dim]Run {i+1}/{repeat}[/dim]")
        try:
            energy_j, elapsed = backend.measure(command, timeout=timeout_s("run_path", "timeout_s", timeout))
            measurement_pairs.append((energy_j, elapsed))
            run_domains.append(backend.get_last_domain_breakdown() if energy_j is not None and energy_j > 0 else {})
            run_providers.append(backend.get_last_provider_energy())
        except RuntimeError as e:
            if json_output: print(_emit_failure_meta(str(e)))
            else: console.print(f"[red]{e}[/red]")
            raise typer.Exit(1)

    # A provider that failed at a boundary read in any repetition is left out of every repetition, so each one sums the same
    # domain set: its energy is subtracted from the repetitions that did read it, and its domains dropped from them.
    lost_providers = {n: v["domains"] for r in run_providers for n, v in r.items() if v["energy_j"] is None}
    lost_domains_by_run = [sorted(d for n, v in r.items() if v["energy_j"] is None for d in v["domains"]) for r in run_providers]
    excluded_domains = sorted({d for doms in lost_providers.values() for d in doms})
    if lost_providers:
        for i, (e, t) in enumerate(measurement_pairs):
            if e is not None:
                measurement_pairs[i] = (e - sum(v["energy_j"] for n, v in run_providers[i].items()
                                                if n in lost_providers and v["energy_j"] is not None), t)
            run_domains[i] = {d: j for d, j in run_domains[i].items() if d not in excluded_domains}

    # default_sensors "auto": a GPU domain enters the headline energy only when a process of the run used a GPU; the
    # domain breakdown keeps every domain.
    policy = sensors_policy(sensors, backend.watch, gpu_domains(run_domains[0]) if run_domains else [])
    if policy["gpu_excluded"]:
        measurement_pairs = [(e - sum(r.get(d, 0.0) for d in policy["gpu_excluded"]) if e is not None else None, t)
                             for (e, t), r in zip(measurement_pairs, run_domains)]

    # Per-run status keeps every reading signed; only "ok" runs enter the statistics, the rest are reasons.
    statuses = ["read_failed" if e is None else "negative_energy" if e < 0 else "zero_energy" if e == 0 else "ok"
                for e, _ in measurement_pairs]
    ok_runs = [i for i, st in enumerate(statuses) if st == "ok"]
    zero_energy_dropped = statuses.count("zero_energy")
    energies = [measurement_pairs[i][0] for i in ok_runs]

    if not energies:
        msg = f"No energy data collected ({backend.name})"
        diag = ""
        if sys.platform == "linux":
            perms = check_energy_permissions()
            rapl = perms.get("rapl_cpu", {})
            if not rapl.get("accessible", False):
                diag = ". " + rapl.get("details", "")
        elif sys.platform == "darwin":
            diag = ". powermetrics requires sudo: run 'sudo codegreen run ...'"
        if isinstance(backend, _TimeOnlyBackend):
            diag = ". No energy sensor found (need NEMB library, or perf on Linux)"
        msg += diag
        if json_output:
            t_only = [t for (_, t) in measurement_pairs]
            t_mean = sum(t_only) / len(t_only) if t_only else 0
            print(_emit_failure_meta(msg, duration_s={"mean": t_mean},
                                     runs={"attempted": len(measurement_pairs),
                                           "energy_valid": 0,
                                           "zero_energy_dropped": zero_energy_dropped}))
        else:
            console.print(f"[red]{msg}[/red]")
            if measurement_pairs:
                t_stats = StatisticalAnalysis.summarize([t for (_, t) in measurement_pairs])
                console.print(f"[bold]Time:[/bold] {t_stats.mean:.4f} s +/- {t_stats.std:.4f} s")
        raise typer.Exit(1)

    # Every statistic covers the ok runs, unfiltered. measurement.report.outlier_method iqr_<k> adds `filtered`: the
    # same summaries over the ok runs whose energy lies inside the Tukey fences (energy, time, power and domains paired).
    method = vcfg["outlier_method"]
    if method != "none" and not method.startswith("iqr_"):
        raise ValueError(f"measurement.report.outlier_method must be none or iqr_<k>, got {method!r}")
    bounds = StatisticalAnalysis.iqr_bounds(energies, float(method.removeprefix("iqr_"))) if method != "none" else None
    kept = [i for i in ok_runs if bounds is None or bounds[0] <= measurement_pairs[i][0] <= bounds[1]]
    iqr_outliers_removed = len(ok_runs) - len(kept)

    def _stats(v: List[float], nd: Optional[int] = None) -> Dict[str, float]:
        x = StatisticalAnalysis.summarize(v, filter_outliers=False)
        return {k: round(y, nd) if nd else y for k, y in (("mean", x.mean), ("std", x.std), ("min", x.min),
                ("max", x.max), ("ci95_lower", x.ci95_lower), ("ci95_upper", x.ci95_upper))}

    def _summary(idx: List[int]) -> Dict[str, Any]:
        """energy_j, duration_s, power_w (mean of per-run e/t), domains (mean J) and domains_power_w (mean of per-run
        domain J/t) over the runs idx; a run without a domain breakdown leaves the domain means."""
        e = _stats([measurement_pairs[i][0] for i in idx])
        t = _stats([measurement_pairs[i][1] for i in idx])
        p = _stats([measurement_pairs[i][0] / measurement_pairs[i][1] for i in idx if measurement_pairs[i][1] > 0], 4)
        dr = [(run_domains[i], measurement_pairs[i][1]) for i in idx if run_domains[i] and measurement_pairs[i][1] > 0]
        keys = {d for r, _ in dr for d in r}
        doms = {d: fmean(r.get(d, 0.0) for r, _ in dr) for d in keys}
        dpow = {d: fmean(r.get(d, 0.0) / t for r, t in dr) for d in keys}
        return {"runs": len(idx),
                "energy_j": {**e, "cv_percent_across_runs": round(e["std"] / e["mean"] * 100, 2) if e["mean"] > 0 else 0.0},
                "duration_s": {k: t[k] for k in ("mean", "std", "min", "max")},
                "power_w": {**p, "computation": "mean_of_per_run_e_over_t"},
                "domains": {d: round(j, 6) for d, j in sorted(doms.items(), key=lambda x: -x[1])},
                "domains_power_w": {d: round(w, 4) for d, w in sorted(dpow.items(), key=lambda x: -x[1])}}

    stats = _summary(ok_runs)
    filtered = {"method": method, **_summary(kept)} if method != "none" else None
    avg_domains, e_mean, t_mean = stats["domains"], stats["energy_j"]["mean"], stats["duration_s"]["mean"]

    budget_exceeded = budget is not None and e_mean > budget
    sampler = backend.sampler()
    validity = run_validity([e for e, _ in measurement_pairs], t_mean, sampler, vcfg, lost_providers, headline_set(sampler, policy))
    validity["checks"] = {"affinity_cpus": _cpuset_size(""),
                          "resolution_ms": resolution_ns(sampler, boundary=True) / 1e6 if sampler else None}
    run_reasons = validity["detail"]
    run_error = f"invalid_measurement: {','.join(run_reasons)}" if run_reasons else ""
    sensor_warnings(validity, policy, backend.launch_warnings)
    idle = idle_fields(avg_domains, t_mean, validity, headline_domains(avg_domains, policy), sampler)

    if json_output:
        _meta_ended_at = datetime.now(_tz.utc).isoformat(timespec="microseconds")
        _meta_ended_at_local = _iso_local_now()
        meta_obj = _build_meta(
            run_id=_meta_run_id,
            started_at_iso=_meta_started_at,
            ended_at_iso=_meta_ended_at,
            started_at_local_iso=_meta_started_at_local,
            ended_at_local_iso=_meta_ended_at_local,
            duration_total_s=time.monotonic() - _meta_t0_mono,
            hostname=_meta_hostname,
            session_name=None,
            measurement_quality="ok" if energies else "no_energy",
            domain_support="full" if avg_domains else ("scalar_only" if energies else "none"),
            domains=avg_domains,
            record_time_series=False,
            nemb_abi_version=nemb_abi_version(),
            extras={"warmup_runs_configured": warmup,
                    "warmup_runs_executed": warmups_done,
                    "validation_run": check is not None,
                    "cores": cores or None,
                    "run_sampler_interval_ms": run_sampler_ms},
        )
        out = {
            "meta": meta_obj,
            "command": command,
            "backend": _backend_descriptor(),
            "runs": {
                "attempted": len(measurement_pairs),
                "energy_valid": len(energies),
                "iqr_outliers_removed": iqr_outliers_removed,
                "zero_energy_dropped": zero_energy_dropped,
                "excluded": len(measurement_pairs) - len(energies),
                "energies_j": [e for e, _ in measurement_pairs],
                "status": statuses,
                "lost_domains": lost_domains_by_run,
                "warmup_runs": warmup,
                "warmup_runs_executed": warmups_done,
                "validation_run": check is not None,
                "measurement_runs": repeat,
            },
            "energy_j": stats["energy_j"],
            "duration_s": stats["duration_s"],
            "power_w": stats["power_w"],
            "budget_exceeded": budget_exceeded,
            "validity": validity,
            "sampler": sampler,
            "sensors": policy,
            **idle,
        }
        if run_error:
            out.update(success=False, error=run_error)
        if budget is not None:
            out["budget_j"] = budget
        if excluded_domains:
            out["excluded_domains"] = excluded_domains
        if avg_domains:
            out.update(domains=avg_domains, domains_power_w=stats["domains_power_w"])
        if filtered:
            out["filtered"] = filtered
        print(json.dumps(out, indent=2))
        if run_error and vcfg["fail_on_invalid"]:
            raise typer.Exit(3)
        if budget_exceeded:
            raise typer.Exit(1)
    else:
        e, t, cv = stats["energy_j"], stats["duration_s"], stats["energy_j"]["cv_percent_across_runs"]
        ci_pct = ((e["ci95_upper"] - e["ci95_lower"]) / e_mean * 100) if e_mean > 0 else 0

        if len(energies) < 3:
            quality, color = "N/A (need 3+ runs)", "dim"
        elif cv < 5:
            quality, color = "excellent", "green"
        elif cv < 15:
            quality, color = "good", "yellow"
        elif cv < 30:
            quality, color = "moderate", "bright_yellow"
        else:
            quality, color = "high noise", "red"

        console.print(f"\n[bold]Energy:[/bold] {e_mean:.4f} J +/- {e['std']:.4f} J")
        console.print(f"  Range: [{e['min']:.4f} .. {e['max']:.4f}] J")
        console.print(f"  CI95:  [{e['ci95_lower']:.4f}, {e['ci95_upper']:.4f}] J ({ci_pct:.1f}% width)")
        console.print(f"  CV:    [{color}]{cv:.1f}% ({quality})[/{color}]")
        console.print(f"[bold]Time:[/bold]   {t_mean:.4f} s +/- {t['std']:.4f} s")
        console.print(f"[bold]Power:[/bold]  {stats['power_w']['mean']:.2f} W (mean of per-run E/t)")
        console.print(f"  Runs: {len(energies)}")
        if filtered:
            console.print(f"  Filtered ({method}): {filtered['energy_j']['mean']:.4f} J over {filtered['runs']} runs, "
                          f"{iqr_outliers_removed} removed")

        if avg_domains:
            console.print("\n[bold]Domain Breakdown (mean over runs):[/bold]")
            max_j = max(avg_domains.values())
            for domain, joules in avg_domains.items():
                if joules <= 0: continue
                bar_len = min(20, int(joules / max_j * 20)) if max_j > 0 else 0
                bar = "[cyan]" + "=" * bar_len + "[/cyan]" + " " * (20 - bar_len)
                console.print(f"  {domain:<25} {joules:>8.4f} J  {stats['domains_power_w'][domain]:>7.2f} W  {bar}")

        if cv > 20:
            console.print(f"[yellow]  Tip: high variance -- try --repeat 30 or reduce background load[/yellow]")
        _print_validity(validity)
        if run_error and vcfg["fail_on_invalid"]:
            raise typer.Exit(3)
        if budget is not None:
            if budget_exceeded:
                console.print(f"[red]BUDGET EXCEEDED: {e_mean:.4f}J > {budget}J[/red]")
                raise typer.Exit(1)
            else:
                console.print(f"[green]Within budget: {e_mean:.4f}J <= {budget}J[/green]")
