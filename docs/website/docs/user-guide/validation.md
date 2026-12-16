# Validation

`codegreen validate` checks the attribution against programs whose answer is known. It ships with CodeGreen, runs on your
host, and exits non-zero when a criterion fails, so it is the release gate and a way to check a new machine.

```bash
codegreen calibrate idle        # once, on a quiet host: the shares are over dynamic energy
codegreen validate              # every program, both bases
codegreen validate python_threads java_idle -o report.json
codegreen validate --list
```

Run it with nothing else active; the energy readings are only as good as the host.

## Programs

Ground-truth programs live in `codegreen/validation/programs/<language>/` as package data. Each run happens in a scratch
copy, so the installed files are never instrumented.

| Program | What it does | Truth |
|---|---|---|
| `<lang>_serial_coarse`, `<lang>_serial_fine` | `a` and `b` have identical bodies; three calls of `a` per call of `b`; long calls and very short calls | CPU share `a` 0.75, `b` 0.25 |
| `<lang>_threads` | three threads run `a`, one thread sleeps in `idle` then runs `b`, the main thread blocks in `wait`/`await` | per-thread CPU time measured by the program; sleepers 0 |
| `<lang>_idle` | the main thread sleeps in `idle`, then computes in `a` | `idle` holds no CPU time; its static energy is proportional to its wall time |
| `<lang>_energy` | `vec` (compute-bound on cache-resident data) and `mem` (memory-bound on a large buffer) | energy share of each function when it runs alone |
| `<lang>_calls` | `drive` calls `p` three times and `q` once per round, both run identical work in `leaf` (`q` through a library scheduler or stream and a lambda), then `shuffler` shuffles a list through the standard library | edges `drive -> p`, `drive -> q`, `drive -> shuffler`, `p -> leaf`, `q -> leaf`; `leaf` reached 0.75 through `p`, 0.25 through `q`; `shuffler`'s self energy all in `random` (Python) or `java.util` (Java) |
| `gpu` | GPU kernels in a 3:1 ratio, host sleep, overlapping streams | present only on hosts with a GPU (`UNAVAILABLE` otherwise) |

`<lang>` is `python` or `java` (needs `javac` and `java`). Truth has two kinds. Serial programs use nominal truth: iteration counts and identical bodies fix the CPU
share (0.75 and 0.25), nothing is measured. Thread programs use measured truth: they write each thread's CPU time per function
to the file named by `CODEGREEN_VALIDATE_TRUTH` (one line per run, summed over the runs of the `codegreen project` call), and
are judged against what each thread actually consumed; the nominal values in the configuration are used only when no such file
exists. A run whose line gives a function of positive nominal truth no CPU time (its thread died) is the `FAIL` criterion
`truth`, never judged against. The thread programs keep the thread mix constant over the run (their threads start together and
do equal work): under package-level RAPL, waking a core costs a near-fixed power, so energy per CPU second depends on how many
threads run, and CPU-time truth equals energy truth only while that number does not change. A changing mix is covered by a
unit test in the source tree, where 1, then 4, then 1 thread run against a fake RAPL counter of constant power and the probe
weights must match the CPU shares.

### What each program costs

One size cannot serve both bases, so the fine serial programs set their run arguments per basis (`validate.programs.<name>.args_by_basis`, substituted for `{args}` in `run_cmd`). The nominal truth is the iteration counts the program writes itself (`a` 3 : `b` 1 at every size), so the size does not change it. The run times and costs below were measured on the development host (one `codegreen project` run, wall time) and change with the machine.

