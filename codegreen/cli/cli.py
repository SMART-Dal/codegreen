#!/usr/bin/env python3
"""
CodeGreen CLI - Command Line Interface

This module provides the main command-line interface for CodeGreen,
driving the NEMB native measurement library from a user-friendly Python interface.

Features:
- Type-safe command line arguments with automatic validation
- Rich-formatted help and error messages
- Automatic shell completion support
- Configuration management
- Sensor initialization and management
- Energy measurement and analysis
"""

import os
import sys
import subprocess
import platform
import time
import uuid
import shutil
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, List, Dict, Any, Annotated
from datetime import datetime, timezone
try:
    import psutil
except ImportError:
    psutil = None
import typer
from rich.markup import escape
from rich.panel import Panel
from codegreen import __version__ as _VERSION
from rich.table import Table
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import (
    _package_file,
    _user_config_path,
    _deep_merge,
    load_config as _load_config,
    _measurement_cfg,
    providers_env,
)
from codegreen.cli.backends import _ENERGY_BACKENDS, _NEMBBackend, _TimeOnlyBackend, _get_energy_backend, check_energy_permissions, counter_access
from codegreen.cli.calibrate import calibrate_app
from codegreen.cli.common import Language, LogLevel, _is_root, console, get_config_path, load_config
from codegreen.cli.launcher import ensure_runtime_available
from codegreen.cli.project import project_energy
from codegreen.cli.run_measure import measure_energy, run_command
from codegreen.cli.validate import run_benchmark, run_measure_workload, validate

# Enhanced Typer app with advanced features
app = typer.Typer(
    name="codegreen",
    help="[bold green]CodeGreen[/bold green] - Know the true energy cost of your code",
    add_completion=True,  # Enable shell completion
    rich_markup_mode="rich",  # Enable Rich markup in help
    no_args_is_help=False,  # Allow version option without command
    context_settings={"help_option_names": ["-h", "--help"]},
    epilog="[dim]For more information, visit: https://github.com/SMART-Dal/codegreen[/dim]"
)

# ============================================================================
# Comprehensive Detection Functions for Init Command
# ============================================================================

def detect_environment() -> Dict[str, Any]:
    """Detect deployment environment type and characteristics."""
    if not psutil:
        console.print("[yellow]Warning: psutil not available - limited environment detection[/yellow]")
    
    env_info = {
        "type": "personal",  # Default
        "platform": platform.system().lower(),
        "platform_version": platform.release(),
        "deployment_mode": "development",
        "detected_features": []
    }
    
    # Check for containerized environment
    if (Path("/.dockerenv").exists() or 
        os.environ.get("CONTAINER") or 
        os.environ.get("CI")):
        env_info["type"] = "container"
        env_info["deployment_mode"] = "containerized"
        env_info["detected_features"].append("container_runtime")
    
    # Check for HPC environment
    elif (Path("/opt/slurm").exists() or 
          os.environ.get("SLURM_JOB_ID") or 
          Path("/usr/local/hpc").exists() or
          any(Path(f"/etc/modulefiles").exists() for _ in [1]) or
          Path("/usr/share/lmod").exists()):
        env_info["type"] = "hpc"
        env_info["deployment_mode"] = "cluster"
        env_info["detected_features"].extend(["job_scheduler", "module_system"])
    
    # Check for shared server environment
    elif len(list(Path("/home").iterdir())) > 10 if Path("/home").exists() else False:
        if psutil:
            try:
                # Check number of users and system load
                users = len(psutil.users())
                if users > 5:
                    env_info["type"] = "shared_server"
                    env_info["deployment_mode"] = "multi_user"
                    env_info["detected_features"].append("multi_user_system")
            except Exception:
                pass
        else:
            # Fallback detection without psutil
            env_info["type"] = "shared_server"
            env_info["deployment_mode"] = "multi_user"
    
    # Check for CI/CD environment
    ci_indicators = ["CI", "GITHUB_ACTIONS", "GITLAB_CI", "JENKINS_URL", "TRAVIS"]
    if any(os.environ.get(indicator) for indicator in ci_indicators):
        env_info["type"] = "cicd"
        env_info["deployment_mode"] = "automation"
        env_info["detected_features"].append("ci_pipeline")
    
    # Detect additional system characteristics
    if psutil:
        try:
            # System resources
            memory_gb = round(psutil.virtual_memory().total / (1024**3), 1)
            cpu_count = psutil.cpu_count()
            env_info["system_resources"] = {
                "memory_gb": memory_gb,
                "cpu_cores": cpu_count,
                "cpu_freq_mhz": int(psutil.cpu_freq().max) if psutil.cpu_freq() else None
            }
            
        except Exception:
            pass
    else:
        # Fallback system detection
        try:
            import multiprocessing
            env_info["system_resources"] = {
                "cpu_cores": multiprocessing.cpu_count(),
                "memory_gb": "unknown"
            }
        except Exception:
            pass

    # Power management capabilities
    if Path("/sys/class/power_supply").exists():
        env_info["detected_features"].append("power_management")
    
    # Virtualization detection
    if Path("/proc/vz").exists() or "hypervisor" in platform.processor().lower():
        env_info["detected_features"].append("virtualized")
    
    return env_info

def detect_hardware_sensors() -> Dict[str, Dict[str, Any]]:
    """Per NEMB provider of measurement.nemb.providers, probed alone by the library that measures: whether it
    initializes on this host, else NEMB's reason (the provider's own message). `init` enables exactly these."""
    names, nemb = _measurement_cfg()["nemb_providers"], _NEMBBackend()
    if not nemb._load():
        return {n: {"available": False, "details": "NEMB native library not found"} for n in names}
    out = {}
    for n in names:
        st = nemb.provider_status(n)
        p = st["providers"][0] if st["providers"] else {"status": "unavailable", "detail": st["error"]}
        out[n] = {"available": p["status"] == "initialized", "details": p["detail"] or p["status"]}
    return out

def generate_optimized_config(environment_info: Dict[str, Any], sensor_info: Dict[str, Any]) -> Dict[str, Any]:
    """The entries init writes to the active config: the detected NEMB providers enabled (the others are left as they are: under "auto" a provider that does not initialize is skipped, a disabled one would fail the run);
    measurement.default_sensors stays "auto" (a written list would be a strict selection that fails on a host where one
    of its sensors does not initialize)."""
    providers = {n: {"enabled": True} for n in _load_config()["measurement"]["nemb"]["providers"] if sensor_info.get(n, {}).get("available")}
    return {"measurement": {"nemb": {"providers": providers}},
            "initialization": {"completed": True, "environment_type": environment_info["type"],
                               "timestamp": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                               "detected_sensors": list(sensor_info), "version": _VERSION}}

def test_configuration(config: Dict[str, Any]) -> Dict[str, Any]:
    """Test the generated configuration: required sections, enabled providers and one real measurement."""
    results: Dict[str, Any] = {"success": True, "errors": [], "warnings": []}
    results["errors"] += [f"Missing required configuration section: {s}" for s in ("measurement", "languages") if s not in config]
    providers = config.get("measurement", {}).get("nemb", {}).get("providers", {})
    if not any(p.get("enabled") for p in providers.values()):
        results["warnings"].append("No energy providers enabled - measurements may not work")
    backend = _get_energy_backend()
    if isinstance(backend, _TimeOnlyBackend):
        results["errors"].append("No energy backend available (the NEMB library is missing and perf has no energy events)")
    elif not results["errors"]:
        try:
            backend._quiet = True
            energy, _ = backend.measure(["true"] if sys.platform != "win32" else ["cmd", "/c", "echo"])
            results["measurement_test"] = "passed" if energy and energy > 0 else "no energy"
            if energy is None or energy <= 0:
                results["warnings"].append("Quick measurement test returned no energy")
        except RuntimeError as e:
            results["warnings"].append(f"Quick measurement test failed: {e}")
    results["success"] = not results["errors"]
    return results

