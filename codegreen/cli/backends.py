"""Energy backends, sensor provider selection and NEMB output parsing."""

import os
import sys
import subprocess
import time
import shutil
import json
import tempfile
import ctypes
from pathlib import Path
from typing import Optional, Iterable, List, Dict, Any
from enum import Enum
import socket
import uuid
import psutil
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import (
    _iso_local_now,
    _iso_utc_now,
    _measurement_cfg,
    build_meta_block,
    _domain_topology,
    providers_env,
    _checkpoint_events,
    _read_nemb_json,
    load_nemb_library,
    sampler_domains,
    exclude_providers,
)
from codegreen.analysis.attribution import exclude_probe_providers
from codegreen.cli.common import _is_root, get_config_path, load_config
from codegreen.cli.launcher import Launch, launch

# --sensors choices: the keys of measurement.sensor_providers (single source of truth for sensor -> providers).
SensorType = Enum("SensorType", {s: s for s in _measurement_cfg()["sensor_providers"]}, type=str)

def check_energy_permissions() -> Dict[str, Dict[str, Any]]:
    """Check permissions for energy monitoring resources."""
    permissions = {}

    # RAPL CPU energy files
    rapl_permission = {"accessible": False, "details": "Not checked"}

    perm = load_config()["permissions"]
    rapl_files = [str(f) for pre in perm["powercap_prefixes"] for f in sorted(Path(perm["powercap_dir"]).glob(f"{pre}*/energy_uj"))]

    accessible_files = []
    denied_files = []

    for file_path in rapl_files:
        if Path(file_path).exists():
            try:
                with open(file_path, 'r') as f:
                    f.read(10)  # Try to read a small amount
                accessible_files.append(file_path)
            except PermissionError:
                denied_files.append(file_path)

    if accessible_files:
        rapl_permission = {
            "accessible": True,
            "details": f"Can access {len(accessible_files)} RAPL energy files",
            "accessible_files": accessible_files
        }
    elif denied_files:
        rapl_permission = {
            "accessible": False,
            "details": f"Permission denied for {len(denied_files)} RAPL files",
            "denied_files": denied_files,
            "fix_command": "sudo install/setup_permissions.sh",
            "fix_instructions": [
                f"Run: sudo codegreen init-sensors (group '{perm['group']}', or sudo install/setup_permissions.sh)",
                "Or: sudo codegreen init --setup-permissions",
                "Then logout and login again for group changes to take effect"
            ]
        }

    permissions["rapl_cpu"] = rapl_permission

    # GPU permissions (NVIDIA)
    gpu_permission = {"accessible": False, "details": "Not checked"}

    if shutil.which("nvidia-smi"):
        try:
            result = subprocess.run(
                ["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=3
            )
            if result.returncode == 0:
                gpu_permission = {
                    "accessible": True,
                    "details": "Can access NVIDIA GPU power data"
                }
            else:
                gpu_permission = {
                    "accessible": False,
                    "details": "NVIDIA tools present but power data inaccessible"
                }
        except Exception:
            gpu_permission["details"] = "NVIDIA permission check failed"

    permissions["nvidia_gpu"] = gpu_permission

    # System permissions (general)
    general_permission = {"accessible": True, "details": "Basic system access OK"}

    # Check if running as root (usually not recommended)
    if _is_root():
        general_permission = {
            "accessible": True,
            "details": "Running as root - all permissions available",
            "warning": "Running as root not recommended for regular use"
        }

    permissions["system"] = general_permission

    return permissions

def perf_paranoid_meaning(level: int) -> str:
    """What /proc/sys/kernel/perf_event_paranoid allows an unprivileged user (kernel.org perf-security)."""
    return ("every event" if level < 0 else "CPU-wide and uncore events, so power/energy-* counters" if level == 0
            else "own-process kernel and user events only: system-wide power/energy-* events need CAP_PERFMON or root" if level == 1
            else "own-process user-space events only: no energy events without CAP_PERFMON or root" if level == 2
            else "no events without CAP_PERFMON/CAP_SYS_ADMIN or root")

def counter_access() -> List[Dict[str, Any]]:
    """How this user can read energy counters on this host, one entry per path: {name, ok (None: absent on this host),
    detail, fix}. Covers powercap energy_uj per configured prefix (intel-rapl and amd zones), the MSR device with
    CAP_SYS_RAWIO, perf_event_paranoid and membership of the configured permission group."""
    import grp
    perm, out = load_config()["permissions"], []
    for pre in perm["powercap_prefixes"]:
        zones = sorted(Path(perm["powercap_dir"]).glob(f"{pre}*/energy_uj"))
        if not zones:
            out.append({"name": f"powercap {pre}", "ok": None, "detail": f"no {pre} zones in {perm['powercap_dir']}", "fix": None})
            continue
        denied = [z for z in zones if not os.access(z, os.R_OK)]
        out.append({"name": f"powercap {pre}", "ok": not denied, "fix": f"sudo codegreen init-sensors (adds a udev rule for group {perm['group']})" if denied else None,
                    "detail": f"{len(zones) - len(denied)}/{len(zones)} energy_uj zones readable" + (f"; denied: {denied[0]} ..." if denied else "")})
    msrs = sorted(Path("/dev/cpu").glob("*/msr"))
    if sys.platform == "linux":
        cap = int(next((ln.split()[1] for ln in Path("/proc/self/status").read_text().splitlines() if ln.startswith("CapEff")), "0"), 16)
        rawio = bool(cap >> 17 & 1)
        out.append({"name": "msr", "ok": None if not msrs else os.access(msrs[0], os.R_OK) and rawio,
                    "detail": (f"/dev/cpu/*/msr: {'absent (modprobe msr)' if not msrs else 'readable' if os.access(msrs[0], os.R_OK) else 'not readable'}"
                               f"; CAP_SYS_RAWIO {'held' if rawio else 'not held'}"), "fix": "modprobe msr, then run as root or grant CAP_SYS_RAWIO" if not rawio else None})
        para = Path("/proc/sys/kernel/perf_event_paranoid")
        if para.exists():
            lvl = int(para.read_text())
            out.append({"name": "perf_event_paranoid", "ok": lvl <= 0, "detail": f"{lvl}: allows {perf_paranoid_meaning(lvl)}",
                        "fix": "sysctl kernel.perf_event_paranoid=0 (root)" if lvl > 0 else None})
        try:
            gid = grp.getgrnam(perm["group"]).gr_gid
            out.append({"name": f"group {perm['group']}", "ok": gid in os.getgroups(), "fix": f"sudo usermod -aG {perm['group']} $USER, then log in again",
                        "detail": "member" if gid in os.getgroups() else "exists, current session is not a member"})
        except KeyError:
            out.append({"name": f"group {perm['group']}", "ok": None, "detail": "does not exist (sudo codegreen init-sensors creates it)", "fix": None})
        if not any(c["ok"] for c in out if c["name"] != f"group {perm['group']}") and (os.environ.get("SLURM_JOB_ID") or Path("/opt/slurm").exists()):
            out.append({"name": "shared cluster lockdown", "ok": False, "fix": "ask the cluster administrators for energy counter access (a node, partition or group that grants it)",
                        "detail": "no counter is readable on a scheduler-managed host: shared clusters usually lock RAPL and MSR access down for users"})
    return out

def _select_providers(env: Dict[str, str], sensors: Optional[List["SensorType"]], vcfg: Dict[str, Any]) -> None:
    """CODEGREEN_PROVIDERS for a measured child or this process: --sensors, else measurement.default_sensors; an
    inherited CODEGREEN_PROVIDERS is kept unless --sensors overrides it. Must run before the library initializes."""
    selection = providers_env([s.value for s in sensors] if sensors else None, vcfg)
    if sensors:
        env["CODEGREEN_PROVIDERS"] = selection
    elif selection:
        env.setdefault("CODEGREEN_PROVIDERS", selection)

class GpuWatch:
    """In-run evidence for default_sensors "auto": every gpu_metrics.series_interval_ms the library's NVML process list
    (nemb_gpu_processes_json: {"devices": {"<device>": [pid, ...]}, "errors": {"<source>": "<message>"}}, a device name
    being its energy domain name) is read, and only when it lists any PID is the run's process tree walked to intersect
    them. A library without the function, one that fails, a source reported in errors with no device, or a run shorter
    than one poll leaves the evidence unusable (usable False): the GPU then stays in the headline."""
    def __init__(self, lib=None):
        self.fn = getattr(lib, "nemb_gpu_processes_json", None) if lib else None
        self.polls, self.used, self.error, self.devices_seen = 0, {}, None, set()
        if self.fn:
            self.fn.argtypes = [ctypes.c_char_p, ctypes.c_int]
            self.fn.restype = ctypes.c_int
        self.poll_s = load_config()["gpu_metrics"]["series_interval_ms"] / 1000

    def __call__(self, root_pid: int) -> None:
        if not self.fn:
            return
        try:
            doc = json.loads(_read_nemb_json(self.fn, 4096))
        except (ValueError, TypeError, RuntimeError, OSError) as e:
            self.fn, self.error = None, str(e)
            return
        self.polls += 1
        self.devices_seen |= set(doc["devices"])
        if doc["errors"]:
            self.error = "; ".join(f"{k}: {v}" for k, v in doc["errors"].items())
        if not any(doc["devices"].values()):
            return
        try:
            tree = {root_pid, *(c.pid for c in psutil.Process(root_pid).children(recursive=True))}
        except psutil.NoSuchProcess:
            return
        for dom, pids in doc["devices"].items():
            if tree & set(pids):
                self.used.setdefault(dom, set()).update(tree & set(pids))

    @property
    def usable(self) -> bool:
        return bool(self.fn) and self.polls > 0 and bool(self.devices_seen or not self.error)

    def evidence(self) -> Dict[str, Any]:
        return {"source": "nemb_gpu_processes_json" if self.fn else "unavailable", "polls": self.polls, "usable": self.usable,
                "error": self.error, "devices_seen": sorted(self.devices_seen), "domains_used": {d: sorted(p) for d, p in self.used.items()}}

def sensors_policy(sensors, watch: Optional[GpuWatch], gpu: List[str]) -> Dict[str, Any]:
    """The headline-total policy of a command for its GPU domains (gpu). With default_sensors "auto" (and no --sensors) a
    GPU domain is left out of the headline only when the evidence covers it (the NVML source listed the device) and no
    process of the run used it (gpu_excluded). A domain the evidence does not cover (no library function, source
    errors, a run shorter than one poll, a vendor with no process source) stays in with a note
    (gpu_unverified): measured energy is never dropped on a guess. Every domain is measured and reported either way."""
    auto = not sensors and _measurement_cfg()["default_sensors"] == "auto"
    ev = watch.evidence() if watch else {"source": "unavailable", "polls": 0, "usable": False, "error": None, "devices_seen": [], "domains_used": {}}
    seen = set(ev["devices_seen"]) if ev["polls"] else set()
    excluded = [d for d in gpu if auto and d in seen and d not in ev["domains_used"]]
    unverified = [d for d in gpu if auto and d not in seen]
    return {"mode": "auto" if auto else "explicit", "gpu_excluded": excluded, "gpu_unverified": unverified, "gpu_evidence": ev}

def gpu_domains(domain_j: Dict[str, float]) -> List[str]:
    return [d for d, t in _domain_topology(domain_j).items() if t["kind"] == "gpu"]

def gpu_provider_domains(sampler: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    """GPU provider name -> its device domains (the counter_check keys of the provider facts)."""
    return {p["name"]: list(p["counter_check"]) for p in (sampler or {}).get("providers", []) if p["hardware_type"] == "gpu"}

def policy_gone(sampler: Optional[Dict[str, Any]], policy: Dict[str, Any], key: str = "gpu_excluded") -> set:
    """GPU providers all of whose device domains the sensors policy lists under key (gpu_excluded: left out of the headline
    energy; gpu_unverified: kept in it without evidence of use). A provider with a device outside the list stays:
    checkpoints carry energy per provider, not per domain."""
    return {p for p, doms in gpu_provider_domains(sampler).items() if doms and set(doms) <= set(policy[key])}
def without_providers_probe(probe: Dict[str, Any], names: Iterable[str]) -> Dict[str, Any]:
    """A probe block (the result block's `probe`) whose records and window markers leave out the named providers: the
    one exclusion for the sensors policy's GPUs, providers the window is too short for and lost providers."""
    gone = list(names)
    return {**probe, "sums": exclude_probe_providers(probe["sums"], gone), "window": exclude_providers(probe["window"], gone) if probe["window"] else None}


def headline_set(sampler: Optional[Dict[str, Any]], policy: Dict[str, Any]) -> Optional[set]:
    """The headline domains of the window verdict under the sensors policy (the one source: every domain of the sampler's
    providers but those of a GPU no process of the run used, and of a GPU with no evidence either way: a GPU is headline
    only with evidence of use or when selected with --sensors); None without a sampler."""
    return sampler_domains(sampler, policy_gone(sampler, policy) | policy_gone(sampler, policy, "gpu_unverified")) if sampler else None

def headline_domains(domains: Iterable[str], policy: Dict[str, Any]) -> List[str]:
    """The domains the headline energy counts under the sensors policy (the one source of the headline set, for the idle
    split and, through the sampler's domains, the window verdict)."""
    return [d for d in domains if d not in policy["gpu_excluded"]]

def sensor_warnings(validity: Optional[Dict[str, Any]], policy: Dict[str, Any], launch_warnings: Dict[str, str]) -> None:
    """Fold the sensors policy and the launcher's warnings into a validity block's warnings: GPU_EXCLUDED naming the
    left-out domains (replacing GPU_IN_TOTAL when no GPU domain remains in the total, with the evidence),
    GPU_EVIDENCE_UNAVAILABLE naming the domains kept for lack of evidence, and the launcher's own (AFFINITY_ESCAPED,
    SAMPLER_SHARES_WORKLOAD_CPUS)."""
    if validity is None:
        return
    w, ev = validity["warnings"], policy["gpu_evidence"]
    if policy["gpu_excluded"]:
        if not policy["gpu_unverified"] and not ev["domains_used"]:
            w.pop("GPU_IN_TOTAL", None)
        w["GPU_EXCLUDED"] = f"no process of the run used GPU domain(s) {policy['gpu_excluded']} (NVML process list); reported, not in the total (evidence: {ev})"
    if policy["gpu_unverified"]:
        w["GPU_EVIDENCE_UNAVAILABLE"] = (f"no process evidence for GPU domain(s) {policy['gpu_unverified']} ({ev['polls']} poll(s), source {ev['source']}, "
                                         f"error: {ev['error']}); kept in the total unless the window is too short to resolve it (WINDOW_BELOW_PROVIDER_RESOLUTION)")
    w.update(launch_warnings)

class _EnergyBackend:
    """Base class for CLI energy measurement backends.
    Open/closed: add new hardware support by subclassing and appending to _ENERGY_BACKENDS.
    No file I/O during measurement -- all data via in-memory APIs or pipes."""
    name: str = "unknown"
    priority: int = 0  # higher = preferred
    _quiet: bool = False
    _stdin_fh = None  # file handle bound by --stdin; rewound per measurement
    cores: str = ""  # --cores: the workload's CPUs
    log_dir: Optional[Path] = None  # full workload output is kept here when set
    watch: Optional[GpuWatch] = None  # in-run GPU process polling (default_sensors "auto")
    _launches = 0
    launch_warnings: Dict[str, str] = {}  # the launcher's warnings of every workload so far
    launcher = "local"  # the LAUNCHERS entry that runs a project workload
    def _stdin(self):
        if self._stdin_fh is None:
            return None
        self._stdin_fh.seek(0)
        return self._stdin_fh
    def _launch(self, command, timeout: Optional[float] = None) -> Launch:
        """One workload through the launcher; a timeout raises RuntimeError."""
        self._launches += 1
        res = launch(command, timeout=timeout, cores=self.cores, stdin=self._stdin(), capture=self._quiet or self.log_dir is not None,
                     tail_only=True, log_dir=self.log_dir, tag=f"run{self._launches}", poll_s=self.watch.poll_s if self.watch else None,
                     on_poll=self.watch)
        self.launch_warnings = {**self.launch_warnings, **res.warnings}
        if not self._quiet and self.log_dir is not None:  # --log-dir keeps the output in files; the console still shows it
            for path, out in ((res.stdout_path, sys.stdout), (res.stderr_path, sys.stderr)):
                if path:
                    with open(path, "rb") as f:
                        shutil.copyfileobj(f, out.buffer)
        if res.timed_out:
            raise RuntimeError(f"Command timed out after {timeout}s")
        return res
    @staticmethod
    def _check_exit(res: Launch) -> None:
        if res.returncode != 0:
            tail = res.tail()
            raise RuntimeError(f"Command failed (exit {res.returncode})" + (f": {tail}" if tail else ""))
    def is_available(self) -> bool: return False
    def measure(self, command: list, timeout: Optional[int] = None) -> tuple:
        """Returns (signed energy_joules, or None when the energy read failed; elapsed_seconds)."""
        raise NotImplementedError
    def sampler(self) -> Optional[Dict[str, Any]]:
        """Provider facts (ABI 4 sampler block) when the backend has them, else None."""
        return None
    def get_last_domain_breakdown(self) -> Dict[str, float]:
        """Joules per domain of the last measure(), empty when the backend reports only a total."""
        return {}
    def get_last_provider_energy(self) -> Dict[str, Dict[str, Any]]:
        """Per provider {energy_j, domains} of the last measure(), empty when the backend reports only a total."""
        return {}
    def wrap_command(self, cmd_str: str, energy_file: str, checkpoint_file: str) -> str:
        """Wrap a shell command for energy + checkpoint capture (project mode)."""
        return f"bash -c '{cmd_str} 2>{checkpoint_file}'"
    def parse_energy(self, energy_file: str) -> float:
        """Parse energy from output file (project mode only). Returns joules or 0."""
        return 0.0
    def _launch_project(self, cmd_str: str, cwd: str, env: dict, timeout: Optional[float]) -> Launch:
        res = launch(cmd_str, shell=True, cwd=cwd, env=env, timeout=timeout, cores=self.cores, sampler_in_child=True, log_dir=self.log_dir,
                     tag="project", poll_s=self.watch.poll_s if self.watch else None, on_poll=self.watch, launcher=self.launcher)
        self.launch_warnings = {**self.launch_warnings, **res.warnings}
        if res.timed_out:
            raise RuntimeError(f"project run timed out after {timeout}s")
        return res
    def run_project(self, cmd_str: str, cwd: str, checkpoint_file: str, env: dict, timeout: Optional[float] = None) -> tuple:
        """Run a project-mode command with stderr sent to checkpoint_file, stopped as a process group at timeout.
        Returns (Launch with bytes output, energy_joules, wall_seconds)."""
        energy_file = tempfile.NamedTemporaryFile(suffix='.txt', delete=False).name
        try:
            result = self._launch_project(self.wrap_command(cmd_str, energy_file, checkpoint_file), cwd, env, timeout)
            return result, self.parse_energy(energy_file), result.wall_s
        finally:
            os.unlink(energy_file)

class _NEMBBackend(_EnergyBackend):
    """In-process NEMB measurement via ctypes. Zero file I/O during measurement.
    Uses the same background polling + ring buffer architecture as fine-grained mode."""
    name = "NEMB (native energy measurement)"
    priority = 100
    _lib = None
    _quiet = False

    def _load(self):
        """The shared runtime loader (package-relative, CODEGREEN_LIB_PATH, system paths; NEMB_VERSION_MISMATCH on a
        library of another ABI or version). False when there is no library."""
        if self._lib is not None:
            return self._lib
        get_config_path()  # exports CODEGREEN_CONFIG: the library reads the same config file as this CLI
        self._lib = load_nemb_library() or False
        return self._lib

    def is_available(self) -> bool:
        """Providers initialize. nemb_probe checks that without starting the background sampler, which would
        otherwise keep polling (system-wide RAPL, NVML) in this process while a measured child runs."""
        lib = self._load()
        if not lib:
            return False
        probe = lib.nemb_probe if hasattr(lib, "nemb_probe") else lib.nemb_initialize
        probe.restype = ctypes.c_int
        return probe() > 0  # nemb_probe: usable provider count; nemb_initialize: 1 on success

    def provider_status(self, selection: Optional[str]) -> Dict[str, Any]:
        """NEMB's account of a provider selection (CODEGREEN_PROVIDERS syntax; None: every registered provider), made
        like nemb_probe without a sampler: {"providers": [{name, status, counter_group, detail}], "error"}."""
        lib, saved = self._load(), os.environ.pop("CODEGREEN_PROVIDERS", None)
        try:
            if selection:
                os.environ["CODEGREEN_PROVIDERS"] = selection
            lib.nemb_provider_status_json.argtypes = [ctypes.c_char_p, ctypes.c_int]
            return json.loads(_read_nemb_json(lib.nemb_provider_status_json, 4096))
        finally:
            os.environ.pop("CODEGREEN_PROVIDERS", None)
            if saved is not None:
                os.environ["CODEGREEN_PROVIDERS"] = saved

    def _init(self):
        lib = self._load()
        lib.nemb_initialize.restype = ctypes.c_int
        if lib.nemb_initialize() != 1:
            raise RuntimeError("NEMB failed to initialize its providers (see stderr)")
        return lib

    def sampler(self) -> Optional[Dict[str, Any]]:
        lib = self._init()
        lib.nemb_get_checkpoints_json.restype = ctypes.c_int
        lib.nemb_get_checkpoints_json.argtypes = [ctypes.c_char_p, ctypes.c_int]
        return json.loads(_read_nemb_json(lib.nemb_get_checkpoints_json, 1 << 16))["sampler"]

    def measure(self, command: list, timeout: Optional[int] = None) -> tuple:
        lib = self._init()
        lib.nemb_start_session.restype = ctypes.c_uint64
        lib.nemb_start_session.argtypes = [ctypes.c_char_p]
        lib.nemb_stop_session.restype = ctypes.c_int
        lib.nemb_stop_session.argtypes = [ctypes.c_uint64, ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_double)]

        sid = lib.nemb_start_session(b"run")
        start = time.perf_counter()
        try:
            result = self._launch(command, timeout)
            elapsed = time.perf_counter() - start
        except RuntimeError:
            energy, power = ctypes.c_double(0), ctypes.c_double(0)
            lib.nemb_stop_session(sid, ctypes.byref(energy), ctypes.byref(power))
            raise

        energy, power = ctypes.c_double(0), ctypes.c_double(0)
        ok = lib.nemb_stop_session(sid, ctypes.byref(energy), ctypes.byref(power))
        self._check_exit(result)
        self._last_domains, self._last_lost_domains, self._last_providers = self._domain_energy(lib)
        return (energy.value if ok else None, elapsed)

    @staticmethod
    def _domain_energy(lib) -> tuple:
        """(joules per domain, lost domains, per-provider {energy_j, domains}) of the last stopped session, signed. A null
        domain belongs to a provider that failed at a session boundary (PROVIDER_LOST): no value, never a zero. Empty when
        the library reports none."""
        out = []
        for call in (lib.nemb_get_domain_energy_json, lib.nemb_get_provider_energy_json):
            call.restype, call.argtypes = ctypes.c_int, [ctypes.c_char_p, ctypes.c_int]
            out.append(json.loads(_read_nemb_json(call, 4096) or "{}"))
        domains, providers = out
        return ({d: j for d, j in domains.items() if j is not None}, sorted(d for d, j in domains.items() if j is None), providers)

    def slow_sampler(self, interval_ms: int) -> Optional[int]:
        """Run path: sessions are synchronous boundary reads, so the background sampler only adds wakeups and NVML
        polls to the measured energy (about 5 W at idle). Widen the sampler period unless a selected provider
        integrates power from the samples at the run boundaries (provider fact boundary_source). Returns the period
        set, or None."""
        if any(p["boundary_source"] == "integrated_power" for p in self.sampler()["providers"]):
            return None
        lib = self._init()
        lib.nemb_set_measurement_interval_ms.argtypes = [ctypes.c_int]
        lib.nemb_set_measurement_interval_ms.restype = ctypes.c_int
        if lib.nemb_set_measurement_interval_ms(interval_ms) != 1:
            raise RuntimeError("nemb_set_measurement_interval_ms refused the run-path sampler interval")
        return interval_ms

    def get_last_domain_breakdown(self) -> dict:
        return getattr(self, '_last_domains', {})

    def get_last_lost_domains(self) -> List[str]:
        """Domains of the last measure() whose provider failed at a session boundary: no value, never a zero."""
        return getattr(self, '_last_lost_domains', [])

    def get_last_provider_energy(self) -> Dict[str, Dict[str, Any]]:
        """{provider: {energy_j (None when it failed at a boundary), domains}} of the last measure(): what `run` needs to
        leave a provider lost in any repetition out of every repetition."""
        return getattr(self, '_last_providers', {})

    def run_project(self, cmd_str: str, cwd: str, checkpoint_file: str, env: dict, timeout: Optional[float] = None) -> tuple:
        # Whole-run energy from an in-process NEMB session spanning the child,
        # the same path `codegreen run` uses; there is no energy file to parse.
        lib = self._init()
        lib.nemb_start_session.restype = ctypes.c_uint64
        lib.nemb_start_session.argtypes = [ctypes.c_char_p]
        lib.nemb_stop_session.restype = ctypes.c_int
        lib.nemb_stop_session.argtypes = [ctypes.c_uint64, ctypes.POINTER(ctypes.c_double), ctypes.POINTER(ctypes.c_double)]
        energy, power = ctypes.c_double(0), ctypes.c_double(0)
        sid = lib.nemb_start_session(b"project")
        start = time.perf_counter()
        try:
            result = self._launch_project(self.wrap_command(cmd_str, "", checkpoint_file), cwd, env, timeout)
        finally:
            wall = time.perf_counter() - start
            ok = lib.nemb_stop_session(sid, ctypes.byref(energy), ctypes.byref(power))
        if not ok or energy.value <= 0:
            raise RuntimeError(f"NEMB session returned no energy for project run ({wall:.2f}s)")
        self._last_domains, self._last_lost_domains, self._last_providers = self._domain_energy(lib)
        return result, energy.value, wall

class _PerfBackend(_EnergyBackend):
    name = "perf (Linux RAPL)"
    priority = 50
    def is_available(self) -> bool:
        import shutil
        return sys.platform == "linux" and shutil.which("perf") is not None
    def _events(self) -> str:
        import subprocess
        events = "power/energy-pkg/"
        try:
            r = subprocess.run(["perf", "list", "power"], capture_output=True, text=True, timeout=5)
            if "energy-ram" in r.stdout:
                events += ",power/energy-ram/"
        except Exception:
            pass
        return events
    def measure(self, command: list, timeout: Optional[int] = None) -> tuple:
        import time, tempfile, os
        with tempfile.NamedTemporaryFile(suffix='.txt', delete=False) as f:
            pf = f.name
        try:
            full = ["perf", "stat", "-e", self._events(), "-o", pf, "--"] + command
            start = time.perf_counter()
            self._check_exit(self._launch(full, timeout))
            elapsed = time.perf_counter() - start
            energy = self.parse_energy(pf)
            return (energy if energy > 0 else None, elapsed)
        finally:
            try: os.unlink(pf)
            except OSError: pass
    def wrap_command(self, cmd_str: str, perf_file: str, checkpoint_file: str) -> str:
        return f"perf stat -e {self._events()} -o {perf_file} -- bash -c '{cmd_str} 2>{checkpoint_file}'"
    def parse_energy(self, perf_file: str) -> float:
        import re
        try:
            content = open(perf_file).read()
            total = 0.0
            for m in re.finditer(r'([\d.,]+)\s+Joules', content):
                total += float(m.group(1).replace(',', ''))
            return total
        except Exception:
            return 0.0

class _PowermetricsBackend(_EnergyBackend):
    name = "powermetrics (macOS IOReport)"
    priority = 30
    def is_available(self) -> bool:
        import shutil
        return sys.platform == "darwin" and shutil.which("powermetrics") is not None
    def measure(self, command: list, timeout: Optional[int] = None) -> tuple:
        import subprocess, time, tempfile, os, re
        with tempfile.NamedTemporaryFile(suffix='.txt', delete=False) as f:
            pm_file = f.name
        proc = None
        try:
            proc = subprocess.Popen(
                ["sudo", "-n", "powermetrics", "--samplers", "cpu_power",
                 "-i", "100", "-o", pm_file],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            time.sleep(0.2)
            # Check if sudo failed immediately (password required)
            if proc.poll() is not None:
                stderr = (proc.stderr.read() or b"").decode(errors="replace").strip()
                if "password" in stderr.lower() or proc.returncode != 0:
                    raise RuntimeError("powermetrics requires sudo. Run: sudo codegreen run ...")
            start = time.perf_counter()
            self._check_exit(self._launch(command, timeout))
            elapsed = time.perf_counter() - start
            time.sleep(0.3)
            proc.terminate()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired: proc.kill()
            mw_samples = []
            try:
                for line in open(pm_file):
                    if "Combined Power" in line or "CPU Power" in line:
                        m = re.search(r'(\d+)\s*mW', line)
                        if m: mw_samples.append(int(m.group(1)))
            except Exception:
                pass
            if mw_samples:
                return ((sum(mw_samples) / len(mw_samples) / 1000.0) * elapsed, elapsed)
            return (None, elapsed)
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=3)
                except subprocess.TimeoutExpired: proc.kill()
            try: os.unlink(pm_file)
            except OSError: pass
    def wrap_command(self, cmd_str: str, perf_file: str, checkpoint_file: str) -> str:
        return f"bash -c '{cmd_str} 2>{checkpoint_file}'"

class _TimeOnlyBackend(_EnergyBackend):
    name = "time-only (no energy)"
    def is_available(self) -> bool: return True
    def measure(self, command: list, timeout: Optional[int] = None) -> tuple:
        start = time.perf_counter()
        self._check_exit(self._launch(command, timeout))
        return (None, time.perf_counter() - start)

_ENERGY_BACKENDS = [_NEMBBackend(), _PerfBackend(), _PowermetricsBackend(), _TimeOnlyBackend()]

def _get_energy_backend() -> _EnergyBackend:
    """Auto-detect best available energy backend, sorted by priority.
    NEMB (100) > perf (50) > powermetrics (30) > time_only (0).
    Extensible: add new backends to _ENERGY_BACKENDS."""
    for b in sorted(_ENERGY_BACKENDS, key=lambda x: x.priority, reverse=True):
        if b.is_available():
            return b
    return _TimeOnlyBackend()

_NEMB_RESULT_START = "--- CODEGREEN_RESULT_START ---"

_NEMB_RESULT_END = "--- CODEGREEN_RESULT_END ---"

def _nemb_result_block(stdout: str) -> Dict[str, Any]:
    """The NEMB result block on stdout ({} when there is none). The language runtime and NEMB's own atexit may
    both print the same data, so the block with the most measurements is used, never a sum. Malformed JSON raises."""
    blocks = [json.loads(chunk.split(_NEMB_RESULT_END, 1)[0]) for chunk in stdout.split(_NEMB_RESULT_START)[1:]]
    return max(blocks, key=lambda b: (len(b.get("measurements", [])), "validity" in b), default={})

def nemb_result_blocks(stdout: str) -> List[Dict[str, Any]]:
    """Every NEMB result block on stdout, one per measured process (a process's runtime and its NEMB atexit may print the
    same data twice: blocks of equal measurements, validity and sampler are one)."""
    seen, out = set(), []
    for chunk in stdout.split(_NEMB_RESULT_START)[1:]:
        b = json.loads(chunk.split(_NEMB_RESULT_END, 1)[0])
        key = json.dumps([b.get("measurements"), b.get("sampler")], sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(b)
    return out

def _nemb_checkpoint_events(stdout: str, known_ids) -> list:
    """Per-event checkpoints from the NEMB result block on stdout (C/C++/Python runtimes)."""
    return _checkpoint_events(_nemb_result_block(stdout).get("measurements", []), known_ids)

def _device_sync_count(stdout: str) -> int:
    """Device synchronisations the Python runtime performed, from its result block."""
    return sum(json.loads(chunk.split(_NEMB_RESULT_END, 1)[0]).get("device_sync", {}).get("syncs", 0)
               for chunk in stdout.split(_NEMB_RESULT_START)[1:])


def report_clock() -> tuple:
    """(UTC start, local start, monotonic start) of a command, for report_meta."""
    return _iso_utc_now(), _iso_local_now(), time.monotonic()

def nemb_abi_version() -> int:
    """ABI version of the loaded NEMB library, 0 without one."""
    lib = _NEMBBackend()._load()
    if not lib:
        return 0
    lib.nemb_abi_version.restype = ctypes.c_int
    return lib.nemb_abi_version()

def report_meta(schema: str, clock: tuple, quality: str = "ok", domains: Optional[Dict[str, float]] = None,
                extras: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The meta block of a measure, project or run document (schema: its report.schemas key), including the NEMB ABI."""
    return build_meta_block(run_id=uuid.uuid4().hex[:12], started_at_iso=clock[0], ended_at_iso=_iso_utc_now(),
                            started_at_local_iso=clock[1], ended_at_local_iso=_iso_local_now(),
                            duration_total_s=time.monotonic() - clock[2], hostname=socket.gethostname(),
                            nemb_abi_version=nemb_abi_version(), measurement_quality=quality,
                            domain_support="full" if domains else "none", domains=domains, extras=extras, schema=schema)
