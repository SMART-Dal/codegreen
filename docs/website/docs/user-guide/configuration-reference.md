# Configuration Reference

Every key a user may want to set, with its default from the bundled
`codegreen/config.json`. Put only the keys you change in
`~/.codegreen/config.json` (or a file named by `--config` /
`CODEGREEN_CONFIG`); the bundled file supplies the rest. How the file is found
and passed to measured processes, and the environment variables, are in the
[Configuration API](../api/config.md). For a first setup see
[Configuration](../getting-started/configuration.md).

Keys are written as dotted paths: `measurement.default_sensors` is
`{"measurement": {"default_sensors": ...}}`.

## Sensor selection

| Key | Default | Description |
|---|---|---|
| `measurement.default_sensors` | `"auto"` | Sensors measured when `--sensors` is not given: `"auto"`, `"all"`, or a list of `sensor_providers` keys such as `["rapl"]` |
| `measurement.sensor_providers` | `rapl`: `[intel_rapl, amd_rapl]`, `amd_cpu`: `[amd_rapl]`, `nvidia`: `[nvidia_gpu]`, `amd_gpu`: `[amd_gpu]` | Sensor name (the `--sensors` choices) to NEMB provider alternatives |
| `measurement.nemb.providers.<name>.enabled` | `true` | `false` removes provider `intel_rapl`, `amd_rapl`, `nvidia_gpu` or `amd_gpu` from every selection |
| `measurement.nemb.providers.intel_rapl.superset_zone` | `.*(psys|platform).*` | Powercap zone that contains all others; when one matches, the total is that zone alone |
| `measurement.nemb.providers.intel_rapl.disjoint_subzone` | `dram.*` | Sub-zones added to the top-level zones when no superset zone exists |