@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    debug: Annotated[bool, typer.Option("--debug", "--verbose", help="Enable verbose diagnostic output")] = False,
    config: Annotated[Optional[Path], typer.Option("--config", help="Path to configuration file")] = None,
    version: Annotated[bool, typer.Option("--version", "-v", help="Show version and exit")] = False,
    log_level: Annotated[LogLevel, typer.Option("--log-level", help="Set logging level")] = LogLevel.INFO,
):
    """
    [bold green]CodeGreen[/bold green] - Know the true energy cost of your code

    Precise, hardware-level energy measurement for any program. Reads directly
    from CPU and GPU energy counters (Intel/AMD RAPL, NVIDIA NVML, Apple
    IOReport, Windows EMI) -- no estimation, no modeling, just what the
    hardware reports.

    [bold]Quick Start:[/bold]
    - [dim]codegreen doctor[/dim]                              - Check system readiness
    - [dim]codegreen run -- python3 script.py[/dim]            - Measure energy of a command
    - [dim]codegreen measure python script.py[/dim]            - Per-function energy breakdown
    - [dim]codegreen run --json --budget 10 -- ./binary[/dim]  - CI/CD energy gate
    """
    if version:
        console.print(f"[bold green]CodeGreen version {_VERSION}[/bold green]")
        raise typer.Exit()

    # If no command is provided and version is not requested, show help
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        # Quick setup check for new users
        backend = _get_energy_backend()
        if isinstance(backend, _TimeOnlyBackend):
            console.print("\n[yellow]Energy measurement not available.[/yellow]")
            if sys.platform == "linux":
                console.print("  Run: [cyan]sudo codegreen init-sensors[/cyan]  (one-time setup)")
            elif sys.platform == "darwin":
                console.print("  NEMB library required. Reinstall: [cyan]pip install --force-reinstall codegreen[/cyan]")
            console.print("  Then: [cyan]codegreen doctor[/cyan]  (verify setup)")
        raise typer.Exit()
    
    if debug:
        os.environ['CODEGREEN_DEBUG'] = '1'
    if config:
        os.environ['CODEGREEN_CONFIG'] = str(config)
    os.environ['CODEGREEN_LOG_LEVEL'] = log_level.value
    os.environ['CODEGREEN_RUN_ID'] = uuid.uuid4().hex[:16]

    if debug:
        import platform as _pf
        pkg_root = Path(__file__).resolve().parent.parent
        import psutil
        console.print(f"\n[bold]CodeGreen Diagnostics:[/bold]")
        console.print(f"  Version:    {_VERSION}")
        console.print(f"  Platform:   {_pf.system()} {_pf.machine()}")
        console.print(f"  OS:         {_pf.platform()}")
        console.print(f"  Python:     {sys.version.split()[0]} ({sys.executable})")
        console.print(f"  Package:    {pkg_root}")
        # Hardware
        try:
            cpu_name = _pf.processor() or "unknown"
            try:
                if sys.platform == "linux":
                    for line in open("/proc/cpuinfo"):
                        if line.startswith("model name"):
                            cpu_name = line.split(":")[1].strip(); break
                elif sys.platform == "darwin":
                    import subprocess as _sp
                    cpu_name = _sp.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
            except Exception:
                pass
            console.print(f"  CPU:        {cpu_name}")
            console.print(f"  Cores:      {psutil.cpu_count(logical=False)} physical, {psutil.cpu_count(logical=True)} logical")
            mem = psutil.virtual_memory()
            console.print(f"  RAM:        {mem.total / (1024**3):.1f} GB ({mem.percent}% used)")
        except Exception:
            pass
        # Dependencies
        try:
            import tree_sitter
            console.print(f"  tree-sitter: {tree_sitter.__version__}")
        except Exception:
            console.print(f"  tree-sitter: not found")
        try:
            import typer as _ty
            console.print(f"  typer:      {_ty.__version__}")
        except Exception:
            pass
        # NEMB library check
        nemb_files = list((pkg_root / "lib").glob("*codegreen-nemb*")) if (pkg_root / "lib").is_dir() else []
        if nemb_files:
            for f in nemb_files:
                console.print(f"  NEMB lib:   {f.name} ({f.stat().st_size} bytes)")
        else:
            console.print(f"  NEMB lib:   [red]NOT FOUND[/red] in {pkg_root / 'lib'}")
            # Search other common locations
            for alt in [pkg_root.parent / "lib", pkg_root.parent / "build" / "lib"]:
                alt_files = list(alt.glob("*codegreen-nemb*")) if alt.is_dir() else []
                if alt_files:
                    console.print(f"  NEMB alt:   found at {alt_files[0]} (not in expected location)")
        # Try loading NEMB and capture exact error
        import ctypes as _ct
        nemb_load_error = None
        nemb_init_result = None
        try:
            test_be = _NEMBBackend()
            lib = test_be._load()
            if not lib or lib is False:
                nemb_load_error = "library not found in search paths"
            else:
                lib.nemb_initialize.restype = _ct.c_int
                nemb_init_result = lib.nemb_initialize()
        except OSError as e:
            nemb_load_error = f"OS load error: {e}"
        except Exception as e:
            nemb_load_error = f"error: {e}"
        if nemb_load_error:
            console.print(f"  NEMB load:  [red]{nemb_load_error}[/red]")
        elif nemb_init_result is not None:
            if nemb_init_result == 1:
                console.print(f"  NEMB load:  [green]OK (providers detected)[/green]")
            else:
                console.print(f"  NEMB load:  loaded but no energy providers found (init={nemb_init_result})")
        # Energy backend detection
        try:
            backend = _get_energy_backend()
            console.print(f"  Backend:    {backend.name}")
            console.print(f"  All backends: {', '.join(f'{b.name}(avail={b.is_available()})' for b in sorted(_ENERGY_BACKENDS, key=lambda x: -x.priority))}")
        except Exception as e:
            console.print(f"  Backend error: {e}")
        # Config
        cfg_path = get_config_path()
        console.print(f"  Config:     {cfg_path or 'not found'}")
        console.print()

