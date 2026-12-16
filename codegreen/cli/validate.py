"""The validate, measure-workload and benchmark commands."""

import json
import math
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Annotated, Tuple
import typer
from rich.table import Table
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _domain_topology, _measurement_cfg, run_validity
from codegreen.cli.backends import _TimeOnlyBackend, _get_energy_backend, _select_providers, headline_domains, report_clock, report_meta
from codegreen.cli.common import console, load_config
from codegreen.cli.launcher import launch

PROGRAMS_DIR = Path(__file__).resolve().parent.parent / "validation" / "programs"
PASS, FAIL, PARTIAL, UNINFORMATIVE, UNAVAILABLE = "PASS", "FAIL", "PARTIAL", "UNINFORMATIVE", "UNAVAILABLE"
TRUTH_ENV = "CODEGREEN_VALIDATE_TRUTH"

class CliTimeout(TimeoutError):
    """A `codegreen` invocation that exceeded validate.timeout_s, carrying the output it had written."""
    def __init__(self, msg: str, stdout: str, stderr: str):
        super().__init__(msg)
        self.stdout, self.stderr = stdout, stderr

def run_cli(args: List[str], cwd: Path, env: Dict[str, str], timeout: Optional[float]) -> Tuple[int, str, str]:
    """One `codegreen` invocation through the public CLI of this interpreter (the single subprocess boundary of validate),
    started by the launcher (process group, timeout, run id)."""
    root = str(Path(__file__).resolve().parent.parent.parent)
    res = launch([sys.executable, "-m", "codegreen.cli.cli", *args], cwd=str(cwd), timeout=timeout,
                 env={**os.environ, **env, "PYTHONPATH": root + os.pathsep + os.environ.get("PYTHONPATH", "")}, tag="validate")
    so, se = res.stdout.decode("utf-8", errors="replace"), res.stderr.decode("utf-8", errors="replace")
    if res.timed_out:
        raise CliTimeout(f"`codegreen {args[0]}` timed out after validate.timeout_s ({timeout} s)", so, se)
    return res.returncode, so, se

def lookup(doc: Any, path: str) -> Tuple[bool, Any]:
    """(found, value) of a dotted path into nested dicts and lists (integers index lists, -1 the last)."""
    for key in path.split("."):
        try:
            doc = doc[int(key)] if isinstance(doc, list) else doc[key]
        except (KeyError, IndexError, TypeError, ValueError):
            return False, None
    return True, doc

def gather(doc: Any, path: str) -> Optional[float]:
    """The number at a dotted path into nested dicts and lists, `*` summing over every key of a dict at that level (the
    GPU domains present), None when no number is found."""
    head, _, rest = path.partition(".")
    if head == "*":
        vals = [v for v in (gather(x, rest) for x in doc.values()) if v is not None] if isinstance(doc, dict) else []
        return sum(vals) if vals else None
    found, val = lookup(doc, head)
    return (gather(val, rest) if rest else val if isinstance(val, (int, float)) else None) if found else None

def short_name(key: str) -> str:
    return re.split(r"[.:#/]", key.split("@")[0])[-1]

def crit(program: str, criterion: str, status: str, reason: str, basis: Optional[str] = None, **facts: Any) -> Dict[str, Any]:
    return {"program": program, "criterion": criterion, "basis": basis, "status": status, "reason": reason, **facts}

class Case:
    """One program's evidence: its config, truth shares (and wall seconds), the project document per basis."""
    def __init__(self, name: str, spec: Dict[str, Any], cfg: Dict[str, Any], truth: Dict[str, float], wall: Dict[str, float]):
        self.name, self.spec, self.cfg, self.truth, self.wall = name, spec, cfg, truth, wall
        self.docs: Dict[str, Dict[str, Any]] = {}
        self.alone: Dict[str, float] = {}
        self.spread: Dict[str, float] = {}

    def sleepers(self) -> List[str]:
        """The functions the program declares to hold no CPU time (nominal truth 0)."""
        return [f for f, v in self.spec["truth"].items() if v == 0]

    def functions(self, basis: str) -> Tuple[Optional[Dict[str, Any]], str]:
        path = self.cfg["fields"]["functions"]
        found, fns = lookup(self.docs[basis], path)
        return (fns if found and isinstance(fns, dict) else None), path

    def share_fields(self, basis: str) -> List[str]:
        """The record fields holding the function's share: the kind's own (validate.kind_shares, a GPU program's per-domain
        dynamic energy, summed over the domains present) else the basis's."""
        return self.cfg["kind_shares"].get(self.spec["kind"]) or self.cfg["bases"][basis]["shares"]

    def share(self, basis: str, rec: Dict[str, Any]) -> Tuple[Optional[float], str]:
        """(share, field used) of one function record: the first of the share fields holding a number."""
        fields = self.share_fields(basis)
        for f in fields:
            if (v := gather(rec, f)) is not None:
                return v, f
        return None, "/".join(fields)

    def shares(self, basis: str) -> Tuple[Optional[Dict[str, List[Optional[float]]]], str]:
        """({truth function: [share of each matching record]} with absent functions as [], or None), or the missing field name."""
        fns, path = self.functions(basis)
        if fns is None:
            return None, path
        if not any(self.share(basis, r)[0] is not None for r in fns.values()):
            return None, "/".join(self.share_fields(basis))
        own = self.spec["kind"] in self.cfg["kind_shares"]
        return {f: [0.0 if own and v is None else v for v in (self.share(basis, r)[0] for k, r in fns.items() if short_name(k) == f)] for f in self.truth}, ""

    def counts(self, basis: str) -> Optional[Dict[str, int]]:
        """{truth function: samples behind its share} when the basis names a count field (validate.bases.<basis>.count) and the share is the basis's own."""
        fns, _ = self.functions(basis)
        field = self.cfg["bases"][basis].get("count")
        return {f: sum(r.get(field) or 0 for k, r in fns.items() if short_name(k) == f) for f in self.truth} if field and fns and self.spec["kind"] not in self.cfg["kind_shares"] else None

