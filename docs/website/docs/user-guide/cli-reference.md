# CLI Reference

Complete reference for the `codegreen` command-line interface.

`codegreen --help` groups the commands into four panels: **Measurement**
(`measure`, `analyze`, `run`, `monitor`, `project`, `timeline`, `callgraph`), **Setup**
(`init`, `config`, `init-sensors`, `calibrate`), **Diagnostics** (`info`, `capabilities`,
`doctor`) and **Validation** (`validate`, `benchmark`). One more command,
`measure-workload`, is hidden from the help but works. Every command accepts `-h`/`--help`.

## Global Options

```bash
codegreen [OPTIONS] COMMAND [ARGS]...
```

| Option | Description |
|--------|-------------|
| `--debug, --verbose` | Verbose diagnostic output (sets `CODEGREEN_DEBUG=1`, which also shows the native library's provider messages) |
| `--config PATH` | Configuration file to use (sets `CODEGREEN_CONFIG`) |
| `-v, --version` | Show version and exit |
| `--log-level [DEBUG|INFO|WARNING|ERROR]` | Accepted and ignored |
| `--install-completion` | Install shell completion |
| `--show-completion` | Print shell completion script |
| `-h, --help` | Show help message |

## Commands

### `measure`

Instruments a single source file, runs it, and reports its energy, per function with `-g fine`.

```bash
codegreen measure [OPTIONS] LANGUAGE:{python|cpp|java|c|javascript} SCRIPT [ARGS]...
```

**Options:**

| Option | Description |
|--------|-------------|
| `-o, --output PATH` | Also write the `--json` report to this file |
| `-s, --sensors [rapl|nvidia|amd_gpu|amd_cpu]` | Sensors to measure (repeatable; the keys of `measurement.sensor_providers`). Default: `measurement.default_sensors` |
| `--cores TEXT` | Pin the workload to these CPUs (e.g. `0-7`); NEMB's sampler runs on one CPU outside them (`measurement.nemb.coordinator.sampler_cpu`), which the measured process is also allowed. See [`--cores`](#-cores) |
| `--compiler-flags TEXT` | Compiler flags (C/C++/Java), default `languages.<lang>.compiler_flags` (`-O2` for C/C++); recorded in `meta.build` |
| `--log-dir PATH` | Save the workload's full stdout/stderr here (the console shows a tail and the path) |
| `-g, --granularity [coarse|fine]` | Instrumentation level (default: coarse) |
| `--export-plot PATH` | Export energy timeline (HTML default, or PNG/PDF) |
| `-t, --timeout INTEGER` | Kill the program after this many seconds (default: `measurement.measure.timeout_s`); the result is then invalid (`INCOMPLETE_TIMEOUT`) |
| `--verbose` | Verbose output |
| `--json` | Output results in JSON format |
| `--no-cleanup` | Keep the instrumented copy and other temporary files |
| `--instrumented` | Run the file as given, without instrumenting it (it already contains checkpoint calls) |

**Granularity:**

- **coarse** (default): Instruments only the entry function's frame (`instrumentation_config.entry_points` in the language config, else the first frame-opening and last frame-closing point). Minimal overhead, gives total program energy.
- **fine**: Instruments all functions per language config. Per-function energy breakdown.

With `--json`, the output carries an `instrumentation_audit` block
(`prospects_detected`, `fine_runtime_checkpoints`, `fallback_to_coarse`,
optional `warning`). If a fine run captures fewer than two checkpoints (work
at module level or in child processes) and did not crash, it is re-measured at
coarse granularity so the report keeps whole-program energy; `granularity` in
the output then reads `coarse`. A failed or checkpoint-less run sets `error`.
Pass script arguments after the script (`codegreen measure cpp main.cpp 5000`).

**Sensors.** `--sensors` (or, without it, `measurement.default_sensors`) maps
each sensor to NEMB registry names through `measurement.sensor_providers` and
passes them to the measured process as `CODEGREEN_PROVIDERS`, one group per
sensor written as alternatives (`rapl` -> `intel_rapl|amd_rapl`: the first that
initializes). Only those providers are summed. A requested sensor whose
providers all fail to initialize makes the run invalid (`NEMB_INIT_FAILED`).
With the default `"auto"`, every provider that initializes is measured and a
GPU counts in the total only when the run used it
([sensor selection](energy-measurement.md#providers-and-sensors)). Use
`--sensors rapl` for CPU-only energy. The same option exists on `run` and
`project`.

**JSON output.** Top-level keys: `success`, `file`, `language`,
`granularity`, `source_fingerprint` (SHA-256 of the source), `system`
(`kernel`, `cpu_model`, `governor`), `instrumentation_points`,
`optimization_suggestions`, `instrumentation_audit`, `error` when the run
failed, and:

- `summary`: `total_energy_j`, `wall_time_s`, `avg_power_w`,
  `checkpoint_count`, `energy_by_provider`, `providers`, `sensors_requested`,
  `exclusive_sum_j`, `exclusive_sum_ratio`, `overlapping_threads`.
- `per_function_energy`: per function `inclusive_j` (energy including
  callees, summed over every call), `exclusive_j` (without callees; the
  exclusive energies partition the run), `energy_j` (= `inclusive_j`),
  `wall_time_s` (summed over calls), `avg_power_w`, `calls` and `quality`.
  Every call on every thread is replayed, so a recursive function's inclusive
  energy counts each nested frame and can exceed the total. `quality` is the
  verdict shared with `project` (see [Per-function quality](#per-function-quality)).
- `checkpoints`: the NEMB result block (`checkpoint_id`, `timestamp`,
  `joules`, `watts`, `ri`, `clamp`, `provider_j`).
- `sampler` and `validity`: see
  [Exit codes and measurement validity](#exit-codes-and-measurement-validity).
  `validity` is `null` when no energy backend is available.

An invalid measurement exits 3 with `success: false` and
`error: "invalid_measurement: CODE[,CODE]"`.

**Examples:**
```bash
# Basic measurement (coarse granularity)
codegreen measure python script.py

# Fine-grained with per-function breakdown
codegreen measure python script.py -g fine

# Export interactive HTML energy timeline
codegreen measure python script.py -g fine --export-plot energy.html

# Export static PNG plot (requires matplotlib)
codegreen measure python script.py -g fine --export-plot energy.png

# Multiple sensors with JSON output
codegreen measure python ml_train.py -s rapl -s nvidia --json

# C++ program with arguments
codegreen measure cpp main.cpp 5000

# Save results
codegreen measure python main.py -o results.json
```

### `run`

Runs a command `--repeat` times and reports the mean energy, time and power with their spread. No instrumentation: energy is read at the start and end of each run.

```bash
codegreen run [OPTIONS] COMMAND...
```

Use `--` before commands that have their own flags; otherwise flags such as
`-c` or `-jar` are parsed as codegreen options and fail.

**Options:**

| Option | Description |
|--------|-------------|
| `-n, --repeat INTEGER` | Number of repetitions (default: 10) |
| `-w, --warmup INTEGER` | Unmeasured warmup runs before the measured ones, each limited to `measurement.run_path.unmeasured_timeout_s` (default: 1; `runs.warmup_runs` configured, `runs.warmup_runs_executed` executed) |
| `--stdin TEXT` | Bind this file as the subprocess's stdin on every repeat (cat/hash/ETL workloads) |
| `--json` | Output results as JSON |
| `--budget FLOAT` | Energy budget in joules; exit 1 when the mean energy exceeds it |
| `--validate / --no-validate` | Execute the command once, unmeasured, before measuring (default: validate; `runs.validation_run` records whether it ran). A failing command is also caught by the first measured run |
| `--validate-timeout INTEGER` | Seconds allowed for the validation run (default: `measurement.run_path.unmeasured_timeout_s`) |
| `--timeout INTEGER` | Per-run limit in seconds (default: `measurement.run_path.timeout_s`, none) |
| `--cores TEXT` | Pin the workload to these CPUs (e.g. `0-7`); NEMB's sampler runs outside them. See [`--cores`](#-cores) |
| `--log-dir PATH` | Save the workload's full stdout/stderr here |
| `--idle-probe` | Run `codegreen calibrate idle` first (`calibration.idle.duration_s`) so the report carries the dynamic/static split |
| `-s, --sensors [rapl|nvidia|amd_gpu|amd_cpu]` | Sensors summed into the energy (repeatable; default: `measurement.default_sensors`). With the default `auto`, a GPU counts in the total only when the run used it; see [sensor selection](energy-measurement.md#providers-and-sensors) |

**Output.** Mean energy with standard deviation, min/max range, 95 %
confidence interval and coefficient of variation; mean time and power; the
per-domain breakdown; the validity verdict. With `--json`:

- `meta`, `command`, `backend` (`name`, `driver`, `domains_seen`), `runs`
  (`attempted`, `energy_valid`, `excluded`, `energies_j`, `status`,
  `warmup_runs`, `measurement_runs`, ...), `budget_exceeded`, `budget_j`
  with `--budget`, `sampler` and `validity`.
- `energy_j`, `duration_s`, `power_w` (mean of per-run energy/time),
  `domains` (mean joules) and `domains_power_w` (mean of per-run domain
  joules/time) cover every `ok` run, unfiltered. With
  `measurement.report.outlier_method` `iqr_<k>` (default `none`), `filtered`
  adds `method`, `runs` and the same five summaries over the runs whose energy
  lies inside the Tukey fences; `runs.iqr_outliers_removed` counts the rest.
  `runs.energies_j` lists every run's signed reading (`null` where the read
  failed) and `runs.status` its status (`ok`, `zero_energy`,
  `negative_energy`, `read_failed`). Only `ok` runs enter the statistics.
- A `validity` block (`--json`) with `checks.affinity_cpus` and
  `checks.resolution_ms`. Fatal reasons: `RUN_BELOW_RESOLUTION` (mean run
  shorter than `min_run_updates` update intervals of the finest selected
  provider; for a provider that integrates power, the sampler interval when
  that is longer), `ZERO_ENERGY_RUNS`, `NEGATIVE_ENERGY_RUNS` and
  `PROVIDER_READ_FAILED`. Warnings include `COARSE_PROVIDER_RESOLUTION`
  (runs too short for a slower selected provider, typically a GPU) and, for a
  backend without provider facts (perf, powermetrics), `RESOLUTION_UNKNOWN`.
  An invalid result exits 3 with `success: false` and
  `error: "invalid_measurement: ..."`, before the `--budget` check.

Energy is read synchronously at each run boundary. During the runs the NEMB
background sampler is slowed to `measurement.run_path.sampler_interval_ms`
(reported as `meta.run_sampler_interval_ms`; `null` when unchanged, which
happens when a selected provider has `boundary_source: integrated_power`, since
its run energy is integrated from the samples). A command that ends in a few
milliseconds is `RUN_BELOW_RESOLUTION` (10 RAPL updates are 10 ms on a 1 ms
counter); put a loop around the work or measure a longer input.

**Examples:**
```bash
# Measure a Python script with 10 runs, CPU package only
codegreen run --sensors rapl -- python3 script.py

# Command with its own flags
codegreen run -- python3 -c "sum(range(10**7))"

# Custom repetitions and warmup
codegreen run --repeat 20 --warmup 3 -- python train.py

# Compiled binary with arguments
codegreen run -- ./my_binary -v arg1

# JSON output for scripting
codegreen run --json -- python script.py

# CI/CD energy budget gating (fails if mean > 10J)
codegreen run --budget 10.0 -- python train.py

# Stdin-driven workload (hash a fixed payload each run)
codegreen run --repeat 5 --stdin payload.bin sha256sum

# Skip the unmeasured validation run; cap each run at 10 minutes
codegreen run --no-validate --timeout 600 -- ./long_job
```

### `monitor`

Samples system energy continuously without launching a workload, for
services that are already running. Samples sum the providers of
`measurement.default_sensors` (there is no `--sensors` option). The options
(`--duration`, `--interval`, `--pid`, `--output`, `--rotate-mb`,
`--max-in-memory`, `--max-labels`, `--listen-on-socket`,
`--attribution-mode`, `--exporter`, `--otlp-endpoint`, `--prometheus-port`,
`--prometheus-listen-addr`, `--json`, `--quiet`) are described in
[Continuous Monitoring: CLI](continuous-monitoring.md#cli).

```bash
codegreen monitor -d 30                                  # 30 s host sample
codegreen monitor --pid 1234 -o pid.jsonl                # per-PID attribution
codegreen monitor --listen-on-socket default -o req.jsonl   # per-request annotations
codegreen monitor --exporter prometheus --prometheus-port 9464
```

`monitor` exits 0 even when its summary is invalid; read `validity` (with
`--json`, `success` is `false`).

### `project`

Profile a project's energy consumption with per-function attribution. The project is copied and everything runs in the copy
(the original is never written): DISCOVER, a SAMPLED PASS (always), and an optional PROBE PASS. See the
[Project Profiling guide](project-profiling.md) for the full walkthrough.

```bash
codegreen project [OPTIONS] LANGUAGE:{python|cpp|java|c|javascript} PROJECT_DIR
```

| Option | Description |
|--------|-------------|
| `-b, --build-cmd TEXT` | Build command (e.g. `mvn package -DskipTests`) |
| `-r, --run-cmd TEXT` | Run command, executed in `PROJECT_DIR` (e.g. `java -jar target/benchmarks.jar`); required |
| `-s, --source-glob TEXT` | Source file glob pattern, project-relative (repeatable) |
| `-g, --granularity [coarse|fine]` | Instrumentation level (default: fine) |
| `--cores TEXT` | Pin the workload to these CPUs (e.g. `0-7`) through the launcher; see [`--cores`](#-cores) |
| `-n, --repeat INTEGER` | Measurement repetitions, `measurement.project.cooldown_s` apart (default: 1) |
| `--json` | Output as JSON |
| `--no-cleanup` | Keep the temporary instrumented copy (a `--workdir` is always kept) |
| `--workdir PATH` | Directory for the copy: absent or empty, and not inside the project. Default: a temporary directory under `measurement.project.copy.workdir_root` |
| `--select [all|sampled]` | Functions the probe pass instruments: all, or those the sampled pass found, down to `measurement.project.selection` (default: all). Needs `--basis auto\|probe` or `--overhead-check` |
| `--functions PATH` | File of record names (one per line) the probe pass instruments; with `--select sampled`, their intersection. Needs a probe pass |
| `--basis [sampled|probe|auto]` | Primary basis per function: `sampled`, `probe` (every probed function) or `auto` (the `attribution.basis_rule` per function). Default `attribution.default_basis` (`sampled`). `probe` and `auto` add a probe pass |
| `--launcher [local|docker]` | Where the workload runs (`launchers.*`; default `launchers.default`). The probe pass needs `local` |
| `--overhead-check` | Run `measurement.project.overhead.runs` interleaved plain and probed pairs in ABBA order, the first probed run being the probe pass (the plain one in a second copy of the project, beside `--workdir` when given) and compare the medians of the measured and the predicted probe overhead (`OVERHEAD_HIGH`, `OVERHEAD_MISPREDICTED`, `OVERHEAD_UNMEASURED`, `OVERHEAD_UNINFORMATIVE` when the bootstrap interval of the log ratio is wider than `validate.overhead_log_tol`) |
| `-o, --output PATH` | Directory for `project_results.json`, the same document `--json` prints, and `logs/` |
| `--sync-device TEXT` | Accelerator to synchronise at every probe (Python: `cuda`). Runs `torch.cuda.synchronize()` before each enter/exit timestamp so a frame owns the device work it launched. Costs one device drain per probe (no CPU/GPU overlap). Fails if no synchronisation ran. Needs a probe pass (`--basis auto\|probe`). Off by default |
| `--min-attribution-pct FLOAT` | Floor for `attribution_pct` (the project functions' summed primary self energy over the run's energy in `energy_unit`; default: 25.0). Below it the result carries an `attribution_warning` |
| `--sensors [rapl|nvidia|amd_gpu|amd_cpu]` | Sensors summed into the energy, as on `measure` (default: `measurement.default_sensors`) |

`--source-glob` is repeatable. If an explicit glob matches no files, or no
checkpoint records are captured, the command exits 1; under `--json` every such failure is
`{"success": false, "error": ..., "failure": {"code": ...}}` (codes in [Project Profiling](project-profiling.md#output)). The output fields are
described in [Project Profiling](project-profiling.md#output);
`skipped_functions` lists functions that are not instrumented (async
functions, generators, coroutines, C++ `constexpr`/`consteval` and some C
functions).

Each entry of `runs` carries `sampler`, `validity` and `resolution_ns`, and each function with calls a `quality`. The top-level
`validity` merges every run (each text is prefixed `run N:`), and an invalid
result exits 3 with `success: false` like `measure`.

#### Per-function quality

`measure` and `project` share one verdict per function:

- `measured`: the mean time per call spans at least `measured_min_factor`
  resolutions (`resolution_ns`: the slowest selected provider's
  `update_interval_ms` or the sampler interval, widened to the largest gap on
  `SAMPLER_GAP`) and, when the markers carry reading indices, every call spans
  at least `measured_min_factor` sampler readings.
- `aggregate_only`: the function's summed time spans at least
  `aggregate_min_factor` resolutions. Use the total, not per-call figures.
- `below_resolution`: below both.
- `gap_spanned` replaces `measured` or `aggregate_only` when a call's enter or exit marker interpolates across a gap in a provider's readings (`sampler.gap_indices`; a gap strictly inside the window is harmless). `provider_lost` does so when a provider in the total had no valid reading on one side of a call's marker (`provider_clamped`); it wins over `gap_spanned`.

`project` is the command for exclusive per-function attribution. Pass
`--cores` with at least two CPUs; a one-CPU set carries the warning
`AFFINITY_SINGLE_CPU`.

**Examples:**
```bash
# Java + Gradle + JMH
codegreen project java . \
  -b "./gradlew build -x test" \
  -r "java -jar jmh/build/libs/benchmarks.jar '.*MyBench.*' -wi 10 -i 50 -f 1"

# Java + Maven
codegreen project java ./my-project \
  -b "mvn package -DskipTests" \
  -r "java -jar target/benchmarks.jar" --cores 0-7

# Python project, two source globs
codegreen project python ./src -r "python main.py" -s "pkg_a/**/*.py" -s "pkg_b/**/*.py"

# GPU workload: attribute CUDA work to the launching function
codegreen project python ./src -r "python train.py" --sync-device cuda
```

### `timeline`

Put power, CPU stacks, GC, allocation and GPU kernels on one monotonic-clock
axis. Writes a Perfetto/Chrome trace for ui.perfetto.dev and prints a phase
and bottleneck summary. At least one of `--nemb`, `--jfr`, `--torch` is required.

```bash
codegreen timeline [OPTIONS] --out PATH
```

| Option | Description |
|--------|-------------|
| `--out PATH` | Perfetto/Chrome trace JSON to write (required) |
| `--nemb PATH` | NEMB time series JSON (power + cumulative energy) |
| `--jfr PATH` | `jfr print --json` output (stacks, GC, allocation) |
| `--jfr-offset-ns INTEGER` | Monotonic minus realtime ns taken during the run (default: 0) |
| `--torch PATH` | `torch.profiler` Chrome trace JSON |
| `--torch-offset-ns INTEGER` | ns added to Kineto `ts` to reach the monotonic clock (default: 0) |
| `--rel-change FLOAT` | Power change (fraction) that starts a phase (default: 0.2) |
| `--confirm INTEGER` | Consecutive samples confirming a phase change (default: 3) |
| `--gap-min-us FLOAT` | GPU idle gap counted above this length (default: 10.0) |
| `--launch-bound-frac FLOAT` | Gap share covered by CUDA launches to call it launch-bound (default: 0.8) |

**Examples:**
```bash
codegreen timeline --nemb nemb.json --out trace.json
codegreen timeline --nemb nemb.json --jfr run.json --jfr-offset-ns 123456789 --out trace.json
codegreen timeline --nemb nemb.json --torch kineto.json --torch-offset-ns 42000 --out trace.json
```

### `callgraph`

Render the call graph of an existing `codegreen project` report (the `--json` output or `-o DIR/project_results.json`).
It runs no measurement. Nodes are the project functions with their self and total energy. Edges carry their energy and
their share of the callee's total energy. `json` also prints the run's library calls.

```bash
codegreen callgraph REPORT [--format json|dot|mermaid] [--run INDEX]
```

| Option | Description |
|--------|-------------|
| `--format, -f TEXT` | `json` (default: the run's `call_graph` and `library_calls` blocks), `dot` (Graphviz) or `mermaid` (flowchart) |
| `--run INTEGER` | Index of the run in the report's `runs` (default: -1, the last) |

A report without a call graph (a failure document, or one written before attribution schema 3) or an unknown format exits 1.

### `analyze`

Lists the instrumentation points Tree-sitter finds, without running the code. See [Code Analysis](code-analysis.md).

```bash
codegreen analyze [OPTIONS] LANGUAGE:{python|cpp|java|c|javascript} SCRIPT
```

**Options:**

| Option | Description |
|--------|-------------|
| `-o, --output PATH` | Output file for analysis results |
| `--verbose` | Verbose output with detailed instrumentation points |
| `--json` | Output in JSON format |
| `--suggestions` | Show optimization suggestions (default: true) |
| `--save-instrumented` | Save instrumented code to current directory |
| `--output-dir PATH` | Directory to save instrumented code |
| `--no-cleanup` | Keep temporary files (default: auto-cleanup) |

**Examples:**
```bash
codegreen analyze python script.py --verbose
codegreen analyze cpp main.cpp --json
codegreen analyze python app.py --save-instrumented --output-dir ./instrumented
```

### `init`

Detects the environment and the energy providers, checks permissions, and
merges the detected providers (`measurement.nemb.providers.<name>.enabled`)
and their sensors (`measurement.default_sensors`) into `--config`, else
`CODEGREEN_CONFIG`, else `~/.codegreen/config.json`; the bundled config is
never written. A provider counts as detected when NEMB initializes it on its
own; the sensor table shows NEMB's reason for every other one (for
`amd_rapl` without MSR access: `/dev/cpu/0/msr: Permission denied`).

```bash
codegreen init [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `-f, --force` | Force re-initialization even if config exists |
| `-i, --interactive` | Interactive mode with user confirmation (default: on) |
| `--config PATH` | Custom config file path |
| `--auto-detect-only` | Only auto-detect, no user interaction |
| `--setup-permissions` | Automatically run permission setup if needed |

### `init-sensors`

Linux: creates the group named by `permissions.group` (default `codegreen`, the same
group `install/setup_permissions.sh` uses), adds the current user, makes the
powercap energy files of every `permissions.powercap_prefixes` zone (`intel-rapl`
and `amd_rapl`) readable by the group and installs a udev rule that keeps the
permissions across reboots. Run it once with sudo, then log out and back in.

```bash
sudo codegreen init-sensors
```

### `config`

Without options, prints the active config file, the user override and the
sampler settings. See [Configuration](../getting-started/configuration.md).

```bash
codegreen config [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--show` | Print the active config file as JSON |
| `--edit` | Open `~/.codegreen/config.json` in `$EDITOR` (or `$VISUAL`, else `nano`), first copying the active file there if it does not exist |
| `--reset` | Delete `~/.codegreen/config.json` |

### `info`

Display CodeGreen installation, hardware sensors, and system information.

```bash
codegreen info [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `-d, --detailed` | Show detailed information |

### `capabilities`

Print, as JSON, what the profiling registries can measure on this host (probes
only, no workload runs).

```bash
codegreen capabilities [KIND...]
```

`KIND` is any of `metric` (CPU hardware counters), `gpu_series` (device time
series, e.g. NVML), `gpu_replay` (per-kernel replay counters, e.g. Nsight
Compute), `gpu_framework` (framework traces mapped to kernels, e.g. torch), `language` (event and line samplers per
language) and `energy` (NEMB providers of `measurement.nemb.providers`, each probed alone; `reason` is the provider's
own message); none prints every registry, an unknown name exits with an error.
Each registry maps to a list of `{provider, available, reason, device,
details}`; `details` lists per-event or per-component availability (for
`hw_counters`: `arch` and each logical event).

### `doctor`

Diagnose CodeGreen installation and configuration issues.

```bash
codegreen doctor [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--test-sensors` | Run a live energy measurement test |

`doctor` also lists what NEMB does with the configured sensor selection, per
provider: `initialized`, did not initialize (with the provider's reason), not
read again because another provider reads the same counter group (`intel_rapl`
and `amd_rapl` both read the AMD package counter), or not tried because an
earlier alternative initialized. A sensor with no working provider is an issue.

It also explains counter access per path: powercap `energy_uj` readability for
`intel-rapl` and `amd_rapl`, `/dev/cpu/*/msr` with `CAP_SYS_RAWIO`,
`perf_event_paranoid` (what the level allows), membership of the permission group
and, on a scheduler-managed host with no readable counter, the hint that shared
clusters usually lock counter access down.

### `--cores`

`--cores LIST` (run, measure, project) always pins the workload to `LIST` with `measurement.launcher.pin_command` and
sets `CODEGREEN_WORKLOAD_CPUS` and `CODEGREEN_SAMPLER_CPU` for a NEMB library inside it. The sampler CPU follows
`measurement.nemb.coordinator.sampler_cpu`: an integer, `auto` (the first CPU this process may use outside `LIST`) or
`null` (sampler unpinned); the rule is the native library's: `LIST` equal to every allowed CPU, an integer the process may not use, or
an integer that is the workload's only CPU leaves the sampler unpinned with the warning `SAMPLER_SHARES_WORKLOAD_CPUS`, never an error.
Where the library lives in the workload (`measure`, `project`) the child's mask is `LIST` plus the sampler CPU. A
command that pins itself (`taskset`, `numactl`, at a command-word position, also inside `sh -c`) to a readable mask other
than `LIST` is refused; one that pins to the same or an unreadable mask (hex mask, node list, `taskset -p`) runs under both
pins and its library is given `CODEGREEN_SAMPLER_CPU=off` (the sampler cannot sit outside a mask that is exactly the
workload's): warning `SAMPLER_SHARES_WORKLOAD_CPUS`. For `run`, after the library is up the `codegreen` process
itself leaves `LIST` (its sampler thread keeps the CPU native gave it). While the workload runs every thread's allowed
CPUs (`/proc/<pid>/task/*/status`) are polled every `measurement.launcher.poll_s`; a process or thread outside its mask
sets `AFFINITY_ESCAPED`. A workload is stopped as a process group on timeout, Ctrl-C and
(`launcher.kill_group_after_exit`) when background processes outlive it; a daemon that left the group with `setsid` is
only reached while it is still in the process tree.

### `calibrate`

```bash
codegreen calibrate idle [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `-s, --sensors [rapl|amd_cpu|nvidia|amd_gpu]` | Sensors the probe samples (repeatable; default: `measurement.default_sensors`). Calibrate the ones your measurements use |
| `-d, --duration FLOAT` | Probe seconds per configuration (default: `calibration.idle.duration_s`) |
| `--json` | Print only the calibration document on stdout |

Measures idle power per top-level energy domain for `calibration.idle.duration_s` seconds (60) in every configuration
of `calibration.configurations` and writes one document to `calibration.path` (default `~/.codegreen/calibration.json`)
with the governor, turbo state and C-state policy. Idle power depends on the sampler load, so the document has one entry
per configuration, keyed `<interval>ms/<samplers>`: `run` at the sampler interval `run` ends up with, the library in this
process (`1000ms/parent` on a host whose providers read counters), `project` at the coordinator interval with a second
process hosting a sampler (`10ms/parent+child`). A report selects the entry of its own `sampler.interval_ms`, samplers
and providers. Each entry holds, per domain, `mean_w` (mean of `calibration.block_s` block means, the one source of the
split and the noise test), `boundary_mean_w`, `std_w`, the long-run variance rate `var_rate_w2s` (batch means; at least
`calibration.min_blocks` blocks), the stationarity statistic `half_diff_w` with its bound and the boundary/block-mean
consistency statistic. It exits 3 when the host was busier than `calibration.idle.max_host_busy_cpus` during a probe;
with `--json` stdout holds only the document (`quiet_check.quiet` carries the verdict) and the human lines go to stderr.
`run` and `project` reports then carry `domains_split` (per-domain `dynamic_j` and `static_j`) and an `idle` block.
Without a usable calibration the split is null with the warning `IDLE_UNCALIBRATED`; `idle.status` says why (`missing`,
`stale`, `host_mismatch`, `policy_mismatch` (governor/turbo/C-states), `configuration_missing`, `provider_mismatch`,
`unquiet`, `insufficient`, `inconsistent`) and a probe whose halves differ beyond `noise_k` sigma is
`nonstationary` with the warning `IDLE_NONSTATIONARY`. Idle power is never assumed. `DYNAMIC_BELOW_NOISE` flags a
dynamic energy of the headline domains below `calibration.noise_k * sqrt(s2 * (T + T^2/T_cal))`, `s2` the variance rate
of their summed idle power and `T_cal` the span of the blocks.

### `benchmark`

Run benchmark programs under CodeGreen and `perf` RAPL and compare the readings. Suites: `benchmarksgame` (default) and `perfopt` (Java JMH benchmarks). The `benchmarksgame` suite reads its programs from `benchmark/benchmarksgame/` of a source checkout, which is not in the git repository or the wheel; without them it reports 0 runs.

```bash
codegreen benchmark [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--suite TEXT` | Benchmark suite: `benchmarksgame` (default), `perfopt` |
| `-p, --problem TEXT` | Problems/tasks to run (repeatable) |
| `-l, --lang TEXT` | Languages to test (repeatable) |
| `-s, --size TEXT` | Problem sizes (repeatable) |
| `--profiler TEXT` | Profilers: `codegreen`, `perf` (repeatable) |
| `-r, --reps INTEGER` | Repetitions per test (default: 5) |
| `-o, --output-dir PATH` | Output directory (default: `benchmark/results`) |
| `--compare` | Show variant comparison (original vs patched) |
| `--dataset-dir PATH` | Dataset directory (perfopt) |
| `--jars-dir PATH` | Pre-built JARs directory (perfopt) |

**Examples:**
```bash
# Run all benchmarks
codegreen benchmark

# Specific problem and language
codegreen benchmark -p nbody -l python -s 5000

# Compare profilers
codegreen benchmark -p nbody --profiler codegreen --profiler perf

# PerfOpt Java suite
codegreen benchmark --suite perfopt --dataset-dir ~/data/PerfOpt --jars-dir ~/data/jars -p 9bb2f78
```

### `measure-workload` (hidden)

Synthetic workload for sensor calibration. Hidden from `--help`; useful
when bringing up a new host.

```bash
codegreen measure-workload [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `--duration INTEGER` | Duration in seconds (default: 3) |
| `--workload TEXT` | `cpu_stress` (default), `memory_stress` |

### `validate`

Checks the attribution against ground-truth programs shipped with CodeGreen (see [Validation](validation.md)): Python and
Java serial, threaded, idle and energy programs, and a GPU program when a GPU is present. Each program runs through
`codegreen project` once per basis (sampled, instrumented) and every function's share of the dynamic energy is compared with
the program's truth.

```bash
codegreen validate [OPTIONS] [PROGRAM]...
```

`PROGRAM...` names the programs to run (default: every program of `validate.programs`).

| Option | Description |
|--------|-------------|
| `-o, --output PATH` | Write the machine-readable report (`validate.schema.json`) |
| `--json` | Print only the report on stdout |
| `--list` | List the programs and exit |

Each criterion is `PASS`, `FAIL`, `UNINFORMATIVE` or `UNAVAILABLE` with its reason; a program is `PASS` when all its criteria
are `PASS` or `UNINFORMATIVE`, else `FAIL` when one failed, else `PARTIAL`. The exit code is 1 when any criterion fails and 2
(with `success: false`) when none passed. Run `codegreen calibrate idle` first, on a quiet host.

## Exit codes and measurement validity

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Error: bad arguments, a failed `project` build, a `run` command that exits non-zero, no energy read at all, `--budget` exceeded, a `validate` criterion that FAILs |
| 2 | `validate`: no criterion PASSed (everything UNAVAILABLE or UNINFORMATIVE), or an unknown program name |
| 3 | `calibrate idle`: the host was busier than `calibration.idle.max_host_busy_cpus` during a probe |
| 3 | `measure`, `run`, `project` (and `measure-workload`): invalid measurement (`measurement.report.validity.fail_on_invalid`, default `true`). For `measure` this includes a program that does not compile (`COMPILE_FAILED`), crashes (`INCOMPLETE_CRASH`) or times out (`INCOMPLETE_TIMEOUT`) |

`monitor` and the Python API do not change the exit code; read their
`validity` block.

The `validity` block is `{"status": "valid"|"invalid", "reasons": [...],
"detail": {code: text}, "warnings": {code: text}}`. Every reason is fatal;
warnings are not. Without `--json`, `measure`, `run` and `project` print the
same verdict after the energy: `Validity: valid`, or
`invalid_measurement: CODE[,CODE]` followed by one `CODE: detail` line per
reason, then one `WARNING CODE: text` line per warning. `measure` prints the
total energy, time and power and, per function, exclusive and inclusive
energy, calls and `quality`.

| Code | Command | Meaning |
|---|---|---|
| `STALE_LIBRARY` | measure, project | Result block without sampler statistics (a binary linked against an older `libcodegreen-nemb`); rebuild it. A library of another ABI or package version loaded by the runtime or the CLI fails earlier with `NEMB_VERSION_MISMATCH` |
| `NEMB_INIT_FAILED` | measure | NEMB could not start, e.g. a `--sensors` provider is unavailable |
| `INCOMPLETE_TIMEOUT` | measure | Killed at `--timeout` |
| `INCOMPLETE_CRASH` | measure, project | Non-zero exit or launch failure |
| `INCOMPLETE_NO_CHECKPOINTS` | measure, project | Fewer than two markers in the result block |
| `COMPILE_FAILED` | measure | C, C++ or Java compile error (compiler output in `detail`) |
| `SAMPLER_STARVED` | measure, project | Max reading gap above `gap_policy.<marker_reads>.max_gap_factor` x interval, or median gap above `median_gap_factor` x interval, where that policy's `severity` is `fatal` (NEMB `interpolated` markers) |
| `PROVIDER_READ_FAILED` | all | A provider read failed where the result depends on it: `last_poll` markers (`failed_reads`), a provider restart (counter discontinuity), a failed `run` session read, a failed `Session` task or a failed final `Monitor` read |
| `PROVIDER_STALLED` | measure, run, project, Session | A provider stopped reporting mid-run: no successful read, or its cumulative energy unchanged or unread (`providers[].max_stall_ns`, `last_ns`) for more than `provider_stall_resolutions` of its resolution. Its share of the total is missing; nothing is filled in |
| `CHECKPOINT_CAP` | measure, project | Markers dropped at `measurement.report.max_checkpoints` |
| `BUFFER_WRAPPED` | measure, project | Ring buffer overwrote the start of the run |
| `MARKER_CLAMPED` | measure, project | A marker lies outside the sampled range |
| `TOTAL_BELOW_RESOLUTION` | measure, project | Root window (or the whole run, for aggregating runtimes) spans fewer than `min_window_updates` (default 5) updates of the slowest provider in the total |
| `ZERO_ENERGY` | measure, project | Root window measured 0 J |
| `NEGATIVE_ENERGY` | measure, project, Session | Cumulative energy decreases between markers, or a task's energy is negative |
| `RUN_BELOW_RESOLUTION` | run | Mean run shorter than `min_run_updates` resolutions of a headline provider (CPU domains, and a GPU with evidence of use or selected with `--sensors`) |
| `COUNTER_INTEGRAL_DIVERGED` | measure, run, project, Session | A provider's boundary energy counter and its power integral (`providers[].counter_check`) differ by more than `counter_check.tolerance` of the integral plus one update interval of energy per counter read and at the end (a counter read discards what accrued since its last update). Another process reading the counter or instant power (`nvidia-smi --query-gpu=power.draw.instant`, DCGM) makes the NVML counter lose energy. Severity `counter_check.severity` (default fatal) |
| `ZERO_ENERGY_RUNS` | run | At least one run read 0 J |
| `NEGATIVE_ENERGY_RUNS` | run | At least one run read negative energy |
| `PROVIDER_LOST` (warning) | measure, project, run, Session | A provider's reads failed (mid-run, or at a boundary read of `run` or a `Session` task): its domains are `null` and the totals exclude it, for every marker and, in `run`, for every repetition (`runs.lost_domains`, `excluded_domains`); calls whose marker could not use it have quality `provider_lost`; the other providers are unaffected |
| `CONCURRENT_MEASUREMENT` (warning) | measure, project, run, Session | Another NEMB session was live at start (`sampler.concurrent_sessions`); the counters are system-wide |
| `REGISTRY_PER_USER` (warning) | measure, project, run, Session | The session registry is per user, so only this user's concurrent measurements are detected |
| `REGISTRY_UNAVAILABLE` (warning) | measure, project, run, Session | No session registry mechanism works here: concurrent measurements cannot be detected |
| `SAMPLER_SHARES_WORKLOAD_CPUS` (warning) | measure, project, run, Session | The sampler could not be kept off the workload's CPUs (the requested CPU is not allowed, none is free, or a thread may still run on the sampler's CPU at report time) |
| `WORKLOAD_CPUS_OUTSIDE_MASK` (warning) | measure, project, run, Session | `CODEGREEN_WORKLOAD_CPUS` names CPUs the process may not use (an inner taskset narrowed it) |
| `WINDOW_BELOW_PROVIDER_RESOLUTION` (warning) | measure, project, run | The root window holds fewer than `min_window_updates` updates of a non-headline provider (a GPU): its domains are left out of per-function energy and the total (`excluded_domains`) |
| `AFFINITY_SINGLE_CPU` (warning) | measure, project | Measured process allowed on fewer than `min_affinity_cpus` CPUs; `SAMPLER_STARVED` is the fatal symptom |
| `SAMPLER_GAP` (warning) | measure, project | A reading gap where the policy's `severity` is `warning` (`last_poll` markers); per-function resolution widened to the gap |
| `PROVIDER_READ_FAILED` (warning) | measure, project | `failed_reads` where `failed_read_severity` is `warning` (`interpolated` markers skip the failed reading) |
| `READINGS_REJECTED` (warning) | measure, project | Readings rejected by the sampler; markers interpolate across them |
| `GPU_IN_TOTAL` (warning) | measure, run, project, Session | The total sums GPU and non-GPU providers (scope label; choose with `--sensors` or `default_sensors`) |
| `GPU_READ_HELD` (warning) | measure, run, project, Session | A failed power read kept the last good value (`providers[].held`) |
| `BOUNDARY_READ_HELD` (warning) | measure, run, project, Session | A boundary read answered from a previous read (`providers[].boundary_held`) spanned more than the provider's update interval (`boundary_held_max_ns`), so it misses energy beyond the counter's resolution. Holds within one update period (back-to-back `run --repeat` boundaries) are counted, not warned |
| `TASK_POWER_INTEGRATED` (warning) | Session | Tasks whose energy integrates sampled power: a provider whose `boundary_source` is `integrated_power`, or an `integrated_power` provider for a task with `shared_boundary` (read while another task was open, so its energy counter was not read) |
| `TASK_BELOW_RESOLUTION` (warning) | Session | Tasks shorter than `min_run_updates` resolutions of the selected providers |
| `COARSE_PROVIDER_RESOLUTION` (warning) | run | Mean run shorter than `min_run_updates` update intervals of a non-headline provider (such as a GPU without evidence of use): that provider's share is not resolved |
| `RUN_POWER_INTEGRATED` (warning) | run | A provider's run energy is integrated from sampled power (`boundary_source: integrated_power`), so it depends on the sampler interval |
| `OVERLAPPING_THREADS` (warning) | measure, project | Several threads inside instrumented frames at once; the raw window energies each span the whole package energy and overlap, the CPU-weighted (`W_E`) ones do not |
| `RESOLUTION_UNKNOWN` (warning) | run | The backend reports no provider facts, so `RUN_BELOW_RESOLUTION` is not checked |
| `SAMPLES_INVALID` (warning) | Monitor | Sample reads failed; the next valid sample's delta spans each gap |

The Python runtime embeds `validity` in its result block from in-process facts;
the CLI adds only process-level reasons (`INCOMPLETE_*`, `NEMB_INIT_FAILED`,
`COMPILE_FAILED`). For C, C++ and Java the CLI computes it from the block with
the same functions (`codegreen_runtime.measurement_validity`).

`sampler` (`measure`, `run`, and each `project` run) describes the sampler for
that run: `interval_ms` (configured), `interval_ms_min`, `interval_ms_max`,
`buffer_capacity`, `readings`, `wrapped`, `rejected_readings`, `failed_reads`,
`provider_restarts`, `dropped_checkpoints`, `first_ns`, `last_ns`, `median_gap_ns`, `max_gap_ns`
(NEMB: over the readings bracketing the markers, so setup before the root
window does not count; the whole sampler life when there are no markers),
`affinity_cpus` (CPUs the measured process may run on),
`sampler_affinity_cpus`, `marker_reads` (`interpolated` for NEMB, `last_poll`
for the Java standalone poller), `config_path` and `providers`: one object per
provider with `name`, `hardware_type`, `energy_source` (`counter` or
`integrated_power`: how sampled and marker readings get energy),
`boundary_source` (the same for `run` and `Session` boundary reads; NVIDIA GPUs
with a total-energy counter read it there), `update_interval_ms`,
`counter_group`, `rejected`, `held` (failed reads that kept the last good
value), `boundary_held` (boundary reads answered from the previous read, since a
fresh counter read within one update period would discard energy) and
`boundary_held_max_ns` (the longest span such an answer covered) and
`readings`, `last_ns` and `max_stall_ns` (successful sampler and one-shot reads,
the time of the last one, and the longest span over them with unchanged
cumulative energy; `null` from the Java poller, which does not track it),
`counter_check` (per domain, `counter_j` and `integral_j`: the energy of the
boundary counter and of the power integral from the first to the last counter
read, `span_ns` apart, and `reads`, the counter reads in that span; empty for a
provider with one energy source). Runs of several processes (JVM forks) merge their records (counts add,
gaps take the worst, `processes` counts them; `gap_statistic: "mean"` marks a
poller that keeps only the mean gap).

Guidance for valid results:

- Do not pin the measured process (or `codegreen` around it) to one CPU.
  The sampler thread runs inside the measured process
  (`AFFINITY_SINGLE_CPU`, and usually `SAMPLER_STARVED`).
- Keep measured windows several sampling intervals long. Below
  `min_window_updates` provider updates the result is `TOTAL_BELOW_RESOLUTION`; for
  short commands use `run --repeat N --warmup M`.
- Choose providers with `--sensors` or `measurement.default_sensors` when a
  GPU is present.
- Use `project` for exclusive per-function attribution across a code base,
  and read each function's `quality`.

Thresholds live in `measurement.report.validity`; see the
[Configuration Reference](configuration-reference.md#measurement-validity).