def analyze_code_structure(
    language: Annotated[Language, typer.Argument(help="Programming language to analyze")],
    script: Annotated[Path, typer.Argument(help="Path to the script file to analyze")],
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Output file for analysis results")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", help="Verbose output with detailed instrumentation points")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output results in JSON format")] = False,
    show_suggestions: Annotated[bool, typer.Option("--suggestions", help="Show optimization suggestions")] = True,
    save_instrumented: Annotated[bool, typer.Option("--save-instrumented", help="Save instrumented code to current directory")] = False,
    output_dir: Annotated[Optional[Path], typer.Option("--output-dir", help="Directory to save instrumented code")] = None,
    no_cleanup: Annotated[bool, typer.Option("--no-cleanup", help="Keep temporary files (default: auto-cleanup)")] = False,
):
    """
    [bold]Analyze code structure[/bold] without energy measurement.

    This command performs static analysis of your code using Tree-sitter AST parsing
    to identify optimal instrumentation points for energy measurement. No code execution
    occurs - this is pure analysis for planning and optimization.

    [bold]Examples:[/bold]
    - [cyan]codegreen analyze python script.py[/cyan]
    - [cyan]codegreen analyze python module.py --verbose[/cyan]
    - [cyan]codegreen analyze python app.py --output analysis.json --suggestions[/cyan]
    - [cyan]codegreen analyze cpp main.cpp --verbose[/cyan]
    - [cyan]codegreen analyze python main.py --json[/cyan]

    [bold]Output formats:[/bold] JSON report with instrumentation points and suggestions
    [bold]Languages supported:[/bold] python, cpp, c, java
    """
    
    if not script.exists():
        if not json_output:
            console.print(f"[red]Error: Script file not found: {script}[/red]")
        else:
            print(json.dumps({"success": False, "error": f"Script file not found: {script}"}))
        raise typer.Exit(1)
    
    try:
        # Read source code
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
            # Display analysis results
            console.print(f"[green]\\[ok] Analysis completed![/green]")
            console.print(f"Analysis method: [cyan]{result.metadata.get('analysis_method', 'unknown')}[/cyan]")
            console.print(f"Parser available: [cyan]{result.metadata.get('parser_available', False)}[/cyan]")
            console.print(f"Instrumentation points: [cyan]{result.checkpoint_count}[/cyan]")
            console.print(f"Analysis time: [cyan]{result.metadata.get('analysis_time_ms', 0):.2f}ms[/cyan]")
            console.print(f"Source lines: [cyan]{result.metadata.get('source_lines', 0)}[/cyan]")
        
        # Save instrumented code if requested
        if save_instrumented:
            if not json_output:
                console.print(f"\n[green]Instrumenting code...[/green]")
            _ns = result.metadata.get('normalised_source', source_code)
            instrumented_code = engine.instrument_code(_ns, result.instrumentation_points, language.value, pre_normalised_source=_ns)

            # Create output directory if it doesn't exist
            if output_dir:
                output_path = Path(output_dir)
                output_path.mkdir(parents=True, exist_ok=True)
                instrumented_filename = script.stem + "_instrumented" + script.suffix
                instrumented_file_path = output_path / instrumented_filename
            else:
                instrumented_file_path = script.with_name(f'{script.stem}_instrumented{script.suffix}')
            
            with open(instrumented_file_path, 'w', encoding='utf-8') as f:
                f.write(instrumented_code)
            
            if not json_output:
                console.print(f"[green]\\[ok] Instrumented code saved to: {instrumented_file_path}[/green]")
        
        if verbose and result.instrumentation_points and not json_output:
            # Show detailed instrumentation points
            console.print(f"\n[bold]Instrumentation Points:[/bold]")
            table = Table()
            table.add_column("Type", style="cyan")
            table.add_column("Subtype", style="blue")
            table.add_column("Name", style="green")
            table.add_column("Line", style="yellow")
            table.add_column("Context", style="dim")
            
            for point in result.instrumentation_points:
                table.add_row(
                    point.type,
                    point.subtype,
                    point.name,
                    str(point.line),
                    point.context[:60] + "..." if len(point.context) > 60 else point.context
                )
            
            console.print(table)
        
        if show_suggestions and result.optimization_suggestions and not json_output:
            console.print(f"\n[bold yellow]Optimization Suggestions:[/bold yellow]")
            for i, suggestion in enumerate(result.optimization_suggestions, 1):
                console.print(f"  {i}. {suggestion}")
        
        # Output JSON results if requested or save to file
        analysis_data = {
            'timestamp': datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            'script': str(script),
            'language': result.language,
            'success': True,
            'analysis_metadata': {
                'method': result.metadata.get('analysis_method'),
                'parser_available': result.metadata.get('parser_available'),
                'time_ms': result.metadata.get('analysis_time_ms'),
                'source_lines': result.metadata.get('source_lines')
            },
            'instrumentation_points_count': result.checkpoint_count,
            'instrumentation_points': [
                {
                    'id': point.id,
                    'type': point.type,
                    'subtype': point.subtype,
                    'name': point.name,
                    'line': point.line,
                    'column': point.column,
                    'context': point.context,
                    'metadata': point.metadata
                }
                for point in result.instrumentation_points
            ],
            'optimization_suggestions': result.optimization_suggestions
        }

        if json_output:
            print(json.dumps(analysis_data, indent=2))
        
        if output:
            with open(output, 'w', encoding='utf-8') as f:
                json.dump(analysis_data, f, indent=2)
            if not json_output:
                console.print(f"[green]\\[ok] Analysis saved to: {output}[/green]")
        
        if not json_output:
            console.print(f"\n[green]\\[ok] Code analysis completed successfully![/green]")
        
    except Exception as e:
        if not json_output:
            console.print(f"[red]Analysis failed: {e}[/red]")
            if verbose:
                import traceback
                console.print(f"[red]Traceback: {traceback.format_exc()}[/red]")
        else:
            print(json.dumps({"success": False, "error": str(e)}))
        raise typer.Exit(1)