def normalised_share(c: Case, got: Dict[str, List[Optional[float]]], f: str) -> Tuple[float, List[str]]:
    """(f's measured share over the summed shares of its group, or of all truth functions, the group): the one
    normalisation of every share criterion, so energy outside the truth functions does not count against a function."""
    members = next((g for g in c.spec.get("groups", []) if f in g), list(c.truth))
    return sum(v for v in got[f] if v is not None) / (sum(sum(v for v in got[g] if v is not None) for g in members) or 1.0), members

def check_shares(c: Case, basis: str) -> List[Dict[str, Any]]:
    got, missing = c.shares(basis)
    tol = c.cfg["max_abs_err"]
    if got is None:
        return [crit(c.name, "shares", UNAVAILABLE, f"report field {missing} is missing", basis, field=missing)]
    out, n, z = [], c.counts(basis), c.cfg["shares_z"]
    for f, truth in c.truth.items():
        if any(v is None for v in got[f]):
            out.append(crit(c.name, "shares", UNAVAILABLE, f"report field {'/'.join(c.share_fields(basis))} is missing for {f}", basis, function=f))
            continue
        m, members = normalised_share(c, got, f)
        facts = {"function": f, "truth": truth, "measured": m, "abs_err": abs(m - truth), "tolerance": tol}
        status, why, k = PASS if abs(m - truth) <= tol else FAIL, "", sum(n[g] for g in members) if n else 0
        if k:
            facts["sd"] = sd = math.sqrt(truth * (1 - truth) / k)
            if z * sd > tol:
                status, why = UNINFORMATIVE, f" ({k} samples: {z} x sd {sd:.4f} at the truth exceeds the tolerance)"
        out.append(crit(c.name, "shares", status, f"{f}: share {m:.4f} vs truth {truth:.4f}" + ("" if got[f] else " (absent from the report)") + why, basis, **facts))
    return out

def check_dyn_sum(c: Case, basis: str) -> List[Dict[str, Any]]:
    fns, path = c.functions(basis)
    vals = [] if fns is None else [s for s, _ in (c.share(basis, r) for r in fns.values()) if s is not None]
    if not vals:
        field = path if fns is None else "/".join(c.cfg["bases"][basis]["shares"])
        return [crit(c.name, "dyn_sum", UNAVAILABLE, f"report field {field} is missing", basis, field=field)]
    limit = 1 + c.cfg["sum_slack"]
    return [crit(c.name, "dyn_sum", PASS if sum(vals) <= limit else FAIL, f"functions' shares sum to {sum(vals):.4f} (limit {limit:.4f})",
                 basis, measured=sum(vals), tolerance=limit)]

def check_sleeper(c: Case, basis: str) -> List[Dict[str, Any]]:
    got, missing = c.shares(basis)
    limit = c.cfg["sleeper_max_share"]
    if got is None:
        return [crit(c.name, "sleeper", UNAVAILABLE, f"report field {missing} is missing", basis, field=missing)]
    out = []
    for f in c.sleepers():
        m = sum(v for v in got[f] if v is not None)
        out.append(crit(c.name, "sleeper", PASS if m <= limit else FAIL, f"{f}: dynamic share {m:.4f} (limit {limit})", basis, function=f, measured=m, tolerance=limit))
    return out

def check_static_wall(c: Case, basis: str) -> List[Dict[str, Any]]:
    fields, tol = c.cfg["fields"], c.cfg["static_wall_tol"]
    found, total = lookup(c.docs[basis], fields["run_static_j"])
    fns, _ = c.functions(basis)
    if not found or not isinstance(total, (int, float)) or total <= 0:
        return [crit(c.name, "static_wall", UNAVAILABLE, f"report field {fields['run_static_j']} is missing", basis, field=fields["run_static_j"])]
    if not c.wall:
        return [crit(c.name, "static_wall", UNAVAILABLE, "the program wrote no wall_s truth", basis, field="wall_s")]
    out, wall_total = [], sum(c.wall.values())
    for f in (f for f in c.sleepers() if f in c.wall):
        vals = [r.get(fields["function_static_j"]) for k, r in (fns or {}).items() if short_name(k) == f]
        if not vals or any(not isinstance(v, (int, float)) for v in vals):
            out.append(crit(c.name, "static_wall", UNAVAILABLE, f"report field {fields['function_static_j']} is missing for {f}", basis, function=f, field=fields["function_static_j"]))
            continue
        m, truth = sum(vals) / total, c.wall[f] / wall_total
        out.append(crit(c.name, "static_wall", PASS if abs(m - truth) <= tol else FAIL, f"{f}: static share {m:.4f} vs wall share {truth:.4f}",
                        basis, function=f, truth=truth, measured=m, abs_err=abs(m - truth), tolerance=tol))
    return out

