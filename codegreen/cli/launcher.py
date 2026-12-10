"""Runtime locations, child-process launch environment and the one workload launcher shared by run, measure, project
and validate."""

import contextlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import functools
import psutil
try:
    import resource
except ImportError:  # Windows has no resource module: a local launch then reports no CPU accounting
    resource = None
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Dict, List, Tuple, Union
import typer
from codegreen.analysis.metrics import Availability, Registry
from codegreen.cli.common import child_env, load_config
from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as runtime
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _CgroupAttributor

def _get_runtime_path() -> Optional[Path]:
    """Get path to runtime module directory"""
    pkg_root = Path(__file__).resolve().parent.parent
    runtime_paths = [
        pkg_root / "instrumentation" / "language_runtimes" / "python",
        pkg_root / "bin" / "runtime",
        pkg_root.parent / "bin" / "runtime",
    ]
    for path in runtime_paths:
        if path.exists() and (path / "codegreen_runtime.py").exists():
            return path
    return None

def ensure_runtime_available() -> bool:
    """Ensure the Python runtime module is available."""
    return _get_runtime_path() is not None

def _get_c_runtime_paths(language: str = "c") -> tuple:
    """Get include path and lib path for C/C++ runtime."""
    pkg_root = Path(__file__).resolve().parent.parent
    repo_root = pkg_root.parent
    include_path = _get_runtime_source_dir() / language
    for candidate in [repo_root / "lib", repo_root / "build" / "lib", pkg_root / "lib"]:
        if candidate.exists() and any(candidate.glob("libcodegreen-nemb*")):
            pkg_rt = candidate / "runtime" / language
            if pkg_rt.exists():
                include_path = pkg_rt
            return include_path, candidate
    return include_path, repo_root / "lib"

def _get_runtime_source_dir() -> Path:
    """Get path to language_runtimes directory."""
    return Path(__file__).resolve().parent.parent / "instrumentation" / "language_runtimes"

def _cpuset_size(cores: str) -> int:
    """CPUs in a taskset -c list ("0-7", "2,3"); the inherited affinity when empty."""
    if not cores:
        return len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    return sum(int(hi or lo) - int(lo) + 1 for lo, _, hi in (p.partition("-") for p in cores.split(",")))

def _runtime_env(proj_cfg: dict) -> Dict[str, str]:
    """project_config.runtime_injection.env of a language config. A value "{config:a.b.c}" is that key of the active
    config, so a setting the injected runtime shares with NEMB (the RAPL zone rule) has one source."""
    cfg = load_config()
    return {k: str(functools.reduce(lambda d, key: d[key], v[8:-1].split("."), cfg)) if v.startswith("{config:") else v
            for k, v in proj_cfg.get("runtime_injection", {}).get("env", {}).items()}

def _rewrite_instrumented_for_standalone(code: str, rt_cfg: dict) -> str:
    """Rewrite instrumented code to use standalone runtime instead of JNI runtime."""
    rewrites = rt_cfg.get("import_rewrite", {})
    if rewrites:
        code = code.replace(rewrites.get("from", ""), rewrites.get("to", ""))
    rewrites = rt_cfg.get("checkpoint_rewrite", {})
    if rewrites:
        code = code.replace(rewrites.get("from", ""), rewrites.get("to", ""))
    return code


