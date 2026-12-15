# 09 - Project hotspots (Python)

Run `codegreen project python` on a generated one-file program with three
functions of different cost. Python needs no build step, so only
`--run-cmd` is given. CodeGreen samples the run's stacks with
[py-spy](https://github.com/benfred/py-spy) and reports each function's
share of the energy. The script prints the instrumentation summary from the
JSON report.

## Prerequisites

- `pip install codegreen`
- `py-spy` on `PATH` (`pip install py-spy`)

## Source

[`examples/09_project_hotspots_python/main.py`](https://github.com/SMART-Dal/codegreen/blob/main/examples/09_project_hotspots_python/main.py)

```python
--8<-- "examples/09_project_hotspots_python/main.py"
```

## Run

```bash
python examples/09_project_hotspots_python/main.py
```

```text
OK: project_hotspots_python; source_files=1; instrumented_files=1; checkpoints=6
```

The script reports the instrumentation summary of its probe pass. To see
the ranking, save `PROG` from the script as `main.py` in a directory and
run:

```bash
codegreen project python . --run-cmd "python3 main.py" --sensors rapl
```

Sample output on the reference host (CodeGreen 0.6.1):

```text
Results
  Total energy: 26.72 J (avg over 1 runs); attributed: 25.78 J (idle not subtracted) (100.0%); basis sampled

Top hotspots by self energy:
  Rank  Function                              Self%   Incl%   Self  Verdict    Basis    Calls
  ----------------------------------------------------------------------------------------------------
  1     heavy                                 94.3%   94.3%   1.00 TYPE_1_DIRECT  sampled        -
  2     medium                                 5.7%    5.7%   1.00    minor  sampled        -
Validity: valid
  WARNING IDLE_UNCALIBRATED: run 0: missing: no calibration at ~/.codegreen/calibration.json; run
`codegreen calibrate idle` or `codegreen run --idle-probe`
  WARNING STATIC_RUN_LEVEL_ONLY: run 0: per-function static energy not attributable: IDLE_UNCALIBRATED: no
idle power
```

`heavy` holds almost all of the energy. `light` runs for microseconds, so
no stack sample lands in it and it does not appear. `basis sampled` means
the shares come from timed stack samples of the uninstrumented program, so
`Calls` is `-`. Add `--basis probe` to count calls with an instrumented
pass. Run `codegreen calibrate idle` once on a quiet host to split dynamic
from static energy.

See also: [Project Profiling](../user-guide/project-profiling.md),
[CLI reference: `project`](../user-guide/cli-reference.md#project),
[04 - Project hotspots (Java)](04_project_hotspots_java.md).