def check_overhead(c: Case, basis: str) -> List[Dict[str, Any]]:
    fields = c.cfg["fields"]
    vals = {k: lookup(c.docs[basis], fields[k]) for k in ("overhead_measured", "overhead_predicted")}
    absent = [fields[k] for k, (found, v) in vals.items() if not found or not isinstance(v, (int, float))]
    if absent:
        return [crit(c.name, "overhead", UNAVAILABLE, f"report field {absent[0]} is missing", basis, field=absent[0])]
    m, p = vals["overhead_measured"][1], vals["overhead_predicted"][1]
    tol, ratio = c.cfg["overhead_log_tol"], math.log((1 + m) / (1 + p))
    flagged = "OVERHEAD_UNINFORMATIVE" in (lookup(c.docs[basis], fields["overhead_flags"])[1] or {})
    metric, clock = (lookup(c.docs[basis], fields[k])[1] for k in ("overhead_metric", "overhead_clock"))
    facts = {k: v for k, v in (("measured_basis", metric), ("predicted_clock", clock)) if isinstance(v, str)}
    note = f"measured on {facts.get('measured_basis', 'an unreported basis')}, predicted on the {facts.get('predicted_clock', 'unreported')} clock"
    status = UNINFORMATIVE if flagged else PASS if abs(ratio) <= tol else FAIL
    return [crit(c.name, "overhead", status, f"measured overhead {m:.4f} vs predicted {p:.4f}, log ratio {ratio:.4f} vs tolerance {tol}" + (" (the pairs' bootstrap interval is wider than the tolerance)" if flagged else "") + f" ({note})",
                 basis, truth=p, measured=m, abs_err=abs(ratio), tolerance=tol, **facts)]

def check_energy_shares(c: Case, basis: str) -> List[Dict[str, Any]]:
    got, missing = c.shares(basis)
    if got is None:
        return [crit(c.name, "energy_shares", UNAVAILABLE, f"report field {missing} is missing", basis, field=missing)]
    e = c.cfg["energy"]
    total, out = sum(c.alone.values()), []
    spread = math.sqrt(sum(v * v for v in c.spread.values()))
    for f, cpu in c.truth.items():
        truth = c.alone[f] / total
        noise = e["noise_k"] * truth * (1 - truth) * spread
        m = normalised_share(c, got, f)[0]
        facts = {"function": f, "truth": truth, "cpu_truth": cpu, "measured": m, "abs_err": abs(m - truth), "noise": noise}
        if abs(m - truth) > e["tolerance"]:
            out.append(crit(c.name, "energy_shares", FAIL, f"{f}: share {m:.4f} vs energy truth {truth:.4f} (CPU-time share {cpu:.4f})", basis, tolerance=e["tolerance"], **facts))
        elif abs(truth - cpu) <= e["tolerance"] + noise:
            out.append(crit(c.name, "energy_shares", UNINFORMATIVE, f"{f}: share {m:.4f} matches the energy truth {truth:.4f}, which is within {e['tolerance'] + noise:.3f} of its CPU-time share {cpu:.4f}", basis, tolerance=e["tolerance"], **facts))
        else:
            out.append(crit(c.name, "energy_shares", PASS, f"{f}: share {m:.4f} vs energy truth {truth:.4f}", basis, tolerance=e["tolerance"], **facts))
    return out

def graph_block(c: Case, basis: str, field: str) -> Tuple[Optional[Dict[str, Any]], str]:
    path = c.cfg["fields"][field]
    found, block = lookup(c.docs[basis], path)
    return (block if found and isinstance(block, dict) else None), path

def truth_edges(c: Case) -> set:
    return {(f, c.spec["callee"]) for f in c.truth} | {tuple(e) for e in c.spec.get("edges", [])}

def check_call_edges(c: Case, basis: str) -> List[Dict[str, Any]]:
    """The recovered call edges among the program's named functions (its truth callers, callee, edges and library
    functions) are exactly the program's edges: none missing, none spurious."""
    g, path = graph_block(c, basis, "call_graph")
    if g is None:
        return [crit(c.name, "call_edges", UNAVAILABLE, f"report field {path} is missing", basis, field=path)]
    want = truth_edges(c)
    named = {f for e in want for f in e} | set(c.spec.get("library", {}))
    got = {(short_name(e["caller"]), short_name(e["callee"])) for e in g["edges"]} & {(a, b) for a in named for b in named}
    missing, spurious = sorted(want - got), sorted(got - want)
    why = "; ".join(x for x in (missing and f"missing {missing}", spurious and f"spurious {spurious}") if x)
    return [crit(c.name, "call_edges", FAIL if why else PASS, why or f"{len(want)} edges recovered, none spurious", basis, truth=sorted(want), measured=sorted(got))]

