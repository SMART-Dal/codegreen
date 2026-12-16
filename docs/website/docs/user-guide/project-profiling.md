# Project Profiling

`codegreen project` measures per-function energy across a whole project. It copies the project, runs your own build and
run commands in the copy, and attributes the run's energy to the project's functions. The original directory is never
written.

## The copy

The project is copied (reflink where the filesystem supports it, `.git` included) into a temporary directory under
`measurement.project.copy.workdir_root` (default: the system temporary directory) or into `--workdir`, which must be
absent or empty and must not lie inside the project. Names in `measurement.project.copy.exclude` and the language's declared
build outputs are left out; the copy needs `measurement.project.copy.min_free_factor` times its size free. A symlink whose
target lies inside the project is re-pointed to the same path inside the copy, so no write reaches the original through it;
a probe-pass write whose resolved path leaves the copy fails with `WRITE_OUTSIDE_COPY`. Paths of the project in
`--build-cmd`, `--run-cmd` and `--source-glob` (the path as given and its resolved form, whole path components only) are
rewritten to the copy's, and both are recorded in `meta.path_rewrites`; file paths in the report name the original.
The temporary copy is removed at the end; `--workdir` and `--no-cleanup` keep it.

## Phases

1. **Discover**: find the sources (`--source-glob`, else the language config's patterns) in the copy and parse them with
   Tree-sitter to locate every function.
2. **Sampled pass (always)**: run `--build-cmd` (without `-b`, the build system is detected from marker files in the
   language config: `CMakeLists.txt` or `Makefile` for C and C++, `pom.xml` or `build.gradle` for Java, `setup.py` or
   `pyproject.toml` for Python; pass `-b true` to skip a detected one), then `--run-cmd` `--repeat` times under a timed stack
   sampler while one NEMB energy series is recorded. Each counter interval's energy is split over the samples in it
   ([Attribution Model](attribution-model.md)). Nothing is inserted into the sources.
3. **Probe pass (`--basis probe|auto` or `--overhead-check`)**: insert checkpoint calls into the selected functions (all, or
   `--select sampled` and `--functions`), copy the language runtime into the copy, rebuild and run again. For C and C++
   nothing is copied: the build must put `codegreen/instrumentation/language_runtimes/c` (or `cpp`) on the include path and
   link `-lcodegreen-nemb`. The probe pass runs the NEMB library inside the workload and needs `--launcher local`.

`--overhead-check` runs `measurement.project.overhead.runs` (5) interleaved pairs of a plain, unsampled run (in a second copy
of the project, built once, beside `--workdir` when given) and a probe run, in ABBA order (plain first in even pairs, probed
first in odd ones, so a linear drift cancels; the first probed run is the probe pass), and compares the medians of the probe pass's measured overhead and of the
overhead predicted from the probe counts and the runtimes' calibrated per-call cost (`OVERHEAD_HIGH`,
`OVERHEAD_MISPREDICTED`, `OVERHEAD_UNMEASURED`). `OVERHEAD_HIGH` flags a predicted overhead above
`measurement.project.overhead.max_overhead_pct` (10 percent). The report carries `log_ratio` = `ln((1 + measured) / (1 + predicted))` and its
bootstrap interval `log_ratio_ci` (resamples of the pairs, `measurement.project.overhead.seed` and `.bootstrap`);
`OVERHEAD_MISPREDICTED` flags `abs(log_ratio)` above `validate.overhead_log_tol` and `OVERHEAD_UNINFORMATIVE` an interval whose half-width exceeds it. The measured overhead is the workload CPU time of the probe pass less the
sampler threads' and startup calibration's own CPU time over the plain run's (or the harness score ratio for a pinned JMH
run); it is `OVERHEAD_UNMEASURED` when fewer processes report their own CPU time than the sampled pass saw. The predicted
overhead is the number of probed calls times `c_self + c_child` over the uninstrumented workload time.