def comprehensive_init(
    force: Annotated[bool, typer.Option("--force", "-f", help="Force re-initialization even if config exists")] = False,
    interactive: Annotated[bool, typer.Option("--interactive", "-i", help="Interactive mode with user confirmation")] = True,
    config_path: Annotated[Optional[Path], typer.Option("--config", help="Custom config file path")] = None,
    auto_detect_only: Annotated[bool, typer.Option("--auto-detect-only", help="Only auto-detect, no user interaction")] = False,
    setup_permissions: Annotated[bool, typer.Option("--setup-permissions", help="Automatically run permission setup if needed")] = False,
):
    """
    [bold]Comprehensive CodeGreen system initialization[/bold].

    Performs intelligent system detection and configuration optimization:
    - [cyan]Environment detection[/cyan]: personal/server/HPC/container/CI environments
    - [cyan]Hardware sensor discovery[/cyan]: Intel RAPL, NVIDIA NVML, AMD ROCm
    - [cyan]Permission validation[/cyan]: RAPL access, GPU permissions, system capabilities
    - [cyan]Performance tuning[/cyan]: CPU scaling, memory optimization, threading
    - [cyan]Auto-configuration[/cyan]: generates optimized config based on your system

    This initialization caches all system information to avoid detection overhead
    during actual energy measurements, ensuring maximum measurement accuracy.

    [bold]Examples:[/bold]
    - [cyan]codegreen init[/cyan] - Interactive setup with confirmations
    - [cyan]codegreen init --auto-detect-only[/cyan] - Quick auto-detection
    - [cyan]codegreen init --setup-permissions[/cyan] - Auto-fix sensor permissions
    - [cyan]codegreen init --force[/cyan] - Re-initialize even if already configured
    """
    console.print(Panel.fit("[bold blue]CodeGreen Comprehensive Initialization[/bold blue]"))
    
    config_file_path = Path(config_path or os.environ.get("CODEGREEN_CONFIG") or _user_config_path())
    
    # Check if initialization already completed
    if not force and config_file_path and Path(config_file_path).exists():
        config = load_config(config_file_path)
        if config.get("initialization", {}).get("completed", False):
            console.print(f"[yellow]CodeGreen already initialized at: {config_file_path}[/yellow]")
            console.print("Use [cyan]--force[/cyan] to re-initialize")
            return
    
    # Step 1: Environment Detection
    console.print("\n[bold]Step 1: Environment Detection[/bold]")
    environment_info = detect_environment()
    
    # Step 2: Hardware Sensor Detection
    console.print("\n[bold]Step 2: Hardware Sensor Detection[/bold]")
    sensor_info = detect_hardware_sensors()
    
    # Step 3: Permission Validation
    console.print("\n[bold]Step 3: Permission Validation[/bold]")
    permission_info = check_energy_permissions()
    
    # Auto-run permission setup if requested and needed
    if setup_permissions and not permission_info.get("rapl_cpu", {}).get("accessible", False):
        install_dir = Path(__file__).resolve().parent.parent.parent / "install"
        setup_script = install_dir / "setup_permissions.sh"
        
        if install_dir.exists() and setup_script.exists():
            console.print("[blue]Auto-running permission setup...[/blue]")
            try:
                result = subprocess.run(
                    ["sudo", str(setup_script)],
                    capture_output=True, text=True, timeout=60
                )
                if result.returncode == 0:
                    console.print("[green]Permission setup completed![/green]")
                    # Re-check permissions after setup
                    permission_info = check_energy_permissions()
                else:
                    console.print("[red]Permission setup failed[/red]")
                    if result.stderr:
                        console.print(result.stderr)
            except subprocess.SubprocessError as e:
                console.print(f"[red]Setup script error: {e}[/red]")
            except subprocess.TimeoutExpired:
                console.print("[red]Setup script timeout[/red]")
        else:
            console.print("[yellow]Permission setup requested but script not found[/yellow]")
    
    # Display detection summary
    console.print("\n" + "="*60)
    console.print("[bold]Detection Summary[/bold]")
    console.print("="*60)
    
    # Environment table
    env_table = Table(title="Environment Information")
    env_table.add_column("Property", style="cyan")
    env_table.add_column("Value", style="green")
    env_table.add_row("Environment Type", environment_info["type"])
    env_table.add_row("Platform", environment_info["platform"])
    env_table.add_row("Deployment Mode", environment_info["deployment_mode"])
    console.print(env_table)
    
    # Hardware table  
    hw_table = Table(title="Hardware Sensors")
    hw_table.add_column("Sensor", style="cyan")
    hw_table.add_column("Status", style="green")
    hw_table.add_column("Details")
    
    for sensor, info in sensor_info.items():
        status = "Available" if info["available"] else "Unavailable"
        hw_table.add_row(sensor, status, info.get("details", ""))
    console.print(hw_table)
    
    # Permissions table
    perm_table = Table(title="Energy Access Permissions")
    perm_table.add_column("Resource", style="cyan") 
    perm_table.add_column("Status", style="green")
    perm_table.add_column("Details")
    
    for resource, info in permission_info.items():
        status = "Accessible" if info["accessible"] else "Denied"
        perm_table.add_row(resource, status, info.get("details", ""))
    console.print(perm_table)
    
    # Interactive confirmation (unless auto-detect-only)
    if interactive and not auto_detect_only:
        console.print("\n[bold]Configuration Confirmation[/bold]")
        
        # Environment-specific setup recommendations
        install_dir = Path(__file__).resolve().parent.parent.parent / "install"
        
        if not permission_info.get("rapl_cpu", {}).get("accessible", False):
            console.print("[yellow]RAPL Permission Setup Required[/yellow]")
            rapl_info = permission_info.get("rapl_cpu", {})
            if "fix_instructions" in rapl_info:
                for instruction in rapl_info["fix_instructions"]:
                    console.print(f"   [cyan]{instruction}[/cyan]")
            else:
                if install_dir.exists():
                    setup_script = install_dir / "setup_permissions.sh"
                    console.print(f"   Run: [cyan]sudo {setup_script}[/cyan]")
                else:
                    console.print("   Run: [cyan]sudo install/setup_permissions.sh[/cyan]")
        
        if environment_info["type"] == "container":
            console.print("[yellow]Container Environment Detected[/yellow]")
            if install_dir.exists():
                docker_script = install_dir / "docker-setup.sh"
                console.print(f"   See container setup: [cyan]{docker_script}[/cyan]")
            console.print("   May need --privileged or specific capabilities")
            
        elif environment_info["type"] == "hpc":
            console.print("[yellow]HPC Environment Detected[/yellow]")
            if install_dir.exists():
                hpc_module = install_dir / "hpc-module.lua"
                console.print(f"   HPC module available: [cyan]{hpc_module}[/cyan]")
            console.print("   Contact admin about module installation and permissions")
            
        # Offer to run setup automatically
        if not permission_info.get("rapl_cpu", {}).get("accessible", False):
            if install_dir.exists() and (install_dir / "setup_permissions.sh").exists():
                run_setup = typer.confirm("Run permission setup script automatically?")
                if run_setup:
                    console.print("[blue]Running permission setup...[/blue]")
                    try:
                        result = subprocess.run(
                            ["sudo", str(install_dir / "setup_permissions.sh")],
                            capture_output=True, text=True, timeout=60
                        )
                        if result.returncode == 0:
                            console.print("[green]Permission setup completed![/green]")
                            console.print("Re-running permission check...")
                            # Re-check permissions after setup
                            permission_info = check_energy_permissions()
                        else:
                            console.print("[red]Permission setup failed[/red]")
                            console.print(result.stderr)
                    except subprocess.SubprocessError as e:
                        console.print(f"[red]Setup script error: {e}[/red]")
                    except subprocess.TimeoutExpired:
                        console.print("[red]Setup script timeout[/red]")
        
        proceed = typer.confirm("Proceed with configuration generation?")
        if not proceed:
            console.print("[yellow]Initialization cancelled by user[/yellow]")
            return

    # Step 4: entries merged into the active config file (a user config keeps the bundled defaults for other keys)
    console.print("\n[bold]Step 4: Generating Configuration[/bold]")
    entries = generate_optimized_config(environment_info, sensor_info)

    def save() -> None:
        config_file_path.parent.mkdir(parents=True, exist_ok=True)
        current = json.loads(config_file_path.read_text()) if config_file_path.exists() else {}
        config_file_path.write_text(json.dumps(_deep_merge(current, entries), indent=2) + "\n")

    console.print("\n[bold]Step 5: Testing Configuration[/bold]")
    test_results = test_configuration(_deep_merge(_load_config(), entries))

    if test_results["success"]:
        console.print("[green]Configuration test successful![/green]")
        save()
        console.print(f"\n[green]Initialization completed successfully![/green]")
        console.print(f"Configuration saved to: [cyan]{config_file_path}[/cyan]")
        
        # Display next steps
        console.print("\n[bold]Next Steps:[/bold]")
        console.print("• Run [cyan]codegreen info[/cyan] to verify system status")
        console.print("• Test with [cyan]codegreen run --repeat 3 -- python3 -c 'sum(range(10**7))'[/cyan]")
        console.print("• Customize settings with [cyan]codegreen config --edit[/cyan]")
        
    else:
        console.print("[red]Configuration test failed[/red]")
        for error in test_results.get("errors", []):
            console.print(f"  • {error}")
        
        if interactive:
            save_anyway = typer.confirm("Save configuration anyway?")
            if save_anyway:
                save()
                console.print(f"Configuration saved with warnings: [cyan]{config_file_path}[/cyan]")
            else:
                console.print("[yellow]Configuration not saved[/yellow]")
        
        raise typer.Exit(1)

def show_info(
    detailed: Annotated[bool, typer.Option("--detailed", "-d", help="Show detailed information")] = False,
):
    """
    [bold]Display CodeGreen installation and system information[/bold].

    Provides comprehensive status overview including configuration files, runtime
    availability, sensor status, and system capabilities.

    [bold]Information included:[/bold]
    - Runtime file locations
    - Configuration file status and settings
    - Python package version and dependencies
    - Hardware sensor availability
    - System platform and environment details

    [bold]Examples:[/bold]
    - [cyan]codegreen info[/cyan] - Basic system information
    - [cyan]codegreen info --detailed[/cyan] - Comprehensive system details
    """
    console.print(Panel.fit("[bold blue]CodeGreen Installation Information[/bold blue]"))
    
    config_path = get_config_path()
    runtime_available = ensure_runtime_available()
    config = load_config(config_path)
    
    # Create info table
    table = Table(title="Installation Status")
    table.add_column("Component", style="cyan")
    table.add_column("Status", style="green")
    table.add_column("Details")
    
    # Configuration information
    if config_path:
        table.add_row("Config", "\\[ok] Found", str(config_path))
    else:
        table.add_row("Config", "- Default", "Using default configuration")
    
    # Runtime information
    if runtime_available:
        table.add_row("Runtime", "\\[ok] Available", "Python runtime modules found")
    else:
        table.add_row("Runtime", "- Missing", "Runtime modules not found")
    
    # System information
    table.add_row("Platform", "\\[ok]", f"{platform.system()} {platform.machine()}")
    table.add_row("Python", "\\[ok]", sys.version.split()[0])
    
    # Package information
    try:
        import codegreen
        table.add_row("Version", "\\[ok]", f"CodeGreen {_VERSION}")
    except Exception:
        table.add_row("Version", "-", "Unknown")
    
    console.print(table)
    
    if detailed:
        console.print("\n[bold]Configuration Details:[/bold]")
        config_table = Table()
        config_table.add_column("Setting", style="cyan")
        config_table.add_column("Value", style="green")
        
        m = config["measurement"]
        config_table.add_row("Default sensors", str(m["default_sensors"]))
        config_table.add_row("Enabled providers", ", ".join(n for n, p in m["nemb"]["providers"].items() if p["enabled"]))
        config_table.add_row("Sampler interval", f"{m['nemb']['coordinator']['measurement_interval_ms']} ms")
        config_table.add_row("Permission group", config["permissions"]["group"])
        config_table.add_row("Idle calibration", str(Path(config["calibration"]["path"]).expanduser()))
        
        console.print(config_table)

