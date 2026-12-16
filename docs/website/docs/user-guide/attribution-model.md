# Attribution Model

How CodeGreen splits a run's measured energy over functions. Everything on this page is computed from raw readings.
No raw reading is smoothed or dropped, and every correction is a field next to the raw value.

## Dynamic and static energy

Per run and energy domain, the energy `E` read over the wall time `T` is split with the idle power `P_idle` of the host
(`codegreen calibrate idle`):

| Quantity | Definition |
|---|---|
| static energy | `P_idle * T`, what the host draws with nothing running |
| dynamic energy | `E - P_idle * T`, what the workload added |

Both are reported for the run, and every attribution result satisfies the identity (to float rounding, raw and dynamic):

```
energy = sum(self energy of methods) + sum(runtime threads) + unattributed
```

Idle power is never assumed. Without a usable calibration (missing, stale, other host, other governor, other sampler
configuration, unquiet or drifting host) the dynamic and static fields are `null` and shares are taken over the raw energy.
`DYNAMIC_BELOW_NOISE` marks a run whose dynamic energy is within `calibration.noise_k * sqrt(s2 * (T + T^2/T_cal))` of zero
(see [`calibrate`](cli-reference.md#calibrate)). This is the uncertainty of `E - P_idle * T` scaled by `calibration.noise_k`
(3). `s2` is the variance rate of the host's idle power in W^2 s, measured during `calibrate idle`. `T` is the run's wall
time and `T_cal` the time span of the calibration blocks. The first term, `s2 * T`, is the idle power's own fluctuation over
the run. The second, `s2 * T^2/T_cal`, is the error of the calibrated idle mean.

## Sampled basis (default)

Timed on-CPU stack samples of the uninstrumented program, and the cumulative energy series of the run. For each interval `k`
between two counter readings:

1. `raw_k = dE_k` and `dyn_k = dE_k - P_idle * dt_k`.
2. The interval's energy is split over the samples inside it in proportion to their weights (`period_ns`, equal when absent).
3. A sample's energy goes to its leaf function (self energy) and to every distinct function on its stack (total energy).
4. An interval without samples is `unattributed`. Negative `dyn_k` stay signed and are counted (`negative_dyn_intervals`).

Samples from the JVM's own threads (GC, JIT, service threads, CodeGreen's threads; `attribution.runtime_thread_pattern`)
are reported per thread name under `runtime_threads` and never charged to methods. Samplers without timestamps give one
run-level interval and the flag `untimed`. Samples outside the energy series are counted (`samples_outside`) and flagged
`SAMPLES_OUTSIDE_WINDOW` above `attribution.max_outside_fraction`.

`self_share` and `total_share` are shares of the run's dynamic energy (of the raw energy while idle is `null`).
`self_share_ci` is a batch-means confidence interval over `attribution.ci_blocks` contiguous blocks of the run at level
`attribution.ci_level`. A run without timed intervals (py-spy) has one interval, so `self_share_ci` is the binomial interval
`p +- z sqrt(p (1 - p) / n)` of the share `p` over the `n` samples used, `z` the normal quantile at `attribution.ci_level`.

Stated assumption (also in `run.assumptions`): energy is not separated between threads running in the same interval; it is
split equally per sample, that is, equal energy per CPU nanosecond across threads.

Host note: on package-level RAPL, waking any core costs a near-fixed power, so the energy per CPU nanosecond varies with the
thread mix. Attribution is per interval by CPU share, and a thread running alone carries the package-awake cost.

## Probe basis (long-running functions)

An instrumented run records per frame, thread and process: calls, child calls, inclusive and exclusive wall and CPU time,
and the window integrals `W_E = sum(dc * dE/dC)` and `W_T = sum(dc * dt/dC)` over the call windows (`dC` is process CPU, `dc`
thread CPU, so each window's energy is scaled by `dc/dC <= 1`). The dynamic energy of a frame is `W_E - P_idle * W_T`,
assuming the frame's CPU rate is uniform inside its call windows. Inclusive values accrue at the outermost activation of a
name in a thread and include the energy of the wait phases inside the window, charged at the window's average ratio. This is
stable only for calls that last many counter updates and are mostly on-CPU, so the probe basis is a refinement for
long-running functions. A window in which the process CPU clock did not advance has no ratio (`cpu_unresolved_calls`).

`attribution.default_basis` (`--basis`) selects the primary basis: `sampled` (default) reports the sampled value for every
function, `probe` the probe value for every function that has a probe record, and `auto` applies `attribution.basis_rule` per
function and uses the probe value when all of these hold:

| `basis_rule` key | Condition | `basis_reason` when it fails |
|---|---|---|
| (probe record) | the function has probe calls | `no_probe` |
| thread CPU time | available to the probes | `no_thread_cpu` |
| (idle power) | in a dynamic report (sampled run calibrated), the probe run has idle power too | `no_probe_idle` |
| `min_updates_per_call` | mean call wall time spans at least this many updates of the coarsest clock the probes rely on (the provider's update interval, or the process CPU clock step when coarser) | `short_calls` |
| `min_excl_segment_updates` | the exclusive pieces between child calls span at least this many updates | `short_segments` |
| (calibration) | the runtime published a probe cost | `no_probe_cost` |
| `max_probe_fraction` | probe cost (`calls * c_self + child_calls * c_child`) is at most this fraction of the exclusive wall time | `probe_dominated` |
| (CPU clock) | no call window had an unadvanced process CPU clock | `cpu_unresolved` |
| `min_cpu_util` | mean call CPU time over wall time is at least this value | `low_cpu_util` |

The other `basis_reason` values: `default_sampled` (the sampled basis was asked for), `forced_probe` (`--basis probe`),
`rule_probe` (`auto`, every condition holds). Under `--basis probe` a probe record with no energy in the report's unit (no
thread CPU time: `no_thread_cpu`; no idle power in a dynamic report: `no_probe_idle`) has `primary_basis` `null`: the function
is not measurable on the probe basis, and its energy fields are `null`, never 0. `primary_basis` is also `null` when the chosen
basis has no record for the function.

Each function's `exclusive_pct` and `energy_pct` are shares of the run its primary basis measured, so numerator and denominator
come from one run. Under `sampled` the denominator is the project functions' summed sampled self energy and under `probe` their
summed probe exclusive energy. Under `auto` the two bases keep their own denominators: sampled-primary functions divide by the
sampled total and probe-primary functions by the probe total, so the shares need not sum to 100 across both. Both are shares of
dynamic energy when idle power is calibrated, else of raw energy. `energy_unit` (`dyn_j` or `raw_j`) in the run says which.

Probe quality (`probe_quality`): `probe_dominated` when the probe cost exceeds `max_probe_fraction` of the exclusive wall time,
`ratio_quantized` when the mean call window spans fewer than `min_ratio_ticks` steps of the process CPU clock (the per-activation
ratio is a quotient of two clock deltas, which a coarse tick such as a JVM's 10 ms quantises; under recursion the mean window
is short and exclusive energy can exceed inclusive energy), `gap_spanned` when a call's window spans a sampler gap.

## Call graph and library calls

The sampled stacks also give each run a dynamic call graph, computed from the same per-interval split. Per sample, the
frames are mapped to project functions; every other frame (library, native, runtime) is contracted, so two project frames
with library frames between them are caller and callee. A function repeated next to itself (an anonymous frame resolved
to its enclosing function, or a callback that re-enters its caller) is one frame.

- An edge `caller -> callee` is credited at the callee's outermost occurrence in the sample, with the sample's energy. The
  edges into a function and its `root` part (samples where it is the first project frame) therefore split its total
  (inclusive) energy and samples exactly. Recursion below the outermost occurrence adds no edge.
- The innermost project frame's own work is split by the frame directly beneath it. If that frame is not a project
  function and does not match `api_skip_re` (runtime plumbing such as reflection, invokers and stubs), it is the library
  entry point the function called, and the sample counts as a library call of that function. Otherwise it is the
  function's own work. Library calls of a function therefore split its self energy.
- An anonymous frame (`anonymous_re`: Java `lambda$main$0`, Python `<lambda>` and `<genexpr>`, C and C++ `.constprop`,
  `.isra`, `.part` and `.cold` clones, JavaScript `(anonymous)`) resolves to its enclosing function: to the function named
  in the frame when the pattern has a `name` group, else to the function of its file declared nearest at or above its line.
  Anonymous frames are never nodes of the graph, and a lambda that does the work is its enclosing function's own work, not
  a call into the library that invoked it.
- A stack whose outermost frame does not match `stack_root_re` was cut by the sampler. Its first project frame's caller is
  unknown, and such samples are counted in `call_graph.truncated`.

The report checks these invariants on the full data before any cap, and fails loudly when one breaks:

| Invariant | Statement |
|---|---|
| I1 | per function, the samples of the edges into it plus its root samples equal its total samples |
| I2 | the same identity in raw and dynamic energy (within the identity tolerance) |
| I3 | every edge joins two project functions of the graph, never a library or non-project frame |
| I4 | per function, its own samples and energy plus those of its library calls equal its self samples and energy, so library calls sit on project functions only |
| I5 | anonymous frames never appear as nodes |
| I6 | the output is ordered by energy, samples and names, so a fixed sample file gives one report |
| I7 | both blocks validate against `attribution.schema.json` (`$defs` `call_graph` and `library_calls`) |

The call graph exists for the sampled basis only; the probe pass does not record callers.

## Static energy

Static energy goes to the critical path, the root thread: `static_self_j[f]` is the run's static energy times the fraction
of the root thread's wall samples whose leaf is `f`. The per-function split is made only when every on-CPU sample came from
the root thread; otherwise the per-function values are `null` and the flag `STATIC_RUN_LEVEL_ONLY` is set (the run's
`static_j` remains). `wait_ns` per function is the off-CPU time its threads spent in it, from the wall-clock samples.

## Concentration

Run reports summarise how concentrated the dynamic energy is over functions: `top1`, `top3`, `k50`, `k80`, `k90` (the
fewest functions holding that share), `hhi` (sum of squared shares) and `n_eff = 1/hhi`. Negative shares are excluded and
counted in `excluded_negative`.

## Multi-process runs

Concurrent processes share one counter, so the samples of all processes are attributed in one call with `(pid, tid)` thread
ids; per-process results are never merged. Static energy needs one process (`STATIC_RUN_LEVEL_ONLY` otherwise). A GPU domain's
kernel timeline (`gpu_kernels` source) is attributed from the domain's own energy series; its static energy goes to the root
thread's frames by the wall pass's samples, or stays run level without a wall pass.

## What it cannot tell you

- Energy per CPU nanosecond is assumed equal across threads in an interval. A vector-heavy and a memory-bound function with
  the same CPU time get the same share; [`codegreen validate`](validation.md) measures the energy programs alone to show
  when the model is blind to that.
- Functions shorter than a few counter updates are resolved only statistically (many samples), never per call. Use the
  confidence interval.
- Idle power is a property of the host state at calibration. Per-core C-state baseline of unused cores is part of the idle
  figure.

Configuration keys are in the [configuration reference](configuration-reference.md) under `attribution.*`.