| Program | Basis | Arguments (total, per call) | Plain run | Cost |
|---|---|---|---|---|
| `python_serial_fine` | sampled | 64,000,000, 32 | 13.4 s | one run, 28 s with start-up and analysis (at least 1,000 samples) |
| `python_serial_fine` | instrumented | 24,000,000, 32 | about 5 s | 0.92 M projected checkpoints (64,000,000 projected 2.45 M, above the 2 M cap); about 4 minutes |
| `java_serial_fine` | sampled | 4,000,000,000, 16 | 4.8 s | one run, 12 s |
| `java_serial_fine` | instrumented | 400,000,000, 16 | about 0.5 s | predicted overhead about 183x, so about 90 s per probed run; 5 interleaved pairs, the first probed run being the probe pass, under 10 minutes (the 4,000,000,000 size needed about 880 s per probed run and exceeded one hour) |
| other serial, threads, idle and energy programs | both | one size | 6 to 11 s | sampled 13 to 23 s, instrumented 200 to 255 s |

`validate.timeout_s` (3600) bounds each `codegreen project` run, per program and basis, and each other subprocess. A run that exceeds it, or fails in any other way, becomes that program and basis's `FAIL` criterion `project`, with a reason naming the failure and the directory that keeps its artifacts. The other programs still run and the report (`-o`, `--json`) is always written.

## What is checked

Every program is run through `codegreen project` once per basis: `sampled` (timed stack samples, the default) and
`instrumented` (probes, with `--basis probe --overhead-check`). The `instrumented` basis is the probe basis. Bases with identical project arguments share one run, and a basis that skips every criterion of a program's kind (the call-graph criteria on the `instrumented` basis) is not run.

| Check | Criterion |
|---|---|
| `shares` | each function's share of the dynamic energy is within `validate.max_abs_err` (0.05) of its truth. For a program without `groups` the measured shares are normalised over the truth functions (start-up and other energy outside them does not count against the split); with groups the shares are compared inside each group. A GPU program's share is the dynamic energy of the function's kernels (`gpu.<domain>.dyn_self_j`, `validate.kind_shares`) summed over every GPU domain in the record, so no device name is assumed; a function with no kernel entry holds 0 |
| `dyn_sum` | the functions' raw shares (not normalised) sum to at most `1 + validate.sum_slack` (the shares of threads must not add up to more than 100 percent) |
| `sleeper` | a sleeping function's share is at most `validate.sleeper_max_share` |
| `static_wall` | a sleeper's share of the run's static energy is within `validate.static_wall_tol` of its share of the wall time |
| `overhead` | on the `instrumented` basis only (`--basis probe --overhead-check`): `abs(ln((1 + measured) / (1 + predicted)))` is at most `validate.overhead_log_tol` (0.05, about ln 1.05: the earlier 5-point rule at small overheads, within 5 % of the prediction at large ones), on the medians of `measurement.project.overhead.runs` interleaved plain and probed runs; the criterion is `UNINFORMATIVE` when the report flags `OVERHEAD_UNINFORMATIVE` (the bootstrap interval of the log ratio is wider than the tolerance); the criterion names the measured basis (`overhead.metric`) and the clock of the prediction (`overhead.predicted_clock`). The sampled basis does not run probes and skips it |
| `call_edges` | calls programs, sampled basis: the recovered edges among the program's named functions are exactly its truth edges, none missing and none spurious |
| `edge_shares` | calls programs: each truth caller's share of the callee's inclusive energy (edge shares normalised over the truth callers) is within `validate.max_abs_err` of the truth; `UNINFORMATIVE` as `shares` is, over the samples of those edges |
| `library_calls` | calls programs: the share of a library function's self energy spent in calls into its truth package is within `validate.max_abs_err` of the truth |
| `energy_shares` | the energy programs' shares match the energy shares measured with each function alone: `validate.energy.alone_runs` runs per function, summing the headline CPU domains' dynamic energy (GPU domains excluded). The noise allowance is `noise_k x s(1-s) x sqrt(sum cv^2)` with `cv` the standard deviation over the mean of the alone runs' energies |

Each criterion ends as one of:

