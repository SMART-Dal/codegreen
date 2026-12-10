# CodeGreen Usage Guide

A comprehensive guide to building, installing, configuring, and using CodeGreen for energy-aware software development.

> **Note**: This document is auto-generated from the official commands reference.

## 📋 Table of Contents

1. [Installation & Setup](#1-installation--setup)
2. [Global Options](#2-global-options--flags)
3. [Measure Energy](#3-command-measure---measure-energy-consumption)
4. [Analyze Code](#4-command-analyze---analyze-code-structure)
5. [System Initialization](#5-command-init---initialize-system)
6. [System Info](#6-command-info---system-information)
7. [Diagnostics](#7-command-doctor---diagnostics)
8. [Benchmarks](#8-command-benchmark---built-in-benchmarks)
9. [Validation](#9-command-validate---validation-tests)
10. [Configuration](#10-command-config---configuration-management)

---

## 1. Installation & Setup

### Prerequisites
```bash
sudo apt-get install build-essential cmake pkg-config
sudo apt-get install libjsoncpp-dev libcurl4-openssl-dev libsqlite3-dev
```

### Install CodeGreen
```bash
git clone https://github.com/SMART-Dal/codegreen.git
cd codegreen
./install.sh
```

### Verify Installation
```bash
codegreen --version
codegreen info
```

### Enable Energy Measurements
Requires sudo permissions for hardware sensor access:
```bash
sudo codegreen init-sensors
# OR
codegreen init --interactive
```

---

## 2. Global Options & Flags

All commands support these global options:

*   `--debug`: Enable debug output with detailed logging
*   `--config PATH`: Use custom configuration file
*   `--version, -v`: Show version and exit
*   `--log-level LEVEL`: Set logging level (DEBUG|INFO|WARNING|ERROR)
*   `--help, -h`: Show help message

**Examples:**
```bash
codegreen --debug measure python script.py
codegreen --config ./custom.json measure python app.py
```

---

## 3. Command: `measure` - Measure Energy Consumption

Instruments code, executes it, and measures energy consumption using hardware sensors (Intel RAPL, NVIDIA NVML, AMD).

**Synopsis:**
```bash
codegreen measure [OPTIONS] LANGUAGE SCRIPT [ARGS...]
```

**Supported Languages:** python, cpp, c, java

**Options:**
*   `-o, --output PATH`: Save results to file (JSON format)
*   `-s, --sensors SENSOR`: NEMB providers to measure (rapl, nvidia, amd_gpu, amd_cpu; default: every provider that initializes). An invalid measurement exits 3; see the `validity` block in `--json` output
*   `--cores CPUS`: pin the workload to these CPUs (a command that already uses taskset/numactl is refused)
*   `-t, --timeout SECONDS`: Execution timeout
*   `--verbose`: Show detailed output
*   `--json`: Output results in JSON format
*   `--no-cleanup`: Keep temporary instrumented files
*   `--instrumented`: Script is already instrumented (skip instrumentation step)

**Examples:**
```bash
# Basic measurement
codegreen measure python script.py

# Specific sensors
codegreen measure python ml_train.py --sensors rapl nvidia

# Measure C++ program
codegreen measure cpp main.cpp
```

---

## 3b. Command: `project` - Per-function energy of a whole project

```bash
codegreen project <language> <dir> --run-cmd "<workload>" [--build-cmd "<build>"] [--cores 2-9] [--json] [-o out/]
```

The project is **always instrumented in a copy** (reflink where the filesystem supports it, `.git` included; only `project.copy.exclude` names and the language's declared `build_outputs` are left out). The original is never written, so an interrupted run leaves nothing to restore. `--workdir DIR` places the copy (must be empty; kept afterwards), `--no-cleanup` keeps the temporary copy, `--launcher docker` runs the workload in `launchers.docker.image`. Absolute paths into the original inside `--build-cmd`, `--run-cmd` and `--source-glob` are rewritten to the copy (`meta.path_rewrites`); reported `file` paths point back at the original. `BUILD_CACHE_SHARED` warns when a declared shared cache (`~/.m2/repository`, `~/.gradle/caches`, ccache) exists. `SOURCE_NOT_EXERCISED` marks a run whose workload never executed the copy.

**Passes**

1. *Sampled pass* (always, uninstrumented): a timed stack sampler (py-spy, async-profiler/JFR, perf, node `--cpu-prof`) runs with the workload while this process records ONE NEMB energy series (its sampler pinned outside `--cores`). Each counter interval's energy is split over the samples in it (`codegreen.analysis.attribution`). Idle power comes from `codegreen calibrate idle` (the `.../sampled` configuration); without it energies are raw (`energy_unit: raw_j`) and `IDLE_UNCALIBRATED` is reported. Static (idle) energy per function needs a wall pass, one process and idle power, else `STATIC_RUN_LEVEL_ONLY`.
2. *Probe pass* (`--basis probe|auto`, `--overhead-check`): the selected functions are instrumented, the copy rebuilt and run. `--select sampled` instruments only the functions the sampled pass found (`measurement.project.selection`), `--functions FILE` those named in FILE (record names, one per line; with `--select sampled` the intersection). `CHECKPOINT_CAP_PREDICTED` stops a run whose probe rate projects beyond the runtime's checkpoint cap after `project.cap.early_check_s`. The progress contract: the probe run exports `measurement.project.cap.progress_file_env` (a file path) and the runtime rewrites `{"checkpoints": <probes so far>, "elapsed_s": <seconds since its first probe>, "cap": <max checkpoints>}` there atomically, at most every `cap.write_interval_s`; the projection is `checkpoints / elapsed_s x` the uninstrumented wall time against `cap`. The Python runtime writes it; Java and native runtimes do not yet, and such a run reports `cap_check: "unavailable"` (warning `CAP_CHECK_UNAVAILABLE`), never a pass. Probe cost comes from the runtimes' calibration (CG_CP_META `calibration` for Java, NEMB `probe.calibration` for Python/native: medians `c_self_*` and `c_child_*` in wall and CPU ns), used by `--basis auto` and `--overhead-check` through `attribution.probe_cost_ns`, `predicted_overhead`, `probe_corrected`, `probe_quality` and `probe_basis_inputs`. Not supported with `--launcher docker`.

`--basis sampled|probe|auto` (default `attribution.default_basis`, `sampled`) picks the primary basis per function: `probe` uses the probe record of every instrumented function, `auto` applies `attribution.basis_rule` (probe only for coarse functions whose probe cost and call length allow it). Each function reports both bases (`sampled_*`, `probe_*`), `primary_basis`, `basis_reason` and `basis_disagreement`.

`--overhead-check` runs `measurement.project.overhead.runs` interleaved pairs of the uninstrumented workload (in a second copy) and the probe pass and compares their medians: `overhead.measured_fraction` (harness score when `measurement.project.overhead.harnesses` matches the command, e.g. JMH `-rf json`, else workload CPU time) against `overhead.predicted_fraction` (probe counts x the runtimes' calibrated per-call cost, on the CPU clock over the uninstrumented CPU time when available). `overhead.log_ratio` is `ln((1 + measured) / (1 + predicted))` with its bootstrap interval `overhead.log_ratio_ci`. Flags: `OVERHEAD_HIGH`, `OVERHEAD_MISPREDICTED` (`abs(log_ratio)` above `validate.overhead_log_tol`), `OVERHEAD_UNMEASURED`, `OVERHEAD_UNINFORMATIVE` (the interval's half-width exceeds `validate.overhead_log_tol`).

**Output (`schema_version` "2")**: `runs[i].functions` maps record name (`name`, or `name@file[@line]` where a name repeats) to `exclusive_pct`, `energy_pct`, `self_ratio`, `verdict`, `file`, `line`, `calls`, `energy_per_call_uj` (the fields ADEPT consumes; now from each function's primary basis; `calls` is 0 and `energy_per_call_uj` null for a function the probe pass did not instrument), `energy_unit`, `static_self_j`, `wait_ns`, `sampled_self_share` and its CI, `probe_excl_share_dyn`. `runs[i].attribution` holds the engine's run record (`run.energy_j`, `dyn_j`, `static_j`, runtime-thread and unattributed energy, assumptions), the non-project and static results, the checked identity (`identity_residual_j`: methods + runtime threads + unattributed = total), `concentration` (top1, top3, k50, k80, k90, hhi, n_eff) and `gpu` (per GPU domain, when the workload writes a framework profiler trace to the file named by the `CODEGREEN_GPU_TRACE` environment variable, which the sampled pass exports with a path under the output directory; `--sync-device` stays the fallback). In the sampled pass a counter or stall problem of a GPU provider is a warning (the CPU samples split the CPU domains' series only), never fatal. `hotspots` lists every function. Full build and run logs are in `<output>/logs`.

## 4. Command: `analyze` - Analyze Code Structure

Performs static analysis using Tree-sitter AST parsing to identify instrumentation points. No code execution - pure analysis.

**Synopsis:**
```bash
codegreen analyze [OPTIONS] LANGUAGE SCRIPT
```

**Options:**
*   `-o, --output PATH`: Save analysis to file
*   `--verbose`: Show detailed instrumentation points
*   `--suggestions`: Show optimization suggestions
*   `--save-instrumented`: Save instrumented code to current directory
*   `--output-dir PATH`: Directory for instrumented code

**Examples:**
```bash
# Basic analysis
codegreen analyze python script.py

# Save instrumented code for review
codegreen analyze python module.py --save-instrumented --output-dir ./instrumented
```

---

## 5. Command: `init` - Initialize System

Comprehensive system initialization: detects hardware, configures sensors, sets permissions, generates optimized configuration.

**Synopsis:**
```bash
codegreen init [OPTIONS]
```

**Options:**
*   `--interactive`: Interactive setup with prompts
*   `--auto-detect-only`: Auto-detect only, no prompts
*   `--sensors SENSOR`: Specify sensors to initialize
*   `--force`: Overwrite existing configuration

---

## 6. Command: `info` - System Information

Display CodeGreen installation, hardware sensors, and system information.

**Synopsis:**
```bash
codegreen info [OPTIONS]
```

**Output Includes:**
*   CodeGreen version and paths
*   Available sensors (RAPL, NVIDIA, AMD)
*   Sensor permissions status
*   Python runtime availability
*   Language support status

---

## 7. Command: `doctor` - Diagnostics

Comprehensive diagnostics to identify and fix common issues.

**Synopsis:**
```bash
codegreen doctor [OPTIONS]
```

**Options:**
*   `--verbose`: Show detailed diagnostic output
*   `--fix`: Attempt to fix issues automatically (e.g., permissions)

---

## 8. Command: `benchmark` - Built-in Benchmarks

Measure energy consumption using built-in synthetic workloads. Useful for validating sensor accuracy and system calibration.

**Synopsis:**
```bash
codegreen benchmark [OPTIONS] WORKLOAD
```

**Workloads:** cpu_stress, memory_stress, mixed, gpu_compute

**Options:**
*   `--duration SECONDS`: Duration of benchmark (default: 10)
*   `--intensity LEVEL`: Workload intensity (low|medium|high)
*   `--output PATH`: Save results to file

**Example:**
```bash
codegreen run --repeat 3 -- python3 -c 'sum(range(10**7))'
```

---

## 9. Command: `validate` - Validation Tests

Check the energy attribution against ground-truth programs shipped with CodeGreen (serial, threaded, idle and energy programs in Python and Java, and a GPU program when a GPU is present). Run `codegreen calibrate idle` first, on a quiet host. Exit status 1 when a criterion fails.

**Synopsis:**
```bash
codegreen validate [OPTIONS] [PROGRAM]...
```

**Options:**
*   `-o, --output PATH`: Write the machine-readable report
*   `--json`: Print only the report on stdout
*   `--list`: List the programs and exit

---

## 10. Command: `config` - Configuration Management

View, edit, and manage CodeGreen configuration.

**Synopsis:**
```bash
codegreen config [OPTIONS]
```

**Options:**
*   `--show`: Display current configuration
*   `--edit`: Open configuration in editor
*   `--reset`: Reset to default configuration
*   `--validate`: Validate configuration syntax

---

**Configuration File Locations:**
1. `--config PATH` or `CODEGREEN_CONFIG`
2. `~/.codegreen/config.json` (user config, merged over the bundled defaults)
3. `codegreen/config.json` (bundled with the package)