def capability_report(kinds: Optional[List[str]] = None) -> dict:
    """Availability of every registered metric provider, GPU provider and language sampler on this host, or of the
    registries named in kinds."""
    from codegreen.analysis import gpu_metrics, hwcounters, languages, line_sampling  # noqa: F401 (registration)
    from codegreen.analysis.metrics import PROVIDERS
    hwcounters.provider()
    from codegreen.analysis.metrics import Availability
    energy = SimpleNamespace(probe=lambda: [Availability(n, d["available"], "" if d["available"] else d["details"])
                                            for n, d in detect_hardware_sensors().items()])
    regs = {"metric": PROVIDERS, "gpu_series": gpu_metrics.GPU_SERIES, "gpu_replay": gpu_metrics.GPU_REPLAY,
            "gpu_framework": gpu_metrics.GPU_FRAMEWORKS, "language": languages.LANGUAGES, "energy": energy}
    unknown = sorted(set(kinds or []) - set(regs))
    if unknown:
        raise typer.BadParameter(f"unknown registries {unknown}; known: {sorted(regs)}")
    return {k: [a.to_dict() for a in regs[k].probe()] for k in kinds or regs}

def capabilities(kinds: Annotated[Optional[List[str]], typer.Argument(
        help="registries to probe (metric = hardware counters, gpu_series, gpu_replay, gpu_framework, language, energy = NEMB "
         "providers); default all")] = None):
    """Report, as JSON, which metrics, GPU providers, language samplers and NEMB energy providers this host supports (capability probes only)."""
    print(json.dumps(capability_report(kinds), indent=2, default=str))

def diagnose(
    test_sensors: Annotated[bool, typer.Option("--test-sensors", help="Run a live energy measurement test")] = False,
):
    """
    [bold]Diagnose CodeGreen installation and configuration issues[/bold].

    Performs comprehensive system diagnostics to identify and resolve common
    installation, configuration, and runtime problems. Provides actionable
    recommendations for fixing detected issues.

    [bold]Diagnostic checks include:[/bold]
    - Python dependencies and imports
    - Configuration file validity
    - Hardware sensor functionality
    - Counter access per provider (powercap, MSR, perf_event_paranoid, permission group, cluster lockdown)
    - Runtime module availability

    [bold]Examples:[/bold]
    - [cyan]codegreen doctor[/cyan] - Basic diagnostic checks
    - [cyan]codegreen doctor --test-sensors[/cyan] - Include sensor functionality tests
    - [cyan]codegreen doctor --test-sensors[/cyan] - Run live sensor test
    """
    console.print(Panel.fit("[bold green]CodeGreen Doctor - System Diagnosis[/bold green]"))
    
    issues = []
    warnings = []
    
    # Check dependencies
    try:
        import typer, rich, psutil
        console.print("[green]\\[ok][/green] Python dependencies available")
    except ImportError as e:
        issues.append(f"Missing Python dependency: {e}")
    # Check runtime
    if not ensure_runtime_available():
        warnings.append("Runtime modules not found - some features may not work")
    else:
        console.print("[green]\\[ok][/green] Runtime modules available")
    
    # Check configuration
    config_path = get_config_path()
    if not config_path:
        warnings.append("Default configuration file not found")
    else:
        console.print(f"[green]\\[ok][/green] Configuration: {config_path}")
    
    # Check NEMB native library
    nemb = _NEMBBackend()
    lib = nemb._load()
    if lib and lib is not False:
        console.print("[green]\\[ok][/green] NEMB native library loaded")
    else:
        issues.append("NEMB native library not found (energy measurement unavailable)")

    # Check energy backend availability
    backend = _get_energy_backend()
    if isinstance(backend, _TimeOnlyBackend):
        issues.append(f"No energy backend available (time-only fallback)")
    else:
        console.print(f"[green]\\[ok][/green] Energy backend: {backend.name}")

    # What NEMB does with the configured sensor selection, provider by provider
    if lib:
        selection = providers_env(None, _measurement_cfg())
        status = nemb.provider_status(selection)
        named = {"auto": "auto (every provider; a GPU counts in the total only when the run used it)",
                 "all": "all (every provider that initializes)"}.get(_measurement_cfg()["default_sensors"])
        console.print(f"Sensor selection: {selection or named}")
        note = {"unavailable": "did not initialize: {}", "counter_already_read": "not read again: {} reads its counter",
                "not_tried": "not tried: an earlier alternative initialized"}
        for p in status["providers"]:
            console.print(f"  [green]\\[ok][/green] {p['name']}: initialized" if p["status"] == "initialized" else
                          f"  [yellow]-[/yellow] {p['name']}: {escape(note[p['status']].format(p['detail']))}")
        if status["error"]:
            issues.append(f"Sensor selection {selection}: {status['error']}")

    # Check GPU (NVIDIA)
    gpu_detected = False
    if shutil.which("nvidia-smi"):
        try:
            r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                gpu_detected = True
                console.print(f"[green]\\[ok][/green] NVIDIA GPU: {r.stdout.strip().splitlines()[0]}")
        except Exception:
            pass
    if gpu_detected and not (lib and lib is not False):
        warnings.append("NVIDIA GPU detected but NEMB library not loaded (no GPU energy measurement)")
        warnings.append("Fix: pip install --force-reinstall --no-cache-dir codegreen")

    # Counter access per path: why a provider could not initialize, and the fix
    if sys.platform == "linux":
        console.print("Counter access:")
        for c in counter_access():
            mark = "[green]\\[ok][/green]" if c["ok"] else "[dim]-[/dim]" if c["ok"] is None else "[yellow]![/yellow]"
            console.print(f"  {mark} {c['name']}: {escape(c['detail'])}" + (f" ({escape(c['fix'])})" if c["fix"] and not c["ok"] else ""))
            if c["ok"] is False and c["name"].startswith("powercap"):
                issues.append(f"{c['name']}: {c['detail']}")
    elif sys.platform == "darwin":
        if not shutil.which("powermetrics"):
            warnings.append("powermetrics not found (macOS energy measurement unavailable)")

    # Test actual measurement if requested
    if test_sensors and not isinstance(backend, _TimeOnlyBackend):
        console.print("\n[bold]Testing energy measurement...[/bold]")
        try:
            backend._quiet = True
            e, t = backend.measure(["true"] if sys.platform != "win32" else ["cmd", "/c", "echo"], timeout=10)
            if e is not None and e > 0:
                console.print(f"[green]\\[ok][/green] Sensor test passed ({e:.4f} J in {t:.3f} s)")
            else:
                warnings.append(f"Sensor returned no energy data (elapsed {t:.3f}s)")
        except Exception as ex:
            issues.append(f"Sensor test failed: {ex}")

    # Summary
    console.print("\n[bold]Diagnosis Summary:[/bold]")
    
    if issues:
        console.print("[red]Issues found:[/red]")
        for issue in issues:
            console.print(f"  [red][!!][/red] {issue}")
    
    if warnings:
        console.print("[yellow]Warnings:[/yellow]")
        for warning in warnings:
            console.print(f"  [yellow]![/yellow] {warning}")
    
    if not issues and not warnings:
        console.print("[green]\\[ok] No issues found! CodeGreen appears to be properly installed.[/green]")
    
    if issues:
        console.print("\n[bold]Recommendations:[/bold]")
        console.print("1. Try reinstalling CodeGreen: [cyan]pip install --force-reinstall codegreen[/cyan]")
        console.print("2. Check system requirements in the documentation")
        console.print("3. Run [cyan]codegreen init[/cyan] to initialize sensors")
        console.print("4. Report issues at: https://github.com/SMART-Dal/codegreen/issues")

