# Changelog

For the latest release notes, see [GitHub Releases](https://github.com/SMART-Dal/codegreen/releases).

## v0.7.0 (Current)

Call edges and library calls from the sampled stacks. The attribution schema is version 3.

### Call edges and library calls

- Each `project` run reports `attribution.call_graph` (project functions with their energy, `caller -> callee` edges with samples, energy and share of the callee's inclusive energy) and `attribution.library_calls` (per function, the library entry points it called with their package, samples, energy and share of its self energy, and a project-wide breakdown by package). Both come from the sampled stacks and the same per-interval energy split: library frames between two project frames are contracted, an edge is credited at the callee's outermost occurrence, and the invariants I1-I4 (edges split the callee's inclusive energy, library calls split the caller's self energy, no edge reaches a non-project frame) are checked on every report. See [Attribution Model](../user-guide/attribution-model.md#call-graph-and-library-calls).
- Anonymous frames (Java lambdas, Python `<lambda>` and comprehensions, C and C++ compiler clones, JavaScript `(anonymous)`) resolve to their enclosing function through `languages.<lang>.line_sampler.anonymous_re`. A lambda's samples were charged to the nearest named caller before; its energy now stays with the function that declares it.
- New per-language keys `api_skip_re`, `package_re`, `stack_root_re` and `attribution.calls` (`min_samples`, `limits`).
- `codegreen callgraph REPORT --format json|dot|mermaid` renders the call graph of a saved report.
- The attribution schema is version 3 (`$defs` `call_graph`, `library_calls`); the project schema stays 2.
- Java timed samples are read with their full stacks (`languages.java.line_sampler.jfr_stack_depth`, 2048). `jfr print` keeps only the 5 innermost frames by default, so any deeper stack lost its outer frames: their total energy was undercounted and their callers were unknown (1062 of 2560 samples of the `java_calls` program). Self energy was not affected.
- `codegreen validate` adds `python_calls` and `java_calls` with the criteria `call_edges`, `edge_shares` and `library_calls`.

### Fixes

- `measure --export-plot` records its run in `measurement.nemb.probe_mode` `events`, so the plot is written under the default config. Before, an aggregate run measured, then warned that it wrote no plot.
- `monitor` per-label latency percentiles use the nearest rank, so `latency_ms_p95` is never below `latency_ms_p50` (with two requests p95 was the shorter one).
- `doctor` names the `auto` sensor selection instead of reporting `all`.
- `project` prints the attributed energy in J and says when idle is not subtracted, instead of the unit name `raw_j`.
- The `measure --help` example selects two sensors as `-s rapl -s nvidia`.
- Documentation: the default sensor selection is `auto` throughout, `project` is described by its sampled default, the CLI and configuration references match `--help` and `config.json`, and the example outputs come from 0.6.1. The docs build is strict.

## v0.6.1

Fixes found while profiling hour-long Java benchmarks (JMH) with `codegreen project`. Report fields and schemas are unchanged.

- NEMB readers never delay the sampler. The sampler only try-locks the ring buffer, and a reading taken while a reader holds it waits in a pending list that readers include. A time-series drain copies only the readings after its cursor. Whole-buffer copies under the lock had stalled the sampler by up to 91 ms on a full ring (`SAMPLER_STARVED` on hour-long runs).
- `BUFFER_WRAPPED` now means an unread reading was overwritten, so a drained session that outlives its ring loses nothing.
- Resizing the ring buffer below its contents no longer reads a moved-from vector (a crash introduced by the change above, caught by the NEMB validation test).
- Probe runs never wrap their ring buffer. `CODEGREEN_BUFFER_SIZE` sets a run's capacity, and the probe pass sizes it to every reading up to the run's stop.
- The probe pass is bounded by wall time. A probe run past `max_wall_factor` times the sampled run's wall time is stopped. With `--basis auto` every function falls back to the sampled basis and the report warns `PROBE_OVERRUN`, otherwise the command fails. Java and native runtimes write no progress file, so their probe runs were unbounded before.
- A single-quoted argument, such as a JMH regex, keeps a run command plain, so the Java sampler sees the JMH jar and loads its agent once. A probe call with no sampled project frame is `NO_ENERGY_BASIS`, never a valid report with zero attribution.

## v0.6.0

### Attribution

`codegreen project` now attributes energy from a timed stack-sample pass and, optionally, a probe pass. The result keeps the
0.5.0 report fields; the semantics below changed. See [Attribution Model](../user-guide/attribution-model.md) and
[Project Profiling](../user-guide/project-profiling.md).

- Sampled basis (default): per-interval stack-sample energy split, with dynamic energy (raw minus calibrated idle power x time) and static energy, run-level identity `energy = sum(self) + sum(runtime threads) + unattributed`, batch-means confidence intervals and concentration metrics. `codegreen calibrate idle` measures the idle power; without a usable calibration the dynamic fields are `null` and shares are of raw energy (`energy_unit` `raw_j`, else `dyn_j`).
- Probe basis (CG_CP_SUM v2) as an option: `--basis sampled|probe|auto`, `--select all|sampled`, `--functions FILE`. Under `auto`, `attribution.basis_rule` picks the probe value per function and `basis_reason` says why not (`short_calls`, `short_segments`, `no_thread_cpu`, `no_probe_idle`, `no_probe_cost`, `probe_dominated`, `cpu_unresolved`, `low_cpu_util`, `no_probe`). Probe quality adds `ratio_quantized` (`attribution.basis_rule.min_ratio_ticks`).
- `--overhead-check` runs `measurement.project.overhead.runs` (5) interleaved plain and probed pairs (the plain run in a second copy, built once) and compares the medians of the measured overhead (workload CPU time less CodeGreen's own sampler and calibration CPU time) with the one predicted from the call counts (`calls * (c_self + c_child)`); `OVERHEAD_HIGH`, `OVERHEAD_MISPREDICTED` when `abs(ln((1 + measured) / (1 + predicted)))` exceeds `validate.overhead_log_tol`, `OVERHEAD_UNMEASURED`, and `OVERHEAD_UNINFORMATIVE` when the bootstrap interval of `ln((1 + measured) / (1 + predicted))` has a half-width above `validate.overhead_log_tol`.
- `codegreen validate` is the ground-truth release gate (Python and Java serial, thread, idle and energy programs, GPU when present), with `validate.schema.json`, UNINFORMATIVE and UNAVAILABLE statuses, and exit codes 1 (a criterion failed) and 2 (no criterion passed). The 0.5.0 hidden `validate` (accuracy against `perf`) is replaced.
- Validation criteria: `overhead` is `abs(ln((1 + measured) / (1 + predicted))) <= validate.overhead_log_tol` (0.05, about ln 1.05), and `UNINFORMATIVE` on `OVERHEAD_UNINFORMATIVE`. A `shares` result is `UNINFORMATIVE`, whatever its outcome, when `validate.shares_z` (3) x the binomial standard deviation at the truth over its sample count exceeds `max_abs_err`, and a thread program's truth that gives a nominally busy function no CPU time in any run is the `FAIL` criterion `truth`. The sampled `self_share_ci` of an untimed run (py-spy) is that binomial interval. A GPU program's shares are the kernels' `dyn_self_j` summed over every GPU domain present (`validate.kind_shares`). `python_serial_fine` runs 64e6 iterations so the sampled run has at least 1000 samples.
- `PROBE_ENERGY_EXCEEDS_RUN` compares the CPU-weighted (`W_E`) probe energies with the run's energy; the raw wall-window sum of a legacy record only warns (`OVERLAPPING_THREADS`). Functions with wall samples but no on-CPU sample get a zero-energy record and a report row. The Java wall pass runs async-profiler with `cstack=fp` (`pass_agent_options`), a batched `WallClockSample` expands into its `samples`, and each pass writes its own GPU trace (`gpu_trace_<pass>.json`).
- Host note (attribution model): on package-level RAPL, waking any core costs a near-fixed power, so energy per CPU nanosecond varies with the thread mix. Attribution is per interval by CPU share, and a thread running alone carries the package-awake cost.
- The Java runtime's RAPL poller interval is `measurement.java_poller.interval_ms` (10, was 1 ms through `CODEGREEN_RAPL_POLL_US`; the runtime reads `CODEGREEN_RAPL_POLL_MS`). At 2 ms or less it kept an EPYC package out of deep C-states (about +48 W at idle), at 10 ms it costs about 2 W. `calibrate idle` keys its java_poller configuration by that interval and the samplers label `parent+java_poller`.
- `codegreen timeline`, `codegreen calibrate`, `analysis.hwcounters`, line and event samplers and the GPU kernel attribution source are new.

### Project profiling runs in a copy

- The project is copied and every build and run happens in the copy; the original directory is never written. `--workdir` chooses the copy (absent or empty, not inside the project) and is kept; the temporary copy is removed unless `--no-cleanup`. Symlinks into the project are re-pointed into the copy, paths of the project in the commands are rewritten (the given and the resolved root, recorded in `meta.path_rewrites`), and a write outside the copy fails with `WRITE_OUTSIDE_COPY`. The `.codegreen_backup` directory and in-place instrumentation are gone.
- Every `project --json` failure is `{"success": false, "error": ..., "failure": {"code": ...}}` with exit 1; an invalid measurement keeps exit 3 and carries `failure.code` (`SOURCE_NOT_EXERCISED` when no project function appears in any sample or probe record).
- `-o DIR` writes the same document as `--json` to `DIR/project_results.json`; it validates against `project.schema.json`.
- Per-process progress files are `<path>.<pid>` and the cap watcher sums them. One thread of a process writes at a time: threads passing the write interval together shared the temporary file and the second rename raised out of the probe into the user's thread.

### NEMB core (ABI 5)

BREAKING (no compatibility shims):

- `Session(warn_on_concurrent=)` is removed. A `Session` surfaces `CONCURRENT_MEASUREMENT` from the sampler block like every other command; the per-uid pidfile is removed.
- `measurement.report.validity.min_window_samples` (2) is `min_window_updates` (5), and it counts provider updates, not sampler readings, per provider in its own resolution. A headline provider (the run's sensors policy for a command: CPU domains and any GPU a process of the run used; `headline_hardware_types`, CPU by default, for a `Session`) below it makes the run invalid, so root windows shorter than 5 updates of it now exit 3 (`TOTAL_BELOW_RESOLUTION`); a GPU outside the headline below it is the warning `WINDOW_BELOW_PROVIDER_RESOLUTION` and is left out of per-function energy. `benchmark.config.ValidityTolerances.min_window_samples` is removed; the validity experiment reads `min_window_updates` from the config.
- A config that still contains `measurement.report.validity.min_window_samples`, `measurement.nemb.accuracy`, `measurement.nemb.timing` or `measurement.nemb.coordinator.cross_validation` is rejected, all such keys in one message with what to do (they were read by nothing or renamed); a non-object `measurement.nemb.providers.<name>` entry and a float for an integer key are rejected too.
- `sampler.sampler_cpu` is `null` (not -1) when unpinned, and the sampler block gains `warnings`.
- `sampler.registry` is `{mechanism, shared, dir}`; the `flock` directory keys `session_registry_dir` and `session_registry_fallback_dir` apply to the `flock` mechanism only.
- `nemb_version()` returns `<package version>+<build id>`.

- `nemb_abi_version()` is 5. One loader (`load_nemb_library`) serves the runtime and the CLI: package-relative first (the source-tree `lib/` and `build/lib/` only when `pyproject.toml` sits next to the package), then `CODEGREEN_LIB_PATH` (a warning when a package-relative library shadows it), then the system paths. A library of another ABI or package version, or in a source tree one built from other sources than the ones next to the package (build id), fails from any path with `NEMB_VERSION_MISMATCH`. The Java JNI load path (`-Dcodegreen.lib.path`) is checked the same way through `-Dcodegreen.expected.abi` and `-Dcodegreen.expected.nemb`.
- Per-provider validity: a failed provider no longer rejects the reading. Its domains are `null`, every marker's joules (and `provider_j`) exclude it, other providers interpolate their own markers, and the run carries the warning `PROVIDER_LOST` with the top-level `excluded_domains` (`sampler.providers[].lost`, `lost_ns`, `domains`; markers add `provider_clamped`; calls whose marker could not use a provider have quality `provider_lost`). `Session` tasks record `lost_domains` and `providers`, and their totals sum one provider set (a provider lost at any task boundary is left out of every task's share and of `totals.domains`, listed in `totals.lost_domains`), and `codegreen run` leaves a provider lost in any repetition out of every repetition (`runs.lost_domains`, `excluded_domains`), so all repetitions sum the same providers.
- Gap tracking: `sampler.gap_threshold_ns`, `gaps_over_threshold`, `gap_hist` and `gap_indices` (`measurement.report.validity.gap_threshold_factor`, `gap_histogram_edges_factor`), judged per provider on its own valid readings against `gap_threshold_factor` x max(sampler interval, provider update interval). A function whose enter or exit marker interpolates across a gap has quality `gap_spanned`; a gap strictly inside its window is harmless. Several processes keep their `gap_indices` per process.
- Concurrent measurements are detected through a per-session registry: an abstract-namespace unix socket on Linux (kernel-cleaned, per network namespace), `flock` files elsewhere (`measurement.nemb.session_registry_mechanism`, `session_registry_dir`, per-user fallback). Warnings: `CONCURRENT_MEASUREMENT`, `REGISTRY_PER_USER`, `REGISTRY_UNAVAILABLE`. A periodic rescan (`session_registry_poll_ms`) also finds sessions that start and end inside this one's window. Sessions of one run (`CODEGREEN_RUN_ID`, generated fresh at every CLI invocation, replacing an id exported by a harness, and passed to the processes it launches; the library only reads it or generates one in memory) and ancestors are not counted, a pid in another pid namespace is kept unchecked, records carry the pid start time to drop reused pids, and a forked child closes the inherited registration. `live_sessions()` lists them. The Java standalone poller does not register sessions yet, so its sampler block has `registry: null`.
- `measurement.nemb.coordinator.sampler_cpu` pins the sampler thread (`auto` avoids `CODEGREEN_WORKLOAD_CPUS`; `CODEGREEN_SAMPLER_CPU` overrides it for a run, `off` meaning no pin) and the thread that starts NEMB is narrowed to the workload's CPUs. Every thread of the process but the sampler's is narrowed to the workload's CPUs; at report time `Cpus_allowed_list` of each thread is read (`sampler.sampler_thread_check`). A CPU the process may not use degrades to an unpinned sampler with the warning `SAMPLER_SHARES_WORKLOAD_CPUS`, never a failed start; workload CPUs outside the allowed mask are `WORKLOAD_CPUS_OUTSIDE_MASK`. The CPU is reported as `sampler.sampler_cpu`.
- The native config is parsed with vendored nlohmann/json (MIT) from nested keys, and `measurement.nemb.providers.<name>.enabled` is honoured. Removed because nothing used them: `measurement.nemb.accuracy.*`, `measurement.nemb.timing.*`, `measurement.nemb.coordinator.cross_validation`.
- `nemb_gpu_processes_json` lists the processes using each GPU (NVML) as `{"devices": {...}, "errors": {...}}`.
- Dead native sources (`energy_code_mapper`, `accuracy_validator`, the legacy `include/` tree, the orphan `optimizer` and `instrumentation` CMake lists) are deleted, and `nemb-validation-test` runs under `ctest` in CI.

### Probe basis (CG_CP_SUM v2)

- Probe runtimes aggregate in process. The Java standalone runtime (and NEMB for C, C++, Python and the Java JNI path) emits one `CG_CP_SUM|<json>` record per (pid, OS thread, frame) instead of the old pipe-separated line: `calls`, `child_calls`, inclusive and exclusive wall and thread-CPU ns, `W_E` and `W_T` (`excl_we_j`, `excl_wt_ns`, `incl_we_j`, `incl_wt_ns`), the raw energy deltas `incl_uj_raw` and `excl_uj_raw`, `cpu_unresolved_calls` and `gap_spanned_calls` (schema `cp_sum`, optional fields added). Inclusive values accrue at the outermost activation of a name per thread, so recursion is not double counted.
- `W_E = sum dc*dE/dC` and `W_T = sum dc*dt/dC` over call windows (`dc` thread CPU, `dC` process CPU, ratio at most 1). The JVM's process CPU clock advances in 10 ms ticks (`probe.process_cpu_resolution_ns`), so the Java poller publishes a rate, its slope over `instrumentation.probe.cpu_slope_ms` (500) plus a pull of the integral back into the band the clock allows over `instrumentation.probe.cpu_track_polls` (2) poll periods (so it does not lag a thread start or stop), and a probe reads process CPU as the integral of that rate: each poll interval's energy goes to the call windows inside it by their CPU share, and a call shorter than a tick keeps its share instead of 0. A window whose process CPU did not advance has no ratio, adds nothing and counts in `cpu_unresolved_calls`. Energy at a probe time is the last counter advance extrapolated at the power of the last `instrumentation.probe.slope_updates` advances, for at most one advance period.
- Startup calibration (`instrumentation.calibration`: `enabled`, `pairs`, `blocks`, `resolution_changes`, `marker_namespace`) times empty frames and frames with one empty child through the real probe path and publishes the medians over the blocks (`c_self_wall_ns`, `c_child_wall_ns`, `c_self_cpu_ns`, `c_child_cpu_ns`) in `CG_CP_META.calibration` (Java) or `probe.calibration` of the result block (Python). Calibration frames never appear among the sums.
- `CG_CP_META` is a JSON object shaped like the native sampler block (`gap_threshold_ns`, `gaps_over_threshold`, `gap_hist`, `gap_indices`, provider `lost`/`lost_ns`/`domains`, `registry: null`, `concurrent_sessions: []`) plus `calibration` and `probe` (schema `cp_meta`, new). The Java poller does not register sessions yet, so its registry is null.
- NEMB `measurement.nemb.probe_mode`: `aggregate` (default) folds markers into thread-local sums without a lock, an event list or the checkpoint cap, and the result block gains `probe` (`sums`, `window`, `peak_threads`, `thread_cpu`, `process_cpu`) beside an empty `measurements`; `events` keeps every marker for correlation after the run (legacy and reference mode). `window` is the first and last probe marker as two correlated markers (per-provider `provider_j`), so validity, the total and `energy_by_provider` come from it. Every record carries `provider_uj` (`{provider: {incl, excl, incl_we_j, excl_we_j}}`, summing to the totals; the Java poller has the one provider `intel_rapl`), and `attribution.exclude_probe_providers` with `codegreen_runtime.exclude_providers` (windows) leave providers out of records and windows, as the CLI does for policy-excluded GPU domains. `codegreen measure` and `project` read the aggregate: per-function energy, the total and the coarse fallback work in both modes, and `measure --export-plot` prints a warning and the report states `timeline.available: false`, because a timeline needs `probe_mode: events` (the report's `checkpoint_mode` names the mode).
- `codegreen.analysis.attribution` gains the probe-basis helpers `probe_cost_ns`, `probe_resolution_ns`, `probe_corrected` (`*_corrected` fields, report only), `probe_quality` (`probe_dominated`, `gap_spanned`), `predicted_overhead` and `probe_basis_inputs`; `probe_energy` sums `cpu_unresolved_calls` and `gap_spanned_calls`, and `probe_ineligibility` adds `cpu_unresolved`.

### Breaking changes

- `calls` and `energy_per_call_uj` are `null` (unknown) for a function the probe pass did not instrument, where 0.5.0 always ran probes. A function with no energy on the chosen basis has `null` energy fields and the verdict `unmeasured`, not 0 J.
- `exclusive_pct` and `energy_pct`: each function's shares are of the attributed energy of the run its primary basis measured, not always of the probe run's attributed energy.
- `codegreen measure --precision`, the native `bin/codegreen` binary and its `--analyze` and `--init-sensors` options, and the `validate-accuracy` experiment command are removed. The CLI is the Python entry point.
- Config keys no code read are removed (`paths.*`, `developer.*`, `performance.*`, `security.*` and the others listed under 0.5.0 "Keys not read"). New sections: `attribution`, `calibration`, `call_graph`, `launchers`, `permissions`, `report`, `session`, `validate`.
- The Java runtime's poller interval setting is `codegreen.rapl.poll_ms` / `CODEGREEN_RAPL_POLL_MS` (milliseconds), replacing `codegreen.rapl.poll_us` / `CODEGREEN_RAPL_POLL_US` (microseconds); the old names are not read.
- `meta.schema_version` and block `schema_version` fields: `attribution` carries the constant `"2"`, and `static`, `gpu_attribution` and `project_function` carry it when standalone.

### Migration from 0.5.0

- Read `calls` and `energy_per_call_uj` as `null` when absent; skip `verdict: "unmeasured"` rows. Use `--basis probe --select all` for per-call figures of every function.
- Drop `--precision` and any use of `bin/codegreen`; use `-g coarse|fine` for instrumentation depth.
- Rerun `codegreen calibrate idle` on a quiet host before a campaign, and `codegreen validate` on a new machine.
- Scripts that read the project directory's instrumented files, or `.codegreen_backup`, read the copy (`--workdir`, `meta.copy`).
- Remove the unused config keys above from a user config; they had no effect.
- Replace `-Dcodegreen.rapl.poll_us=N` or `CODEGREEN_RAPL_POLL_US=N` with `-Dcodegreen.rapl.poll_ms=M` or `CODEGREEN_RAPL_POLL_MS=M`, M = N / 1000, or set `measurement.java_poller.interval_ms` and let `codegreen project` export it.

### Experimental

- Docker launcher (`--launcher docker`, `launchers.docker.*`): the sampler runs in the container, energy is read on the host (RAPL is host-wide); the probe pass needs the local launcher.
- GPU kernel attribution (`gpu_kernels` source, `TorchTrace.capture`): kernel busy time splits the GPU domain's dynamic energy; only kernels count as busy time and only the profiling thread's host stacks are recorded.
- The `auto` basis rule: thresholds in `attribution.basis_rule` are defaults to be tuned on your hosts; each function's shares are of the attributed energy of the run its primary basis measured.
- The Java standalone poller does not register NEMB sessions, so its sampler block has `registry: null`.

### Known limitations

- 0.6.0 is validated on Linux. The macOS and Windows wheels build and import, but the launcher (`run`, `project`, `validate`) uses POSIX process groups and `sched_setaffinity`, so on Windows those commands do not run yet and on macOS `--cores` is unavailable; the `monitor` socket needs a Unix uid.
- No macOS wheel for Python 3.11 in 0.6.0 or 0.6.1 (the wheel test hangs on that interpreter); on that platform pip builds from the source distribution.

## v0.5.0

### Measurement validity

Every `measure`, `run` and `project` result now states whether it is a valid measurement. Before 0.5.0 several failure modes produced plausible numbers silently: markers outside the sampled range took the nearest edge reading, a starved or wrapped sampler went unreported, a failed provider read added `-1` J into totals that were then clamped to 0, `--sensors` was ignored, and a GPU was summed into CPU totals. These cases are now detected and reported. See [Exit codes and measurement validity](../user-guide/cli-reference.md#exit-codes-and-measurement-validity).

- New `validity` block: `{status, reasons, detail, warnings}`. `status` is `valid` or `invalid`; `reasons` lists fatal codes, `detail` explains each, `warnings` holds non-fatal facts (`SAMPLER_GAP`, `OVERLAPPING_THREADS`, `AFFINITY_SINGLE_CPU`, `GPU_IN_TOTAL`, `GPU_READ_HELD`, `READINGS_REJECTED`).
- `measure`, `run` and `project` exit 3 on an invalid measurement, with `success: false` and `error: "invalid_measurement: CODE[,CODE]"` in `--json` output. Set `measurement.report.validity.fail_on_invalid` to `false` to keep exit 0 and only report.
- One policy: the rules live in `codegreen_runtime` (stdlib only). The Python runtime embeds the verdict in its result block; the CLI adds process-level reasons and computes the same verdict for NEMB's C, C++ and Java blocks. `Session`, `Monitor`, `run` and `measure-workload` use the same block.
- Gaps are judged by the sampler's `marker_reads` (`measurement.report.validity.gap_policy`): `interpolated` (NEMB) markers make a starved sampler fatal (`SAMPLER_STARVED`); `last_poll` (Java standalone poller) markers make a gap the warning `SAMPLER_GAP` and a failed read fatal (`PROVIDER_READ_FAILED`). Resolutions come from provider facts (`update_interval_ms`) and the sampler interval, not a RAPL constant.
- `--sensors` (on `measure`, `run` and `project`) and `measurement.default_sensors` (default `"all"`) select the NEMB providers through `measurement.sensor_providers` and `CODEGREEN_PROVIDERS`, one group per sensor with alternatives (`intel_rapl|amd_rapl`). A requested sensor that cannot initialize is `NEMB_INIT_FAILED`. A total mixing GPU and CPU providers carries the warning `GPU_IN_TOTAL`.
- `CODEGREEN_PROVIDERS` (comma-separated items, each a registry name or `a|b` alternatives) restricts NEMB to those providers and fails loud on an unknown one or an item with no working provider. Without it every provider that initializes is used, one per counter group (`intel_rapl` and `amd_rapl` read the same package counter).
- Config: the CLI, the runtime and the native library read one file (`CODEGREEN_CONFIG`, else `~/.codegreen/config.json`, else the bundled one); a file that does not parse raises. `measurement.nemb.providers` is keyed by registry name.

### NEMB sampler and result block (ABI 4)

- The reading buffer is seeded synchronously before the sampler thread starts, and a final synchronous reading is taken at report time, so every marker is bracketed by real readings. A marker outside the sampled range is flagged (`clamp`) instead of silently taking the edge value.
- Each checkpoint carries `ri` (index of the upper bracketing reading), `clamp` (`none`, `before_first`, `after_last`) and `provider_j` (interpolated cumulative joules per provider, summing to `joules`).
- The result block and `nemb_get_checkpoints_json` share one schema and add a `sampler` object (interval, buffer capacity, readings, wrap, rejected readings, dropped checkpoints, gap statistics, CPU affinity, providers, config path). `nemb_get_checkpoints_json` now returns the `measurements` key, not `checkpoints`.
- `sampler.median_gap_ns` and `max_gap_ns` are computed over the readings that bracket the root window (first to last marker), so setup before the window or a pause after it no longer counts as sampler starvation; without markers they cover the whole sampler life.
- A reading with a failed provider is rejected and counted (`rejected_readings`) instead of being buffered with that provider missing; negative provider energy is never summed.
- `measurement.report.max_checkpoints` (default 2000000) caps stored markers; drops are counted and reported as `CHECKPOINT_CAP`.
- The result block is written to a copy of stdout taken at initialization, so it survives a workload that closes stdout. A NEMB initialization failure is printed once on stderr (`NEMB init failed: ...`).
- NVIDIA: a transient power-read miss keeps the GPU's cumulative energy instead of dropping it from the total; a GPU lost mid-run invalidates the readings.
- NVIDIA: `run` and `Session` boundaries read the cumulative total-energy counter (`boundary_source: counter`) when every GPU has one; the sampler and markers keep the power integral, so the two series never mix. A counter read discards the energy accumulated since the counter's last update, so boundaries read it at most once per update period (measured at initialization, reported as `update_interval_ms`) and answer from the previous read otherwise (`boundary_held`, longest span `boundary_held_max_ns`; separate from `held`, the failed power reads). Such holds stay within one update period, the counter's own resolution, so they are counted and warned (`BOUNDARY_READ_HELD`) only when a span exceeds the update interval. Another process reading the counter or instant power (`nvidia-smi power.draw.instant`, DCGM) makes the counter lose energy (about 90 % at a 10 ms poll); `providers[].counter_check` reports counter and power-integral energy over the same span, and `COUNTER_INTEGRAL_DIVERGED` (`measurement.report.validity.counter_check`) flags a disagreement beyond tolerance. `run` keeps the sampler slow unless a provider's `boundary_source` is `integrated_power` (warning `RUN_POWER_INTEGRATED`).
- `sampler.providers` are objects (`name`, `hardware_type`, `energy_source`, `boundary_source`, `update_interval_ms`, `counter_group`, `rejected`, `held`, `boundary_held`, `boundary_held_max_ns`, `readings`, `last_ns`, `max_stall_ns`, `counter_check`); the sampler adds `marker_reads`, `interval_ms_min`/`interval_ms_max`, `affinity_cpus` (process mask at start), `sampler_affinity_cpus` and `failed_reads`.
- NVIDIA: a `Session` task boundary read while another task is open no longer reads the energy counter, which discarded about half an update period of the open task's energy per read (an outer task with inner tasks every 150 ms read 16 W instead of 23 W). It answers from the last counter read plus the power integral since (`shared_boundary` on the task, warning `TASK_POWER_INTEGRATED`). `Session` reports now carry `sampler` and the provider checks of `run`, and warn `TASK_BELOW_RESOLUTION` for tasks shorter than `min_run_updates` resolutions.
- A provider that stops reporting mid-run (no successful read, or cumulative energy unchanged or unread for more than `measurement.report.validity.provider_stall_resolutions` resolutions) is `PROVIDER_STALLED`, from its own `readings`, `last_ns` and `max_stall_ns`; it is counted, never filled.
- Java standalone runtime: each JVM writes one `CG_CP_META|<sampler json>` record (`marker_reads: "last_poll"`); the CLI merges the JVMs of a run. Its RAPL settings come from `java.json` `project_config.runtime_injection.env`.
- The CLI checks NEMB availability with `nemb_probe()` (no background sampler in the CLI process while a measured child runs).
- `nemb_provider_status_json` reports, per provider of a selection, `initialized`, `unavailable` (with the provider's own message, e.g. `amd_rapl: /dev/cpu/0/msr: Permission denied`), `counter_already_read` (naming the provider that reads its counter group) or `not_tried`; an item with no working provider fails after every item was tried. `init` enables exactly the providers NEMB initializes (it enabled `amd_rapl` whenever `/sys/class/hwmon` existed), `doctor` lists the outcome for the configured selection and `capabilities energy` reports each provider.

### `codegreen measure`

- Per-function energy replays every call on per-thread stacks. Each entry reports `inclusive_j`, `exclusive_j`, `energy_j` (= inclusive), `wall_time_s`, `calls` and `quality` (`measured`, `aggregate_only` or `below_resolution`, shared with `project`). Previously only the last call's enter/exit was used while every call was counted.
- `summary` adds `energy_by_provider`, `providers`, `sensors_requested`, `exclusive_sum_j`, `exclusive_sum_ratio` and `overlapping_threads`. Top-level `sampler` and `validity` are added.
- Negative energy deltas are no longer clamped to 0 (`NEGATIVE_ENERGY`). `wall_time_s` is always nanoseconds / 1e9 (the unit was guessed from magnitude before).
- The child's exit code and a timeout are reported (`INCOMPLETE_CRASH`, `INCOMPLETE_TIMEOUT`); a malformed result block raises instead of being ignored. A compile error is `COMPILE_FAILED` with the compiler output.
- C/C++ compilers come from `measurement.toolchain` (`CC`/`CXX` override), resolved in `prefer_dirs` before `PATH`.
- `--output`/`-o` writes the `--json` document (with `success: false` and `error: "invalid_measurement: ..."` on an invalid run); the former `{timestamp, analysis, measurement}` file reported `measurement.success: true` for invalid runs and had no per-function energy.
- Text output prints Energy, Time, Power, a per-function table, the validity status, fatal reasons with detail and warnings.
- `codegreen --version` reads `pyproject.toml` in a source or editable tree, so stale installed metadata no longer reports an older version.
- Coarse granularity is config-driven: `instrumentation_config.entry_points` names the entry functions and `ast_config.insertion_rules.<type>.boundary` (`enter`/`exit`) marks frame points, so C's `main` closes on every return.

### `codegreen run`

- New `validity` block with `RUN_BELOW_RESOLUTION` (mean run shorter than `min_run_updates` resolutions), `ZERO_ENERGY_RUNS`, `NEGATIVE_ENERGY_RUNS` and `PROVIDER_READ_FAILED`; `checks` records `affinity_cpus` and `resolution_ms`. Each run keeps its signed reading (`runs.energies_j`, `null` for a failed read) and a status (`runs.status`); only `ok` runs enter the statistics.
- `run --json` statistics cover every ok run unfiltered (`energy_j`, `duration_s`, `domains`, `domains_power_w`; power is the mean of per-run E/t). `measurement.report.outlier_method` defaults to `none`; with `iqr_<k>` a separate `filtered` block carries the filtered summary. `energy_j.raw`, `energy_j.outlier_method`, `duration_s.outliers_removed` and `duration_s.paired_with` are removed.
- New `--sensors` option.
- Text output prints the validity status, fatal reasons with their detail and warnings, as `measure` and `project` do.
- `--include-warmup` is removed. Warmup runs were measured but never entered the statistics while the output claimed `runs.warmup_included_in_stats: true`; a warmup counted in the statistics is a measured run (`--warmup 0` with a larger `--repeat`). `runs.warmup_runs` is the number of unmeasured warmup runs; `meta.include_warmup` is gone.
- During run sessions the NEMB background sampler is slowed to `measurement.run_path.sampler_interval_ms` (default 1000), because run energy is read synchronously at each boundary; it is kept at the coordinator interval when a selected provider integrates power (`energy_source`). The value is in `meta.run_sampler_interval_ms` (`null` when not changed).

### `codegreen project`

- Each run carries `sampler`, `validity` and `resolution_ns`; the top-level `validity` merges every run, and an invalid result exits 3.
- Each function has `quality`: `measured`, `aggregate_only` (summed time at least `aggregate_min_factor` resolutions) or `below_resolution`.
- New `--sensors` option (no short form: `-s` is `--source-glob`).
- `energy_pct` (`Incl%`) is the function's inclusive energy as a share of the attributed energy, like `exclusive_pct`: the root reads 100 % and a leaf its exclusive share. It was divided by the sum of all inclusive energies, which counts nested calls once per enclosing frame (a leaf holding 60 % read 30 %); the `wrapper` verdict's `inclusive_pct_min` now sees the undiluted share. A recursive function's inclusive energy counts every nested frame and can exceed 100 %.
- Java standalone runs build `sampler` from the JVMs' `CG_CP_META` records; a poller gap (GC safepoint) is the warning `SAMPLER_GAP` and widens the resolution to the largest gap, a failed poller read is `PROVIDER_READ_FAILED`.

### Python API

- `Session.stop()` emits every validity reason and warning (including `GPU_IN_TOTAL`) as a `RuntimeWarning`.
- `Session`: a task whose energy read failed (`provider_read_failed`) or came out negative is flagged (`TaskResult.valid`, `invalid_reason`), excluded from `totals` (`totals.invalid_tasks`) and named in the report's `validity`; `meta.measurement_quality` reports it. It was a silent 0 J before.
- `Monitor`: a failed sample read is written as `{"type": "sample", "t": ..., "valid": false}`, skipped by annotations, the in-memory deque and exporters, and counted (`invalid_samples`); valid samples carry `valid: true`. The summary adds `validity`. A failed read used to be 0 J, which produced a negative delta followed by a spike of the whole cumulative counter.
- Injected runtime files are removed before their directories.

### Upgrading from 0.4.x

- **Exit code 3.** `measure`, `run` and `project` exit 3 on an invalid measurement (`measurement.report.validity.fail_on_invalid`, default `true`). Scripts that treat any non-zero exit as a crash should read `validity.reasons`, or set `fail_on_invalid` to `false` to only report.
- **Sensor selection.** `measurement.default_sensors` (`"all"`) keeps 0.4.x totals: every provider that initializes, GPUs included, now labelled by the warning `GPU_IN_TOTAL`. Set it to `["rapl"]` (or pass `--sensors rapl`) for CPU-only energy. Rename provider blocks in a user `config.json` to registry names (`nvidia_nvml` -> `nvidia_gpu`, `amd_rocm` -> `amd_gpu`); stale keys are ignored.
- **Per-function `energy_j` is inclusive** energy summed over every call, so functions called more than once report larger values than 0.4.x (which used the last call). Use `exclusive_j` for a partition of the run.
- **ABI 4.** The result block's markers are under `measurements` (was `checkpoints` from `nemb_get_checkpoints_json`) and carry `ri`, `clamp` and `provider_j`; `sampler` is required. The Python runtime refuses checkpoint readback from an older `libcodegreen-nemb` (`STALE_LIBRARY`); rebuild the native library with the package.
- **`TaskResult.valid`** (and `invalid_reason`): a task whose read failed is no longer 0 J; filter on `valid` and read `totals.invalid_tasks`.
- **`Monitor` samples carry `valid`**; a failed read is a `valid: false` record with no energy fields. Exporters only receive valid samples.
- **`codegreen run --json` statistics** cover every ok run unfiltered. Filtering is opt-in with `measurement.report.outlier_method` (`iqr_<k>`) and appears in a separate `filtered` block. `energy_j.raw`, `energy_j.outlier_method`, `duration_s.outliers_removed` and `duration_s.paired_with` are removed, and `run --include-warmup` is removed.
- **Config errors are fatal.** An unparsable config file raises instead of silently falling back to defaults.

### Changed behaviour and compatibility

- **Pinning the measured process to one CPU** carries the warning `AFFINITY_SINGLE_CPU`; the sampler thread then competes with the workload, which shows up as the fatal `SAMPLER_STARVED`. Pin to at least `min_affinity_cpus` (default 2) CPUs.
- **Short windows are invalid.** A root window spanning fewer than `min_window_samples` sampler readings is `TOTAL_BELOW_RESOLUTION`; a `run` shorter than `min_run_updates` resolutions is `RUN_BELOW_RESOLUTION`.
- **RAPL zones:** the zone rule (a psys zone alone when present, else every top-level zone plus its dram sub-zones, never core) is one config entry, `measurement.nemb.providers.intel_rapl.superset_zone` / `disjoint_subzone`, read by NEMB and the Java poller. Zones that share a name keep their own domain (`dram`, `dram-1`), so domain keys on multi-socket hosts change.
- **`codegreen init`** writes registry-named provider flags and the detected sensors as `default_sensors`, and no longer shrinks `measurement_buffer_size` to 500 on shared servers and hosts with less than 4 GB of memory (a 5 s window at the default 10 ms interval).

### Known limitations

- A provider that fails while others read still rejects the whole reading (counted in `rejected_readings`); a provider that stops reporting is the fatal `PROVIDER_STALLED`.
- Concurrent threads inside instrumented frames are each charged the whole package energy (`OVERLAPPING_THREADS`), so exclusive energies can sum above the total.

## v0.4.9

### Per-function attribution: frames close on every exit path

- Work inside `return <expr>` and in functions without a trailing return is now attributed to the function. Each language closes the frame after the value exists, through `instrumentation_config.exit_strategy`:
    - Python, Java, JavaScript: `try`/`finally` wraps the body (one atomic edit), so early returns, exceptions and fall-through all close the frame.
    - C++: an RAII `CodeGreen::Frame` guard whose destructor emits the exit.
    - C: each `return v;` is rewritten to `{ T tmp = v; exit; return tmp; }` using the declared return type, which also works on unbraced bodies.
- Function names are qualified in all languages (`Class.method`, `Outer.Inner.method`, namespaces), for enter and exit probes alike. Python methods without a trailing return and Java void methods and constructors previously exited under an unqualified name.
- Java and JavaScript lambdas and arrow functions no longer emit the enclosing method's exit.
- Refused constructs are reported, not instrumented: async functions, generators and coroutines (frames would interleave), C++ `constexpr`/`consteval` functions, and C functions with an unspellable return type (inline struct/enum, function pointer) or that call a same-file macro containing `return`. They appear in `skipped_functions` (`AnalysisResult.metadata` and `codegreen project --json`).
- New `BraceNormaliser` pre-pass gives every unbraced `if`/`else`/loop body in brace languages a block (configured per language by `non_braced_body_parents`), so every probe site sits inside a braced scope. The normalised source is what gets instrumented.
- One-line function bodies (`def f(n): return f(n - 1) if n > 0 else 0`, `a; b` suites, `int f() { return 1; }`, JavaScript and C++ one-line methods) are framed like any other function: the normalisation pre-pass moves the body's statements, and a brace body's closing brace, onto their own lines before analysis (whitespace, `;` separators and line breaks only). `instrument_code` derives the normalised source itself when `pre_normalised_source` is omitted. A function that still cannot hold a frame is listed in `skipped_functions` instead of being dropped, and so are named JavaScript arrow functions, function expressions and generator declarations, which no query instruments.
- Fixed probes misplaced in non-ASCII sources (byte offsets were used as string indexes), JavaScript enter probes placed before the signature, the runtime import placed above `from __future__` imports (left the whole file uninstrumented), and orphan exits for single-line Java and C methods.
- Call graph (`codegreen.analysis.cfg.callgraph`) now supports Python in addition to Java, with typed edges and confidence scores. A mixed-language file set is refused.

### `codegreen project`

- `--source-glob` is repeatable (multi-package projects). The `**/` prefix was stripped as a character set, so `**/*.java` became `.java` and only worked through a silent instrument-everything fallback; it now uses `removeprefix`. Absolute patterns inside the project are taken relative to it.
- `--sync-device cuda` (Python): drains the device before every probe timestamp so a frame owns the GPU work it launched. Kernel launches are asynchronous, so without it GPU energy lands outside every function. Costs one device drain per probe (no CPU/GPU overlap), fails if no synchronisation ran, and is off by default.
- `--min-attribution-pct` (default 25.0): floor for `attribution_pct`. Below it the output carries `attribution_warning` (`code: LOW_ATTRIBUTION`, `attribution_pct`, `floor_pct`, `sync_device`, `message`).
- New output fields: `attribution_pct`, `attribution_warning`, `sync_device`, `skipped_functions`; per-run `checkpoints_run<N>.sum` aggregates are saved next to the checkpoint files under `--output`.
- Instrumented sources are backed up to `.codegreen_backup/` and restored at the start of the next run if an earlier run was interrupted. SIGTERM and SIGHUP restore the originals before exiting.
- Java runtime: one daemon poller thread publishes the RAPL counter (`codegreen.rapl.poll_us`, default 1000) instead of a sysfs read on every enter/exit (about 80 ns per instrumented call pair). Per-JVM aggregates go to a per-run file instead of `System.err`, which JMH forks can close before the shutdown hook runs.
- Python and C/C++ projects now measure energy through the NEMB backend (previously 0 J and no checkpoints on every NEMB-backed language; only Java worked).

### `codegreen run`

- `--validate/--no-validate` and `--validate-timeout` (default 300 s) control the unmeasured validation run. `--timeout` sets a per-run limit.
- `--stdin <file>` binds a file as the subprocess stdin on every repeat (cat, hash, ETL workloads) while keeping N-run statistics and `--budget` gating.

### `codegreen measure`

- New `instrumentation_audit` block in `--json` output (`prospects_detected`, `fine_runtime_checkpoints`, `fallback_to_coarse`, optional `warning`).
- A fine-granularity run that captures fewer than two checkpoints (work at module level or in child processes) is re-measured at coarse granularity so the report carries whole-program energy instead of 0 J. A crashed run is not re-run and reports its error.
- Failed or checkpoint-less runs set `error` in the JSON, naming the traceback or error line.

### Continuous monitor and telemetry export

- New `codegreen.Monitor` Python class and `codegreen monitor` CLI sample host energy without launching a workload. JSONL output, file rotation (`--rotate-mb`), in-memory cap (`--max-in-memory`), distinct-label cap (`--max-labels`, overflow collapses into `__other__`), SIGHUP hot-reload of `monitor.*` config. Sampling intervals below 50 ms raise `ValueError` (RAPL noise floor). In run-forever mode (no `--duration`), intervals below 100 ms emit a `RuntimeWarning` about sampling overhead.
- Per-PID attribution via `--pid` with `cgroup_v2` (preferred), `cgroup_v1` and `cpu_percent` (last resort) backends. `--attribution-mode` selects one, `auto` picks the most accurate available. `attribution_backend` appears on every sample header and the summary record.
- Per-request attribution: `codegreen.annotate_request` context manager and `codegreen monitor --listen-on-socket /path/to.sock`. Each label becomes a `per_label` bucket in the summary (count, total_joules, p50_ms, p95_ms). Events are dropped when the socket is unreachable so middleware never blocks a request.
- OTLP and Prometheus exporters: `--exporter otlp|prometheus` (repeatable), `--otlp-endpoint`, `--prometheus-port`, `--prometheus-listen-addr`. Install with `pip install codegreen[otlp]` or `codegreen[prometheus]`; a missing dependency fails at start. Prometheus binds to loopback by default (non-loopback emits a warning) and supports an optional bearer token. Label cardinality for both is bounded by `monitor.annotation.max_labels`. See [Continuous Monitoring](../user-guide/continuous-monitoring.md).

### `codegreen timeline`

- New command that places power (NEMB time series), CPU stacks, GC and allocation (JFR), and GPU kernels (`torch.profiler` Chrome trace) on one monotonic-clock axis. It writes a Perfetto/Chrome trace (`--out`, open at ui.perfetto.dev) and prints a phase and bottleneck summary (`--rel-change`, `--confirm`, `--gap-min-us`, `--launch-bound-frac`). At least one of `--nemb`, `--jfr`, `--torch` is required.
- New `codegreen.analysis.sampling` library module (no CLI flag yet): async-profiler stack sampling for Java (JMH jars load the agent through `-jvmArgsAppend`) and per-method energy from sampled stacks, as a low-overhead second hotspot signal. Python stack sampling is not included.

### Examples directory and test harness

- `examples/` ships 14 numbered end-to-end scripts, `01_quickstart_measure` through `14_monitor_prometheus_scrape`. Each prints `OK: <feature>; <metric>=<value>` on success or `SKIP: <reason>` on missing dependencies. Harness: `pytest tests/test_examples.py -q`.
- The docs site mirrors the layout under `/examples/`, with a use-case landing page, per-example pages, a Continuous Monitoring guide and a Project Profiling guide.

### Changed behaviour and compatibility

- **`attribution_pct` is now exclusive.** It was inclusive energy over total run energy, which double-counts nested calls and could exceed 100%. `attributed_energy_j` equals `exclusive_energy_j`. Compare old and new runs only on `exclusive_energy_j`.
- **Qualified function names appear in all output** (`Class.method` instead of `method`), in `project --json` hotspots, `measure --json` checkpoints and the runtime reports. Scripts that match on bare names must be updated.
- **`codegreen project` exits 1** when no checkpoint records are captured (it used to report success with 0 J) and when an explicit `--source-glob` matches no files (it used to widen to every source file).
- **`codegreen run` no longer limits a run to about 300 s.** The per-run default is unlimited; pass `--timeout` for a limit. The project run lost its hardcoded 3600 s limit as well. The unmeasured validation run still happens by default (`--no-validate` skips it).
- **Failures that used to be skipped now raise**: a failing tree-sitter query, instrumentation-point creation errors and AST-based instrumentation errors raise `RuntimeError` instead of logging a fallback and continuing, and a missing tree-sitter raises instead of falling back to legacy line-based instrumentation.
- **`measure --json` has new fields** (`instrumentation_audit`, `error`), and a fine-granularity run with too few checkpoints may be re-run at coarse granularity, so `granularity` in the output can differ from the one requested.
- **`measure -o` output** now includes `normalised_source` and `brace_normaliser_applied` in the saved metadata. Instrumented files that contained one-line function bodies have those bodies expanded over several lines, so line numbers after them shift.
- **`install_info.json`** is written to `$XDG_CONFIG_HOME/codegreen/` (default `~/.config/codegreen/`) on first run, to cache the detected clock source.
- `measure-workload` reports an error when the backend returns no energy instead of printing stderr.
- **Annotation socket.** `annotate_request` no longer defaults to `/tmp/codegreen.sock`. Pass a path, or start the monitor with `--listen-on-socket default`, which uses `$XDG_RUNTIME_DIR/codegreen.sock` (else `/tmp/codegreen-<uid>/codegreen.sock`, created 0700). The listener now refuses to remove a path that is not a socket owned by the current user.
- **Java runtime fails loudly without RAPL.** The standalone Java runtime raises at startup when no package RAPL domain is readable (it used to report 0 J per function), sums every package domain, and handles counter wraparound.
- **Timeseries clock label** is `clock_monotonic`, matching the clock NEMB stamps with (0.4.8 reported `clock_monotonic_raw`); cached `install_info.json` files are regenerated.
- **Packaging.** The sdist now contains the native NEMB sources and language runtimes, so source installs build the measurement backend; wheels built from the sdist are correctly platform-tagged. `tree-sitter-java` is now a declared dependency, and `cmake` is a build requirement so isolated source builds compile NEMB. `codegreen project` now fails up front with a clear message when the native library is missing, instead of reporting no checkpoint records after the run (after restoring any sources an interrupted run left instrumented).

### Known limitations

- `--sync-device` supports torch/CUDA on a single device. Other accelerators and multi-device runs are not synchronised.
- C `longjmp` and `exit` skip the frame exit, so the frame stays open. Macros from headers that contain `return` are invisible to the C return rewrite.
- C and C++ functions returning pointers or references are not matched by the definitions query and are not instrumented.
- Project-mode hotspot percentages that feed the verdict thresholds (`Excl%`/`Incl%` and `_classify_hotspot_verdict`) still use the inclusive sum as denominator, which double-counts nested calls. Changing it needs threshold recalibration against the benchmark harness (todo A10). `attribution_pct` itself is exclusive.
- Without `CODEGREEN_INSTALL_DIR`, NEMB falls back to a 1 ms, 2000-sample ring buffer (a 2 s window). Checkpoints older than the window clamp to the first reading, so long runs lose per-function energy until the buffer is sized from the run length (todo A14).
- NEMB total system energy includes idle GPU draw; CPU-code attribution spreads it by time (todo A11).

## v0.4.8

### Local-timezone display companions (additive — UTC contract unchanged)

Adds three meta fields so users can read timestamps in their host's local timezone without losing the cross-machine UTC contract:

- `meta.started_at_local` — same instant as `started_at`, rendered in the host's local timezone with explicit offset (e.g. `2026-05-10T11:16:56.209074-07:00`).
- `meta.ended_at_local` — same instant as `ended_at`, local TZ.
- `meta.host_timezone` — local TZ label at measurement time (e.g. `PDT`, `ADT`, `+05:30` for non-DST regions).

Canonical `started_at` / `ended_at` are still UTC `+00:00`; the contract field `meta.iso_timestamp_format = "rfc3339_utc"` is unchanged. Both pairs are captured at the same wall-clock instant; UTC ↔ local round-trip is verified to ≤ 1 ms in the test battery.

Why both: UTC stays the wire format for joins/sorts (avoids DST ambiguity, server-migration breakage, mixed-TZ aggregation bugs); local is purely for display when reviewing a single run on your own host. Pick what fits the use case.

Test coverage: 52 audit-battery checks (45 v0.4.7 + 7 new local-field checks, all green on AMD EPYC). The 45 v0.4.7 checks still pass unchanged — proves the canonical fields are not perturbed by the new ones.

## v0.4.7

### JSON-schema + correctness overhaul (32 fixes from 5-track audit)

**Breaking field renames** (CLI JSON only — Session API was already on the short forms):
- `energy_joules.{...}` → `energy_j.{...}`
- `time_seconds.{...}` → `duration_s.{...}`
- `domains_power_watts.{...}` → `domains_power_w.{...}`
- `runs: int` → `runs: {attempted, energy_valid, iqr_outliers_removed, zero_energy_dropped, warmup_runs, measurement_runs, ...}` (structured record)
- `backend: "NEMB (...)"` → `backend: {name, driver, domains_seen}` (structured record)
- `cv_percent` (across runs) → `cv_percent_across_runs`; `worst_power_cv_percent` (within-task) → `worst_within_task_power_cv_percent`
- Session: `session_name`/`abi_version`/`providers` at root → moved into `meta` (`meta.session_name`, `meta.nemb_abi_version`); `providers: []` placeholder removed.

**`meta` block expanded** with reproducibility metadata: `schema_version`, `cpu_model`, `kernel`, `cwd`, `argv`, `codegreen_env`, `measurement_quality`, `domain_support`, `outlier_method`, `iso_timestamp_format`, `domain_topology`, `timeseries.{enabled,schema_version,sample_keys,t_ns_clock,inclusive_of_children}`. Failure-path JSONs now also include `meta` for log correlation.

**`totals` block split into time-window-aware fields**: `wall_duration_s` (s.start → s.stop, monotonic), `task_duration_s` (sum of depth-0 instrumented work — matches `energy_j`'s window), `gap_duration_s = wall − union(task intervals)` (uninstrumented work between/around tasks), `concurrent_overlap_s` (positive when tasks ran in parallel threads). `duration_s` retained as alias for `task_duration_s`.

**Math correctness fixes**:
- CLI `power_w` now computed as `mean(per-run e/t)` with full CI95, not the broken `e_mean/t_mean` over disjoint sample sets. Energy and time arrays are pair-filtered by run index; zero-energy runs drop both members. Surfaces `runs.zero_energy_dropped` so users see the funnel.
- Session totals aggregate per-domain power as `Σenergy / Σduration_over_tasks_where_domain_was_reported` so a domain present on only some tasks is not diluted.
- Empty session emits `meta.measurement_quality = "no_tasks"`; TimeOnly backend emits `"no_backend"`; energy=0 emits `"energy_zero"`. No silent zero-J reports.

**Time/clock robustness**:
- `wall_duration_s` and `duration_total_s` now use `time.monotonic()` end-to-end (NTP-immune).
- `_dur` fallback in `_close_by_sid` uses monotonic delta (was wall-clock).
- `TaskResult.started_at_mono_ns` / `ended_at_mono_ns` persisted so consumers can align task windows with `timeseries[].t_ns` exactly.
- Naive `datetime.now()` calls migrated to `datetime.now(timezone.utc)`; ISO format documented in `meta.iso_timestamp_format = "rfc3339_utc"`.

**Timeseries-mode fixes** (`record_time_series=True`):
- Per-task timeseries slices are sorted by `t_ns` and de-duplicated before assignment.
- `_compute_task_noise` distinguishes "timeseries disabled" (returns `None`) from "timeseries enabled but task too short" (returns `drop_ratio=1.0`); uses sample stdev (not population); computes `samples_expected` from observed median interval when n ≥ 3.
- Buffer-saturation warning reworded to make clear that `buffer_samples` cannot be resized mid-run.
- `meta.timeseries.inclusive_of_children = true` documents that nested-task timeseries DO contain their children's samples (consumers summing across all tasks would double-count).

**Reliability**:
- `_write_json` is now atomic (temp + `os.replace`) — concurrent / crash-safe.
- `_build_report` is wrapped in try/except; an exception in the noise calculation no longer prevents the report from being emitted (`meta.error` carries the failure reason).
- SIGTERM/SIGINT handlers installed alongside `atexit` so graceful termination still flushes the report; SIGKILL remains unrecoverable by definition.
- `_auto_finalize` closes open tasks in LIFO order (deepest first) and re-derives `parent` linkage from the remaining open set — eliminates `depth=N, parent=null` inconsistency on forgot-to-stop.

**Open/Closed compliance**: All meta-block construction goes through a single shared `build_meta_block()` (used by both Session API and CLI). Every magic-number threshold (CV%, drop%, run-id length, quality cutoffs) lives in `config.json` under `measurement.report` — open for extension via config edits, closed for modification via callers. Domain-naming patterns are in a `_DOMAIN_PATTERNS` table; new hardware families add a tuple, not an `if`. Hardware-specific resolvers (CPU model, domain topology) sit in a thin adapter layer separate from the core builder.

**Test coverage**: 42 Session-API checks + 26 CLI checks + 39 logical-correctness assertions on real workloads (GPT-2 inference, multi-task pipelines, concurrent threads, nested tasks, empty sessions). All green on AMD EPYC 9554P.

## v0.4.6

### Fix: DRAM excluded from total energy on Skylake-SP+ Xeons
- On Linux 5.x+ kernels, DRAM is exposed as a sub-zone of the package zone (`intel-rapl:0/intel-rapl:0:0/name=dram`). The RAPL provider previously treated all sub-zones as nested-in-package and excluded them from `total_energy` — but per Intel SDM Vol 4 §14.9, MSR_PKG_ENERGY_STATUS (0x611) and MSR_DRAM_ENERGY_STATUS (0x619) are physically disjoint counters.
- Result was a 10–15 % undercount of `energy_j` on memory-bound workloads on Skylake-SP+ Xeons (verified on Intel Xeon Gold: `perf stat` reported pkg=1118 J + ram=146 J, codegreen reported energy_j=1121 J = pkg+gpu only).
- Fix: promote any sub-zone whose name starts with `dram` to top-level domain. Idempotent across all platforms — AMD EPYC (no dram exposed), Sandy/Ivy/Haswell-EP (dram already zone-level), and PSYS-present chips are all unchanged.
- Other sub-zones (`core`/`pp0`, `uncore`/`pp1`) remain excluded — they ARE genuine subsets of package energy.

## v0.4.5

### Per-task domains_power_w in Session JSON
- `TaskResult` now carries `domains_power_w: Dict[str, float]` (W per domain = `domains[d] / duration_s`), parallel to the existing per-task `domains` energy split. Same time-base as `avg_power_w`.
- `totals.domains` and `totals.domains_power_w` aggregate across depth-0 tasks.
- CSV writer adds `domains_power_w_json` column.
- Dataclass docstring + API docs explain the RAPL nesting semantics (`sum(domains) ≠ energy_j` by design).

## v0.4.4

### Per-domain power split in `codegreen run --json`
- New `domains_power_watts: Dict[str, float]` field in CLI JSON output, parallel to the existing `domains` (joules-per-domain). Computed as `joules / mean wall time`.

## v0.4.3

### Sample interval default + totals
- Fixed `sample_interval_ms` default not propagating into recorded sessions.
- `totals.sample_interval_ms` now surfaces the effective rate that produced the time-series.

## v0.4.2

### Self-describing time-series schema
- Each timeseries sample now uses unit-suffixed keys: `t_ns` (ns), `energy_j` (J cumulative system total), `power_w` (W system total), `domain_j` (per-domain cumulative joules), `domain_w` (per-domain average watts since previous sample). Replaces the older `t/j/w/d` shorthand which was ambiguous about units and granularity.
- New `domain_w` field exposes per-domain instantaneous power directly. Previously users had to derive GPU/CPU power manually from successive `d[t]` joule deltas; now `s["domain_w"]["gpu0"]` is reported per sample. Domains whose provider does not expose per-domain wattage (Darwin IOReport, Windows EMI, AMD RAPL) are absent rather than zero, so callers can distinguish "0 W" from "not measured".
- Verified across 1 ms / 5 ms / 20 ms sampling intervals: `∫ domain_w · dt` recovers `domain_j` to within 0.05 % for CPU package and GPU domains; computation is independent of polling rate (each domain's watts is itself an interval-average from the underlying counter).
- `Session.export_plot()`, the plot.py renderer, and noise computation updated; `t_ns` confirmed to be `CLOCK_MONOTONIC` nanoseconds on Linux, `mach_continuous_time` on macOS, `QueryPerformanceCounter` on Windows -- all explicitly converted to nanoseconds.

## v0.4.1

### Noise / quality reporting in `Session` JSON
- Each task carries a `noise` dict when `record_time_series=True`: `samples_captured`, `samples_expected`, `drop_ratio`, `power_mean_w`, `power_std_w`, `power_cv_percent`, `sample_interval_ms`, `quality` (`excellent` <2 %, `good` <5 %, `moderate` <10 %, `high-noise` >=10 %).
- `totals.worst_power_cv_percent` and `totals.noise_warnings` roll up across tasks.
- `RuntimeWarning` emitted at `stop()` for any task with CV >=10 % or sample drop >=20 %, so unreliable readings are never silent.
- Computation runs once at finalize on already-captured samples; bias-checked at -0.05 % vs `record_time_series=False` on identical workloads (3 fresh subprocesses each, GPT-2 generation).
- CSV export gains `power_cv_percent`, `samples_captured`, `samples_expected`, `drop_ratio`, `quality` columns.

### Documentation
- API reference now documents `record_time_series=True` overhead: mean unchanged (<=0.3 %), run-to-run spread slightly widens because the drain thread competes briefly with the workload for CPU.

## v0.4.0

### Manual span-based measurement (`codegreen.Session`)
- New `codegreen.Session` class -- import directly, bracket code regions as named tasks; reads RAPL/NVML hardware counters in-process.
- Three forms: context manager (`with s.task(...)`), explicit `start_task("X")` / `stop_task("X")`, decorator (`@codegreen.task("name")`).
- Per-task energy + per-RAPL/NVML domain breakdown (`package-0`, `core`, `gpu0`, etc.) computed atomically in NEMB ABI v2.
- Nested tasks supported; per-thread task stacks for concurrent use.
- Single-Session-per-process guard; cross-process pidfile detection (RAPL is system-wide).
- Atexit cleanup -- file written and drain thread joined even if user forgets `.stop()`.
- JSON output by default (`codegreen_<pid>.json`); CSV opt-in via `.csv` extension or `output_format="csv"`.

### Time-series sampling + plotting (ABI v3)
- New C ABI: `nemb_get_time_series_json(buf, size, since_ts_ns)` returns sampled (timestamp, energy, power, per-domain) tuples since a timestamp.
- New C ABI: `nemb_set_buffer_size(n)`, `nemb_set_measurement_interval_ms(ms)` -- runtime mutators on existing coordinator state (no parallel config).
- `Session(record_time_series=True)` captures samples per-task (CLOCK_MONOTONIC ns timestamps) using an adaptive Python drain thread (50 ms floor / 2 s ceiling, auto-tunes from observed buffer saturation).
- Verified: 30-second task with defaults only -- 28,460 samples, full span, zero gaps >50 ms.
- `Session.export_plot(path)` renders power-vs-time charts; format chosen from extension (`.html` Plotly / `.png` `.svg` `.pdf` matplotlib).
- Trapezoidal integration of `w(t)` recovers task `energy_j` to within ~0.2% (verified on a 5 s task with ~4,800 samples).

### Multi-language distribution
- Java runtime JAR (`codegreen-runtime.jar`) auto-built via `javac`/`jar` in `setup.py` and bundled into the wheel under `codegreen/lib/runtime/java/`.
- C/C++ runtime headers (`codegreen_runtime.h`, `runtime.hpp`) bundled under `codegreen/lib/runtime/{c,cpp}/`.
- CI: manylinux + macOS images install JDK 17 so the JAR ships with every published wheel.

### Backward compatibility
- `nemb_stop_session(id, e, p)` retained as a thin shim over `nemb_stop_session_v2`.
- Auto-instrumenter checkpoints + manual Session output emit into the same JSON envelope.
- `config.json -> coordinator.measurement_interval_ms` unchanged; `Session(sample_interval_ms=N)` is an opt-in per-session runtime override on the same field.

### Documentation
- Updated README, Quickstart, Examples → Python, and API → Python pages with verified code samples for every form. See [Quickstart](../getting-started/quickstart.md) → [Python examples](../examples/python.md) → [Python API](../api/python.md).

## v0.3.16

### NVML Runtime Loading
- NVML loaded via dlopen/LoadLibrary instead of link-time dependency (fixes `libnvidia-ml.so.1: cannot open shared object file`)
- Works on all platforms without NVIDIA drivers installed (no hard .so dependency)
- `CODEGREEN_NVML_PATH` env var for non-standard NVML locations
- Detailed error messages listing all searched paths when NVML not found
- Eliminates `HAVE_NVML` compile flag entirely -- provider always compiles, decides at runtime

## v0.3.15

### Crash Fixes
- Fix core dump when RAPL permission denied (C++ exception no longer crosses ctypes boundary)
- Fix `os.geteuid()` crash on Windows (AttributeError)
- Fix NEMB session leak on subprocess timeout (always calls `nemb_stop_session`)
- Fix random crash from unhandled `TimeoutExpired` in all measurement backends

### NVML / GPU
- Fix NVML never working: `HAVE_NVML` compile definition now passed to `codegreen-nemb` target
- Add Windows NVML search paths (`C:/Windows/System32`, CUDA toolkit)
- NVIDIA GPU detected and reported in `codegreen doctor`

### Measurement Accuracy
- Consistent `capture_output=True` across JSON and human modes (was 22% energy difference)
- RAPL provider skips inaccessible domains instead of failing entirely (partial access works)
- JSON output budget exit code fixed (was exit 0 even when exceeded)

### CLI Improvements
- `codegreen doctor` now checks NEMB library, energy backend, RAPL permissions, GPU
- `--include-warmup` flag: measure energy during warmup and include in results
- `--repeat` validation (must be >= 1)
- Permission check before measurement runs (fail fast with fix instructions)
- No silent fallbacks: refuses to run without real energy backend
- JSON output includes `backend`, `domains`, `cv_percent`, `power_watts`, `outliers_removed`
- JSON `command` field is now a list (preserves argument boundaries)
- Command grouping: Measurement / Setup / Diagnostics / Validation panels
- Shutdown message suppressed in non-debug mode

### Build & Packaging
- cmake errors now visible under pip install (stderr with captured build output)
- Python 3.14 classifier added
- Version single source of truth via `importlib.metadata`
- Config path alignment between Python CLI and NEMB C++ backend
- Production defaults: `debug_mode: false`, `verbose_logging: false`

### Documentation
- 57 documentation issues fixed across README, INSTALL, CITATION, config, help text
- License classifier corrected (MIT -> MPL-2.0)
- All broken `benchmark cpu_stress` references replaced with working commands
- JavaScript added to Language enum (analysis works; instrumented measurement WIP)

## v0.3.14

### Build
- Remove dead tree-sitter from CMake (fixes sdist build on Python 3.14+)
- Better build error messages in setup.py

## v0.3.13

### Diagnostics
- `--verbose` shows full NEMB init log, provider detection, load errors, alternate paths

## v0.3.12

### Fixes
- Verbose shows exact NEMB load error and searches alternate paths

## v0.3.11

### Diagnostics
- `--verbose`/`--debug` flag shows CPU model, cores, RAM, dependency versions, NEMB status, backend detection

## v0.3.10

### Energy Domain Accuracy
- Correct PSYS-aware domain summation: uses PSYS alone when present (was 82-91% overcount on Skylake+ laptops)
- Multi-socket support: all package-* and dram-* domains summed (was missing socket 1 on dual-socket)
- macOS power calculation uses only top-level domain deltas (was 67% overcount)
- Per-domain breakdown in `codegreen run` output: energy (J) + power (W) per hardware domain
- Structural hierarchy detection: sysfs path depth determines top-level vs sub-domain
- Dynamic channel normalization on macOS (no hardcoded if-else chain)
- Unknown future domains default to top-level (safe overcount, never silent drop)
- Negative energy delta clamping (handles counter reset/sleep)

### Output Quality
- CV (coefficient of variation) and quality rating (excellent/good/moderate/high noise)
- Per-domain energy and power breakdown with relative bar chart
- Noise warning with recommendation to increase repeats
- Domain values averaged across all runs (consistent with total energy)

### Windows 11 Support
- WindowsEMIProvider: RAPL energy via inbox `intelpep.sys` driver (PKG, PP0/cores, PP1/iGPU, DRAM)
- Zero driver install, HVCI-compatible, pre-built Windows x64 wheels on PyPI
- Verified on i7-1165G7 and i7-12700H

### Build & CI
- Pre-built wheels: Linux x64, Linux ARM64, macOS ARM64, Windows x64
- Legacy codegreen-core removed (2,565 lines, jsoncpp/curl/sqlite deps gone)
- Auto GitHub Release on tag push
- Python 3.9+ compatibility
- CodeCarbon and JoularJX profiler wrappers
- DaCapo and Renaissance benchmark suites

## v0.3.1

### Windows 11 Energy Measurement
- WindowsEMIProvider: RAPL energy via inbox `intelpep.sys` driver (PKG, PP0/cores, PP1/iGPU, DRAM)
- Zero driver install, HVCI-compatible, cumulative picowatt-hours via PDH Performance Counters
- Verified on i7-1165G7: idle 47W, load 80W, 4 RAPL domains
- PrecisionTimer: QueryPerformanceCounter path for Windows timestamps

### Fixes
- Python 3.9 compatibility: `from __future__ import annotations` in setup.py
- Removed legacy codegreen-core C++ code (2,565 lines deleted, moved to archive/)
- Removed jsoncpp, curl, sqlite build dependencies (only NEMB remains)
- CMakeLists.txt simplified: single `codegreen-nemb` target
- Version display reads from `__version__` (was hardcoded 0.1.0 in CLI)

## v0.3.0

### Cross-Platform Energy Measurement
- **macOS**: DarwinIOReportProvider via `libIOReport.dylib` (CPU, GPU, ANE, DRAM), DarwinKPCProvider via `kperf.framework` (~200ns exact hardware counters), per-channel unit handling (mJ/nJ via `IOReportChannelGetUnitLabel`), `mach_continuous_time` precision timer (~42ns)
- **Windows 11**: WindowsEMIProvider via PDH Energy Meter counters (RAPL via inbox `intelpep.sys`)
- **Linux**: IntelRAPLProvider, AMDRAPLProvider, NvidiaGPUProvider, AMDGPUProvider
- Pre-built macOS ARM64 wheels on PyPI

### Platform-Aware Energy Backends
- NEMB-first backend selection: NEMB (in-process, zero file I/O) > perf (Linux) > powermetrics (macOS) > time-only
- Extensible backend registry via `_EnergyBackend` subclassing
- `codegreen run` and `codegreen project` auto-detect best backend per platform

## v0.1.0

### Features

- Multi-language energy measurement: Python, C, C++, Java, JavaScript
- Tree-sitter based code instrumentation with config-driven language support
- NEMB C++ backend with Intel RAPL, NVIDIA NVML, AMD ROCm drivers
- `codegreen run` command: measure energy of any shell command with `--repeat`, `--warmup`, `--json`, and `--budget` flags
- CI/CD energy budget gating via `codegreen run --budget`
- Granularity control: coarse (main only) and fine (all functions) modes
- Multiple output formats: JSON, CSV, Markdown, text
- Interactive energy timeline visualization via `--export-plot` (Plotly HTML)
- Hotspot detection (>90th percentile functions)
- Benchmark suite: 0.03% error vs perf RAPL (binarytrees/18)
- 13 CLI commands
- Fork safety for multiprocessing programs (pthread_atfork)

### Architecture

- Signal-generator model: ~100-200ns checkpoint overhead (25-100x lower than synchronous reads)
- Background polling at 1ms with binary search + linear interpolation correlation
- Config-driven language extension via JSON (no core code changes needed)