def check_edge_shares(c: Case, basis: str) -> List[Dict[str, Any]]:
    """Each truth caller's share of the callee's inclusive energy (its edge's share, normalised over the truth callers)
    within max_abs_err of the truth; UNINFORMATIVE as `shares` is, over the samples of those edges."""
    g, path = graph_block(c, basis, "call_graph")
    if g is None:
        return [crit(c.name, "edge_shares", UNAVAILABLE, f"report field {path} is missing", basis, field=path)]
    callee, tol, z = c.spec["callee"], c.cfg["max_abs_err"], c.cfg["shares_z"]
    into = {f: [e for e in g["edges"] if short_name(e["caller"]) == f and short_name(e["callee"]) == callee and e["share"] is not None] for f in c.truth}
    total, n = sum(e["share"] for es in into.values() for e in es), sum(e["samples"] for es in into.values() for e in es)
    out = []
    for f, truth in c.truth.items():
        if not into[f] or total <= 0:
            out.append(crit(c.name, "edge_shares", FAIL, f"{f} -> {callee}: no edge with a share in the report", basis, function=f, truth=truth))
            continue
        m = sum(e["share"] for e in into[f]) / total
        sd = math.sqrt(truth * (1 - truth) / n)
        status, why = (UNINFORMATIVE, f" ({n} samples: {z} x sd {sd:.4f} at the truth exceeds the tolerance)") if z * sd > tol else (PASS if abs(m - truth) <= tol else FAIL, "")
        out.append(crit(c.name, "edge_shares", status, f"{f} -> {callee}: share {m:.4f} vs truth {truth:.4f}" + why, basis, function=f, truth=truth, measured=m, abs_err=abs(m - truth), tolerance=tol, sd=sd))
    return out

def check_library_calls(c: Case, basis: str) -> List[Dict[str, Any]]:
    """Each library function's share of its self energy spent in calls into its truth package within max_abs_err."""
    lib, path = graph_block(c, basis, "library_calls")
    if lib is None:
        return [crit(c.name, "library_calls", UNAVAILABLE, f"report field {path} is missing", basis, field=path)]
    out, tol = [], c.cfg["max_abs_err"]
    for f, t in c.spec["library"].items():
        calls = [x for r in lib["functions"] if short_name(r["function"]) == f for x in r["calls"] if x["package"] == t["package"] and x["share"] is not None]
        m = sum(x["share"] for x in calls)
        out.append(crit(c.name, "library_calls", PASS if abs(m - t["share"]) <= tol else FAIL, f"{f}: share {m:.4f} of its self energy in {t['package']} ({', '.join(sorted({x['entry'] for x in calls})) or 'no call'}) vs truth {t['share']:.4f}",
                        basis, function=f, truth=t["share"], measured=m, abs_err=abs(m - t["share"]), tolerance=tol))
    return out

CHECKS: Dict[str, Callable[[Case, str], List[Dict[str, Any]]]] = {
    "shares": check_shares, "dyn_sum": check_dyn_sum, "sleeper": check_sleeper, "static_wall": check_static_wall,
    "overhead": check_overhead, "energy_shares": check_energy_shares, "call_edges": check_call_edges, "edge_shares": check_edge_shares,
    "library_calls": check_library_calls}

def normalise(weights: Dict[str, float], groups: Optional[List[List[str]]] = None) -> Dict[str, float]:
    """Weights as shares of their total, or, with groups, of their group's total (a function in no group has weight 0)."""
    out = {}
    for members in groups or [list(weights)]:
        total = sum(weights[f] for f in members)
        if total <= 0:
            raise ValueError(f"truth weights sum to {total}")
        out.update({f: weights[f] / total for f in members})
    return {f: out.get(f, 0.0) for f in weights}

def toolchain_gap(spec: Dict[str, Any], cfg: Dict[str, Any]) -> Optional[str]:
    """The reason the program cannot run on this host (missing tool, no GPU, no program directory), else None."""
    if not (PROGRAMS_DIR / spec["dir"]).is_dir():
        return f"program directory codegreen/validation/programs/{spec['dir']} is absent"
    if spec.get("requires") == "gpu" and subprocess.run(cfg["gpu"]["detect_cmd"], capture_output=True).returncode != 0:
        return f"no GPU ({' '.join(cfg['gpu']['detect_cmd'])} failed)"
    for cmd in (spec["build_cmd"], *spec.get("alone", {}).values(), spec["run_cmd"]):
        tool = shlex.split(cmd)[0] if cmd else "{python}"
        if tool != "{python}" and shutil.which(tool) is None:
            return f"{tool} not found on PATH"
    return None

def sh(cmd: str) -> str:
    return cmd.replace("{python}", shlex.quote(sys.executable))

def run_cmd(spec: Dict[str, Any], basis: str) -> str:
    """The program's run command for a basis: `{args}` is replaced by validate.programs.<name>.args_by_basis[basis] (a program whose
    work must differ per basis, as the fine programs' iteration counts do, names an entry for every basis)."""
    return spec["run_cmd"].replace("{args}", spec["args_by_basis"][basis]) if "{args}" in spec["run_cmd"] else spec["run_cmd"]