For the options see [CLI Reference: `project`](cli-reference.md#project).

## Examples

```bash
# Python: no build step
codegreen project python ./src -r "python3 main.py" --sensors rapl

# Java + Gradle + JMH
codegreen project java . \
  -b "./gradlew build -x test" \
  -r "java -jar jmh/build/libs/benchmarks.jar '.*MyBench.*' -wi 10 -i 50 -f 1"

# Java + Maven, run on cores 0-7
codegreen project java ./my-project \
  -b "mvn package -DskipTests" \
  -r "java -jar target/benchmarks.jar" --cores 0-7

# C: the build adds the runtime include path and links libcodegreen-nemb
codegreen project c ./src -b "make -j$(nproc)" -r "./build/run_benchmark"

# GPU work attributed to the Python function that launched it
codegreen project python ./src -r "python3 train.py" --sync-device cuda

# Probe basis for the functions the sampled pass found, with the overhead check, in a kept copy
codegreen project python ./src -r "python3 main.py" --basis auto --select sampled --overhead-check --workdir /scratch/copy
```

A run on the `sums.py` program of the [Quick Start](../getting-started/quickstart.md), placed in `src/main.py`:

```console
$ codegreen project python ./src -r "python3 main.py" --sensors rapl
...
Results
  Total energy: 68.50 J (avg over 1 runs); attributed: 50.10 dyn_j (73.1%); basis sampled

Top hotspots by self energy:
  Rank  Function                              Self%   Incl%   Self  Verdict    Basis    Calls
  ----------------------------------------------------------------------------------------------------
  1     square_sum                            63.9%   63.9%   1.00 TYPE_1_DIRECT sampled        -
  2     cube_sum                              36.0%   36.0%   1.00 TYPE_1_DIRECT sampled        -
  3     main                                   0.0%  100.0%   0.00  wrapper sampled        -
Validity: valid
```

`Total energy` is the whole run, including interpreter start-up and exit; `attributed` is the project functions' summed
primary self energy. The numbers above are illustrative; `Calls` is `-` (unknown) without a probe pass.

## Output

With `--json` the result is printed; with `-o DIR` the same document is written to `DIR/project_results.json`, and it
validates against [`project.schema.json`](https://github.com/SMART-Dal/codegreen/blob/main/codegreen/schemas/project.schema.json).
Top-level fields:

| Field | Meaning |
|---|---|
| `success`, `error`, `failure` | `success` is `false` when the merged validity is invalid: `error` is `invalid_measurement: CODE[,CODE]` and `failure` is `{code, reasons}` (`code` is `SOURCE_NOT_EXERCISED` when it is among the reasons, else the first) |
| `project`, `language`, `source_files`, `instrumented_files`, `total_points` | What was analysed and instrumented |
| `schema_version`, `basis` | The schema version (`"2"`) and the `--basis` value (`sampled`, `probe` or `auto`) |
| `skipped_functions`, `skipped_files` | Functions that the probe pass cannot instrument (async functions, generators, coroutines, C++ `constexpr`/`consteval`, some C functions), and source files that failed analysis, each with a `reason` |
| `sync_device` | The `--sync-device` value |
| `total_energy_j`, `window_energy_j` | Means over the runs. `total_energy_j` is the whole process of the sampled run, with start-up, class loading, JIT and teardown. `window_energy_j` is the attributed energy (`attributed_energy_j`) |
| `energy_note` | A fixed text that says what `total_energy_j`, `attributed_energy_j` and `attribution_pct` cover |
| `overhead` | The last run's overhead check (`null` without `--overhead-check`) |
| `attribution_pct`, `attribution_warning` | Last run: the project functions' summed primary self energy as a percentage of the run's energy in `energy_unit`. Below `--min-attribution-pct` (default 25) the warning `LOW_ATTRIBUTION` says the per-function shares cover only part of the run |
| `validity` | Every run's verdict merged, each text prefixed `run N:` |
| `runs` | One entry per repetition: `run_idx`, `total_energy_j`, `window_energy_j`, `wall_time_s`, `avg_power_w`, `attributed_energy_j` (= `exclusive_energy_j`), `energy_unit`, `attribution_pct`, `attribution_warning`, `sensors`, `domains_split` (per-domain `dynamic_j` and `static_j`, `null` without a usable idle calibration), `functions`, `attribution` (with `call_graph` and `library_calls`), `overhead`, `probe_run`, `launcher`, `total_checkpoints`, `sampler`, `validity`, `resolution_ns` |
| `hotspots` | The last run's functions ranked by exclusive share, each with `rank`, `function` and the fields below |
| `meta` | Run facts, `copy`, `copy_kept` and `path_rewrites` |

Every failure under `--json` is a document of its own on stdout, `{"success": false, "error": "...", "failure": {"code":
"..."}}`, and exit status 1. The codes:

| Code | Meaning |
|---|---|
| `PROJECT_NOT_FOUND` | The project directory does not exist |
| `INVALID_ARGUMENT` | An option value or combination is invalid (for example an unknown `--basis`, no `--run-cmd`, a `--source-glob` outside the project, or `--select` without a probe pass) |
| `LAUNCHER_UNAVAILABLE` | The chosen launcher is not available on this host |
| `NEMB_UNAVAILABLE` | This install lacks the NEMB native library |
| `COPY_FAILED` | The copy of the project could not be made |
| `NO_SOURCE_FILES` | No source file matched `--source-glob` or the language patterns |
| `NO_INSTRUMENTABLE_CODE` | The source files contain no instrumentable function |
| `BUILD_FAILED` | The build command exited with an error |
| `BUILD_TIMEOUT` | The build passed `measurement.project.build_timeout_s` |
| `TOOLCHAIN_MISSING` | The build exited with status 127 (a build tool is not installed) |
| `SAMPLER_UNAVAILABLE` | No stack sampler is available for the language |
| `SAMPLED_RUN_FAILED` | The sampled pass failed |
| `PLAIN_RUN_FAILED` | The plain run of the overhead check failed |
| `NO_PROBED_FUNCTIONS` | The probe pass has no function to instrument (empty selection) |
| `PROBE_RUN_FAILED` | The probe run failed |
| `PROBE_OVERRUN` | The probe run took more than `measurement.project.cap.max_wall_factor` (10) times the sampled run and was stopped. Under `--basis auto` without `--overhead-check` this is the warning `PROBE_OVERRUN` instead, and every function keeps the sampled basis |
| `CHECKPOINT_CAP_PREDICTED` | The probe run's checkpoint rate projected beyond `measurement.report.max_checkpoints` (2 million), so it was stopped |
| `NO_CHECKPOINTS` | The probe run recorded no checkpoint |
| `SYNC_DEVICE_UNUSED` | `--sync-device` was set but the workload never used the device |
| `WRITE_OUTSIDE_COPY` | A probe-pass write resolved to a path outside the copy |

An invalid measurement exits 3 with the full report and the codes of its validity. Two codes of the project report are
specific to the sampled pass:

| Code | Meaning |
|---|---|
| `SOURCE_NOT_EXERCISED` | No function of the copy appears in any sampled stack or probe record, so the workload ran code outside it, such as an installed copy of the project. The report is invalid. With only some files unexercised it is a warning |
| `NO_ENERGY_BASIS` | The probe pass called project functions but no function has an energy basis, so the sampled run never sampled the project. The report is invalid |

The warning `CAP_CHECK_UNAVAILABLE` says the probe runtime wrote no cap progress file, so the checkpoint-cap projection did
not run (the Java and native runtimes do not write one yet).

Per function:

| Field | Meaning |
|---|---|
| `energy_j` | Total energy of the primary basis (with callees) |
| `exclusive_energy_j` | Energy in the function's own body; these partition the attributed energy |
| `energy_pct`, `exclusive_pct` | Each function's shares are of the attributed energy of the run its primary basis measured: the project functions' summed self energy of the sampled run (sampled primary) or exclusive energy of the probe run (probe primary), so numerator and denominator come from one run. On one basis exclusive shares sum to 100 and a recursive function's inclusive share can exceed 100; under `--basis auto` the two bases' shares have different denominators and need not sum to 100. `energy_unit` says whether energies and shares are of dynamic (`dyn_j`, idle power calibrated) or raw (`raw_j`) energy |
| `self_ratio` | `exclusive_energy_j / energy_j` |
| `verdict` | Hotspot class, checked in this order with thresholds from [`hotspot_taxonomy`](configuration-reference.md#hotspot-verdicts) (see below) |
| `file`, `line` | Original source file and 1-based declaration line (`null` when the name is declared in more than one file) |
| `signature` | Parameter types as written, where the language config sets `node_types.parameter_signature` (Java) |
| `wall_time_s`, `avg_power_w` | Probe inclusive wall time and power (`null` without probe records) |
| `calls`, `energy_per_call_uj` | Probe call count and microjoules per call. `null` (unknown, never 0) for a function the probe pass did not instrument or when there was no probe pass; `0` calls for an instrumented function that never ran |
| `quality` | `measured`, `aggregate_only`, `below_resolution`, `gap_spanned` or `provider_lost` ([Per-function quality](cli-reference.md#per-function-quality)); `null` without calls |
| `primary_basis`, `basis_reason`, `basis_disagreement`, `sampled_*`, `probe_*`, `static_self_j`, `wait_ns` | Both bases side by side ([Attribution Model](attribution-model.md#probe-basis-long-running-functions), and [static energy](attribution-model.md#static-energy) for `static_self_j` and `wait_ns`) |

Verdicts, in the order they are tested (the first match wins, thresholds are the defaults of `hotspot_taxonomy`):

| `verdict` | Meaning | Default condition |
|---|---|---|
| `wrapper` | Passes work to its callees and does little itself | `self_ratio` below 0.2 and `energy_pct` at least 5 |
| `TYPE_2_INEFFICIENT` | Costs far more energy per call than the median function | `exclusive_pct` at least 5 and energy per call above 3 times the median |
| `TYPE_1_DIRECT` | Its own body holds much of the energy | `exclusive_pct` at least 10 |
| `TYPE_5_FREQUENCY` | Called very often at a low cost per call | more than 100000 calls, `exclusive_pct` at least 3 and energy per call below 1.5 times the median |
| `TYPE_1_DIRECT` (relaxed) | The same class, tested after `TYPE_5_FREQUENCY` | `exclusive_pct` at least 3 |
| `minor` | None of the above | |
| `unmeasured` | No energy on the chosen basis (see below) | |

`TYPE_2_INEFFICIENT` and `TYPE_5_FREQUENCY` need call counts from a probe pass, so they cannot match without one.

A function with `primary_basis` `null` has no energy on the chosen basis (no record, or under `--basis probe` a record
without thread CPU time or without idle power in a dynamic report, `basis_reason` `no_thread_cpu` or `no_probe_idle`): its
energy fields are `null` and its verdict `unmeasured`, never 0 J.

### Call graph and library calls

`runs[i].attribution.call_graph` and `runs[i].attribution.library_calls` come from the sampled pass's stacks (see
[Attribution Model](attribution-model.md#call-graph-and-library-calls) for the rules and invariants). Energies are in the
run's `unit` (`dyn_j` when idle power is calibrated, else `raw_j`).

| Field | Meaning |
|---|---|
| `call_graph.nodes[]` | Project functions seen in a stack: `function`, `self_j`, `total_j`, `samples`, `total_samples`, and `root_samples`, `root_j` (where the function is the first project frame) |
| `call_graph.edges[]` | `caller`, `callee`, `samples`, `energy_j` (the callee's inclusive energy reached through this caller) and `share` (of the callee's `total_j`; `null` when that is not positive) |
| `call_graph.omitted_edges` | Edges left out by `attribution.calls.min_samples` or the `attribution.calls.limits` caps (ranked by energy) |
| `call_graph.truncated` | `samples` and `energy_j` of stacks whose outermost frame does not match the language's `stack_root_re` |
| `library_calls.functions[]` | Per function that called a library: `self_j`, `library_samples`, `library_j` (all its library calls), `calls[]` (`package`, `entry`, `samples`, `energy_j`, `share` of the function's `self_j`) and `omitted` |
| `library_calls.packages[]` | Project-wide per package: `package`, `samples`, `energy_j`, `share` (of the graph's summed self energy) and `functions` (how many called it); `omitted_packages` counts those past the cap |

The entry point is the frame's label from the package on, for example `java.util.Collections:shuffle` or
`random.py:shuffle`; `package` is `null` when the language's `package_re` does not match (a native frame without a
library prefix). [`codegreen callgraph`](cli-reference.md#callgraph) renders a saved report's graph as JSON, Graphviz or
Mermaid.

### Record names

Where probes emit qualified names (`instrumentation_config.record_name_field`, Java and Python) a function's record name is
`name`, `name@<line>`, `name@<path>` or `name@<path>@<line>`. The grammar: split on `@`; a trailing part of digits only is
the declaration line (`@<digits>`, added where one file declares the name more than once); any other part after the name is
the project-relative path of the file (added where several files declare the name). A name that still merges
declarations carries `merged_declarations`. `file` and `line` repeat both facts as fields.

Probe runtimes write one `CG_CP_SUM|<json>` record per process, thread and frame
(schema `cp_sum`): calls, child calls, inclusive and exclusive wall and thread-CPU
time, the energy weights `W_E` and `W_T`, and the raw energy deltas the report's
`energy_j` columns are built from. The record is aggregated in the probed process, so
a frame's cost does not grow with its call count.

Java standalone runs build `sampler` from each JVM's `CG_CP_META` record
(`marker_reads: "last_poll"`), so a JIT or GC pause shows up as the warning
`SAMPLER_GAP` rather than an invalid run. The record also carries the probe-cost
`calibration` of that JVM and the facts of its probes (`probe`). The poller's settings come from
`project_config.runtime_injection.env` in
`codegreen/instrumentation/configs/java.json`; a value `{config:a.b.c}` is
that key of the active config, and the caller's environment overrides them.

## Getting valid attribution

- Pass `--cores` with at least two CPUs: the sampler runs outside the workload's CPUs (`AFFINITY_SINGLE_CPU` otherwise).
- A low `attribution_pct` means most of the run's energy is spent outside the project's functions (start-up, libraries,
  runtime threads); the percentages then describe the project part only.
- Probe inclusive energy includes the energy of wait phases (a call blocked on I/O or a lock) at the call window's average
  energy-per-CPU ratio, so a frame that mostly waits has a higher inclusive energy on the probe basis than on the sampled one.
- On the probe basis the energy of an activation is scaled by the ratio of its thread CPU to the process CPU over its window,
  and a coarse process CPU clock (a JVM's 10 ms tick) quantises that ratio. A frame whose mean call window spans fewer than
  `attribution.basis_rule.min_ratio_ticks` ticks (recursive frames have short mean windows) carries `probe_quality`
  `ratio_quantized`: its exclusive energy can exceed its inclusive energy. Prefer the sampled basis for such frames.
- The CPU-weighted probe energies (`W_E`, scaled by each thread's share of process CPU) of all frames sum to at most the run's
  energy, and a sum above it is `PROBE_ENERGY_EXCEEDS_RUN` (invalid). The raw wall-window energies of a legacy record
  share one counter between concurrent threads, so their excess is only the warning `OVERLAPPING_THREADS`.

## GPU timeline attribution

`--sync-device` attributes GPU energy by draining the device at every probe, which removes CPU/GPU overlap.
The `gpu_kernels` attribution source (`codegreen.analysis.gpu_attribution`) keeps the overlap. A workload recorded with
`TorchTrace.capture(path)` (torch.profiler with host stacks and a CLOCK_MONOTONIC clock bracket) gives each kernel its
launching Python frame. Per interval of the GPU domain's cumulative NVML counter (the counter is the truth, power
samples never rescale it), dynamic energy (interval energy minus the domain's calibrated idle power x time) is split
over the kernels in the interval by their busy ns in it, so kernels on overlapping streams share by busy time; an
interval without a kernel leaves its dynamic energy unattributed. Idle power x time goes to the root thread's frames by
wall samples (the sampled pass's wall pass, when the language has one), or stays run level (`STATIC_RUN_LEVEL_ONLY`) without them. `gpu_domain_attribution(series, trace, idle_w,
frame_key=...)` returns the per-frame result and the clock alignment bound (`clock.uncertainty_ns`). Limits: only kernels
count as busy time (memcpy and memset do not), and the trace records host stacks of the profiling thread only, so
kernels launched from other threads are unattributed.

## When to use `project` and `measure`

| Scenario | Use |
|---|---|
| One source file with an entry point | [`codegreen measure`](cli-reference.md#measure) |
| Multi-file project with its own build system | `codegreen project` |
| Existing JMH benchmark suite | `codegreen project` with `--run-cmd "java -jar ...jar"` |
| Compare two commits | run `codegreen project` on each with `-o` and compare `project_results.json` |

## See also

- [04 - Project hotspots (Java)](../examples/04_project_hotspots_java.md)
- [09 - Project hotspots (Python)](../examples/09_project_hotspots_python.md)