@dataclass
class Launch:
    """A finished workload: exit status, whether the launcher stopped it at the timeout, wall seconds and the full
    captured output (bytes; empty when not captured; the last launcher.tail_bytes with tail_only), and the launcher's own
    warnings (AFFINITY_ESCAPED). With a log directory the same output stays in stdout_path and
    stderr_path (stderr_path is None when merged into stdout). cpu_ns is the CPU time the workload consumed (the children's
    rusage; for a container its cgroup's cumulative CPU as of the last poll, so a lower bound within one poll), None when
    not measurable; launcher the launcher's name, path_map its {path in the workload: host path} and pid_map {pid in the
    workload: host pid}."""
    returncode: int
    timed_out: bool
    wall_s: float
    stdout: bytes = b""
    stderr: bytes = b""
    stdout_path: Optional[Path] = None
    stderr_path: Optional[Path] = None
    warnings: Dict[str, str] = field(default_factory=dict)
    cpu_ns: Optional[int] = None
    launcher: str = "local"
    path_map: Dict[str, str] = field(default_factory=dict)
    pid_map: Dict[int, int] = field(default_factory=dict)

    def tail(self, lines: Optional[int] = None) -> str:
        """The last lines of stderr (else stdout) and, when logged, the log path: what a console shows for a failed
        workload (the full text is in the log)."""
        n = lines if lines is not None else load_config()["measurement"]["launcher"]["tail_lines"]
        text = (self.stderr or self.stdout).decode("utf-8", errors="replace").strip().splitlines()[-n:]
        log = self.stderr_path or self.stdout_path
        return "\n".join(text + ([f"full log: {log}"] if log else []))

def timeout_s(section: str, key: str, override: Optional[float] = None) -> Optional[float]:
    """A workload timeout in seconds: the command-line override, else measurement.<section>.<key> (null = none)."""
    return override if override is not None else load_config()["measurement"][section][key]

_ALLOWED: Optional[set] = None  # this process's allowed CPUs before confine_parent narrowed them
_SAMPLER_NOTE = ""  # why export_cores left this process's own sampler unpinned (sampler_cpu), "" when it is pinned or not wanted pinned

def allowed_cpus() -> set:
    return set(_ALLOWED if _ALLOWED is not None else os.sched_getaffinity(0) if hasattr(os, "sched_getaffinity") else range(os.cpu_count() or 1))

def cpu_list(spec: str) -> List[int]:
    """CPUs of a taskset-style list such as "0-7,9"."""
    return sorted({c for part in spec.split(",") for lo, _, hi in [part.partition("-")] for c in range(int(lo), int(hi or lo) + 1)})

def parse_cores(spec: str) -> List[int]:
    """CPUs of --cores; each must be one this process may run on."""
    cpus = cpu_list(spec)
    if not cpus or not set(cpus) <= allowed_cpus():
        raise ValueError(f"--cores {spec!r}: CPUs must be a non-empty subset of the allowed CPUs {sorted(allowed_cpus())}")
    return cpus

def sampler_cpu(cores: List[int]) -> Tuple[Optional[int], str]:
    """(CPU NEMB's sampler runs on while the workload is pinned to cores, why it could not be pinned): the native
    library's rule (measurement.nemb.coordinator.sampler_cpu, resolve_sampler_cpu), implemented once here for the child
    mask. An int is that CPU, "auto" the first CPU this process may use outside cores, null leaves the sampler unpinned
    (None, ""). A CPU this process may not use, one that is the workload's only CPU, or no free CPU degrade to unpinned
    with a reason (SAMPLER_SHARES_WORKLOAD_CPUS), never fatal; any other value fails."""
    want = load_config()["measurement"]["nemb"]["coordinator"]["sampler_cpu"]
    if want is not None and want != "auto" and (not isinstance(want, int) or isinstance(want, bool) or want < 0):
        raise ValueError(f"measurement.nemb.coordinator.sampler_cpu is {want!r}: use a CPU number, \"auto\" or null (no sampler pin)")
    allowed = allowed_cpus()
    if want is None:
        return None, ""
    if want == "auto":
        free = sorted(allowed - set(cores))
        return (free[0], "") if free else (None, f"sampler_cpu auto: every allowed CPU is in the workload CPUs {cores}")
    if want not in allowed:
        return None, f"sampler_cpu {want} is not in the process's allowed CPUs"
    if allowed & set(cores) <= {want}:
        return None, f"sampler_cpu {want} is the only allowed CPU of the workload CPUs {cores}"
    return want, ""