def alone_runs(spec: Dict[str, Any], workdir: Path, cfg: Dict[str, Any]) -> Tuple[Dict[str, float], Dict[str, float], Optional[str]]:
    """({function: dynamic joules}, {function: relative spread of its runs' energies}, None) of each function run alone by
    `codegreen run`, or ({}, {}, the reason it is unavailable). Dynamic joules sum the headline CPU domains (the sensors
    policy's headline set without GPU domains) of the idle split; the spread is the standard deviation over the mean of the
    runs' total energies (at least two runs)."""
    out, spread = {}, {}
    for f, cmd in spec["alone"].items():
        rc, so, se = run_cli(["run", "--json", "-n", str(cfg["energy"]["alone_runs"]), "--", *shlex.split(sh(cmd))], workdir, {}, cfg["timeout_s"])
        try:
            doc = json.loads(so)
        except ValueError:
            doc = {"error": (se or so).strip()[-200:]}
        if rc or doc.get("success") is False:
            return {}, {}, f"`codegreen run` of {f} alone failed (exit {rc}): {doc.get('error')}"
        split = doc.get("domains_split")
        if not split or any(v["dynamic_j"] is None for v in split.values()):
            return {}, {}, "report field domains_split is missing (the idle power is not calibrated: run `codegreen calibrate idle`)"
        topo = _domain_topology(split)
        head = [d for d in headline_domains(split, doc["sensors"]) if topo[d]["kind"] != "gpu"]
        energies = doc["runs"]["energies_j"]
        if len(energies) < 2 or not statistics.mean(energies) > 0:
            return {}, {}, f"`codegreen run` of {f} alone gave {len(energies)} energy reading(s): the spread of its runs is undefined"
        out[f], spread[f] = sum(split[d]["dynamic_j"] for d in head), statistics.stdev(energies) / statistics.mean(energies)
    return out, spread, None