def config_management(
    show: Annotated[bool, typer.Option("--show", help="Show current configuration")] = False,
    edit: Annotated[bool, typer.Option("--edit", help="Edit configuration file")] = False,
    reset: Annotated[bool, typer.Option("--reset", help="Reset to default configuration")] = False,
):
    """
    [bold]Manage CodeGreen configuration and settings[/bold].

    View, modify, and manage CodeGreen's configuration including sensor preferences,
    measurement accuracy settings, performance tuning, and environment-specific
    optimizations. All changes are validated before saving.

    Works out of the box with sensible defaults. Customize by creating
    a user config at [cyan]~/.codegreen/config.json[/cyan] (overrides package defaults).

    [bold]Key settings:[/bold] (defaults are the bundled config.json)
    - [cyan]measurement_interval_ms[/cyan]: sampler period (default: {interval} ms)
    - [cyan]measurement_buffer_size[/cyan]: ring buffer capacity (default: {buffer})
    - [cyan]cross_validation_threshold[/cyan]: provider agreement threshold (default: {xval})
    - Provider enable/disable: measurement.nemb.providers.<name>.enabled ([cyan]intel_rapl[/cyan], [cyan]amd_rapl[/cyan], [cyan]nvidia_gpu[/cyan], [cyan]amd_gpu[/cyan])
    - [cyan]measurement.default_sensors[/cyan]: sensors measured when --sensors is not given (default: {sensors})

    [bold]Examples:[/bold]
    - [cyan]codegreen config[/cyan]         - Show active settings summary
    - [cyan]codegreen config --show[/cyan]  - Full JSON dump
    - [cyan]codegreen config --edit[/cyan]  - Open user config in editor (creates if needed)
    - [cyan]codegreen config --reset[/cyan] - Delete user config, revert to defaults
    """
    config_path = get_config_path()
    user_config = Path.home() / ".codegreen" / "config.json"

    if show:
        if config_path:
            console.print(f"[green]Active config:[/green] {config_path}")
            if config_path == user_config:
                console.print(f"  [dim](user override -- delete to revert to defaults)[/dim]")
            config = load_config(config_path)
            console.print(json.dumps(config, indent=2))
        else:
            console.print("[yellow]No configuration file found (using built-in defaults)[/yellow]")

    elif edit:
        if not user_config.exists():
            if config_path:
                user_config.parent.mkdir(parents=True, exist_ok=True)
                import shutil
                shutil.copy2(config_path, user_config)
                console.print(f"[green]Created user config:[/green] {user_config}")
                console.print(f"  [dim]Copied defaults from {config_path}[/dim]")
            else:
                console.print("[red]No default config to copy[/red]")
                raise typer.Exit(1)
        editor = os.environ.get("EDITOR", os.environ.get("VISUAL", "nano"))
        console.print(f"[blue]Opening {user_config} with {editor}[/blue]")
        os.execvp(editor, [editor, str(user_config)])

    elif reset:
        if user_config.exists():
            user_config.unlink()
            console.print(f"[green]Removed user config:[/green] {user_config}")
            console.print(f"  Using package defaults from: {get_config_path() or 'built-in'}")
        else:
            console.print("[dim]No user config to reset (already using defaults)[/dim]")

    else:
        # No flag: show summary of what's active and how to customize
        console.print(f"[bold]Configuration[/bold]")
        if config_path:
            console.print(f"  Active: {config_path}")
        else:
            console.print(f"  Active: built-in defaults")
        if user_config.exists():
            console.print(f"  User override: {user_config}")
        else:
            console.print(f"  User override: [dim]none (using defaults)[/dim]")
        config = load_config(config_path)
        coord = config["measurement"]["nemb"]["coordinator"]
        console.print(f"\n[bold]Measurement Settings[/bold]")
        console.print(f"  Sampling interval:  {coord['measurement_interval_ms']} ms")
        console.print(f"  Buffer size:        {coord['measurement_buffer_size']}")
        console.print(f"  Sampler CPU:        {coord['sampler_cpu']}")
        console.print(f"\n[dim]To customize: codegreen config --edit[/dim]")
        console.print(f"[dim]Full dump:    codegreen config --show[/dim]")

def init_sensors():
    """
    [bold]Initialize energy sensor permissions[/bold].

    Creates the permission group (config permissions.group), adds the current user,
    and sets read permissions on the powercap energy files (intel-rapl and amd_rapl
    zones). A udev rule ensures permissions persist across reboots. Must be run
    once with sudo.

    [bold]Examples:[/bold]
    - [cyan]sudo codegreen init-sensors[/cyan] - Set up RAPL access
    """
    import os
    import pwd
    import grp
    from pathlib import Path

    perm = load_config()["permissions"]
    group, prefixes, root = perm["group"], perm["powercap_prefixes"], Path(perm["powercap_dir"])
    zone_files = lambda name: [f for pre in prefixes for f in root.glob(f"{pre}*/{name}")]

    # First check if sensors are already accessible (no sudo needed)
    rapl_test_paths = zone_files("energy_uj")
    if rapl_test_paths:
        try:
            rapl_test_paths[0].read_text()
            console.print("[green]Sensors already initialized and accessible![/green]")
            console.print("")
            console.print("Current user has permission to read RAPL sensors.")
            console.print("You can now use CodeGreen commands without sudo:")
            console.print("  codegreen info")
            console.print("  codegreen run --repeat 3 -- python3 -c 'sum(range(10**7))'")
            return
        except PermissionError:
            pass

    # Check if running as root
    if not _is_root():
        console.print("[red]This command must be run with sudo[/red]")
        console.print("[yellow]Usage: sudo codegreen init-sensors[/yellow]")
        raise typer.Exit(1)

    # Get actual user
    actual_user = os.environ.get('SUDO_USER', os.environ.get('USER'))
    if not actual_user or actual_user == 'root':
        console.print("[red]Could not determine actual user[/red]")
        raise typer.Exit(1)

    console.print(f"[bold blue]Setting up CodeGreen for user: {actual_user}[/bold blue]")
    console.print("")

    try:
        # 1. Create the group
        console.print(f"[cyan]Creating '{group}' group...[/cyan]")
        try:
            grp.getgrnam(group)
            console.print("  \\[ok] Group already exists")
        except KeyError:
            subprocess.run(['groupadd', group], check=True)
            console.print("  \\[ok] Group created")

        # 2. Add user to group
        console.print(f"[cyan]Adding {actual_user} to '{group}' group...[/cyan]")
        user_groups = [g.gr_name for g in grp.getgrall() if actual_user in g.gr_mem]
        if group not in user_groups:
            subprocess.run(['usermod', '-aG', group, actual_user], check=True)
            console.print("  \\[ok] User added to group")
        else:
            console.print("  \\[ok] User already in group")

        # 3. Set permissions on every powercap zone
        console.print("[cyan]Setting powercap permissions...[/cyan]")
        count = 0
        for name in ("energy_uj", "max_energy_range_uj"):
            for zone_file in zone_files(name):
                subprocess.run(['chgrp', group, str(zone_file)], check=False)
                subprocess.run(['chmod', 'g+r', str(zone_file)], check=False)
                count += name == "energy_uj"

        if count > 0:
            console.print(f"  \\[ok] Set permissions on {count} powercap zones")
        else:
            console.print("  ! No powercap zones found (CPU may not support it)")

        # 4. Create udev rule
        console.print("[cyan]Creating udev rule for persistent permissions...[/cyan]")
        udev_rule = "# CodeGreen - Persistent powercap permissions\n" + "".join(
            f'SUBSYSTEM=="powercap", KERNEL=="{pre}:*", GROUP="{group}", MODE="0640"\n' for pre in prefixes)
        udev_file = Path("/etc/udev/rules.d/99-codegreen-rapl.rules")
        udev_file.write_text(udev_rule)
        console.print(f"  \\[ok] Created {udev_file}")

        # 5. Reload udev
        console.print("[cyan]Reloading udev rules...[/cyan]")
        subprocess.run(['udevadm', 'control', '--reload-rules'], check=False)
        subprocess.run(['udevadm', 'trigger'], check=False)
        console.print("  \\[ok] Udev rules reloaded")

        console.print("")
        console.print("[green]Sensor setup complete![/green]")
        console.print("")
        console.print("[yellow]IMPORTANT: Log out and log back in for group changes to take effect[/yellow]")
        console.print("")
        console.print("After relogin, test with:")
        console.print("  codegreen info")
        console.print("  codegreen run --repeat 3 -- python3 -c 'sum(range(10**7))'")
        console.print("")
        console.print("[green]No sudo needed after this![/green]")

    except Exception as e:
        console.print(f"[red]Setup failed: {e}[/red]")
        raise typer.Exit(1)

