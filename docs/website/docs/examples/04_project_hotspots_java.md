# 04 - Project hotspots (Java)

Run `codegreen project java` on a one-class program. CodeGreen discovers
the sources, builds a copy with your command (`--build-cmd`), runs your
command (`--run-cmd`) under a stack sampler and reports each method's share
of the energy. The same flags drive Maven, Gradle or JMH builds.

## Prerequisites

- `pip install codegreen`
- A JDK on `PATH` (`java`, `javac`). The script prints `SKIP:` without one.
- [async-profiler](https://github.com/async-profiler/async-profiler), with `CODEGREEN_ASYNC_PROFILER` set to its release directory. The script prints `SKIP:` without it.

## Source

- [`examples/04_project_hotspots_java/main.py`](https://github.com/SMART-Dal/codegreen/blob/main/examples/04_project_hotspots_java/main.py)
- [`examples/04_project_hotspots_java/Hello.java`](https://github.com/SMART-Dal/codegreen/blob/main/examples/04_project_hotspots_java/Hello.java)

```python
--8<-- "examples/04_project_hotspots_java/main.py"
```

```java
--8<-- "examples/04_project_hotspots_java/Hello.java"
```

## Run

```bash
python examples/04_project_hotspots_java/main.py
```

```text
OK: project_hotspots_java; source_files=1; checkpoints=6; hotspots=3
```

The script copies `Hello.java` into `.work/` next to itself and profiles
that copy. To see the hotspot table, run the command directly. The Java
sampler is [async-profiler](https://github.com/async-profiler/async-profiler),
which pip does not install: download a release and point
`CODEGREEN_ASYNC_PROFILER` at its directory.

```bash
cd examples/04_project_hotspots_java/.work
export CODEGREEN_ASYNC_PROFILER=~/tools/async-profiler-4.5-linux-x64
codegreen project java . --build-cmd "javac Hello.java" --run-cmd "java -cp . Hello" --sensors rapl
```

Sample output on the reference host (CodeGreen 0.6.1):

```text
Results
  Total energy: 30.53 J (avg over 1 runs); attributed: 2.17 J (idle not subtracted) (7.4%); basis sampled
  WARNING project functions cover 7.4% of run energy (floor 25.0%); per-function shares are relative to the
attributed energy only

Top hotspots by self energy:
  Rank  Function                              Self%   Incl%   Self  Verdict    Basis    Calls
  ----------------------------------------------------------------------------------------------------
  1     Hello.slowSum                        100.0%  100.0%   1.00 TYPE_1_DIRECT  sampled        -
  2     Hello.main                             0.0%  100.0%   0.00  wrapper  sampled        -
Validity: valid
  WARNING BUILD_CACHE_SHARED: run 0: the build may reuse or write the shared cache(s) ['~/.m2/repository',
'~/.gradle/caches']: a stale artifact of the original project could be used instead of the copy's
  WARNING IDLE_UNCALIBRATED: run 0: missing: no calibration at ~/.codegreen/calibration.json; run
`codegreen calibrate idle` or `codegreen run --idle-probe`
  WARNING STATIC_RUN_LEVEL_ONLY: run 0: per-function static energy not attributable: IDLE_UNCALIBRATED: no
idle power
```

## Reading the result

- `Total energy` covers the whole run, JVM start-up included. `attributed`
  is the energy of samples that fall in project methods. The JVM dominates
  this short program, so only 7.4% of the run is attributed and the report
  warns (floor `--min-attribution-pct`, default 25).
- `basis sampled` means the shares come from timed stack samples of the
  uninstrumented program, so `Calls` is `-`. Add `--basis probe` to count
  calls with an instrumented pass.
- `Self%` and `Incl%` are shares of the attributed energy. `Hello.main` is a
  `wrapper`: 100% inclusive, nothing of its own.
- Without an idle calibration, shares are of raw energy (idle not
  subtracted). Run `codegreen calibrate idle` once on a quiet host to split
  dynamic from static energy.
- `BUILD_CACHE_SHARED` is conservative: it appears whenever the language's
  shared build caches exist on the host, because a build script may call
  Maven or Gradle indirectly.
- Exit code 3 means the measurement is invalid; see
  [Exit codes and measurement validity](../user-guide/cli-reference.md#exit-codes-and-measurement-validity).

See also: [Project Profiling](../user-guide/project-profiling.md),
[09 - Project hotspots (Python)](09_project_hotspots_python.md).