def read_truth(path: Path) -> Optional[Dict[str, Any]]:
    """The truth the program wrote, one JSON line per run of it (the sampled, plain and probed runs of one `codegreen project`):
    weights and wall_s summed over the runs, which are kept. None without a file."""
    if not path.exists():
        return None
    runs = [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
    def pool(k: str) -> Dict[str, float]:
        return {f: sum(r[k].get(f, 0.0) for r in runs) for f in {f for r in runs for f in r[k]}}
    return {"weights": pool("weights"), "wall_s": pool("wall_s"), "runs": runs}

def dead_functions(spec: Dict[str, Any], measured: Dict[str, Any]) -> List[str]:
    """`run i: f` for every run whose truth gives a function of positive nominal truth no CPU time (its thread died, or the
    truth is corrupt): such a truth must not be judged against."""
    return [f"run {i}: {f}" for i, r in enumerate(measured["runs"]) for f, v in spec["truth"].items() if v > 0 and not r["weights"].get(f, 0.0) > 0]

def run_program(name: str, spec: Dict[str, Any], cfg: Dict[str, Any], runs_dir: Path) -> List[Dict[str, Any]]:
    gap = toolchain_gap(spec, cfg)
    if gap:
        return [crit(name, "program", UNAVAILABLE, gap)]
    checks = cfg["kinds"][spec["kind"]]
    if not spec["truth"]:
        return [crit(name, "program", UNAVAILABLE, f"validate.programs.{name}.truth declares no function")]
    with tempfile.TemporaryDirectory(prefix=f"codegreen_validate_{name}_") as tmp:
        work = Path(tmp) / spec["dir"]
        shutil.copytree(PROGRAMS_DIR / spec["dir"], work)
        truth_file = work / "truth.json"
        env = {TRUTH_ENV: str(truth_file)}
        if spec["build_cmd"]:
            b = launch(sh(spec["build_cmd"]), shell=True, cwd=str(work), timeout=cfg["timeout_s"], tag="build")
            if b.timed_out or b.returncode:
                return [crit(name, "program", FAIL, f"build {'timed out' if b.timed_out else 'failed'} (exit {b.returncode}): {b.stderr.decode(errors='replace').strip()[-200:]}")]
        case_alone: Dict[str, float] = {}
        case_spread: Dict[str, float] = {}
        if "alone" in spec:
            case_alone, case_spread, why = alone_runs(spec, work, cfg)
            if why:
                return [crit(name, "energy_shares", UNAVAILABLE, why)]
        out, docs, runs = [], {}, {}
        for basis, bcfg in cfg["bases"].items():
            if not set(checks) - set(bcfg.get("skip", [])):
                continue
            key = json.dumps([bcfg["project_args"], run_cmd(spec, basis)])
            if key not in runs:
                args = ["project", spec["language"], str(work), "-b", sh(spec["build_cmd"]), "-r", sh(run_cmd(spec, basis)), "-s", spec["source_glob"],
                        "-g", "fine", "-n", str(cfg["repeat"]), "--json", *bcfg["project_args"]]
                truth_file.unlink(missing_ok=True)
                err = None
                try:
                    rc, so, se = run_cli(args, work, env, cfg["timeout_s"])
                except Exception as e:
                    err, rc, so, se = f"{type(e).__name__}: {e}", -1, getattr(e, "stdout", ""), getattr(e, "stderr", "")
                doc = {"success": False, "error": err}
                if err is None:
                    try:
                        doc = json.loads(so)
                    except ValueError:
                        doc = {"success": False, "error": f"output is not JSON (exit {rc}): {(se or so).strip()[-200:]}"}
                runs[key] = (doc, read_truth(truth_file), (rc, so, se))
            doc, measured, (rc, so, se) = runs[key]
            keep = runs_dir / name / basis
            keep.mkdir(parents=True, exist_ok=True)
            (keep / "project.json").write_text(json.dumps(doc, indent=2) + "\n")
            (keep / "project.stdout").write_text(so)
            (keep / "project.stderr").write_text(se)
            (keep / "exit_code").write_text(f"{rc}\n")
            if measured:
                (keep / "truth.json").write_text(json.dumps(measured, indent=2) + "\n")
            if not doc.get("success"):
                gone = (doc.get("failure") or {}).get("code") in cfg["unavailable_codes"]
                out.append(crit(name, "project", UNAVAILABLE if gone else FAIL, f"codegreen project {'unavailable' if gone else 'failed'}: {doc.get('error', 'success is false')} (artifacts: {keep})", basis))
            else:
                docs[basis] = (doc, measured)
        for basis, (doc, measured) in docs.items():
            if measured and (dead := dead_functions(spec, measured)):
                out.append(crit(name, "truth", FAIL, f"the program's truth gives no CPU time to {', '.join(dead)} though its nominal truth is positive: "
                                f"a thread died or the truth is corrupt (artifacts: {runs_dir / name / basis})", basis, field=TRUTH_ENV))
                continue
            weights = {f: measured["weights"].get(f, 0.0) for f in spec["truth"]} if measured else dict(spec["truth"])
            if spec["kind"] == "energy" and not measured:
                out.append(crit(name, "energy_shares", UNAVAILABLE, "the program wrote no CPU-time truth", basis, field=TRUTH_ENV))
                continue
            case = Case(name, spec, cfg, normalise(weights, spec.get("groups")), (measured or {}).get("wall_s", {}))
            case.docs, case.alone, case.spread = {basis: doc}, case_alone, case_spread
            for chk in checks:
                if chk not in cfg["bases"][basis].get("skip", []):
                    out.extend(CHECKS[chk](case, basis))
        return out

def summarise(criteria: List[Dict[str, Any]]) -> Dict[str, int]:
    return {s: sum(c["status"] == s for c in criteria) for s in (PASS, FAIL, UNINFORMATIVE, UNAVAILABLE)}

def program_status(statuses: set) -> str:
    """PASS when every criterion is PASS or UNINFORMATIVE and one is PASS (all UNINFORMATIVE: UNINFORMATIVE), else FAIL when
    any criterion FAILed, UNAVAILABLE when none could be judged, else PARTIAL (some criteria PASS or UNINFORMATIVE, the others
    UNAVAILABLE)."""
    if FAIL in statuses:
        return FAIL
    if not statuses or statuses == {UNAVAILABLE}:
        return UNAVAILABLE
    if statuses <= {PASS, UNINFORMATIVE}:
        return PASS if PASS in statuses else UNINFORMATIVE
    return PARTIAL

def validate(
    programs: Annotated[Optional[List[str]], typer.Argument(help="Programs to run (default: every program of validate.programs)")] = None,
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write the machine-readable report (validate.schema.json) here")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print only the report on stdout")] = False,
    list_programs: Annotated[bool, typer.Option("--list", help="List the programs and exit")] = False,
):
    """
    [bold]Validate energy attribution against ground-truth programs[/bold].

    Runs the programs shipped with CodeGreen (Python and Java serial, threaded, idle and
    energy programs, and a GPU program when a GPU is present) through [cyan]codegreen project[/cyan] once per basis (sampled,
    instrumented) and compares each function's share of the dynamic energy with the program's own truth
    (CPU time per function, or energy measured with the function run alone). Tolerances and truth live in the
    [cyan]validate[/cyan] config section.

    Each criterion is PASS, FAIL, UNINFORMATIVE (the energy truth equals the CPU-time truth within the noise, so
    the criterion cannot tell energy from CPU time, or the measurement is too imprecise to judge: too few samples behind a
    share, overhead pairs too noisy) or UNAVAILABLE (a report field, tool or GPU is missing; the reason
    names it). A program is PASS when all its criteria are PASS or UNINFORMATIVE, else FAIL when one FAILed, else PARTIAL
    (UNAVAILABLE when none could be judged). Exit status 1 when any criterion FAILs, 2 (success false) when none PASSed.
    Serial programs' truth is nominal (their iteration counts, with identical function bodies), thread programs' the CPU time
    each thread measured. Run it on a quiet host after [cyan]codegreen calibrate idle[/cyan].

    [bold]Examples:[/bold]
    - [cyan]codegreen validate[/cyan] - every program
    - [cyan]codegreen validate python_threads java_idle -o report.json[/cyan]
    """
    cfg = load_config()["validate"]
    names = programs or list(cfg["programs"])
    if unknown := [n for n in names if n not in cfg["programs"]]:
        raise typer.BadParameter(f"unknown program(s) {unknown}; available: {list(cfg['programs'])}")
    if list_programs:
        for n in names:
            console.print(f"{n:<24} {cfg['programs'][n]['kind']}")
        return
    clock, criteria = report_clock(), []
    runs_dir = (output.resolve().parent if output else Path(tempfile.mkdtemp(prefix="codegreen_validate_"))) / "runs"
    for n in names:
        if not json_output:
            console.print(f"[bold]{n}[/bold] ...")
        try:
            criteria += run_program(n, cfg["programs"][n], cfg, runs_dir)
        except Exception as e:
            criteria.append(crit(n, "program", FAIL, f"{type(e).__name__}: {e} (artifacts: {runs_dir / n})"))
    summary = summarise(criteria)
    success = not summary[FAIL] and summary[PASS] > 0
    doc = {"meta": report_meta("validate", clock, "ok" if success else "failed"), "success": success, "summary": summary,
           "tolerances": {k: cfg[k] for k in ("max_abs_err", "sum_slack", "sleeper_max_share", "static_wall_tol", "overhead_log_tol", "shares_z", "energy")},
           "programs": {n: {"language": cfg["programs"][n]["language"], "kind": cfg["programs"][n]["kind"],
                            "status": program_status({c["status"] for c in criteria if c["program"] == n}),
                            "artifacts": {b.name: str(b) for b in sorted((runs_dir / n).glob("*")) if b.is_dir()}} for n in names},
           "criteria": criteria}
    if not success:
        doc["error"], doc["failure"] = (f"{summary[FAIL]} criteria failed", {"code": "CRITERIA_FAILED"}) if summary[FAIL] else ("no criterion passed", {"code": "NO_CRITERION_PASSED"})
    text = json.dumps(doc, indent=2)
    if output:
        output.write_text(text + "\n")
    if json_output:
        print(text)
    else:
        table = Table(title="codegreen validate")
        for col in ("Program", "Criterion", "Basis", "Status", "Reason"):
            table.add_column(col)
        colour = {PASS: "green", FAIL: "red", UNINFORMATIVE: "yellow", UNAVAILABLE: "yellow"}
        for c in criteria:
            table.add_row(c["program"], c["criterion"], c["basis"] or "-", f"[{colour[c['status']]}]{c['status']}[/]", c["reason"])
        console.print(table)
        console.print(" ".join(f"{s} {n}" for s, n in summary.items()))
        console.print(f"project reports and logs: {runs_dir}")
    if not success:
        raise typer.Exit(1 if summary[FAIL] else 2)

