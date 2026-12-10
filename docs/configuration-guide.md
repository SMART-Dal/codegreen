# CodeGreen Configuration Guide

Complete guide to configuring CodeGreen for optimal performance and accuracy.

## Table of Contents

1. [Configuration File Locations](#configuration-file-locations)
2. [Configuration Structure](#configuration-structure)
3. [NEMB Measurement Settings](#nemb-measurement-settings)
4. [Instrumentation Options](#instrumentation-options)
5. [Language-Specific Settings](#language-specific-settings)
6. [Validation and Testing](#validation-and-testing)
7. [Migration from Old Configs](#migration-from-old-configs)
8. [Troubleshooting](#troubleshooting)

---

## Configuration File Locations

CodeGreen reads the first of:

1. `--config PATH` or `CODEGREEN_CONFIG`
2. `~/.codegreen/config.json` (user config, merged over the bundled defaults)
3. `codegreen/config.json` (bundled with the package)

Python merges the bundled file under the active one key by key.

### Recommended Setup

```bash
# User-level config: only the keys you change
mkdir -p ~/.codegreen
echo '{"measurement": {"default_sensors": ["rapl"]}}' > ~/.codegreen/config.json
```

---

## Configuration Structure

### Minimal Working Configuration

```json
{
  "version": "0.1.0",
  "measurement": {
    "nemb": {
      "enabled": true,
      "coordinator": {
        "measurement_interval_ms": 10
      },
      "providers": {
        "intel_rapl": { "enabled": true }
      }
    }
  }
}
```

### Complete Configuration Reference

```json
{
  "version": "0.1.0",

  "measurement": {
    "nemb": {
      "enabled": true,

      "coordinator": {
        "measurement_interval_ms": 10,
        "measurement_buffer_size": 100000,
        "auto_restart_failed_providers": true,
        "provider_restart_interval": 5000,
        "cross_validation_threshold": 0.05,
        "sampler_cpu": "auto"
      },

      "providers": {
        "intel_rapl": {
          "enabled": true,
          "domains": ["package", "pp0", "dram"],
          "validation_enabled": true
        },
        "nvidia_gpu": {
          "enabled": true,
          "device_indices": [0],
          "validation_enabled": true
        },
        "amd_gpu": {
          "enabled": false
        }
      }
    }
  },

  "languages": {
    "python": {
      "executable": "python3",
      "runtime_module": "codegreen_runtime.py",
      "extensions": [".py", ".pyw", ".pyi"]
    },
    "c": {
      "executable": "gcc",
      "compiler_flags": ["-O2"],
      "extensions": [".c", ".h"]
    },
    "cpp": {
      "executable": "g++",
      "compiler_flags": ["-O2"],
      "extensions": [".cpp", ".cxx", ".cc", ".hpp", ".h"]
    },
    "java": {
      "executable": "java",
      "compiler": "javac",
      "extensions": [".java"]
    }
  },

  "output": {
    "format": "json",
    "verbose": false
  }
}
```

---

## NEMB Measurement Settings

### Coordinator Settings

| Setting | Default | Options | Description |
|---------|---------|---------|-------------|
| `measurement_interval_ms` | 10 | 1-1000 | Background polling interval in ms (lower = finer resolution; 10 ms balances accuracy and trace size). Pass `sample_interval_ms=N` to `codegreen.Session(...)` to override per-run. |
| `measurement_buffer_size` | 100000 | 1000-1000000 | Circular buffer size for energy readings |
| `auto_restart_failed_providers` | true | true/false | Automatically restart crashed providers |
| `provider_restart_interval` | 5000 | 1000-60000 | Wait time (ms) before restart |

**Performance vs Accuracy:**

```json
// High Accuracy (recommended for profiling)
"coordinator": {
  "measurement_interval_ms": 1,
  "measurement_buffer_size": 100000
}

// Balanced (default)
"coordinator": {
  "measurement_interval_ms": 10,
  "measurement_buffer_size": 10000
}

// Low Overhead (production monitoring)
"coordinator": {
  "measurement_interval_ms": 100,
  "measurement_buffer_size": 1000
}
```

### Provider Settings

**Intel RAPL:**
```json
"intel_rapl": {
  "enabled": true,
  "domains": ["package", "pp0", "dram"],
  "validation_enabled": true
}
```

**Available domains:**
- `package`: Total CPU package energy
- `pp0`: Core energy (all cores)
- `pp1`: Uncore/GPU energy (integrated GPU)
- `dram`: Memory subsystem energy
- `psys`: Platform energy (Skylake+)

**NVIDIA NVML:**
```json
"nvidia_gpu": {
  "enabled": true,
  "device_indices": [0],
  "validation_enabled": true
}
```

**AMD ROCm:**
```json
"amd_gpu": {
  "enabled": false
}
```

---

## Instrumentation Options

Instrumentation is chosen per command (`--granularity coarse|fine`) and per language file (`codegreen/instrumentation/configs/<lang>.json`); there is no `instrumentation` block in `config.json`.

---

## Language-Specific Settings

### Compiler Configuration

**C Programs:**
```json
"c": {
  "executable": "gcc",
  "compiler_flags": ["-O2"],
  "extensions": [".c", ".h"]
}
```

**C++ Programs:**
```json
"cpp": {
  "executable": "g++",
  "compiler_flags": ["-O2"],
  "extensions": [".cpp", ".cxx", ".cc", ".hpp", ".h"]
}
```

**Important:** `codegreen measure` compiles with these flags (default `-O2`; `--compiler-flags` overrides them) and records them in `meta.build.compiler_flags`. An empty list uses the compiler's own default (no optimization).

---

## Validation and Testing

### Validate Configuration

```bash
# Check syntax and values
codegreen config --validate --verbose

# Show current active configuration
codegreen config --show

# Test with minimal workload
codegreen run --repeat 3 -- python3 -c 'sum(range(10**7))'
```

### Common Validation Errors

**Error: Provider name mismatch**
```json
// ❌ Wrong
"nvidia_gpu": { "enabled": true }

// ✅ Correct
"nvidia_gpu": { "enabled": true }
```

**Error: Missing required fields**
```json
// ❌ Incomplete
"nemb": {
  "enabled": true
}

// ✅ Complete
"nemb": {
  "enabled": true,
  "coordinator": {
    "measurement_interval_ms": 10
  }
}
```

---

## Migration from Old Configs

### From PMT-based Config (v0.0.x)

**Old Structure:**
```json
{
  "pmt": {
    "preferred_sensors": ["rapl", "nvml"],
    "measurement_interval_ms": 1
  }
}
```

**New Structure:**
```json
{
  "measurement": {
    "nemb": {
      "coordinator": {
        "measurement_interval_ms": 1
      },
      "providers": {
        "intel_rapl": { "enabled": true },
        "nvidia_gpu": { "enabled": true }
      }
    }
  }
}
```

### Migration Script

```bash
# Back up the old user config, then start from a copy of the bundled one
mv ~/.codegreen/config.json ~/.codegreen/config.json.backup
codegreen config --edit
```

---

## Troubleshooting

### Config Not Loading

```bash
# Check which config file is being used
codegreen config

# Output will show:
#   Active: /path/to/config.json
```

### Syntax Errors

```bash
# Validate JSON syntax
codegreen config --validate

# Use a JSON validator
python3 -m json.tool ~/.codegreen/config.json
```

### Permission Issues

```bash
# RAPL access requires permissions
sudo codegreen init-sensors

# Or manual setup
sudo chmod 644 /sys/class/powercap/intel-rapl:*/energy_uj
```

### Performance Issues

```bash
# Check measurement overhead
codegreen doctor --test-sensors

# Lengthen the sampler interval if needed
{
  "coordinator": { "measurement_interval_ms": 100 }
}
```

---

## Environment Variable Substitution

Config values are read as written; the removed `paths`, `performance`, `security`, `developer` and `instrumentation` blocks had no readers.

**Available Variables:**
- `${USER_HOME}`: User's home directory
- `${SYSTEM_TEMP}`: System temp directory (/tmp)
- `${EXECUTABLE_DIR}`: CodeGreen installation directory
- Any custom environment variable: `${MY_VAR}`

---

## Best Practices

1. **Start with Defaults**: Keep only changed keys in `~/.codegreen/config.json`
2. **Validate Early**: Run `codegreen config --validate` after changes
3. **Test Incrementally**: Change one setting at a time
4. **Monitor Overhead**: Use `codegreen doctor` to check measurement impact
5. **Version Control**: Commit project-specific configs to git
6. **Document Changes**: Add comments (strip before using JSON parsers)

---

## Command Reference

```bash
# Show current configuration
codegreen config --show

# Edit configuration
codegreen config --edit

# Validate configuration
codegreen config --validate

# Reset to defaults
codegreen config --reset

# Show config search path
codegreen info --verbose
```

---

## See Also

- [Architecture Documentation](architecture/nemb-vs-v1.md) - Understanding NEMB architecture
- [CLI Reference](website/docs/user-guide/cli-reference.md) - Command-line options
- [Commands Reference](scripts/commands.txt) - Complete command guide

---

## Launcher, calibration and permissions

| Key | Default | Meaning |
|-----|---------|---------|
| `measurement.launcher.grace_s` | 5 | Seconds between SIGTERM and SIGKILL when a workload's process group is stopped (timeout, Ctrl-C, leftovers) |
| `measurement.launcher.kill_group_after_exit` | true | Stop background processes a workload leaves behind after it exits (a daemon that left the group with `setsid` is found through the process tree only while still attached to it) |
| `measurement.launcher.tail_bytes`, `poll_s` | 65536, 0.1 | Bytes a tail-only launch reads back; poll period of the per-thread affinity check (`AFFINITY_ESCAPED`) |
| `measurement.launcher.tail_lines` | 20 | Lines of a workload's output shown on the console (the full output goes to `--log-dir`) |
| `measurement.launcher.pin_command`, `pin_commands`, `shells` | `taskset -c {cores}`, taskset/numactl with their CPU-list flags | How `--cores` pins, the pin commands recognised at a command-word position of the run command (also inside `shells -c`), and the flags carrying their CPU list |
| `measurement.nemb.coordinator.sampler_cpu` | `auto` | CPU of the sampler while the workload is pinned: an int, `auto` (first allowed CPU outside `--cores`) or null (unpinned); no other value. A CPU the process may not use, the workload's only CPU, or no free CPU leaves the sampler unpinned with the warning `SAMPLER_SHARES_WORKLOAD_CPUS` (never fatal); a launched library then gets `CODEGREEN_SAMPLER_CPU=off` |
| `measurement.run_path.timeout_s` / `unmeasured_timeout_s` | null / 300 | Measured run limit (null: none) and validation/warmup limit |
| `measurement.measure.timeout_s` / `compile_timeout_s` | 300 / 120 | `codegreen measure` run and compile limits |
| `measurement.project.build_timeout_s` / `run_timeout_s` / `cooldown_s` | 600 / null / 30 | `codegreen project` build limit, run limit and pause between repeats |
| `validate.*` | see config.json | `codegreen validate`: ground-truth programs, tolerances, report fields (see the Validation page of the website) |
| `measurement.project.copy.workdir_root` / `exclude` / `min_free_factor` | empty / `[".codegreen*"]` / 1.5 | Parent of the temporary instrumented copy (empty: system temp), names never copied besides the language's `project_config.build_outputs`, free space required as a multiple of the copied size |
| `measurement.project.selection.min_self_share` / `cumulative_share` | 0.01 / 0.9 | `--select sampled`: functions are instrumented in sampled order until their self shares reach `cumulative_share`; those below `min_self_share` never |
| `measurement.project.cap.early_check_s` / `progress_file_env` / `write_interval_s` | 5 / `CODEGREEN_PROGRESS_FILE` / 0.5 | Probe run: the runtime writes `{checkpoints, elapsed_s, cap}` to that file; after `early_check_s` the run stops with `CHECKPOINT_CAP_PREDICTED` when the rate projects beyond the cap |
| `measurement.java_poller.interval_ms` | 10 | Interval of the injected Java runtime's RAPL poller and of the `calibrate idle` java_poller configuration (at 2 ms or less the poller kept an EPYC package out of deep C-states, about +48 W at idle; at 10 ms about 2 W) |
| `measurement.project.overhead.runs` / `seed` / `bootstrap` | 5 / 0 / 1000 | `--overhead-check`: interleaved plain and probed pairs and the seed and resamples of the bootstrap interval of the overhead log ratio (`OVERHEAD_UNINFORMATIVE` above `validate.overhead_log_tol`, 0.05) |
| `measurement.project.overhead.max_overhead_pct` / `harnesses` | 10 / jmh | `--overhead-check`: `OVERHEAD_HIGH` above `max_overhead_pct` predicted, `OVERHEAD_MISPREDICTED` when `abs(ln((1 + measured) / (1 + predicted)))` exceeds `validate.overhead_log_tol` (the one overhead tolerance); `harnesses.<name>` = `detect` (regex on the run command), `append` (arguments writing the result file, `{file}`), `parser` (`jmh_json`) |
| `attribution.default_basis`, `basis_rule`, `runtime_thread_pattern`, `ci_blocks`, `ci_level`, `max_outside_fraction`, `static.root_thread_only` | `sampled` | `codegreen project` primary basis (`--basis`) and the engine settings, documented in config.json |
| `attribution.gpu.trace_env` / `framework` | `CODEGREEN_GPU_TRACE` / `torch` | Environment variable naming the file a workload writes its framework profiler trace to, and the `GPU_FRAMEWORKS` entry that reads it (per-GPU-domain attribution) |
| `launchers.default`, `name_prefix`, `docker.{binary,image,network,user,cap_add,security_opt,mounts,env_pass}` | `local`, `codegreen`, see config.json | Where a workload runs (`--launcher`). Docker runs the sampler in the container (mounts make the sampler binaries visible, same path read-only by default; `host:container` mounts become the path map), energy is measured on the host, `--cores` becomes `--cpuset-cpus`, CPU time is read from the container's cgroup (v1 `cpuacct.usage` or v2 `cpu.stat`) |
| `languages.<lang>.line_sampler.wall_pass` / `wall_run` / `output` / `root_thread_re` | per language | Timed samplers: the wall-clock (off-CPU) pass name and whether it needs its own run, whether the sampler writes a file or a directory, the Java root thread pattern |
| `languages` config `project_config.build_outputs` / `build_isolation` | per language | Directories left out of the copy (`dir` pattern, optional `sibling` files that make it a build output), build environment prepended to the caller's and the shared caches that raise `BUILD_CACHE_SHARED` |
| `measurement.validate.workload_margin_s` | 30 | Slack added to `measure-workload --duration` |
| `measurement.default_sensors` | `auto` | All domains measured; a GPU domain enters the headline only with NVML process evidence |
| `calibration.path`, `idle.duration_s` (60), `idle.max_host_busy_cpus`, `idle.max_age_h`, `block_s` (5), `min_blocks` (10), `configurations`, `noise_k` | see config.json | `codegreen calibrate idle` and the dynamic/static split; `DYNAMIC_BELOW_NOISE` is `abs(dynamic) < noise_k * sqrt(s2 * (T + T^2/T_cal))`, s2 the batch-means variance rate of the headline domains' summed idle power |
| `permissions.group`, `powercap_prefixes`, `powercap_dir` | `codegreen`, `intel-rapl`/`amd_rapl` | Group and zones for `init-sensors` and `install/setup_permissions.sh` |
| `report.schemas.<kind>` | `"2"` | `meta.schema_version` of each output document (kinds: run, measure, project, timeseries, calibration, validate, cp_sum, cp_meta, session) |
| `measurement.nemb.probe_mode` | `aggregate` | How NEMB records enter/exit markers: `aggregate` (thread-local per-frame sums, no lock, no marker list, no checkpoint cap; the result block carries them as `probe`) or `events` (every marker stored and correlated after the run; the reference mode, needed for the `measure --export-plot` timeline) |
| `instrumentation.probe.slope_updates` | 8 | Counter advances the probe energy rate is taken over (energy at a probe time is the last advance extrapolated for at most one advance period) |
| `instrumentation.probe.cpu_slope_ms` | 500 | Java runtime: span of the process CPU clock's slope; a probe reads process CPU as the integral of the poller's rate, since the JVM's process CPU clock ticks at 10 ms |
| `instrumentation.probe.cpu_track_polls` | 2 | Java runtime: poll periods over which the rate pulls the integral back into the band the process CPU clock allows, so it does not lag a thread start or stop |
| `instrumentation.calibration.enabled`, `pairs`, `blocks` | true, 5000, 9 | Startup probe-cost calibration: `blocks` blocks of `pairs` empty frames and of `pairs` frames with one empty child; the medians are published as `c_self_*`/`c_child_*` |
| `instrumentation.calibration.resolution_changes`, `marker_namespace` | 3, `codegreen.calibration` | Process-CPU clock changes timed to find its step (`probe.process_cpu_resolution_ns`, Java), and the frame-name prefix NEMB keeps out of the root window and the checkpoint cap |
| `measurement.report.validity.gap_threshold_factor`, `gap_histogram_edges_factor` | 2.0, `[4, 8, 16]` | Sampler gap threshold and histogram edges as multiples of the poll period (Java poller; the native sampler uses the same keys) |
| `session.output_dir` | null | Directory for `Session` report files (null: none unless `output_file=`) |
