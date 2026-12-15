# Energy Measurement

How CodeGreen turns hardware energy counters into per-run and per-function
energy, and what limits the result.

## Which command

| You want to ... | Use | How energy is taken |
|---|---|---|
| Measure an unmodified command, repeated, with statistics | [`codegreen run`](cli-reference.md#run) | Counters read at the start and end of every run |
| Per-function energy of one source file | [`codegreen measure`](cli-reference.md#measure) | Checkpoints at function entry and exit, folded into per-frame sums (default) or interpolated in the sampled series (`events` mode) |
| Per-function energy of a project with its own build | [`codegreen project`](project-profiling.md) | Timed stack samples of the uninstrumented program. Checkpoints only in the optional probe pass |
| Regions inside a Python program | [`codegreen.Session`](../api/python.md#manual-api-codegreensession) | Counters read at each task boundary |
| A service that is already running | [`codegreen monitor`](continuous-monitoring.md) | Periodic counter reads, optionally attributed to a PID or to requests |

## Providers and sensors

NEMB (the Native Energy Measurement Backend, `libcodegreen-nemb`) reads
energy through providers: `intel_rapl` (Linux powercap, Intel and AMD CPUs),
`amd_rapl` (AMD RAPL MSRs), `nvidia_gpu` (NVML) and `amd_gpu` (ROCm SMI) on
Linux, IOReport on macOS and EMI on Windows. See
[Installation](../getting-started/installation.md#hardware-sensors) for their
requirements.

`--sensors` (on `measure`, `run` and `project`) and
`measurement.default_sensors` choose which providers are summed: `rapl`,
`amd_cpu`, `nvidia`, `amd_gpu`. The default, `"auto"`, measures and reports
every provider that initializes and counts a GPU in the total only when a
process of the run appears in the GPU's process list. A GPU the run did not
use is reported but left out of the total (warning `GPU_EXCLUDED`). A GPU
without that evidence (no process list for its vendor, or a run shorter than
one poll) stays in the total with the warning `GPU_EVIDENCE_UNAVAILABLE`.
`"all"` always sums every provider that initializes (warning `GPU_IN_TOTAL`),
and a list such as `["rapl"]` selects sensors strictly. Use `--sensors rapl`
for the CPU package alone.

The total sums non-overlapping counters only. For RAPL that is the package
zones plus DRAM where the CPU exposes it (or the psys zone alone, when
present); `core` and `uncore` lie inside the package and are reported as
domains but never added. AMD CPUs have no DRAM counter. Domain breakdowns
(`domains` in `run` and `Session` reports) therefore do not sum to the total;
`meta.domain_topology` says which domains are top-level.

RAPL, NVML and the other counters are system-wide: they include every
process on the package or device, not just the measured one. Measure on an
otherwise idle machine and do not run two measurements at the same time.

## How `measure` attributes energy

1. Inside the measured process, a background NEMB thread reads the selected
   providers every `measurement.nemb.coordinator.measurement_interval_ms`
   (default 10 ms) into a ring buffer of cumulative energy. The buffer is
   seeded with a reading before the thread starts and closed with one at
   exit, so every checkpoint lies between two real readings.
2. A checkpoint call records only a timestamp and a name. It does not read a
   counter. In CPython an instrumented call cost about 1 µs in one measured
   example (1.27 million checkpoints added 1.2 s to a 0.4 s program on an
   AMD EPYC 9554P).
3. The default `measurement.nemb.probe_mode` is `aggregate`. Each thread folds
   its checkpoints into per-frame sums (calls, wall and thread CPU time and
   the energy weights described in the
   [Attribution Model](attribution-model.md#probe-basis-long-running-functions))
   and keeps no checkpoint list. The report then has `checkpoints: []`,
   `checkpoint_mode: "aggregate"` and `timeline.available: false`.
4. In `events` mode every checkpoint is stored. At exit, each checkpoint's
   cumulative energy is linearly interpolated between the two readings that
   bracket it. A checkpoint outside the sampled range is flagged (`clamp`) and
   the run is invalid (`MARKER_CLAMPED`). Calls are replayed on per-thread
   stacks: a call's inclusive energy is the difference between its exit and
   entry values, and its exclusive energy subtracts its instrumented callees.
   `measure --export-plot` switches its run to this mode (see
   [Reports](reports.md#energy-timeline-plot)).

`codegreen project` does not use checkpoints by default. It splits each
counter interval's energy over timed stack samples of the uninstrumented
program, the sampled basis described in the
[Attribution Model](attribution-model.md#sampled-basis-default). Only the
optional probe pass (`--basis probe|auto`, `--overhead-check`) inserts
checkpoints.

`run` and `Session` read the counters directly at each boundary instead, so
their windows do not depend on the sampler interval (except for providers
that only report power, whose energy is integrated from the samples).

## Resolution

A window can be resolved only to the update interval of its slowest
selected provider or the sampler interval, whichever is larger. Each
provider reports its update interval in `sampler.providers[].update_interval_ms`.
On one measured host (AMD EPYC 9554P with an NVIDIA RTX 5000 Ada), RAPL updated every 1 ms and
NVML about every 100 ms. With the default 10 ms sampler:

| Result | Requirement (defaults) | Otherwise |
|---|---|---|
| `measure` / `project` root window | at least `min_window_updates` (5) updates of the slowest provider in the total (or sampler intervals, whichever is longer) | `TOTAL_BELOW_RESOLUTION` (invalid) |
| Per-function `measured` | mean call at least 10 resolutions, and at least 10 readings in every call | `aggregate_only` (summed time at least 10 resolutions) or `below_resolution` |
| `run` | mean run at least 10 update intervals of every headline provider (a GPU only with evidence of use or selected with `--sensors`) | `RUN_BELOW_RESOLUTION` (invalid) |
| `Session` task | at least 10 resolutions | warning `TASK_BELOW_RESOLUTION` |

Including a GPU provider widens the per-function resolution to its update
interval. In one measured example on that host, with `"all"`, a 0.73 s `main()` is
`below_resolution`, while with `--sensors rapl` it is `measured`.
The thresholds are in
[`measurement.report.validity`](configuration-reference.md#measurement-validity).

## Validity

Each result carries a `validity` verdict built from the sampler statistics
and the providers' own facts: CPU affinity, reading gaps, buffer wrap,
clamped checkpoints, window length, failed or stalled providers and zero or
negative energy. `measure`, `run` and `project` exit 3 on an invalid result.
The codes are listed under
[Exit codes and measurement validity](cli-reference.md#exit-codes-and-measurement-validity).

- Do not pin the measured process to one CPU: the sampler thread runs inside
  it and competes with the workload (`AFFINITY_SINGLE_CPU`, and usually
  `SAMPLER_STARVED`).
- Choose sensors explicitly on hosts with a GPU.
- Make measured windows long enough (see above); repeat short commands with
  `codegreen run --repeat N`.
- Read each function's `quality` before comparing functions.

## Granularity

| Mode | Instrumented | Use |
|---|---|---|
| `coarse` (default for `measure`) | The entry function's frame only | Whole-program energy with two checkpoints |
| `fine` | Every function the language config matches | Per-function breakdown |

`project` also takes `-g` (default `fine`), but it sets only the level of the
optional probe pass. The default sampled pass instruments nothing.

A fine `measure` run that records fewer than two checkpoints (all work at module level
or in child processes) is re-measured at coarse granularity, and
`instrumentation_audit.fallback_to_coarse` is `true`.

## Checkpoint throttling

`CODEGREEN_CHECKPOINT_THROTTLE_MS=N` makes the Python runtime drop a call
whose entry comes within N ms of the last kept entry of the same function,
together with its exit. A kept entry always keeps its exit. It reduces
overhead for very hot functions, but the throttled functions lose most of
their calls and their energy is attributed to their callers. The result is still
reported as valid; use it only to locate coarse hotspots.

## Comparing with `perf`

`codegreen benchmark` runs programs under CodeGreen and `perf stat` RAPL and
compares the readings (it needs the Benchmarks Game sources in a source
checkout; see [CLI Reference: `benchmark`](cli-reference.md#benchmark)).
[Example 10](../examples/10_codegreen_vs_perf.md) does the same comparison
with `codegreen run` and `perf stat` directly.