def run_measure_workload(
    duration: Annotated[int, typer.Option("--duration", help="Duration in seconds to run the workload")] = 3,
    workload: Annotated[str, typer.Option("--workload", help="Type of workload to measure (cpu_stress, memory_stress)")] = "cpu_stress",
):
    """
    [bold]Measure energy consumption of specified workload[/bold].

    Executes a controlled workload while measuring energy consumption using
    hardware sensors. This is useful for benchmarking system energy usage,
    calibrating sensors, and testing measurement accuracy.

    [bold]Available workloads:[/bold]
    - [cyan]cpu_stress[/cyan] - Intensive CPU computation (mathematical operations)
    - [cyan]memory_stress[/cyan] - Memory allocation and access patterns
    - [cyan]mixed[/cyan] - Combination of CPU and memory operations

    [bold]Measurement details:[/bold]
    - Uses Intel RAPL energy counters for CPU package power
    - Measures total energy consumption in Joules
    - Calculates average power consumption in Watts
    - Reports measurement uncertainty and validity
    - Creates timestamped measurement records

    [bold]Requirements:[/bold]
    - Initialized sensors (run 'codegreen init-sensors' first)
    - Hardware energy measurement support
    - Sufficient system permissions for sensor access

    [bold]Examples:[/bold]
    - [cyan]codegreen measure-workload[/cyan] - Default 3-second CPU stress test
    - [cyan]codegreen measure-workload --duration 10 --workload cpu_stress[/cyan]
    - [cyan]codegreen measure-workload --duration 5 --workload memory_stress[/cyan]

    [bold]Output includes:[/bold]
    - Total energy consumed (Joules)
    - Average power consumption (Watts)
    - Measurement duration and validity
    - Uncertainty estimates and error bounds
    """
    console.print("[bold blue]Starting workload measurement...[/bold blue]")
    console.print(f"[blue]Duration:[/blue] {duration} seconds")
    console.print(f"[blue]Workload:[/blue] {workload}")

    _select_providers(os.environ, None, _measurement_cfg())
    backend = _get_energy_backend()
    if isinstance(backend, _TimeOnlyBackend):
        console.print("[red]No energy measurement backend available[/red]")
        raise typer.Exit(1)

    # Generate workload command
    if workload == "cpu_stress":
        cmd = ["python3", "-c", f"import time;t=time.time();[sum(range(10**6)) for _ in iter(lambda:time.time()-t<{duration},True)]"]
    elif workload == "memory_stress":
        cmd = ["python3", "-c", f"import time;t=time.time();exec('x=[]\\nwhile time.time()-t<{duration}:\\n x.append(bytearray(10**6))\\n if len(x)>100: x.clear()')"]
    else:
        cmd = ["python3", "-c", f"import time;time.sleep({duration})"]

    try:
        energy_j, elapsed = backend.measure(cmd, timeout=duration + load_config()["measurement"]["validate"]["workload_margin_s"])
        vcfg = _measurement_cfg()
        validity = run_validity([energy_j], elapsed, backend.sampler(), vcfg)
        if energy_j is not None:
            console.print(f"Energy: {energy_j:.4f} J")
            console.print(f"Power:  {energy_j/elapsed:.2f} W")
        console.print(f"Duration: {elapsed:.2f} s")
        for code, text in {**validity["detail"], **validity["warnings"]}.items():
            console.print(f"[{'red' if code in validity['detail'] else 'yellow'}]{code}: {text}[/]")
        if validity["status"] != "valid":
            raise typer.Exit(3 if vcfg["fail_on_invalid"] else 0)
        console.print("[green]Workload measurement completed successfully[/green]")
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Error during workload measurement: {e}[/red]")
        raise typer.Exit(1)

