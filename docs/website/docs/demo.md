# Demo

A short terminal tour of CodeGreen. Every output below is from a real run on
the reference host (an AMD EPYC 9554P with an NVIDIA RTX 5000 Ada GPU). Long
outputs are trimmed to their result lines. Steps 1 and 4 come from 0.6.1,
steps 2 and 3 from 0.6.0, whose output format is the same.

## 1. Check the installation

```console
$ codegreen --version
CodeGreen version 0.6.1
$ codegreen doctor
...
Sensor selection: auto (every provider; a GPU counts in the total only when the run used it)
  - amd_gpu: did not initialize: initialize or self_test failed; the provider logged no reason
  - amd_rapl: did not initialize: amd_rapl: /dev/cpu/0/msr: Permission denied (needs the msr module,
read access to the device and CAP_SYS_RAWIO)
  - arm_eas: did not initialize: initialize or self_test failed; the provider logged no reason
  [ok] intel_rapl: initialized
  [ok] nvidia_gpu: initialized
[ok] NVIDIA GPU: NVIDIA RTX 5000 Ada Generation
Counter access:
  [ok] powercap intel-rapl: 2/2 energy_uj zones readable
...
Diagnosis Summary:
[ok] No issues found! CodeGreen appears to be properly installed.
```

Providers that do not initialize are expected on a host without that
hardware or permission: here `intel_rapl` (the Linux powercap interface,
used on AMD CPUs too) and `nvidia_gpu` cover the CPU package and the GPU. On
Linux, `sudo codegreen init-sensors` grants counter access once.

## 2. Measure any command

```console
$ codegreen run --repeat 5 --sensors rapl -- python3 lookup_list.py
...
Energy: 85.3807 J +/- 1.3071 J
  CV:    1.5% (excellent)
Time:   1.0806 s +/- 0.0022 s
Validity: valid
```

## 3. Find the expensive function

```console
$ codegreen analyze python sorting_comparison.py
...
Instrumentation points: 8
...
$ codegreen measure python sorting_comparison.py -g fine --sensors rapl
...
Energy: 82.6265 J
Time:   1.0699 s
Power:  77.23 W

  Function                         Excl J     Incl J    Calls  Quality
  bubble_sort                     81.1461    81.1461        1  measured
  quick_sort                       1.3354    16.1971     5581  aggregate_only
  generate_data                    0.1394     0.1394        1  below_resolution
  main                             0.0056    82.6265        1  measured
Validity: valid
```

## 4. Profile a project

```console
$ codegreen project python . --run-cmd "python3 main.py" --sensors rapl
...
Top hotspots by self energy:
  Rank  Function                              Self%   Incl%   Self  Verdict    Basis    Calls
  ----------------------------------------------------------------------------------------------------
  1     heavy                                 94.3%   94.3%   1.00 TYPE_1_DIRECT  sampled        -
  2     medium                                 5.7%    5.7%   1.00    minor  sampled        -
Validity: valid
```

## Where next

- The scripts: [Python deep dive](examples/python.md) (steps 2 and 3),
  [09 - Project hotspots (Python)](examples/09_project_hotspots_python.md)
  (step 4).
- [Quickstart](getting-started/quickstart.md) and the
  [CLI reference](user-guide/cli-reference.md).