`"auto"` measures every provider that initializes and counts a GPU in the
total only when the run used it; `"all"` sums every provider, GPUs included
(warning `GPU_IN_TOTAL`); see [sensor selection](energy-measurement.md#providers-and-sensors). A list selects sensors
strictly: each sensor is satisfied by the first of its providers that
initializes, and a sensor with no working provider makes the measurement
invalid (`NEMB_INIT_FAILED`). The CLI and the Python runtime pass the
selection to the native library as `CODEGREEN_PROVIDERS`
(`intel_rapl|amd_rapl`, comma-separated per sensor). Disabling a provider
while `default_sensors` is `"auto"` or `"all"` is rejected; list the sensors to measure
instead. `codegreen init` enables the providers that initialize on the host
and writes their sensors to `default_sensors`.

The two zone keys are full-name regular expressions, matched
case-insensitively, and apply to NEMB and to the Java poller of
`codegreen project`. Without a superset zone the total is every top-level zone
plus the sub-zones matching `disjoint_subzone`; other sub-zones (`core`,
`uncore`) lie inside their zone and are never summed. Zones that share a name
(the `dram` of each socket) are reported with the zone index appended
(`dram`, `dram-1`).

## Sampler

Keys under `measurement.nemb.coordinator`, read by the native library at
startup.

| Key | Default | Description |
|---|---|---|
| `measurement_interval_ms` | 10 | Background sampler period. Sets the resolution of `measure`, `project` and `Session` time series |
| `measurement_buffer_size` | 100000 | Ring-buffer capacity in readings |
| `auto_restart_failed_providers` | true | Restart a provider that fails repeatedly; a restart breaks the cumulative counter and makes the run invalid (`PROVIDER_READ_FAILED`) |
| `provider_restart_interval` | 5000 | Milliseconds between restart attempts (whole seconds are used) |
| `max_consecutive_failures` | 5 | Failed reads after which a provider is treated as failed (a GPU is then lost and its readings invalid) |
| `real_time_filtering` | false | Add `power_w_filtered` (an exponential moving average of `power_w`) to time-series samples |
| `sampler_cpu` | `"auto"` | CPU the sampler thread is pinned to: `"auto"` (the first allowed CPU not in `CODEGREEN_WORKLOAD_CPUS`, a taskset-style list; no pinning when that variable is unset), a CPU number, or `null` (no pinning; `off` is accepted only as the value of `CODEGREEN_SAMPLER_CPU`, which replaces this key for a run). A malformed value fails at start. A number outside the process's allowed set, or `auto` with no allowed CPU outside the workload's, does not fail: the sampler runs unpinned, `sampler.sampler_cpu` is `null` and `sampler.warnings` carries `SAMPLER_SHARES_WORKLOAD_CPUS` (a validity warning). A launcher's `CODEGREEN_WORKLOAD_CPUS` also narrows every other thread of the process (JVM GC and JIT threads, existing pools) to those CPUs less the sampler's, so workload threads do not share the sampler's CPU; threads created later inherit the narrowed mask. CPUs of that list outside the process's allowed set raise `WORKLOAD_CPUS_OUTSIDE_MASK` (and with none inside it nothing is narrowed). At report time each thread's `Cpus_allowed_list` is read: a thread that may still run on the sampler's CPU raises `SAMPLER_SHARES_WORKLOAD_CPUS`; the check is reported as `sampler.sampler_thread_check` (`not_pinned`, `ok`, `shared`, or `unavailable` off Linux) |
| `session_registry_poll_ms` | 1000 | Period of the rescan of the registry (health thread). A session that started and ended inside this one's window is found by it and kept in `sampler.concurrent_sessions` |
| `session_registry_mechanism` | `"auto"` | `auto` (an abstract-namespace unix socket per session on Linux, a `flock` lock file elsewhere), `flock`, or `none`; see Concurrent measurements |

Providers are enabled or disabled with `measurement.nemb.providers.<name>.enabled`
(`false` removes a provider from detection; naming it in `CODEGREEN_PROVIDERS`
then fails).

A provider whose reads fail `max_consecutive_failures` times mid-run no longer
invalidates the reading. Its domains read `null`, the totals exclude it, other
providers keep interpolating their own markers, and the run carries the warning
`PROVIDER_LOST`. The per-provider fields are `sampler.providers[].lost`,
`lost_ns` and `domains`.

## Concurrent measurements

Every NEMB session registers itself so that another session can see it.
On Linux (`session_registry_mechanism` `auto`) the registration is an
abstract-namespace unix socket named `codegreen-session/<run id>/<pid>/<start time>/<n>`, listed in
`/proc/net/unix` and removed by the kernel when the process dies, so a killed
process leaves no entry. The socket namespace is the network namespace:
detection is per network namespace, and sessions in another one are invisible.
Everywhere else (macOS, BSD, `session_registry_mechanism: "flock"`) a session holds a `flock`
lock file in `measurement.nemb.session_registry_dir` (default `/run/codegreen-sessions`),
accepted only when it has mode 01777 and is owned by root or the current user
(an administrator can provision it with a `tmpfiles.d` line
`d /run/codegreen-sessions 1777 root root -`; the process creates it when it may);
otherwise `session_registry_fallback_dir` (`${XDG_RUNTIME_DIR}/codegreen-sessions`, mode 0700)
is used and only the same user's sessions are visible. The registry is
reported as `sampler.registry` (`mechanism`, `shared`, `dir`): not shared
raises the warning `REGISTRY_PER_USER`, and no working mechanism (or `none`)
`REGISTRY_UNAVAILABLE`. The directory keys apply to `flock` only.

Another live session, at start or found by the periodic rescan (`session_registry_poll_ms`, so one that began and ended inside this session is kept), is recorded in `sampler.concurrent_sessions`
and raises the warning `CONCURRENT_MEASUREMENT`, because the counters are
system-wide. Left out: this process, its ancestors (a launcher such as
`codegreen run`), sessions of the same run (`CODEGREEN_RUN_ID`: each CLI invocation generates a fresh one, replacing an exported id, and passes it to its children; a process without one generates its own in memory) and records whose pid now has another start time
(pid reuse). A pid that is not visible in this pid namespace (another
container) cannot be checked and is kept unchecked. A child forked while a session is
open closes the inherited registration. `live_sessions()` in
`codegreen.instrumentation.language_runtimes.python.codegreen_runtime` lists
the same sessions for tests and tools.

The buffer holds `measurement_buffer_size` x `measurement_interval_ms` of
readings, 1000 s at the defaults. A longer measured process overwrites the
start of its run and is invalid (`BUFFER_WRAPPED`); raise the buffer or the
interval for long runs. A shorter interval gives finer per-function
resolution at the cost of more sampler wake-ups in the measured process.
`codegreen run` slows the sampler to `measurement.run_path.sampler_interval_ms`
(below), because it reads the counters directly at each run boundary.

## Measurement validity

Keys under `measurement.report.validity`: the thresholds of the
[validity verdict](cli-reference.md#exit-codes-and-measurement-validity).
A resolution is the slowest selected provider's update interval
(`sampler.providers[].update_interval_ms`, a hardware fact) or the sampler
interval, whichever is larger; there is no built-in RAPL constant.

| Key | Default | Description |
|---|---|---|
| `fail_on_invalid` | true | Exit 3 on an invalid `measure`, `run` or `project` result; `false` only reports |
| `min_window_updates` | 5 | Fewest updates the root window must span, counted per provider in its own resolution (the larger of the sampler interval and its `update_interval_ms`; native `sampler.providers[].window_updates`). Below it, a headline provider makes the run invalid (`TOTAL_BELOW_RESOLUTION`); a non-headline provider only raises the warning `WINDOW_BELOW_PROVIDER_RESOLUTION` and its domains are left out of per-function energy and the total. The per-run counterpart is `min_run_updates`, which should stay at least this large |
| `headline_hardware_types` | `["cpu"]` | Provider kinds (`sampler.providers[].hardware_type`) whose domains are the headline set a `Session` is judged on (it has no sensors policy; GPUs are not headline by default). The commands judge the window on their sensors policy instead: every domain except a GPU that no process of the run used. A single function, `window_verdict`, takes the per-provider counts and this domain set |
| `gap_threshold_factor` | 2.0 | A gap in one provider's valid readings longer than this many of max(sampler interval, that provider's update interval) is counted in `sampler.gaps_over_threshold`; a function whose enter or exit marker interpolates across one gets quality `gap_spanned` (a gap strictly inside the window is harmless, the counter being cumulative) |
| `gap_histogram_edges_factor` | `[4.0, 8.0, 16.0]` | Upper edges (sampler intervals) of the `sampler.gap_hist` buckets above the threshold; must increase and exceed `gap_threshold_factor` |
| `median_gap_factor` | 1.5 | Median reading gap, in sampler intervals, above which the sampler is starved |
| `gap_policy.<marker_reads>.max_gap_factor` | 3.0 | Largest reading gap, in sampler intervals, above which the sampler is starved |
| `gap_policy.<marker_reads>.severity` | `interpolated`: `fatal`; `last_poll`: `warning` | `fatal` reports `SAMPLER_STARVED`; `warning` reports `SAMPLER_GAP` and widens the per-function resolution to the gap |
| `gap_policy.<marker_reads>.failed_read_severity` | `interpolated`: `warning`; `last_poll`: `fatal` | Severity of `PROVIDER_READ_FAILED` for failed sampler reads |
| `min_affinity_cpus` | 2 | Fewest CPUs the measured process may run on before the warning `AFFINITY_SINGLE_CPU` |
| `min_run_updates` | 10 | `run`: fewest resolutions per run (`RUN_BELOW_RESOLUTION`); `Session`: per task (`TASK_BELOW_RESOLUTION`) |
| `measured_min_factor` | 10 | Per-function `measured`: mean time per call in resolutions, and sampler readings in every call |
| `aggregate_min_factor` | 10 | Per-function `aggregate_only`: summed time in resolutions |
| `counter_check.tolerance` | 0.05 | Allowed disagreement, as a fraction of the power integral, between a provider's energy counter and its power integral (plus one update interval of energy per counter read) |
| `counter_check.severity` | `fatal` | Severity of `COUNTER_INTEGRAL_DIVERGED` |
| `provider_stall_resolutions` | 10 | A provider without new energy for longer than this many of its resolutions is `PROVIDER_STALLED` |

`gap_policy` is keyed by `sampler.marker_reads`: `interpolated` for NEMB
(markers are interpolated between readings, so a starved sampler corrupts
them) and `last_poll` for the Java standalone poller (markers take the last
polled value, so a gap only coarsens them, while a failed read leaves a stale
counter).

## Reports and toolchain

| Key | Default | Description |
|---|---|---|
| `measurement.report.max_checkpoints` | 2000000 | Markers NEMB stores per process; later ones are dropped and counted, and the run is invalid (`CHECKPOINT_CAP`) |
| `measurement.report.outlier_method` | `none` | `run`: `iqr_<k>` adds a `filtered` block computed over the runs inside the Tukey fences at k IQRs of energy; the primary statistics stay unfiltered |
| `measurement.report.noise_warning.within_task_power_cv_pct_threshold` | 10.0 | `Session` with `record_time_series`: power CV (%) within a task that raises a noise warning |
| `measurement.report.noise_warning.sampling_drop_ratio_threshold` | 0.2 | Same: fraction of missing samples that raises a noise warning |
| `measurement.report.noise_warning.quality_{excellent,good,moderate}_below_cv_pct` | 2.0, 5.0, 10.0 | CV bands of the task `quality` label (`high-noise` above) |
| `measurement.report.timeseries_clock_override` | `""` | Clock label written to `meta.timeseries.t_ns_clock` instead of the one detected for the machine |
| `measurement.run_path.sampler_interval_ms` | 1000 | Sampler period during `codegreen run` (kept at the coordinator interval when a selected provider's `boundary_source` is `integrated_power`) |
| `measurement.toolchain.c` / `.cpp` | `gcc` / `g++` | Compilers for instrumented C and C++ in `measure`; `CC` and `CXX` override them |
| `measurement.toolchain.prefer_dirs` | `["/usr/bin"]` | Directories searched for the compiler before `PATH` |

## Calibration

Keys under `calibration`, read by `codegreen calibrate idle` and by the dynamic/static split of reports.

| Key | Default | Description |
|---|---|---|
| `path` | `~/.codegreen/calibration.json` | File the calibration is written to |
| `idle.duration_s` | 60 | Idle probe length per configuration |
| `idle.max_host_busy_cpus` | 0.5 | Busiest the host may be during a probe (CPUs busy by `/proc/stat`), else the calibration is unquiet and unused (exit 3) |
| `idle.max_age_h` | 24 | Age beyond which a calibration is `stale` |
| `block_s` | 5 | Block length for the batch-means variance rate of the summed idle power |
| `min_blocks` | 10 | Fewest blocks a probe needs, else it is refused |
| `noise_k` | 3.0 | Sigma multiplier of the `DYNAMIC_BELOW_NOISE` bound and of the stationarity and consistency tests |
| `configurations.<name>` | `run`, `project`, `project_java`, `sampled` | One probe each. `interval_source` is `run_path` or `coordinator`, `child_sampler` is `false`, `true` (a second process hosting a sampler) or `"java_poller"` (a JVM running the Java RAPL poller; skipped when `javac` or `java` is missing) |

## Run paths, launcher and project

Timeouts are in seconds, `null` means none.

| Key | Default | Description |
|---|---|---|
| `measurement.measure.timeout_s` | 300 | Bound on the instrumented run of `measure` (`--timeout`) |
| `measurement.measure.compile_timeout_s` | 120 | Bound on the C, C++ or Java compile of `measure` |
| `measurement.run_path.timeout_s` | `null` | Bound on each measured run of `run` (`--timeout`) |
| `measurement.run_path.unmeasured_timeout_s` | 300 | Bound on the validation and warmup runs of `run` |
| `measurement.nemb.probe_mode` | `"aggregate"` | `aggregate` folds each thread's markers into per-frame sums. `events` keeps every marker for a timeline, and `measure --export-plot` records its run in `events` mode |
| `measurement.launcher.grace_s` | 5 | Seconds between SIGTERM and SIGKILL when a workload is stopped |
| `measurement.launcher.tail_lines` / `.tail_bytes` | 20 / 65536 | Output lines printed on failure, and bytes read back from a tail-only launch |
| `measurement.launcher.poll_s` | 0.1 | Period of the per-thread affinity check (`AFFINITY_ESCAPED`) |
| `measurement.launcher.kill_group_after_exit` | true | Stop background processes that outlive the workload |
| `measurement.launcher.pin_command` | `["taskset", "-c", "{cores}"]` | Command prefix that `--cores` pins the workload with |
| `measurement.launcher.pin_commands` | `taskset`: `[-c, --cpu-list]`, `numactl`: `[-C, --physcpubind]` | Self-pinning commands and the flags carrying their CPU list; one that pins to another mask than `--cores` is refused |
| `measurement.launcher.shells` | `[sh, bash, dash, zsh]` | Commands whose `-c` string is also searched for a self-pin |
| `measurement.project.build_timeout_s` | 600 | Bound on the project build |
| `measurement.project.run_timeout_s` | `null` | Bound on each measured run |
| `measurement.project.cooldown_s` | 30 | Pause between repeated runs |
| `measurement.project.console_top_n` | 15 | Hotspot rows printed (the JSON lists every function) |
| `measurement.project.copy.workdir_root` | `""` | Parent of the temporary copy (empty: the system temp directory) |
| `measurement.project.copy.exclude` | `[".codegreen*"]` | Names never copied, besides the language's build outputs |
| `measurement.project.copy.min_free_factor` | 1.5 | Free space required, as a multiple of the copied size |
| `measurement.project.selection.cumulative_share` / `.min_self_share` | 0.9 / 0.01 | `--select sampled`: functions are instrumented in sampled order until their self shares reach the first, and those below the second never |
| `measurement.project.cap.*` | `early_check_s` 5, `write_interval_s` 0.5, `max_wall_factor` 10 | Checkpoint-cap watcher: after `early_check_s` a run whose marker rate projects beyond the cap stops (`CHECKPOINT_CAP_PREDICTED`), the runtime writes its progress every `write_interval_s`, and a probe run past `max_wall_factor` x the sampled run's wall time stops (`PROBE_OVERRUN`) |
| `measurement.project.overhead.max_overhead_pct` | 10.0 | `--overhead-check`: predicted overhead above this raises `OVERHEAD_HIGH` |
| `measurement.project.overhead.harnesses.<name>` | `jmh`: `detect` regex, `append` `-rf json -rff {file}`, `parser` `jmh_json` | Fixed-time harnesses whose score replaces CPU time as the work metric: a regex on the run command, the arguments that add the result file, and the report parser |

## Hotspot verdicts

`codegreen project` labels every function with the first verdict whose
thresholds it meets, in this order. Percentages are shares of the run's
attributed energy (the sum of exclusive energies), as in the report's
`energy_pct` and `exclusive_pct`; `self_ratio` is exclusive / inclusive
energy; `efficiency_ratio` is the function's energy per call over the median
energy per call of all functions.

| Verdict | Keys (`hotspot_taxonomy.<verdict>.*`) and defaults | Meaning |
|---|---|---|
| `wrapper` | `self_ratio_max` 0.2, `inclusive_pct_min` 5.0 | Large inclusive share, little work of its own |
| `TYPE_2_INEFFICIENT` | `exclusive_pct_min` 5.0, `efficiency_ratio_min` 3.0 | Energy per call far above the median |
| `TYPE_1_DIRECT` | `exclusive_pct_min` 10.0 | Large exclusive share: optimize the body |
| `TYPE_5_FREQUENCY` | `calls_min` 100000, `exclusive_pct_min` 3.0, `efficiency_ratio_max` 1.5 | Many cheap calls: batch or cache |
| `minor` | | None of the above |

## Monitor

Keys under `monitor`, read by `codegreen monitor` and `codegreen.Monitor`.
`SIGHUP` makes a running `codegreen monitor` re-read them and apply the
interval, rotation, in-memory and label limits. See
[Continuous Monitoring](continuous-monitoring.md).

| Key | Default | Description |
|---|---|---|
| `interval_ms_default` | 500 | Sample period when `--interval` / `interval_ms` is not given |
| `interval_ms_min` | 50 | Smallest allowed period (`ValueError` below it) |
| `interval_ms_warn_below` | 100 | Periods below this warn when the monitor runs without a duration |
| `max_samples_in_memory` | 10000 | In-memory sample deque size (`--max-in-memory`) |
| `rotate_mb_default` | 0 | Rotate the JSON-lines file above this many MB (0 = never) |
| `rotate_max_backups` | 5 | Rotated files kept |
| `attribution.mode_default` | `auto` | PID attribution backend: `auto`, `cgroup_v2`, `cgroup_v1`, `cpu_percent` |
| `attribution.cgroup_root` / `.cgroup_unified_root` | `/sys/fs/cgroup` / `/sys/fs/cgroup/unified` | cgroup mount points |
| `attribution.allow_cgroup_v1` | true | Let `auto` fall back to cgroup v1 |
| `annotation.max_labels` | 1000 | Distinct annotation labels before new ones collapse into `overflow_bucket` (0 = unlimited) |
| `annotation.overflow_bucket` | `__other__` | Label of the overflow bucket |
| `annotation.max_label_count` | 64 | Key-value labels allowed on one annotation |
| `annotation.summary_top_labels` | 50 | Labels listed in the summary's `per_label` |
| `annotation.listener_backlog` / `.recv_buf_bytes` | 16 / 65536 | Annotation socket listen backlog and receive buffer |
| `exporters.otlp.*` | `endpoint` `http://localhost:4317`, `protocol` `grpc`, `timeout_s` 10, `queue_size` 10000, `batch_size` 128, `export_interval_ms` 1000, `tls.{ca_file,cert_file,key_file}` empty; `headers` (a dict, empty) | OTLP exporter (`--exporter otlp`) |
| `exporters.prometheus.*` | `listen_addr` `127.0.0.1`, `port` 9464, `endpoint_metrics` `/metrics`, `endpoint_health` `/healthz`, `auth_token` empty, `histogram_buckets_request_duration_seconds`, `redact_resource_attrs` `[]` | Prometheus exporter (`--exporter prometheus`) |

An exporter runs only when named with `--exporter` (or `exporters=` in the
Python API); its `enabled` key is not read. `exporters.remote_push` is a
placeholder with no implementation.

## Attribution and validation

Keys under `attribution` (see [Attribution Model](attribution-model.md)) and `validate` (see [Validation](validation.md)).

| Key | Default | Description |
|---|---|---|
| `attribution.default_basis` | `sampled` | Primary basis of per-function energy: `sampled`, or `auto` (probe basis for functions passing `basis_rule`) |
| `attribution.basis_rule.min_updates_per_call` / `.min_excl_segment_updates` / `.max_probe_fraction` / `.min_cpu_util` | 10 / 1 / 0.1 / 0.9 | Conditions for the probe basis to be primary |
| `attribution.basis_rule.min_ratio_ticks` | 10 | A probe frame whose mean call window spans fewer process-CPU clock steps than this carries `probe_quality` `ratio_quantized` (a JVM ticks at 10 ms) |
| `attribution.ci_blocks` / `.ci_level` | 10 / 0.95 | Batch-means confidence interval of sampled shares |
| `attribution.max_outside_fraction` | 0.1 | Share of samples outside the energy series above which `SAMPLES_OUTSIDE_WINDOW` is flagged |
| `attribution.runtime_thread_pattern` | regex | JVM and CodeGreen threads reported per thread name, never charged to methods |
| `attribution.static.root_thread_only` | true | Per-function static energy only when every on-CPU sample came from the root thread |
| `attribution.calls.min_samples` | 1 | Edges and library calls with fewer samples are left out of the report (counted as omitted) |
| `attribution.calls.limits` | `callers_per_function` 32, `edges` 2000, `library_calls_per_function` 16, `packages` 200 | Caps on what the call graph and library calls list, ranked by energy; the invariants are checked before any cap |
| `validate.max_abs_err` / `.sum_slack` / `.sleeper_max_share` / `.static_wall_tol` | 0.05 / 0.01 / 0.05 / 0.05 | Tolerances of the `shares`, `dyn_sum`, `sleeper` and `static_wall` checks |
| `validate.overhead_log_tol` | 0.05 | `overhead` check: measured and predicted overhead agree when `abs(ln((1 + measured) / (1 + predicted))) <= overhead_log_tol`; also the largest half-width of the bootstrap interval of that ratio before `OVERHEAD_UNINFORMATIVE` |
| `validate.shares_z` | 3 | `shares` check: `UNINFORMATIVE` when a share outside `max_abs_err` has `shares_z x sqrt(p (1 - p) / n)` above `max_abs_err` (`n` the samples behind it, `validate.bases.<basis>.count`) |
| `validate.kind_shares.<kind>` | `{"gpu": ["gpu.*.dyn_self_j"]}` | Record fields of a program kind's share where the basis's do not apply; `*` sums over every key (every GPU domain present) |
| `measurement.java_poller.interval_ms` | 10 | Interval of the injected Java runtime's RAPL poller and of the `calibrate idle` java_poller configuration. Lower values raise idle power |
| `measurement.project.overhead.runs` / `.seed` / `.bootstrap` | 5 / 0 / 1000 | `--overhead-check`: interleaved plain and probed pairs, the seed and the resamples of the bootstrap interval of `ln((1 + measured) / (1 + predicted))` of the medians |
| `validate.energy.tolerance` / `.noise_k` / `.alone_runs` | 0.05 / 2.0 / 5 | Energy programs: tolerance, the multiplier of the noise margin `noise_k x share x (1 - share) x` the root of the summed squared relative spreads of the alone runs (it widens the `UNINFORMATIVE` rule), and `run` repetitions of each function alone |
| `validate.repeat` / `.timeout_s` | 1 / 3600 | `project` repetitions per program and the bound on each subprocess and on each `project` run (a timeout is that program and basis's FAIL `project` criterion; the report is still written) |
| `validate.bases.<basis>.{project_args,shares,count,skip}` | `sampled`, `instrumented` | Extra `project` arguments, the report fields holding the basis's share (first present wins), the report field counting the samples behind a share (`sampled_samples` on `sampled`) and the criteria not judged on that basis (`overhead` on `sampled`) |
| `validate.fields.*` | dotted paths | Where the checks read the project report (functions, run static energy, function static key, overhead) |
| `validate.kinds.<kind>` | lists of checks | Checks applied to a program kind |
| `validate.programs.<name>` | see config.json | `language`, `kind`, `dir` (under `codegreen/validation/programs/`), `source_glob`, `build_cmd`, `run_cmd`, nominal `truth`, `alone` commands, `requires` |
| `validate.gpu.detect_cmd` | `["nvidia-smi", "-L"]` | A program with `requires: gpu` is `UNAVAILABLE` unless this succeeds |
| `validate.experiments.<name>` | see config.json | Thresholds of the validation experiments |

## Profiling metrics

Read by `codegreen.analysis` on profiled runs only, never on measured runs;
`codegreen capabilities` reports what each provider can do on the host.

| Key | Default | Description |
|---|---|---|
| `hw_counters.perf` | `perf` | `perf` binary for counter runs and event sampling; event names per architecture live in `codegreen/hw_events/*.json` |
| `hw_counters.attribution.<event>` | `cache_misses`: 10007 | Events sampled with call stacks (one extra unmeasured run each); the value is the events between samples |
| `gpu_metrics.series_interval_ms` | 50 | Device time-series period |
| `gpu_metrics.clock_marker` | `codegreen_clock_sync` | `record_function` slice whose CLOCK_MONOTONIC bracket aligns a Kineto trace's clock (`TorchTrace.capture`) |
| `gpu_metrics.ncu.launch_count` | 200 | Kernels replayed for counters |
| `gpu_metrics.ncu.metrics` | `dram_pct`, `sm_pct`, `occupancy_pct`, `duration_ns` | Logical name to Nsight Compute metric |
| `gpu_metrics.roofline.latency_pct` | 30.0 | A kernel whose DRAM and SM shares both stay below it is latency or launch bound |
| `gpu_metrics.peaks` | not set | Per-device datasheet values `{device: {dram_gbps, fp32_tflops, source}}`, declared in the user config; roofline metrics raise without them |
| `languages.<lang>.line_sampler.rate_hz` | python 97, java 1003 | Line-sample rate |
| `languages.<lang>.line_sampler.flags` / `.feature_flags` / `.pass_flags` | | Sampler options: always on / switched on by feature name / one extra profiled run each (python: `native`; `idle`, `gil`) |
| `languages.<lang>.line_sampler.frame_re` / `.library_re` / `.irreducible_re` | | One collapsed frame (groups `func`, `file`, `line`), library files, frames a source rewrite cannot remove |
| `languages.<lang>.line_sampler.anonymous_re` | | Anonymous frames (lambdas, comprehensions, compiler clones) matched on the function name; a `name` group names the enclosing function, else the function declared nearest at or above the frame's line |
| `languages.<lang>.line_sampler.api_skip_re` / `.package_re` / `.stack_root_re` | | Matched on a frame's label (`file:function`, or the function or raw frame without a file): runtime plumbing passed over when finding a library entry point, the library package (group `package`), and the frames a complete stack starts with |
| `languages.python.line_sampler.binary` / `.record` | `py-spy` / `record --format raw --full-filenames` | py-spy binary and its arguments before `--rate` |
| `languages.python.line_sampler.interpreter_re` / `.alloc_*` | | Interpreter word of the workload command, and the tracemalloc allocation run |
| `languages.java.line_sampler.async_profiler` | `""` | async-profiler release directory (empty: `$CODEGREEN_ASYNC_PROFILER`); `flags` are JVM options loaded with the agent, `file_replace` maps class separators |
| `languages.java.line_sampler.jfr_stack_depth` | 2048 | Frames per stack trace read from the recording (`jfr print --stack-depth`); the tool's default of 5 cuts deeper stacks |

## GPU validation program

`validate.programs.gpu` is the ground truth of `codegreen/validation/programs/gpu/gpu_kernels.py` (CUDA GPU and torch required):
`matrix_n`, `overlap_matrix_n`, `unit_reps`, `overlap_unit_reps`, `overlap_chunk` and `sleep_s` size the phases, `truth` gives
each function's relative work (heavy 3, light 1, overlap_a 1, overlap_b 1), `groups` the functions whose dynamic shares
are compared inside the group with `truth[f] / sum(truth over the group)` (within `validate.max_abs_err`, 0.05), and a
function with truth 0 (`host_sleep`) launches no kernel: its dynamic share must stay below `validate.sleeper_max_share`.

## Upgrading a pre-0.5 config

Provider blocks are keyed by NEMB registry name: rename `nvidia_nvml` to
`nvidia_gpu` and `amd_rocm` to `amd_gpu`; stale names are ignored. A user
config copied from an older release keeps working because the bundled
defaults fill in missing keys, but its stale values still apply, so the
simplest upgrade is to keep only the keys you changed:

```bash
mv ~/.codegreen/config.json ~/.codegreen/config.json.old
echo '{"measurement": {"default_sensors": ["rapl"]}}' > ~/.codegreen/config.json
```