def self_pins(text: str) -> List[tuple]:
    """(command, CPUs or None) of every pin command (measurement.launcher.pin_commands) at a command-word position of a
    shell command line: argv[0]'s basename of each simple command after variable assignments, also inside `sh -c '...'`.
    CPUs is None when the mask is not readable (a numactl node list, a hex mask, pid mode -p, a quoting error). A pin
    command named only as an argument is not a pin; one behind a wrapper (env, sudo) is not found: the runtime
    AFFINITY_ESCAPED check covers what the text does not show."""
    cfg = load_config()["measurement"]["launcher"]
    lex = shlex.shlex(text, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return [(n, None) for n in cfg["pin_commands"] if re.search(rf"(^|[\s;&|(])(\S*/)?{re.escape(n)}\s", text + " ")]
    found, cmd = [], []
    for tok in tokens + [";"]:
        if not set(tok) <= set("();|&<>"):
            cmd.append(tok)
            continue
        words, cmd = [w for w in cmd if not re.match(r"\w+=", w)], []
        name = os.path.basename(words[0]) if words else ""
        if name in cfg["shells"] and "-c" in words and words.index("-c") + 1 < len(words):
            found += self_pins(words[words.index("-c") + 1])
        elif name in cfg["pin_commands"]:
            mask = None
            if "-p" not in words and "--pid" not in words:
                for i, w in enumerate(words[1:], 1):
                    for f in cfg["pin_commands"][name]:
                        val = (words[i + 1] if i + 1 < len(words) else None) if w == f else (w[len(f):].lstrip("=") if w.startswith(f + "=") or (not f.startswith("--") and w.startswith(f)) else None)
                        try:
                            mask = cpu_list(val) if val else mask
                        except ValueError:
                            pass
            found.append((name, mask))
    return found

def export_cores(cores: str, command_text: str = "") -> str:
    """Validate --cores and export CODEGREEN_SAMPLER_CPU for this process's own library: the CPU the rule (sampler_cpu) finds,
    else "off" (the reason, if any, is a launch warning, SAMPLER_SHARES_WORKLOAD_CPUS). CODEGREEN_WORKLOAD_CPUS is never exported
    here: it would make the library narrow this process's own threads to the workload CPUs (launch() gives it to children
    only; confine_parent moves this process off them). The workload is always pinned to --cores by launch(); a command that
    itself pins to another readable mask is refused (two masks, one silently wins), anything else it does to affinity is caught
    by the AFFINITY_ESCAPED check while it runs. Returns cores."""
    try:
        cpus = parse_cores(cores)
        cpu, why = sampler_cpu(cpus)
        pin_argv(cores)
    except (ValueError, RuntimeError) as e:
        raise typer.BadParameter(str(e), param_hint="--cores")
    for name, mask in self_pins(command_text):
        if mask is not None and mask != cpus:
            raise typer.BadParameter(f"the command already pins CPUs with {name} to {mask}, not to --cores {cores}: remove that pin and pass --cores instead",
                                     param_hint="--cores")
    global _ALLOWED, _SAMPLER_NOTE
    _ALLOWED, _SAMPLER_NOTE = allowed_cpus(), why  # before confine_parent narrows this process
    os.environ["CODEGREEN_SAMPLER_CPU"] = "off" if cpu is None else str(cpu)
    return cores

def own_sampler_tid() -> int:
    """OS thread id of the NEMB sampler thread of this process (-1 when it runs none), through the library handle the runtime
    client or the NEMB backend already loaded: nothing is loaded here."""
    from codegreen.cli.backends import _ENERGY_BACKENDS, _NEMBBackend
    client = runtime._nemb_client
    lib = (client.lib if client is not None else None) or next((b._lib for b in _ENERGY_BACKENDS if isinstance(b, _NEMBBackend) and b._lib), None)
    return lib.nemb_sampler_tid() if lib and hasattr(lib, "nemb_sampler_tid") else -1

def confine_parent(cores: str) -> None:
    """Move every thread of this process off --cores and off the sampler's CPU (CODEGREEN_SAMPLER_CPU) except the library's
    sampler thread (nemb_sampler_tid), which keeps the CPU the library pinned it to, so no CodeGreen thread competes with the
    workload or the sampler. With no CPU left outside both the sampler's CPU is shared (the library reports it); with none
    outside --cores this is a no-op (--cores is every allowed CPU)."""
    global _ALLOWED
    allowed, workload = allowed_cpus(), set(parse_cores(cores))
    pinned = os.environ.get("CODEGREEN_SAMPLER_CPU", "")
    rest = allowed - workload - ({int(pinned)} if pinned.isdigit() else set()) or allowed - workload
    if not rest or not hasattr(os, "sched_setaffinity"):
        return
    sampler = own_sampler_tid()
    _ALLOWED = allowed
    for tid in map(int, os.listdir("/proc/self/task")):
        if tid != sampler:
            with contextlib.suppress(ProcessLookupError):  # a thread that exited since the listing
                os.sched_setaffinity(tid, rest)

def pin_argv(cores: str) -> List[str]:
    """The pinning command prefix (measurement.launcher.pin_command) for a CPU list."""
    argv = [a.format(cores=cores) for a in load_config()["measurement"]["launcher"]["pin_command"]]
    if not shutil.which(argv[0]):
        raise RuntimeError(f"--cores needs {argv[0]} on PATH (Linux util-linux); it is not available on {sys.platform}")
    return argv

def group_alive(proc: subprocess.Popen) -> bool:
    """True while any process of the workload's group exists (zombies included until reaped)."""
    proc.poll()
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        return False
    return True

def stop_group(proc: subprocess.Popen, grace_s: float) -> None:
    """Stop a workload and everything it started: SIGTERM to its process group, SIGKILL to what is left after grace_s
    (Windows: CTRL_BREAK, then taskkill /T /F). The group is the workload's own session, so nothing outside it is
    signalled. A daemon that left the group (setsid) is found through the process tree seen before the kill and killed
    too; one already re-parented to init is out of reach."""
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            proc.wait(grace_s)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        return
    try:
        tree = psutil.Process(proc.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        tree = []
    try:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            deadline = time.monotonic() + grace_s
            while group_alive(proc) and time.monotonic() < deadline:
                time.sleep(0.02)
    except BaseException:  # a second Ctrl-C while the grace runs out: the group is killed now, not left running
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    finally:
        for p in tree:
            with contextlib.suppress(psutil.NoSuchProcess):
                p.kill()
        proc.wait()

def thread_masks(pid: int) -> List[set]:
    """Allowed CPUs of every thread of a process (Linux /proc Cpus_allowed_list), [] when it is gone."""
    out = []
    try:
        files = list(Path(f"/proc/{pid}/task").glob("*/status"))
    except OSError:  # gone between the listing and the read (Python < 3.12 raises here)
        return out
    for f in files:
        try:
            line = next(ln for ln in f.read_text().splitlines() if ln.startswith("Cpus_allowed_list:"))
        except (OSError, StopIteration):
            continue
        out.append(set(cpu_list(line.split(":", 1)[1].strip())))
    return out

@dataclass
class Prepared:
    """A workload command as a launcher runs it: what to execute, where the container's paths live on the host, and the
    accounting the launcher keeps while it runs (poll(host_root_pid) each poll period, cpu() and pids() afterwards)."""
    cmd: Union[str, List[str]]
    shell: bool
    cwd: Optional[str]
    env: Dict[str, str]
    pinned: bool = False
    path_map: Dict[str, str] = field(default_factory=dict)
    poll: Optional[Callable[[int], None]] = None
    cpu: Callable[[], Optional[int]] = lambda: None
    pids: Callable[[], Dict[int, int]] = lambda: {}


class LocalLauncher:
    """The workload runs on the host; its CPU is the children's rusage."""
    name = "local"

    def probe(self) -> Availability:
        return Availability(self.name, True)

    def prepare(self, cmd, shell, cwd, env, cores, name) -> Prepared:
        if resource is None:
            return Prepared(cmd, shell, cwd, env)
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        def cpu() -> int:
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            return round((after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime) * 1e9)
        return Prepared(cmd, shell, cwd, env, cpu=cpu)


class DockerLauncher:
    """The workload runs in `launchers.docker.image`: the sampler runs in the container with it, while energy is measured on
    the host (RAPL is host-wide, so NEMB stays in the CLI process). The working directory is mounted read-write and every
    `mounts` entry (`host[:container][:ro|rw]`, read-only and the same path by default) so sampler binaries and output
    directories resolve unchanged; a mount at another path is a path_map entry (the sampler's container paths are mapped
    back to host paths). --cores becomes --cpuset-cpus. CPU is read from the container's cgroup (v2 cpu.stat or v1
    cpuacct.usage) while it runs."""
    name = "docker"

    def __init__(self):
        self.cfg = lambda: load_config()["launchers"]["docker"]

    def probe(self, sampler_paths: Optional[List[str]] = None) -> Availability:
        """Why the launcher cannot run a workload: no docker binary, a daemon that does not answer, no image configured or
        present, or a sampler binary no mount makes visible in the container."""
        c = self.cfg()
        if not shutil.which(c["binary"]):
            return Availability(self.name, False, f"{c['binary']} not on PATH")
        if not c["image"]:
            return Availability(self.name, False, "launchers.docker.image is empty")
        for sub, why in ((["info"], "the docker daemon does not answer"), (["image", "inspect", c["image"]], f"image {c['image']!r} is not present locally")):
            if subprocess.run([c["binary"], *sub], capture_output=True).returncode:
                return Availability(self.name, False, why)
        seen = [m[0] for m in self.mounts()]
        hidden = [p for p in sampler_paths or [] if not any(p == h or p.startswith(h.rstrip("/") + "/") for h in seen)]
        if hidden:
            return Availability(self.name, False, f"sampler path(s) {hidden} are not mounted into the container: add them to launchers.docker.mounts")
        return Availability(self.name, True, details={"image": c["image"]})

    def mounts(self, cwd: Optional[str] = None) -> List[tuple]:
        """[(host path, container path, mode)] of the configured mounts, then the working directory (read-write)."""
        out = []
        for spec in self.cfg()["mounts"]:
            host, *rest = os.path.expanduser(spec).split(":")
            mode = rest.pop() if rest and rest[-1] in ("ro", "rw") else "ro"
            out.append((host, rest[0] if rest else host, mode))
        return out + ([(cwd, cwd, "rw")] if cwd else [])

    def prepare(self, cmd, shell, cwd, env, cores, name) -> Prepared:
        c = self.cfg()
        argv = [c["binary"], "run", "--rm", "--name", name, "--network", c["network"]]
        if c["user"] == "host":
            argv += ["--user", f"{os.getuid()}:{os.getgid()}"]
        if cores:
            argv += ["--cpuset-cpus", ",".join(map(str, cpu_list(cores)))]
        for cap in c["cap_add"]:
            argv += ["--cap-add", cap]
        for opt in c["security_opt"]:
            argv += ["--security-opt", opt]
        mounts = self.mounts(cwd)
        for host, cont, mode in mounts:
            argv += ["-v", f"{host}:{cont}:{mode}"]
        sent = {k: v for k, v in env.items() if k in c["env_pass"] or os.environ.get(k) != v}
        for k, v in sent.items():
            argv += ["-e", f"{k}={v}"]
        if cwd:
            argv += ["-w", cwd]
        argv += [c["image"], *(["sh", "-c", cmd] if shell else cmd)]
        state: Dict[str, Any] = {"cg": None, "last": None, "pids": {}}

        def poll(_root: int) -> None:
            if state["cg"] is None:
                got = subprocess.run([c["binary"], "inspect", "-f", "{{.State.Pid}}", name], capture_output=True, text=True)
                init = int(got.stdout.strip() or 0) if got.returncode == 0 else 0
                if not init:
                    return
                state["cg"] = _CgroupAttributor(init, "auto", load_config()["monitor"]["attribution"])
                if state["cg"].resolve() == "cpu_percent":
                    raise RuntimeError(f"container {name}: no cgroup v1 or v2 CPU accounting for its init process {init}")
                state["init"] = init
            usec = state["cg"]._read_cgroup_usec()
            state["last"] = usec if usec is not None else state["last"]
            for p in [psutil.Process(state["init"]), *psutil.Process(state["init"]).children(recursive=True)]:
                nspid = next((ln.split()[1:] for ln in Path(f"/proc/{p.pid}/status").read_text().splitlines() if ln.startswith("NSpid:")), [])
                if nspid:
                    state["pids"][int(nspid[-1])] = p.pid
        path_map = {cont: host for host, cont, _ in mounts if host != cont}
        return Prepared(argv, False, None, dict(os.environ), True, path_map, poll, lambda: None if state["last"] is None else state["last"] * 1000, lambda: dict(state["pids"]))


LAUNCHERS: Registry = Registry("launcher")
LAUNCHERS.register(LocalLauncher())
LAUNCHERS.register(DockerLauncher())


def read_output(path: Optional[Path], tail_only: bool) -> bytes:
    if not path:
        return b""
    if not tail_only:
        return path.read_bytes()
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - load_config()["measurement"]["launcher"]["tail_bytes"]))
        return f.read()