def monitor_energy(
    duration: Annotated[Optional[float], typer.Option("--duration", "-d", help="Stop after N seconds (default: run until Ctrl-C)")] = None,
    interval: Annotated[Optional[int], typer.Option("--interval", "-i", help="Sample period in ms (config floor enforced)")] = None,
    pid: Annotated[Optional[int], typer.Option("--pid", "-p", help="Attribute energy to this process via CPU% share")] = None,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Stream samples as JSON-lines to this file")] = None,
    rotate_mb: Annotated[Optional[int], typer.Option("--rotate-mb", help="Rotate JSONL when it exceeds N MB (0 = disabled)")] = None,
    max_in_memory: Annotated[Optional[int], typer.Option("--max-in-memory", help="Bound in-memory sample deque (0 = drop when -o set)")] = None,
    max_labels: Annotated[Optional[int], typer.Option("--max-labels", help="Cap distinct annotation labels; overflow collapses into __other__ bucket (0 = unlimited)")] = None,
    listen_socket: Annotated[Optional[str], typer.Option("--listen-on-socket", help="Bind a UDS for request-annotation events ('default' = per-user path, see annotate_request)")] = None,
    attribution_mode: Annotated[Optional[str], typer.Option("--attribution-mode", help="PID share backend: auto|cgroup_v2|cgroup_v1|cpu_percent (default: auto)")] = None,
    exporter: Annotated[Optional[List[str]], typer.Option("--exporter", help="Enable a telemetry exporter sink (repeatable). Known: otlp, prometheus. Requires `pip install codegreen\\[otlp]` for OTLP or `codegreen\\[prometheus]` for Prometheus.")] = None,
    otlp_endpoint: Annotated[Optional[str], typer.Option("--otlp-endpoint", help="OTLP/gRPC collector endpoint (overrides monitor.exporters.otlp.endpoint)")] = None,
    prometheus_port: Annotated[Optional[int], typer.Option("--prometheus-port", help="Prometheus /metrics port (overrides monitor.exporters.prometheus.port). 0 = ephemeral.")] = None,
    prometheus_listen_addr: Annotated[Optional[str], typer.Option("--prometheus-listen-addr", help="Prometheus bind address (overrides monitor.exporters.prometheus.listen_addr). Default 127.0.0.1; non-loopback emits a runtime warning.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print final summary as JSON")] = False,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Suppress live sample output")] = False,
):
    """[bold]Continuously sample[/bold] system energy without launching a workload.

    Use this for already-running services (web servers, daemons) where the
    Session API cannot be embedded. Samples cumulative energy from the NEMB
    backend at fixed intervals; optionally attributes a share to a target PID
    or per-request via the UDS annotation channel.

    [bold]Examples:[/bold]
    - [cyan]codegreen monitor -d 30[/cyan] - sample for 30 seconds
    - [cyan]codegreen monitor --pid 1234 -o energy.jsonl[/cyan] - attribute to PID
    - [cyan]codegreen monitor -i 1000 -d 3600[/cyan] - 1Hz sampling for 1 hour
    - [cyan]codegreen monitor --listen-on-socket default -o energy.jsonl[/cyan]
      - accept request annotations from a Flask/Django/FastAPI middleware
    - [cyan]codegreen monitor --max-labels 1000[/cyan]
      - cap distinct labels at 1000; overflow collapses to `__other__`

    [bold]Signals:[/bold] SIGINT/SIGTERM stop cleanly (summary flushed).
    SIGHUP re-reads `monitor.*` from config.json and hot-applies
    `--interval`, `--rotate-mb`, `--max-in-memory`, `--max-labels`
    without dropping in-flight annotations or the open JSONL position.
    """
    from codegreen import Monitor
    import signal

    def _fail(msg: str) -> None:
        rec = {"success": False, "error": msg}
        if json_output:
            print(json.dumps(rec), file=sys.stderr)
        else:
            print(f"error: {msg}", file=sys.stderr)
        raise typer.Exit(1)

    exporters_req = list(exporter) if exporter else None
    exporter_overrides: Dict[str, Dict[str, Any]] = {}
    if otlp_endpoint:
        exporter_overrides["otlp"] = {"endpoint": otlp_endpoint}
        if not exporters_req or "otlp" not in exporters_req:
            _fail("--otlp-endpoint requires --exporter otlp")
    if prometheus_port is not None or prometheus_listen_addr is not None:
        if not exporters_req or "prometheus" not in exporters_req:
            _fail("--prometheus-port/--prometheus-listen-addr require --exporter prometheus")
        prom_over: Dict[str, Any] = {}
        if prometheus_port is not None:
            prom_over["port"] = int(prometheus_port)
        if prometheus_listen_addr is not None:
            prom_over["listen_addr"] = str(prometheus_listen_addr)
        exporter_overrides["prometheus"] = prom_over
    try:
        mon = Monitor(interval_ms=interval, duration_s=duration, pid=pid,
                      output_file=str(output) if output else None,
                      rotate_mb=rotate_mb, max_samples_in_memory=max_in_memory,
                      listen_socket_path=listen_socket,
                      attribution_mode=attribution_mode,
                      max_labels=max_labels,
                      exporters=exporters_req,
                      exporter_overrides=exporter_overrides or None)
    except (ValueError, RuntimeError) as e:
        _fail(str(e))

    def _on_sigint(signum, frame):
        mon._stop_evt.set()
    def _on_sighup(signum, frame):
        mon.request_reload()
    signal.signal(signal.SIGINT, _on_sigint)
    signal.signal(signal.SIGTERM, _on_sigint)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _on_sighup)

    try:
        mon.start()
    except (ValueError, RuntimeError) as e:
        _fail(str(e))
    eff_interval = int(mon._interval_s * 1000)
    if not quiet and not json_output:
        console.print(f"[green]Monitoring[/green] (interval={eff_interval}ms"
                      + (f", duration={duration}s" if duration else ", press Ctrl-C to stop")
                      + (f", pid={pid}" if pid else "")
                      + (f", listen={listen_socket}" if listen_socket else "") + ")")

    if not quiet and not json_output:
        last_n = 0
        try:
            while not mon._stop_evt.is_set() and (mon._thread and mon._thread.is_alive()):
                time.sleep(min(1.0, mon._interval_s * 2))
                cur = mon._samples_count
                if cur > last_n and mon._samples:
                    s = mon._samples[-1]
                    extra = f" cpu={s.get('proc_cpu_percent','-')}%" if pid else ""
                    console.print(f"  t={s['t']:>6.1f}s  dJ={s['joules_delta']:>7.2f}  W={s['watts']:>6.1f}{extra}")
                    last_n = cur
        except KeyboardInterrupt:
            mon._stop_evt.set()
    else:
        if mon._thread:
            mon._thread.join()

    summary = mon.stop()
    if json_output:
        print(json.dumps({"success": summary["validity"]["status"] == "valid", **summary}))
    else:
        console.print("\n[bold]Summary[/bold]")
        console.print(f"  duration: {summary['duration_s']:.2f} s")
        console.print(f"  total energy: {summary['total_joules']:.3f} J ({summary['total_joules']/3600.0:.4f} Wh)")
        console.print(f"  avg power: {summary['avg_watts']:.2f} W")
        console.print(f"  samples: {summary['samples']} valid, {summary['invalid_samples']} failed reads")
        for code, text in {**summary["validity"]["detail"], **summary["validity"]["warnings"]}.items():
            console.print(f"  [yellow]{code}: {text}[/yellow]")
        if pid:
            backend = summary.get("attribution_backend") or "cpu_percent"
            console.print(f"  pid {pid} attributed: {summary['proc_attributed_joules']:.3f} J [backend={backend}]")
        if summary.get('terminated_reason'):
            console.print(f"  [yellow]terminated: {summary['terminated_reason']}[/yellow]")
        if summary.get("per_label"):
            console.print(f"  [bold]Per-label[/bold] ({len(summary['per_label'])} groups):")
            for name, b in summary["per_label"].items():
                console.print(f"    {name:30s} n={b['count']:>5d} J={b['joules_total']:>8.3f} "
                              f"p50={b['latency_ms_p50']:>6.1f}ms p95={b['latency_ms_p95']:>6.1f}ms")
        if output:
            console.print(f"  samples written: [cyan]{output}[/cyan]")