def run_benchmark(
    suite_name: Annotated[str, typer.Option("--suite", help="Benchmark suite: benchmarksgame, perfopt")] = "benchmarksgame",
    problems: Annotated[Optional[List[str]], typer.Option("--problem", "-p", help="Problems/tasks to run")] = None,
    languages: Annotated[Optional[List[str]], typer.Option("--lang", "-l", help="Languages to test")] = None,
    sizes: Annotated[Optional[List[str]], typer.Option("--size", "-s", help="Problem sizes")] = None,
    profilers: Annotated[Optional[List[str]], typer.Option("--profiler", help="Profilers: codegreen, perf")] = None,
    repetitions: Annotated[int, typer.Option("--reps", "-r", help="Repetitions per test")] = 5,
    output_dir: Annotated[Path, typer.Option("--output-dir", "-o", help="Output directory")] = Path("benchmark/results"),
    compare: Annotated[bool, typer.Option("--compare", help="Show variant comparison (original vs patched)")] = False,
    dataset_dir: Annotated[Optional[Path], typer.Option("--dataset-dir", help="Dataset directory (for perfopt)")] = None,
    jars_dir: Annotated[Optional[Path], typer.Option("--jars-dir", help="Pre-built JARs directory (for perfopt)")] = None,
):
    """Run benchmarks comparing codegreen vs perf RAPL.

    Suites: benchmarksgame (default), perfopt (Java JMH benchmarks).

    Examples:
      codegreen benchmark                              # benchmarksgame defaults
      codegreen benchmark -p nbody -l python --reps 5  # specific problem
      codegreen benchmark --suite perfopt --dataset-dir ~/data/PerfOpt --jars-dir ~/data/jars -p 9bb2f78
    """
    from benchmark.suites import get_suite
    from benchmark.harness import BenchmarkHarness
    from benchmark.results import ComparisonReport

    def progress_cb(msg: str):
        console.print(f"[dim]{msg}[/dim]")

    output_dir.mkdir(parents=True, exist_ok=True)

    suite_kwargs = {}
    if suite_name == "benchmarksgame":
        suite_kwargs = {"languages": languages, "problems": problems, "sizes": sizes}
    elif suite_name == "perfopt":
        suite_kwargs = {"dataset_dir": dataset_dir, "jars_dir": jars_dir,
                        "projects": languages, "tasks": problems}

    suite = get_suite(suite_name, **suite_kwargs)
    harness = BenchmarkHarness(suite=suite, repetitions=repetitions,
                                progress_callback=progress_cb)
    profs = profilers or ["perf", "codegreen"]

    console.print("[bold]Running benchmarks[/bold]")
    console.print(f"  Suite: {suite_name}")
    console.print(f"  Profilers: {profs}")
    console.print(f"  Repetitions: {repetitions}")
    console.print(f"  Output: {output_dir}")

    try:
        filters = {}
        if problems:
            filters["problems"] = problems
        if languages:
            filters["languages"] = languages

        collector = harness.run_suite(profilers=profs, repetitions=repetitions,
                                       filters=filters if filters else None)

        console.print(f"\n[bold green]Benchmark complete: {len(collector.results)} runs[/bold green]")

        # Profiler comparison table (CodeGreen vs perf accuracy)
        if "perf" in profs and "codegreen" in profs:
            prof_comparisons = ComparisonReport.compare_profilers(collector)
            if prof_comparisons:
                table = Table(title="Profiler Accuracy: CodeGreen vs perf RAPL")
                table.add_column("Task")
                table.add_column("Perf (J)")
                table.add_column("CodeGreen (J)")
                table.add_column("Error %")
                for c in prof_comparisons:
                    table.add_row(c["task"], f"{c['baseline_mean_j']:.2f}",
                                  f"{c['test_mean_j']:.2f}", f"{c['error_pct']:.1f}%")
                console.print(table)

        # Variant comparison table (original vs patched for PerfOpt)
        if compare or suite_name == "perfopt":
            var_comparisons = ComparisonReport.compare_variants(collector)
            if var_comparisons:
                table = Table(title="Energy: Original vs Patched")
                table.add_column("Task")
                table.add_column("Original (J)")
                table.add_column("Patched (J)")
                table.add_column("Delta %")
                table.add_column("Significant")
                for c in var_comparisons:
                    b = c["baseline_energy"]
                    p = c["candidate_energy"]
                    b_str = f"{b.mean:.2f}" if hasattr(b, 'mean') else str(b)
                    p_str = f"{p.mean:.2f}" if hasattr(p, 'mean') else str(p)
                    sig = "Yes" if c["significant"] else "No"
                    table.add_row(c["task"], b_str, p_str,
                                  f"{c['delta_pct']:.1f}%", sig)
                console.print(table)

        json_file = output_dir / f"benchmark_{suite_name}_latest.json"
        csv_file = output_dir / f"benchmark_{suite_name}_latest.csv"
        collector.to_json(json_file)
        collector.to_csv(csv_file)
        console.print(f"\n{collector.to_text()}")
        console.print(f"\nResults saved to {json_file}")
    finally:
        harness.cleanup()