def launch(cmd: Union[str, List[str]], *, shell: bool = False, cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None,
           timeout: Optional[float] = None, cores: str = "", sampler_in_child: bool = False, stdin=None, capture: bool = True,
           merge: bool = False, tail_only: bool = False, log_dir: Optional[Path] = None, tag: str = "workload",
           poll_s: Optional[float] = None, on_poll: Optional[Callable[[int], None]] = None, launcher: str = "local",
           unpinned_argc: int = 0) -> Launch:
    """Start a workload in its own session (environment: env or this process's, with this process's own CODEGREEN_RUN_ID so a
    measurement session in this process never lists its own child as a competing one; the one place a child's environment is built) and wait for it, stopping its whole process group at timeout seconds (None:
    no limit), on any exception (Ctrl-C included) and, with launcher.kill_group_after_exit, on leftover background
    processes after a normal exit. cores pins it through the configured pin command, plus the sampler CPU when the
    NEMB library lives in the workload (sampler_in_child) and the command does not pin itself; only then are
    CODEGREEN_WORKLOAD_CPUS and CODEGREEN_SAMPLER_CPU exported to it, else CODEGREEN_SAMPLER_CPU=off (note
    SAMPLER_SHARES_WORKLOAD_CPUS when a library in a self-pinning command loses its sampler pin). While it runs every
    thread's allowed CPUs are checked (warning AFFINITY_ESCAPED). Output goes to files, never pipes,
    so a grandchild holding a pipe cannot hang the wait: log_dir/<tag>.stdout and <tag>.stderr when given, else
    temporary files (always removed); capture=False inherits the console, merge folds stderr into stdout, tail_only
    returns just the last launcher.tail_bytes of each stream (the log files hold all). on_poll(root_pid) runs every
    poll_s seconds while the workload lives. launcher names the LAUNCHERS entry that runs it (local, docker): a container
    is pinned by its cpuset instead of the pin command, and its affinity is not checked from the host. unpinned_argc leading
    words of a list command are a wrapper the pin does not reach (a sampler such as py-spy that starts the workload): the pin
    prefix goes after them, so the wrapper runs on this process's own CPUs outside --cores and its energy is not the workload's,
    and the wrapper itself is not affinity-checked."""
    cfg = load_config()["measurement"]["launcher"]
    prep = LAUNCHERS.get(launcher).prepare(cmd, shell, cwd, dict(env if env is not None else os.environ), cores, f"{load_config()['launchers']['name_prefix']}-{os.getpid()}-{time.monotonic_ns()}")
    cmd, shell, cwd, env = prep.cmd, prep.shell, prep.cwd, prep.env
    cpus = parse_cores(cores) if cores else []
    cpu, shares = sampler_cpu(cpus) if cores else (None, "")
    env = child_env(env)
    notes: Dict[str, str] = {}
    allowed = set(cpus)
    if cores and prep.pinned:
        env.pop("CODEGREEN_WORKLOAD_CPUS", None)
        env["CODEGREEN_SAMPLER_CPU"] = "off"
    elif cores:
        inner = bool(self_pins(cmd if shell else shlex.join(cmd)))
        if sampler_in_child and cpu is not None and not inner:
            allowed.add(cpu)
            env.update(CODEGREEN_WORKLOAD_CPUS=cores, CODEGREEN_SAMPLER_CPU=str(cpu))
        else:  # the library in the workload could not pin a sampler outside a mask that is exactly the workload's CPUs
            env.pop("CODEGREEN_WORKLOAD_CPUS", None)
            env["CODEGREEN_SAMPLER_CPU"] = "off"
            why = "the command pins itself, with no CPU left for the sampler" if cpu is not None else shares
            if sampler_in_child and why:
                notes["SAMPLER_SHARES_WORKLOAD_CPUS"] = f"{why}: its NEMB sampler is left unpinned and shares the workload CPUs {cores}"
        prefix = pin_argv(",".join(map(str, sorted(allowed))))
        if shell:  # the waiting shell is pinned too, not only the command inside its string
            cmd, shell = prefix + ["/bin/sh", "-c", cmd], False
        else:
            cmd = [*cmd[:unpinned_argc], *prefix, *cmd[unpinned_argc:]]
        if _SAMPLER_NOTE and own_sampler_tid() > 0:
            notes.setdefault("SAMPLER_SHARES_WORKLOAD_CPUS", f"{_SAMPLER_NOTE}: this process's NEMB sampler is left unpinned and shares the workload CPUs {cores}")
    paths: List[Optional[Path]] = [None, None]
    temp: List[Path] = []
    files: list = []
    suspects, escaped = set(), set()

    def poll(pid: int) -> None:
        if prep.poll:
            prep.poll(pid)
        if cores and sys.platform == "linux" and not prep.pinned:
            try:
                tree = [pid, *(c.pid for c in psutil.Process(pid).children(recursive=True))]
            except psutil.NoSuchProcess:
                tree = []
            for q in tree[1 if unpinned_argc else 0:]:
                if any(not m <= allowed for m in thread_masks(q)):  # a thread widening its own mask (JVM, OpenMP) counts
                    (escaped if q in suspects else suspects).add(q)  # one poll of grace: a fork before its pin applies
        if on_poll:
            on_poll(pid)

    try:
        if capture:
            if log_dir:
                log_dir = Path(log_dir).expanduser()
                log_dir.mkdir(parents=True, exist_ok=True)
                paths = [log_dir / f"{tag}.stdout", None if merge else log_dir / f"{tag}.stderr"]
            else:
                for i in range(1 if merge else 2):
                    fd, name = tempfile.mkstemp(prefix="codegreen_out_")
                    os.close(fd)
                    temp.append(Path(name))
                    paths[i] = temp[-1]
            files = [open(p, "wb") if p else None for p in paths]
        out_f, err_f = files if files else (None, None)
        kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, shell=shell, cwd=cwd, env=env, stdin=stdin, stdout=out_f,
                                stderr=err_f if err_f else (subprocess.STDOUT if capture and merge else None), **kw)
        timed_out, deadline = False, None if timeout is None else t0 + timeout
        every = (poll_s or cfg["poll_s"]) if (on_poll or cores or prep.poll) else None
        try:
            while True:
                waits = [w for w in (every, None if deadline is None else deadline - time.monotonic()) if w is not None]
                try:
                    proc.wait(max(min(waits), 0) if waits else None)
                    break
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        stop_group(proc, cfg["grace_s"])
                        timed_out = True
                        break
                    poll(proc.pid)
            if not timed_out and cfg["kill_group_after_exit"] and sys.platform != "win32" and group_alive(proc):
                stop_group(proc, cfg["grace_s"])
        except BaseException:
            stop_group(proc, cfg["grace_s"])
            raise
        wall = time.monotonic() - t0
        for f in files:
            if f:
                f.close()
        return Launch(proc.returncode, timed_out, wall, read_output(paths[0], tail_only), read_output(paths[1], tail_only),
                      paths[0] if log_dir and capture else None, paths[1] if log_dir and capture else None,
                      {**notes, **({"AFFINITY_ESCAPED": f"process(es) {sorted(escaped)} of the workload ran outside its CPUs {sorted(allowed)}: "
                                    "the run was not confined to --cores"} if escaped else {})},
                      prep.cpu(), launcher, prep.path_map, prep.pids())
    finally:
        for f in files:
            if f and not f.closed:
                f.close()
        for p in temp:
            p.unlink(missing_ok=True)