def timeline_cmd(
    out: Annotated[Path, typer.Option("--out", help="Perfetto/Chrome trace JSON to write (ui.perfetto.dev)")],
    nemb: Annotated[Optional[Path], typer.Option("--nemb", help="NEMB time series JSON (power + cumulative energy)")] = None,
    jfr: Annotated[Optional[Path], typer.Option("--jfr", help="`jfr print --json` output (stacks, GC, allocation)")] = None,
    jfr_offset_ns: Annotated[int, typer.Option(help="monotonic minus realtime ns taken during the run")] = 0,
    torch_trace: Annotated[Optional[Path], typer.Option("--torch", help="torch.profiler Chrome trace JSON")] = None,
    torch_offset_ns: Annotated[int, typer.Option(help="ns added to Kineto ts to reach the monotonic clock")] = 0,
    rel_change: Annotated[float, typer.Option(help="power change (fraction) that starts a phase")] = 0.2,
    confirm: Annotated[int, typer.Option(help="consecutive samples confirming a phase change")] = 3,
    gap_min_us: Annotated[float, typer.Option(help="GPU idle gap counted above this length")] = 10.0,
    launch_bound_frac: Annotated[float, typer.Option(help="gap share covered by CUDA launches to call it launch-bound")] = 0.8,
):
    """One time axis for a run: power, CPU stacks, GC, allocation and GPU kernels,
    exported for ui.perfetto.dev plus a phase and bottleneck summary."""
    from codegreen.analysis import timeline as tl
    if not (nemb or jfr or torch_trace):
        raise typer.BadParameter("give at least one of --nemb, --jfr, --torch")
    tr = tl.Trace()
    if nemb:
        tr = tr.merge(tl.from_nemb(json.loads(nemb.read_text())))
    if jfr:
        tr = tr.merge(tl.from_jfr(json.loads(jfr.read_text()), jfr_offset_ns))
    if torch_trace:
        tr = tr.merge(tl.from_torch(json.loads(torch_trace.read_text()), torch_offset_ns))
    out.write_text(json.dumps(tl.to_perfetto(tr)))
    print(json.dumps(tl.analyze(tr, rel_change=rel_change, confirm=confirm, gap_min_ns=int(gap_min_us * 1000),
                                launch_bound_frac=launch_bound_frac), indent=2, default=str))

def callgraph_cmd(
    report: Annotated[Path, typer.Argument(help="A `codegreen project` report (--json output or -o DIR/project_results.json)")],
    fmt: Annotated[str, typer.Option("--format", "-f", help="json, dot (Graphviz) or mermaid")] = "json",
    run: Annotated[int, typer.Option("--run", help="Index of the run in the report's runs (-1: the last)")] = -1,
):
    """Render the call graph of an existing project report: project functions with their self and total energy,
    caller -> callee edges with their energy and share of the callee's total (json also lists the library calls).
    Runs no measurement."""
    from codegreen.cli.sampled import render_callgraph
    try:
        print(render_callgraph(json.loads(report.read_text()), fmt, run), end="")
    except (ValueError, OSError) as e:
        console.print(f"[red]{escape(str(e))}[/red]")
        raise typer.Exit(1)

app.add_typer(calibrate_app, name="calibrate", rich_help_panel="Setup")
app.command("measure", rich_help_panel="Measurement")(measure_energy)
app.command("analyze", rich_help_panel="Measurement")(analyze_code_structure)
app.command("init", rich_help_panel="Setup")(comprehensive_init)
app.command("info", rich_help_panel="Diagnostics")(show_info)
app.command("capabilities", rich_help_panel="Diagnostics")(capabilities)
app.command("doctor", rich_help_panel="Diagnostics")(diagnose)
app.command("validate", rich_help_panel="Validation")(validate)
_bundled = json.loads(_package_file("config.json").read_text())["measurement"]
config_management.__doc__ = config_management.__doc__.format(
    interval=_bundled["nemb"]["coordinator"]["measurement_interval_ms"], buffer=_bundled["nemb"]["coordinator"]["measurement_buffer_size"],
    xval=_bundled["nemb"]["coordinator"]["cross_validation_threshold"], sensors=_bundled["default_sensors"])
app.command("config", rich_help_panel="Setup")(config_management)
app.command("init-sensors", rich_help_panel="Setup")(init_sensors)
app.command("measure-workload", hidden=True, rich_help_panel="Validation")(run_measure_workload)
app.command("benchmark", rich_help_panel="Validation")(run_benchmark)
app.command("run", rich_help_panel="Measurement")(run_command)
app.command("monitor", rich_help_panel="Measurement")(monitor_energy)
app.command("project", rich_help_panel="Measurement")(project_energy)
app.command("timeline", rich_help_panel="Measurement")(timeline_cmd)
app.command("callgraph", rich_help_panel="Measurement")(callgraph_cmd)

def main_cli():
    """Main entry point for the CLI."""
    try:
        app()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user[/yellow]")
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]Unexpected error: {e}[/red]")
        if os.environ.get('CODEGREEN_DEBUG'):
            import traceback
            console.print(traceback.format_exc())
        raise typer.Exit(1)

if __name__ == '__main__':
    main_cli()