| Status | Meaning |
|---|---|
| `PASS` | within tolerance |
| `FAIL` | outside tolerance, or the program or `codegreen project` failed, or (criterion `truth`) a run of a thread program wrote no CPU time for a function of positive nominal truth. Makes the command exit 1 |
| `UNINFORMATIVE` | the criterion cannot decide. `energy_shares`: the energy truth equals the CPU-time truth within `validate.energy.tolerance` plus the noise term (`noise_k x s(1-s) x sqrt(sum cv^2)`, see `energy_shares`); applies only when the measured share is within `validate.energy.tolerance` of that truth (a share outside it is `FAIL`); matching it proves nothing about energy, only about CPU time. `shares` on the sampled basis: `validate.shares_z` (3) times the binomial standard deviation at the truth, `sqrt(t (1 - t) / n)` over the `n` samples behind the share (reported as `sd`), exceeds `max_abs_err`, whatever the share: too few samples (an untimed py-spy run) can neither confirm nor refute it. `overhead`: see above. Reported, never counted as a pass |
| `UNAVAILABLE` | a needed report field, tool or GPU is missing; the reason names it (for example `report field sampled_self_share is missing`, `javac not found on PATH`, `no GPU`). A `codegreen project` failure whose `failure.code` is in `validate.unavailable_codes` (`NEMB_UNAVAILABLE`, `LAUNCHER_UNAVAILABLE`, `SAMPLER_UNAVAILABLE`, `TOOLCHAIN_MISSING`) is `UNAVAILABLE`; any other project failure is `FAIL` |

A report field the attribution has not produced yet is `UNAVAILABLE`, not a crash and not a pass.

A program is `PASS` when every criterion is `PASS` or `UNINFORMATIVE`, `FAIL` when any criterion `FAIL`ed, `UNAVAILABLE` when all
are, else `PARTIAL`. The command exits 1 when any criterion failed (`failure.code` `CRITERIA_FAILED`), and 2 with `success: false`
when no criterion passed (`NO_CRITERION_PASSED`): an all-`UNAVAILABLE` run is not a release pass.

## Report

`-o report.json` (or `--json`) writes a document conforming to
[`validate.schema.json`](https://github.com/SMART-Dal/codegreen/blob/main/codegreen/schemas/validate.schema.json):
`meta` (schema version 2), `success`, `failure`, `summary` (counts per status), `tolerances`, `programs` (status per program) and
`criteria`, one entry per program, check, basis and function with `truth`, `measured`, `abs_err`, `tolerance`, `reason`
and, when unavailable, the `field` that is missing.

## Configuration

All truth, tolerances and commands live under `validate.*` in `config.json`: `max_abs_err`, `sum_slack`,
`sleeper_max_share`, `static_wall_tol`, `overhead_log_tol`, `shares_z`, `energy.{tolerance,noise_k,alone_runs}`, `unavailable_codes`, `repeat`, `timeout_s` (per project run),
`bases` (extra `project` arguments, the report fields holding each basis's share and its sample `count` field), `kind_shares` (a kind's own share fields, where the basis's do not apply), `fields` (paths into the project
report), `kinds` (checks per program kind) and `programs` (language, directory, build and run commands, `args_by_basis` for a run command with `{args}`, nominal truth).
A new program needs a directory under `codegreen/validation/programs/` and one `programs` entry; no code changes.

## Paper experiments

The overhead, accuracy (against `perf`), scalability, cross-language and linearity experiments of the CodeGreen paper
remain available as `python -m benchmark.validation.experiments --out FILE --experiment overhead` (and `accuracy`, `scalability`,
`crosslang`, `linearity`; default `validity`). The module needs a source checkout (it reads the Benchmarks Game sources
under `benchmark/`), and `--out` (the JSON file for the criteria and raw records) is required. Their pass thresholds are `validate.experiments.*`.

`-o FILE` also keeps each program's and basis's `project.json`, stdout, stderr, exit code and truth under `<dir of FILE>/runs/<program>/<basis>/` (a temporary directory without `-o`) and lists the paths in `programs.<name>.artifacts`.
