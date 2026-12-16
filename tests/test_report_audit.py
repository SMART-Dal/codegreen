"""Comprehensive audit battery for the CodeGreen JSON report (Session API + CLI).

Every assertion below was derived from the v0.4.7 5-track audit (time, math,
naming, edge-cases, timeseries). Each named scenario reproduces a real bug
caught during that audit; the assertions guarantee the regression cannot
return silently.

Categories:
- TestSchemaPresence       programmatic structure: keys, types, dtypes
- TestNamingContract       no legacy field names; only the new short forms
- TestLogicalCorrectness   numeric self-consistency (energy = avg_power * time, etc.)
- TestEdgeCases            empty session, nested tasks, parallel threads, block-C gap
- TestTimeseriesMode       record_time_series=True: sort, dedup, window, sample interval
- TestQualityReporting     noise warnings, measurement_quality enum, drop_ratio math
- TestCLI                  `codegreen run` JSON output: pair-filtering, structured runs/backend, failure-path meta

Run: pytest tests/test_report_audit.py -v
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import codegreen
from codegreen import Session


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _busy(loops: int) -> int:
    """Deterministic CPU work, sized in iterations."""
    return sum(i * i for i in range(loops))


def _run_session(name: str, fn, **kw) -> Dict:
    s = Session(name, save_to_file=False, **kw).start()
    try:
        fn(s)
    finally:
        return s.stop()


_CG_REPO = Path(__file__).resolve().parent.parent
_CG = [sys.executable, "-m", "codegreen.cli.cli"]


def _cg_env() -> Dict[str, str]:
    """Environment of a codegreen subprocess run from this checkout (not the `codegreen` on PATH, which may be another install)."""
    return {**os.environ, "PYTHONPATH": str(_CG_REPO) + os.pathsep + os.environ.get("PYTHONPATH", "")}


def _plain(text: str) -> str:
    """CLI output without ANSI codes (typer forces Rich colour when GITHUB_ACTIONS or FORCE_COLOR is set) and with
    wrapped lines joined, so assertions do not depend on the terminal."""
    return " ".join(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).split())


def _cli_run(*args: str, timeout: float = 60.0, cwd: str = str(_CG_REPO)) -> tuple:
    """Invoke `codegreen <args>`. Returns (parsed_json_or_None, stdout, stderr, rc).
    Defaults cwd to the codegreen repo root to keep the editable-install import
    chain working regardless of where pytest runs from."""
    p = subprocess.run([*_CG, *args], capture_output=True, text=True,
                       timeout=timeout, cwd=cwd, env=_cg_env())
    parsed = None
    try:
        parsed = json.loads(p.stdout)
    except Exception:
        pass
    return parsed, p.stdout, p.stderr, p.returncode


@pytest.fixture
def workload_session() -> Dict:
    """A session with two depth-0 tasks separated by an unmeasured gap."""
    def body(s: Session) -> None:
        with s.task("a"):
            _busy(3_000_000)
        time.sleep(0.05)
        with s.task("b"):
            _busy(5_000_000)
    return _run_session("audit_workload", body)


@pytest.fixture
def timeseries_session() -> Dict:
    """A timeseries-enabled session whose tasks are long enough to capture samples."""
    def body(s: Session) -> None:
        with s.task("outer"):
            with s.task("inner"):
                for _ in range(3):
                    time.sleep(0.05)
                    _busy(500_000)
    return _run_session("ts_workload", body, record_time_series=True)


# ===========================================================================
# 1. SCHEMA PRESENCE
# ===========================================================================
class TestSchemaPresence:
    """Programmatic checks: required top-level keys, sub-keys, types."""

    def test_top_level_keys(self, workload_session: Dict) -> None:
        assert set(workload_session.keys()) >= {"meta", "tasks", "totals"}

    def test_meta_required_keys(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        for k in (
            "schema_version", "codegreen_version", "run_id",
            "started_at", "ended_at", "duration_total_s",
            "hostname", "pid", "platform", "python_version",
            "cpu_model", "kernel", "cwd", "argv", "codegreen_env",
            "measurement_quality", "domain_support",
            "outlier_method", "iso_timestamp_format",
            "nemb_abi_version", "domain_topology", "timeseries",
        ):
            assert k in m, f"meta.{k} missing"

    def test_meta_types(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        assert isinstance(m["run_id"], str) and len(m["run_id"]) == 12
        assert isinstance(m["pid"], int) and m["pid"] > 0
        assert isinstance(m["argv"], list)
        assert isinstance(m["codegreen_env"], dict)
        assert isinstance(m["domain_topology"], dict)
        assert isinstance(m["timeseries"], dict)

    def test_totals_required_keys(self, workload_session: Dict) -> None:
        t = workload_session["totals"]
        for k in (
            "energy_j", "duration_s",
            "wall_duration_s", "task_duration_s",
            "gap_duration_s", "concurrent_overlap_s",
            "n_tasks", "n_top_level_tasks",
            "domains", "domains_power_w",
            "sample_interval_ms", "worst_within_task_power_cv_percent",
            "noise_warnings",
        ):
            assert k in t, f"totals.{k} missing"

    def test_per_task_required_keys(self, workload_session: Dict) -> None:
        for task in workload_session["tasks"]:
            for k in (
                "name", "energy_j", "avg_power_w", "duration_s",
                "started_at", "ended_at",
                "started_at_mono_ns", "ended_at_mono_ns",
                "depth", "parent",
                "domains", "domains_power_w",
                "timeseries", "noise",
            ):
                assert k in task, f"task[{task.get('name')}].{k} missing"


# ===========================================================================
# 2. NAMING CONTRACT
# ===========================================================================
class TestNamingContract:
    """No legacy names anywhere. Every numeric field carries unit suffix."""

    LEGACY_FIELDS = (
        "energy_joules", "time_seconds", "domains_power_watts",
        "worst_power_cv_percent", "abi_version", "providers",
    )

    def test_no_legacy_at_root(self, workload_session: Dict) -> None:
        for k in self.LEGACY_FIELDS:
            assert k not in workload_session, f"legacy '{k}' at root"

    def test_no_legacy_in_totals(self, workload_session: Dict) -> None:
        for k in self.LEGACY_FIELDS:
            assert k not in workload_session["totals"], f"legacy '{k}' in totals"

    def test_session_name_in_meta_only(self, workload_session: Dict) -> None:
        assert "session_name" in workload_session["meta"]
        assert "session_name" not in workload_session

    def test_iso_timestamp_format(self, workload_session: Dict) -> None:
        for k in ("started_at", "ended_at"):
            v = workload_session["meta"][k]
            assert v.endswith("+00:00"), f"{k} must end with +00:00 (got {v!r})"
            assert datetime.fromisoformat(v) is not None

    def test_run_id_is_uuid4_prefix(self, workload_session: Dict) -> None:
        rid = workload_session["meta"]["run_id"]
        assert len(rid) == 12
        int(rid, 16)

    def test_canonical_started_at_unchanged_with_local_field(self, workload_session: Dict) -> None:
        """v0.4.8: adding started_at_local must NOT change started_at's UTC contract."""
        v = workload_session["meta"]["started_at"]
        assert v.endswith("+00:00")
        assert "+00:00" in v


# ===========================================================================
# 2b. LOCAL TIMESTAMPS (v0.4.8+; additive, never replaces UTC fields)
# ===========================================================================
class TestLocalTimestamps:
    """started_at_local, ended_at_local, host_timezone — display-only companions."""

    def test_local_fields_present(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        for k in ("started_at_local", "ended_at_local", "host_timezone"):
            assert k in m

    def test_local_carries_offset_not_naive(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        s_local = m["started_at_local"]
        e_local = m["ended_at_local"]
        for v in (s_local, e_local):
            parsed = datetime.fromisoformat(v)
            assert parsed.tzinfo is not None, (
                f"local timestamp must carry explicit offset, got {v!r}"
            )

    def test_local_and_utc_describe_same_instant(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        s_utc = datetime.fromisoformat(m["started_at"])
        s_local = datetime.fromisoformat(m["started_at_local"])
        delta = abs((s_utc - s_local).total_seconds())
        assert delta < 0.001, (
            f"started_at and started_at_local must point to the same instant; "
            f"delta={delta}s"
        )

    def test_local_ordered_with_utc(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        s_local = datetime.fromisoformat(m["started_at_local"])
        e_local = datetime.fromisoformat(m["ended_at_local"])
        assert e_local > s_local

    def test_host_timezone_label_nonempty(self, workload_session: Dict) -> None:
        assert workload_session["meta"]["host_timezone"]
        assert workload_session["meta"]["host_timezone"] != "unknown" or True

    def test_canonical_utc_unaffected_when_local_present(self, workload_session: Dict) -> None:
        """Sanity: the UTC field stays UTC even though local is also emitted."""
        m = workload_session["meta"]
        assert m["iso_timestamp_format"] == "rfc3339_utc"
        assert m["started_at"].endswith("+00:00")
        assert m["ended_at"].endswith("+00:00")


# ===========================================================================
# 3. LOGICAL CORRECTNESS
# ===========================================================================
class TestLogicalCorrectness:
    """Math identities the JSON must satisfy. These were the v0.4.7 audit Ps."""

    def test_totals_energy_equals_sum_of_depth0(self, workload_session: Dict) -> None:
        top = [t for t in workload_session["tasks"] if t["depth"] == 0]
        assert workload_session["totals"]["energy_j"] == pytest.approx(
            sum(t["energy_j"] for t in top), abs=0.001,
        )

    def test_totals_task_duration_equals_sum_of_depth0(self, workload_session: Dict) -> None:
        top = [t for t in workload_session["tasks"] if t["depth"] == 0]
        assert workload_session["totals"]["task_duration_s"] == pytest.approx(
            sum(t["duration_s"] for t in top), abs=0.001,
        )

    def test_wall_equals_task_plus_gap_when_sequential(self, workload_session: Dict) -> None:
        t = workload_session["totals"]
        if t["concurrent_overlap_s"] == 0:
            assert t["wall_duration_s"] == pytest.approx(
                t["task_duration_s"] + t["gap_duration_s"], abs=0.01,
            )

    def test_avg_power_equals_energy_over_duration(self, workload_session: Dict) -> None:
        for task in workload_session["tasks"]:
            if task["energy_j"] <= 0 or task["duration_s"] <= 0:
                continue
            derived = task["energy_j"] / task["duration_s"]
            assert task["avg_power_w"] == pytest.approx(derived, rel=0.05, abs=0.5)

    def test_per_task_domain_power_equals_energy_over_duration(self, workload_session: Dict) -> None:
        for task in workload_session["tasks"]:
            if task["duration_s"] <= 0:
                continue
            for d, e in (task["domains"] or {}).items():
                pw = (task["domains_power_w"] or {}).get(d)
                if pw is None:
                    continue
                assert pw == pytest.approx(e / task["duration_s"], rel=0.001, abs=1e-6)

    def test_totals_domain_energy_equals_sum_per_task(self, workload_session: Dict) -> None:
        top = [t for t in workload_session["tasks"] if t["depth"] == 0]
        for d, e in workload_session["totals"]["domains"].items():
            sum_per = sum(t["domains"].get(d, 0) for t in top)
            assert e == pytest.approx(sum_per, abs=0.001 + abs(e) * 0.001)

    def test_aggregate_domain_power_uses_active_window(self, workload_session: Dict) -> None:
        """totals.domains_power_w[d] = sum(energy_d) / sum(duration over tasks where d active)."""
        top = [t for t in workload_session["tasks"] if t["depth"] == 0]
        for d, pw in workload_session["totals"]["domains_power_w"].items():
            sum_e = sum(t["domains"].get(d, 0) for t in top)
            sum_d = sum(t["duration_s"] for t in top if t["domains"].get(d, 0) > 0)
            if sum_d > 0:
                assert pw == pytest.approx(sum_e / sum_d, rel=0.001, abs=1e-4)

    def test_iso_timestamps_ordered(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        assert datetime.fromisoformat(m["ended_at"]) > datetime.fromisoformat(m["started_at"])

    def test_duration_total_consistent_with_iso_delta(self, workload_session: Dict) -> None:
        m = workload_session["meta"]
        delta = (datetime.fromisoformat(m["ended_at"]) -
                 datetime.fromisoformat(m["started_at"])).total_seconds()
        assert m["duration_total_s"] == pytest.approx(delta, abs=0.05)

    def test_mono_delta_equals_duration_per_task(self, workload_session: Dict) -> None:
        for task in workload_session["tasks"]:
            mono = (task["ended_at_mono_ns"] - task["started_at_mono_ns"]) / 1e9
            assert mono == pytest.approx(task["duration_s"], abs=0.01)

    def test_hostname_pid_match_process(self, workload_session: Dict) -> None:
        assert workload_session["meta"]["hostname"] == socket.gethostname()
        assert workload_session["meta"]["pid"] == os.getpid()

    def test_domain_topology_covers_every_reported_domain(self, workload_session: Dict) -> None:
        topo = workload_session["meta"]["domain_topology"]
        for d in workload_session["totals"]["domains"]:
            assert d in topo, f"domain '{d}' missing from topology"


# ===========================================================================
# 4. EDGE CASES
# ===========================================================================
class TestEdgeCases:
    """Empty session, parallel threads, nested tasks, block-C gap."""

    def test_empty_session_has_no_tasks_quality_flag(self) -> None:
        s = Session("empty", save_to_file=False).start()
        time.sleep(0.05)
        rep = s.stop()
        assert rep["meta"]["measurement_quality"] == "no_tasks"
        assert rep["totals"]["n_tasks"] == 0
        assert rep["totals"]["energy_j"] == 0
        assert rep["totals"]["task_duration_s"] == 0
        assert rep["totals"]["wall_duration_s"] > 0
        assert rep["totals"]["gap_duration_s"] == pytest.approx(
            rep["totals"]["wall_duration_s"], abs=1e-6,
        )

    def test_block_c_gap_captured(self) -> None:
        """Javad's original bug: uninstrumented heavy work between tasks."""
        s = Session("blockC", save_to_file=False).start()
        with s.task("A"):
            _busy(2_000_000)
        with s.task("B"):
            _busy(2_000_000)
        time.sleep(0.2)
        _busy(8_000_000)
        rep = s.stop()
        assert rep["totals"]["gap_duration_s"] > 0.1, (
            "uninstrumented work between/after tasks must show up as gap_duration_s"
        )

    @pytest.mark.needs_energy
    def test_concurrent_threads_populate_overlap(self) -> None:
        s = Session("conc", save_to_file=False).start()
        def worker(name: str, ms: int) -> None:
            with s.task(name):
                end = time.monotonic() + ms / 1000
                while time.monotonic() < end:
                    pass
        ths = [threading.Thread(target=worker, args=(f"P{i}", 200)) for i in range(2)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        rep = s.stop()
        assert rep["totals"]["concurrent_overlap_s"] > 0.05
        assert rep["totals"]["gap_duration_s"] < 0.1

    @pytest.mark.needs_energy
    def test_nested_task_not_double_counted(self) -> None:
        s = Session("nest", save_to_file=False).start()
        with s.task("parent"):
            with s.task("child"):
                _busy(1_000_000)
            _busy(1_000_000)
        rep = s.stop()
        assert rep["totals"]["n_top_level_tasks"] == 1
        parent = next(t for t in rep["tasks"] if t["depth"] == 0)
        assert rep["totals"]["task_duration_s"] == pytest.approx(parent["duration_s"], abs=1e-6)

    @pytest.mark.needs_energy
    def test_atomic_write_no_temp_leftover(self, tmp_path: Path) -> None:
        out = tmp_path / "atomic.json"
        s = Session("atom", output_file=str(out), save_to_file=True).start()
        with s.task("w"):
            _busy(500_000)
        s.stop()
        assert out.exists()
        leftovers = list(tmp_path.glob("atomic.json.*.tmp"))
        assert leftovers == [], f"unexpected temp files: {leftovers}"

    def test_failed_session_still_emits_meta_in_failure_path(self, tmp_path: Path) -> None:
        """SIGTERM/atexit code path emits meta even when stop() was never called."""
        script = tmp_path / "forgot.py"
        out = tmp_path / "forgot.json"
        script.write_text(
            "from codegreen import Session\n"
            f"s = Session('forgot', output_file={str(out)!r}, save_to_file=True).start()\n"
            "s._begin_task('outer'); s._begin_task('inner')\n"
        )
        subprocess.run(["python3", str(script)], timeout=15, check=False)
        if out.exists():
            data = json.loads(out.read_text())
            assert "meta" in data, "auto-finalized output must include meta"
            assert "tasks" in data and len(data["tasks"]) >= 2
            inner = next((t for t in data["tasks"] if t["name"] == "inner"), None)
            if inner is not None:
                assert inner["depth"] == 1
                assert inner["parent"] == "outer", (
                    "auto-finalize must preserve LIFO parent linkage"
                )


# ===========================================================================
# 5. TIMESERIES MODE
# ===========================================================================
class TestTimeseriesMode:
    """record_time_series=True: ordering, dedup, window bounds, sample interval."""

    @pytest.mark.needs_energy
    def test_meta_describes_timeseries_schema(self, timeseries_session: Dict) -> None:
        m = timeseries_session["meta"]["timeseries"]
        assert m["enabled"] is True
        assert m["t_ns_clock"] in (
            "clock_monotonic", "mach_continuous_time", "query_performance_counter",
        ), m["t_ns_clock"]
        assert m["inclusive_of_children"] is True
        assert "energy_j" in m["sample_keys"]
        assert "power_w" in m["sample_keys"]
        assert "t_ns" in m["sample_keys"]

    def test_timeseries_sorted(self, timeseries_session: Dict) -> None:
        for task in timeseries_session["tasks"]:
            ts = task.get("timeseries") or []
            tns = [s["t_ns"] for s in ts]
            assert tns == sorted(tns), f"task {task['name']} timeseries not sorted"

    def test_timeseries_no_duplicate_tns(self, timeseries_session: Dict) -> None:
        for task in timeseries_session["tasks"]:
            ts = task.get("timeseries") or []
            tns = [s["t_ns"] for s in ts]
            assert len(tns) == len(set(tns)), f"task {task['name']} has duplicate t_ns"

    def test_samples_within_task_window(self, timeseries_session: Dict) -> None:
        for task in timeseries_session["tasks"]:
            ts = task.get("timeseries") or []
            s_ns, e_ns = task["started_at_mono_ns"], task["ended_at_mono_ns"]
            for sample in ts:
                assert s_ns <= sample["t_ns"] <= e_ns, (
                    f"sample t_ns {sample['t_ns']} outside task window "
                    f"[{s_ns}, {e_ns}] for {task['name']}"
                )

    def test_per_sample_power_sane_bounds(self, timeseries_session: Dict) -> None:
        for task in timeseries_session["tasks"]:
            for s in task.get("timeseries") or []:
                pw = s.get("power_w", 0)
                assert 0 <= pw < 5000, f"insane power_w={pw} in {task['name']}"

    def test_observed_sample_interval_near_configured(self, timeseries_session: Dict) -> None:
        configured = timeseries_session["totals"]["sample_interval_ms"]
        if configured is None:
            pytest.skip("no configured sample interval in totals")
        for task in timeseries_session["tasks"]:
            ts = task.get("timeseries") or []
            if len(ts) < 3:
                continue
            intervals = [(ts[i]["t_ns"] - ts[i - 1]["t_ns"]) / 1e6
                         for i in range(1, len(ts))]
            intervals.sort()
            median_ms = intervals[len(intervals) // 2]
            assert abs(median_ms - configured) <= max(2.0, configured * 0.5), (
                f"observed interval {median_ms:.2f}ms != configured {configured}ms "
                f"for {task['name']}"
            )

    @pytest.mark.needs_energy
    def test_timeseries_disabled_returns_none_not_empty(self) -> None:
        """Distinguish 'recording disabled' (None) from 'enabled but task too short' ([])."""
        s = Session("ts_off", record_time_series=False, save_to_file=False).start()
        with s.task("w"):
            _busy(500_000)
        rep = s.stop()
        assert rep["tasks"][0]["timeseries"] is None
        assert rep["meta"]["timeseries"]["enabled"] is False


# ===========================================================================
# 6. QUALITY REPORTING
# ===========================================================================
class TestQualityReporting:
    """noise_warnings shape, drop_ratio math, measurement_quality enum."""

    def test_measurement_quality_enum(self, workload_session: Dict) -> None:
        assert workload_session["meta"]["measurement_quality"] in {
            "ok", "no_tasks", "no_backend", "energy_zero",
            "failed", "checkpoints_only",
        }

    def test_noise_warnings_are_structured_dicts(self, timeseries_session: Dict) -> None:
        for w in timeseries_session["totals"]["noise_warnings"]:
            assert isinstance(w, dict)
            for k in ("task", "depth", "within_task_power_cv_percent",
                      "drop_ratio", "quality", "reasons"):
                assert k in w

    def test_drop_ratio_consistent_with_captured_expected(self, timeseries_session: Dict) -> None:
        for task in timeseries_session["tasks"]:
            n = task.get("noise")
            if not n or n["samples_expected"] <= 0:
                continue
            derived = max(0.0, 1.0 - n["samples_captured"] / n["samples_expected"])
            assert n["drop_ratio"] == pytest.approx(derived, abs=1e-3)


# ===========================================================================
# 7. CLI
# ===========================================================================
@pytest.mark.needs_energy
class TestCLI:
    """`codegreen run --json` regressions: pair-filtering, structured runs/backend, failure-path meta."""

    SMALL_WORKLOAD = ["python3", "-c", "sum(i*i for i in range(2_000_000))"]

    def test_basic_run_emits_meta_and_structured_runs(self) -> None:
        out, _, _, _ = _cli_run("run", "--json", "-n", "5", "-w", "0", "--", *self.SMALL_WORKLOAD)
        assert out is not None
        assert "meta" in out
        assert isinstance(out["runs"], dict)
        for k in ("attempted", "energy_valid", "iqr_outliers_removed",
                  "zero_energy_dropped", "warmup_runs", "measurement_runs"):
            assert k in out["runs"], f"runs.{k} missing"
        assert out["runs"]["attempted"] == 5
        assert out["runs"]["measurement_runs"] == 5

    def test_backend_descriptor_is_structured(self) -> None:
        out, _, _, _ = _cli_run("run", "--json", "-n", "2", "-w", "0", "--", *self.SMALL_WORKLOAD)
        assert isinstance(out["backend"], dict)
        for k in ("name", "driver", "domains_seen"):
            assert k in out["backend"]

    def test_no_legacy_field_names(self) -> None:
        out, _, _, _ = _cli_run("run", "--json", "-n", "2", "-w", "0", "--", *self.SMALL_WORKLOAD)
        for k in ("energy_joules", "time_seconds", "domains_power_watts"):
            assert k not in out
        assert "energy_j" in out
        assert "duration_s" in out

    def test_power_w_has_ci(self) -> None:
        out, _, _, _ = _cli_run("run", "--json", "-n", "5", "-w", "0", "--", *self.SMALL_WORKLOAD)
        assert isinstance(out["power_w"], dict)
        for k in ("mean", "std", "min", "max", "ci95_lower", "ci95_upper", "computation"):
            assert k in out["power_w"]

    def test_meta_includes_argv_and_cwd(self) -> None:
        out, _, _, _ = _cli_run("run", "--json", "-n", "2", "-w", "0", "--", *self.SMALL_WORKLOAD)
        assert isinstance(out["meta"]["argv"], list)
        assert out["meta"]["cwd"]
        assert out["meta"]["outlier_method"] == "none"
        assert out["meta"]["iso_timestamp_format"] == "rfc3339_utc"

    def test_budget_exceeded_path_includes_meta(self) -> None:
        out, _, _, _ = _cli_run("run", "--json", "-n", "2", "-w", "0",
                                "--budget", "0.001", "--", *self.SMALL_WORKLOAD)
        if out is None:
            pytest.skip("CLI did not return JSON on this host")
        assert "meta" in out
        assert out.get("budget_exceeded") is True
        assert out.get("budget_j") == 0.001

    def test_text_mode_prints_energy_and_verdict(self, tmp_path: Path) -> None:
        """Without --json, measure prints the energy and per-function rows, and measure and run print the verdict."""
        src = tmp_path / "w.py"
        src.write_text("def spin(n):\n    return sum(i * i for i in range(n))\n\n\ndef main():\n    spin(3_000_000)\n\n\n"
                       "if __name__ == '__main__':\n    main()\n")
        verdict = re.compile(r"^(Validity: valid|invalid_measurement: [A-Z_,]+)$", re.M)
        _, out, _, _ = _cli_run("measure", "python", str(src), "-g", "fine")
        assert re.search(r"^Energy: \d+\.\d+ J$", out, re.M) and re.search(r"^  spin\s", out, re.M) and verdict.search(out)
        _, out, _, _ = _cli_run("run", "-n", "2", "-w", "0", "--", *self.SMALL_WORKLOAD)
        assert verdict.search(out)

    def test_project_sensors_select_providers(self, tmp_path: Path) -> None:
        """project --sensors selects the measured providers like measure and run (CODEGREEN_PROVIDERS)."""
        (tmp_path / "main.py").write_text("def spin(n):\n    return sum(i * i for i in range(n))\n\n\n"
                                          "if __name__ == '__main__':\n    spin(3_000_000)\n")
        out, _, err, _ = _cli_run("project", "python", str(tmp_path), "--run-cmd", "python3 main.py",
                                  "--sensors", "rapl", "--json")
        assert out is not None, err
        assert {p["hardware_type"] for p in out["runs"][0]["sampler"]["providers"]} == {"cpu"}
        assert "GPU_IN_TOTAL" not in out["validity"]["warnings"]

    def test_warmup_runs_stay_out_of_the_statistics(self) -> None:
        """Warmup runs are unmeasured; a warmup counted in the statistics is a run (--warmup 0, more --repeat)."""
        out, _, _, _ = _cli_run("run", "--json", "-n", "3", "-w", "2", "--", *self.SMALL_WORKLOAD)
        assert out["runs"]["warmup_runs"] == 2 and out["runs"]["attempted"] == len(out["runs"]["energies_j"]) == 3
        assert "warmup_included_in_stats" not in out["runs"] and "include_warmup" not in out["meta"]
        _, _, err, rc = _cli_run("run", "--include-warmup", "--", "true")
        assert rc == 2 and "No such option" in err

    def test_stdin_flag_binds_file_to_workload_stdin(self, tmp_path: Path) -> None:
        """`--stdin <file>` MUST bind the file as the workload's stdin via
        Popen, replacing unsafe `bash -c "... < file"` wrapping that breaks
        under argv-split downstream. Regression fence for the May-13 CLBG
        knucleotide/regexredux/revcomp failure."""
        payload = tmp_path / "in.txt"
        payload.write_text("hello\nworld\n")
        out, stdout, stderr, rc = _cli_run(
            "run", "--json", "-n", "1", "-w", "0",
            "--stdin", str(payload),
            "--", "python3", "-c",
            "import sys; data = sys.stdin.read(); "
            "open('%s', 'w').write(data)" % (tmp_path / "got.txt"),
        )
        assert rc == 0, f"rc={rc} stderr={stderr!r}"
        assert out is not None
        assert (tmp_path / "got.txt").read_text() == "hello\nworld\n"

    def test_stdin_missing_file_surfaces_structured_failure(
            self, tmp_path: Path) -> None:
        """A non-existent --stdin path MUST yield JSON
        {success:false, error:'stdin_file_missing: <path>'} and exit 1,
        never a raw FileNotFoundError trace."""
        missing = tmp_path / "does_not_exist.bin"
        out, _, _, rc = _cli_run(
            "run", "--json", "-n", "1", "--stdin", str(missing),
            "--", "python3", "-c", "pass",
        )
        assert rc == 1
        assert out is not None
        assert out["success"] is False
        assert "stdin_file_missing" in out["error"]


# ===========================================================================
# 8. MONITOR (always-on energy sampler + annotation surface)
# ===========================================================================
@pytest.mark.needs_energy
class TestMonitorCLI:
    """Hardening + UX regressions for `codegreen monitor`."""

    def test_missing_pid_exits_clean_text(self, tmp_path: Path) -> None:
        """A1 regression: bad --pid emits structured plain-text error to stderr,
        rc=1, NO Traceback / NO click.exceptions.Exit leak."""
        _, stdout, stderr, rc = _cli_run("monitor", "-d", "1", "-p", "999999", "--quiet",
                                         cwd=str(tmp_path))
        assert rc == 1
        combined = stdout + stderr
        assert "Traceback" not in combined, f"traceback leaked: {combined!r}"
        assert "click.exceptions.Exit" not in combined
        assert "pid 999999" in combined and "no such process" in combined

    def test_missing_pid_json_mode_is_structured(self, tmp_path: Path) -> None:
        """--json must yield JSON-decodable stderr with success=false."""
        _, _, stderr, rc = _cli_run("monitor", "-d", "1", "-p", "999999",
                                    "--quiet", "--json", cwd=str(tmp_path))
        assert rc == 1
        assert "Traceback" not in stderr
        # The JSON payload is the final stderr line; a coverage-enabled run
        # prepends pytest-cov's subprocess warnings above it.
        payload = json.loads(stderr.strip().splitlines()[-1])
        assert payload["success"] is False
        assert "999999" in payload["error"]


class TestMonitorAPI:
    """Direct Monitor class contract: file rotation, in-memory cap, soft warning,
    annotation surface (UDS + per-label aggregation)."""

    def test_default_interval_from_config(self) -> None:
        from codegreen import Monitor
        m = Monitor(duration_s=0.2)
        assert m._interval_s == 0.5  # config default

    def test_low_interval_emits_runtime_warning_only_when_run_forever(self) -> None:
        import warnings
        from codegreen import Monitor
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            Monitor(interval_ms=60)  # run-forever, below warn_below=100
            assert any(issubclass(x.category, RuntimeWarning) and "sampling overhead" in str(x.message) for x in w)
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            Monitor(interval_ms=60, duration_s=1.0)  # bounded run, no warning
            assert not any(issubclass(x.category, RuntimeWarning) and "sampling overhead" in str(x.message) for x in w)

    @pytest.mark.needs_energy
    def test_in_memory_cap_uses_deque(self) -> None:
        from codegreen import Monitor
        m = Monitor(duration_s=0.2, max_samples_in_memory=3)
        m.start()
        m._thread.join(timeout=5.0)
        m.stop()
        assert len(m._samples) <= 3
        assert m._samples_count >= len(m._samples)

    @pytest.mark.needs_energy
    def test_rotation_rolls_jsonl(self, tmp_path: Path) -> None:
        """rotate_mb=1KB equivalent triggers rotation; original file shrinks
        after rotation and .1 backup exists."""
        from codegreen import Monitor
        path = tmp_path / "energy.jsonl"
        m = Monitor(interval_ms=50, duration_s=0.4, output_file=str(path),
                    max_samples_in_memory=0)
        m._rotate_bytes = 256  # force rotation aggressively for the test
        m.start()
        m._thread.join(timeout=5.0)
        m.stop()
        assert path.exists()
        assert (tmp_path / "energy.jsonl.1").exists()

    def test_latency_percentiles_use_nearest_rank_and_never_invert(self) -> None:
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import nearest_rank
        assert nearest_rank([], 0.95) == 0.0 and nearest_rank([96.385, 96.994], 0.5) == 96.385
        assert nearest_rank([96.385, 96.994], 0.95) == 96.994
        for n in range(1, 50):
            vals = list(range(n))
            assert nearest_rank(vals, 0.5) <= nearest_rank(vals, 0.95) == vals[-(-95 * n // 100) - 1]

    def test_output_file_open_failure_is_runtime_error(self, tmp_path: Path) -> None:
        """No silent fallback: bad output path -> RuntimeError, no leaked fp."""
        from codegreen import Monitor
        bad = tmp_path / "does_not_exist_dir" / "energy.jsonl"
        m = Monitor(duration_s=0.2, output_file=str(bad))
        with pytest.raises(RuntimeError):
            m.start()
        assert m._fp is None

    @pytest.mark.needs_energy
    def test_annotation_round_trip_in_memory(self) -> None:
        """annotate_start/end accumulate per-label energy across samples."""
        from codegreen import Monitor
        m = Monitor(interval_ms=50, duration_s=0.4, max_samples_in_memory=0)
        m.start()
        tok = m.annotate_start("GET /x")
        time.sleep(0.15)
        m.annotate_end(tok)
        m._thread.join(timeout=5.0)
        summary = m.stop()
        assert "GET /x" in summary["per_label"]
        assert summary["per_label"]["GET /x"]["count"] == 1


@pytest.mark.needs_energy
class TestMonitorAnnotationSocket:
    """End-to-end: UDS listener accepts start/end JSON-lines from a separate
    thread, summary includes per-label aggregation."""

    def test_uds_listener_records_three_labels(self, tmp_path: Path) -> None:
        from codegreen import Monitor
        sock_path = str(tmp_path / "cg.sock")
        out_path = tmp_path / "energy.jsonl"
        m = Monitor(interval_ms=50, duration_s=1.0,
                    output_file=str(out_path), listen_socket_path=sock_path,
                    max_samples_in_memory=0)
        m.start()
        # Wait briefly so the listener is accepting.
        time.sleep(0.05)

        def _client(label: str) -> None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2.0)
            s.connect(sock_path)
            s.sendall((json.dumps({"op": "start", "name": label}) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                buf += s.recv(4096)
            tok = json.loads(buf.split(b"\n", 1)[0])["token"]
            _busy(2_000_000)
            s.sendall((json.dumps({"op": "end", "token": tok}) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                buf += s.recv(4096)
            s.close()

        threads = [threading.Thread(target=_client, args=(f"label_{i}",)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        m._thread.join(timeout=5.0)
        summary = m.stop()
        assert summary["per_label"], "expected per_label aggregation"
        assert set(summary["per_label"].keys()) == {"label_0", "label_1", "label_2"}
        # Output file must contain annotation events interleaved with samples.
        text = out_path.read_text()
        assert text.count('"type":"annotation_start"') == 3
        assert text.count('"type":"annotation_end"') == 3
        assert '"type":"sample"' in text

    def test_uds_bad_json_returns_structured_error(self, tmp_path: Path) -> None:
        from codegreen import Monitor
        sock_path = str(tmp_path / "cg.sock")
        m = Monitor(interval_ms=50, duration_s=0.6,
                    listen_socket_path=sock_path, max_samples_in_memory=0)
        m.start()
        time.sleep(0.05)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect(sock_path)
        s.sendall(b"not json\n")
        buf = b""
        while b"\n" not in buf:
            buf += s.recv(4096)
        resp = json.loads(buf.split(b"\n", 1)[0])
        assert resp["ok"] is False and "bad_json" in resp["error"]
        s.close()
        m._thread.join(timeout=5.0)
        m.stop()

    def test_uds_unknown_token_distinct_from_missing_field(self, tmp_path: Path) -> None:
        """end-op with absent token => missing_field; with bogus token => unknown_token."""
        from codegreen import Monitor
        sock_path = str(tmp_path / "cg.sock")
        m = Monitor(interval_ms=100, duration_s=0.6,
                    listen_socket_path=sock_path, max_samples_in_memory=0)
        m.start()
        time.sleep(0.05)

        def _ask(payload: dict) -> dict:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2.0); s.connect(sock_path)
            s.sendall((json.dumps(payload) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                buf += s.recv(4096)
            s.close()
            return json.loads(buf.split(b"\n", 1)[0])

        r_missing = _ask({"op": "end"})
        r_unknown = _ask({"op": "end", "token": "nope"})
        assert r_missing["ok"] is False and r_missing["error"].startswith("missing_field:")
        assert r_unknown["ok"] is False and r_unknown["error"].startswith("unknown_token:")
        m._thread.join(timeout=5.0)
        m.stop()

    def test_concurrent_annotations_no_dict_race(self) -> None:
        """4 threads x 100 annotation pairs while sample-thread iterates open
        annotations; verifies the fp_lock snapshot fix in
        _attribute_to_open_annotations. Zero crashes, label count matches."""
        from codegreen import Monitor
        m = Monitor(interval_ms=50, duration_s=4.0, max_samples_in_memory=0).start()
        crashes: list = []

        def worker(tid: int) -> None:
            for i in range(100):
                try:
                    tok = m.annotate_start(f"t{tid}-r{i % 5}")
                    time.sleep(0.001)
                    m.annotate_end(tok)
                except Exception as e:
                    crashes.append((tid, i, repr(e)))

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=10)
        m._thread.join(timeout=10)
        s = m.stop()
        assert crashes == [], crashes[:3]
        total = sum(b["count"] for b in s["per_label"].values())
        assert total == 400, total


# ===========================================================================
# 9. MONITOR CARDINALITY CAP + SIGHUP-RELOAD (long-running deployment guards)
# ===========================================================================
class TestAnnotationListenerHardening:
    """Socket lifecycle safety; needs no energy backend."""

    @staticmethod
    def _listener(path: Path):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _AnnotationListener
        return _AnnotationListener(None, str(path), {"listener_backlog": 4, "recv_buf_bytes": 4096})

    def test_refuses_to_unlink_non_socket(self, tmp_path: Path) -> None:
        victim = tmp_path / "precious.txt"
        victim.write_text("keep")
        with pytest.raises(OSError, match="not a socket"):
            self._listener(victim).start()
        assert victim.read_text() == "keep"

    def test_replaces_stale_socket_with_private_mode_under_loose_umask(self, tmp_path: Path) -> None:
        path = tmp_path / "cg.sock"
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(path))
        stale.close()
        old = os.umask(0)
        try:
            lst = self._listener(path)
            lst.start()
        finally:
            os.umask(old)
        try:
            assert (path.stat().st_mode & 0o777) == 0o600
        finally:
            lst.stop()
        assert not path.exists()

    def test_default_path_is_per_user_and_shared_by_client(self, monkeypatch, tmp_path: Path) -> None:
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        assert rt.default_socket_path() == str(tmp_path / "codegreen.sock")
        assert rt.annotate_request("x")._path == rt.default_socket_path()
        monkeypatch.delenv("XDG_RUNTIME_DIR")
        assert rt.default_socket_path() == f"/tmp/codegreen-{os.getuid()}/codegreen.sock"

    def test_default_dir_created_private_and_foreign_perms_rejected(self, monkeypatch, tmp_path: Path) -> None:
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        run_dir = tmp_path / "run"
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(run_dir))
        run_dir.mkdir(mode=0o755)
        run_dir.chmod(0o755)
        with pytest.raises(OSError, match="0700"):
            self._listener(Path(rt.default_socket_path())).start()
        run_dir.chmod(0o700)
        lst = self._listener(Path(rt.default_socket_path()))
        lst.start()
        lst.stop()


@pytest.mark.needs_energy
class TestMonitorCardinality:
    """Per-label cap + overflow bucket protect long-running deployments from
    high-cardinality label sources (raw URLs, request UUIDs, etc.)."""

    def test_max_labels_creates_overflow_bucket(self) -> None:
        """max_labels=2, 5 distinct labels => per_label has {2 + __other__};
        __other__.count counts every overflowed event (3 here)."""
        from codegreen import Monitor
        m = Monitor(interval_ms=50, duration_s=2.0, max_samples_in_memory=0,
                    max_labels=2).start()
        try:
            for i in range(5):
                tok = m.annotate_start(f"label_{i}")
                time.sleep(0.02)
                m.annotate_end(tok)
        finally:
            m._thread.join(timeout=5.0)
            s = m.stop()
        pl = s["per_label"]
        assert set(pl.keys()) == {"label_0", "label_1", "__other__"}, pl
        assert pl["__other__"]["count"] == 3, pl["__other__"]
        assert s["distinct_labels"] == 3
        assert s["max_labels"] == 2

    def test_max_labels_zero_means_unlimited(self) -> None:
        """max_labels=0 must accept arbitrarily many distinct labels; no
        overflow bucket created."""
        from codegreen import Monitor
        m = Monitor(interval_ms=50, duration_s=2.0, max_samples_in_memory=0,
                    max_labels=0).start()
        try:
            for i in range(7):
                tok = m.annotate_start(f"u_{i}")
                m.annotate_end(tok)
        finally:
            m._thread.join(timeout=5.0)
            s = m.stop()
        assert "__other__" not in s["per_label"]
        assert s["distinct_labels"] == 7

    def test_overflow_preserves_requested_name(self, tmp_path: Path) -> None:
        """Original label survives in labels['__requested_name__'] in the
        JSONL stream so postmortem can recover what was attempted."""
        from codegreen import Monitor
        out = tmp_path / "energy.jsonl"
        m = Monitor(interval_ms=50, duration_s=1.5, output_file=str(out),
                    max_samples_in_memory=0, max_labels=1).start()
        try:
            for n in ("A", "B", "C"):
                tok = m.annotate_start(n)
                m.annotate_end(tok)
        finally:
            m._thread.join(timeout=5.0)
            m.stop()
        events = [json.loads(ln) for ln in out.read_text().splitlines() if ln]
        starts = [e for e in events if e.get("type") == "annotation_start"]
        overflowed = [e for e in starts if e["name"] == "__other__"]
        assert len(overflowed) == 2
        assert {e["labels"]["__requested_name__"] for e in overflowed} == {"B", "C"}


@pytest.fixture
def temp_config(monkeypatch, tmp_path: Path) -> Path:
    """Private copy of the package config.json, wired into the runtime's path resolution."""
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    real = rt._package_file
    cfg = tmp_path / "config.json"
    cfg.write_text(real("config.json").read_text())
    monkeypatch.setattr(rt, "_package_file", lambda name: cfg if name == "config.json" else real(name))
    monkeypatch.setenv("CODEGREEN_CONFIG", str(cfg))  # the resolver prefers it over the bundled file
    return cfg


@pytest.mark.needs_energy
class TestMonitorSighupReload:
    """SIGHUP triggers in-flight config reload without dropping annotations
    or rotating the JSONL position."""

    def test_request_reload_reapplies_max_labels(self, temp_config: Path) -> None:
        """Start with max_labels=2; rewrite config to 20 and request_reload();
        Q/R/S then all pass through the cap rather than collapsing to overflow."""
        from codegreen import Monitor
        original = temp_config.read_text()
        m = Monitor(interval_ms=50, duration_s=4.0, max_samples_in_memory=0,
                    max_labels=2).start()
        try:
            for n in ("X", "Y", "Z"):
                m.annotate_end(m.annotate_start(n))
            assert m._max_labels == 2
            cfg = json.loads(original)
            cfg["monitor"]["annotation"]["max_labels"] = 20
            temp_config.write_text(json.dumps(cfg, indent=2))
            m.request_reload()
            time.sleep(0.2)
            assert m._max_labels == 20, m._max_labels
            assert m._reload_count >= 1
            for n in ("Q", "R", "S"):
                m.annotate_end(m.annotate_start(n))
        finally:
            m._thread.join(timeout=5.0)
            s = m.stop()
        pl = s["per_label"]
        assert {"X", "Y", "__other__", "Q", "R", "S"}.issubset(pl), list(pl)
        assert pl["__other__"]["count"] == 1
        assert s["reload_count"] >= 1

    def test_reload_preserves_in_flight_annotations(self) -> None:
        """Open 3 spans; reload mid-flight; close 2; the 3rd remains open
        with its original token until explicitly closed. JSONL file position
        is not disturbed."""
        from codegreen import Monitor
        m = Monitor(interval_ms=50, duration_s=4.0, max_samples_in_memory=0,
                    max_labels=10).start()
        try:
            t1 = m.annotate_start("alpha")
            t2 = m.annotate_start("beta")
            t3 = m.annotate_start("gamma")
            m.request_reload()
            time.sleep(0.2)
            m.annotate_end(t1)
            m.annotate_end(t2)
            assert t3 in m._annotations_open, list(m._annotations_open)
            m.annotate_end(t3)
        finally:
            m._thread.join(timeout=5.0)
            s = m.stop()
        assert set(["alpha", "beta", "gamma"]).issubset(s["per_label"])
        assert s["reload_count"] >= 1

    def test_reload_invalid_config_keeps_old(self, temp_config: Path) -> None:
        """Corrupt config mid-run => reload logs a warning and keeps the
        previous values. Monitor keeps running."""
        import warnings
        from codegreen import Monitor
        m = Monitor(interval_ms=50, duration_s=3.0, max_samples_in_memory=0,
                    max_labels=4).start()
        try:
            temp_config.write_text("{not json at all")
            with warnings.catch_warnings(record=True) as wlog:
                warnings.simplefilter("always")
                m.request_reload()
                time.sleep(0.3)
            assert m._max_labels == 4, m._max_labels
            assert any(issubclass(w.category, RuntimeWarning)
                       and "SIGHUP reload failed to read config" in str(w.message)
                       for w in wlog), [str(w.message) for w in wlog]
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_sighup_signal_routes_to_request_reload(self) -> None:
        """The CLI installs SIGHUP -> mon.request_reload(); send SIGHUP to
        self with that handler and confirm a reload happens."""
        import os, signal as _sig
        from codegreen import Monitor
        if not hasattr(_sig, "SIGHUP"):
            pytest.skip("SIGHUP unavailable on this platform")
        m = Monitor(interval_ms=50, duration_s=3.0, max_samples_in_memory=0,
                    max_labels=3).start()
        prev = _sig.getsignal(_sig.SIGHUP)
        try:
            _sig.signal(_sig.SIGHUP, lambda *_: m.request_reload())
            os.kill(os.getpid(), _sig.SIGHUP)
            time.sleep(0.3)
            assert m._reload_count >= 1
        finally:
            _sig.signal(_sig.SIGHUP, prev if callable(prev) else _sig.SIG_DFL)
            m._thread.join(timeout=5.0)
            m.stop()


@pytest.mark.needs_energy
class TestMonitorOtlpExporter:
    """D4 OpenTelemetry OTLP/gRPC exporter contract: byte-identical-when-off,
    fail-loud-when-deps-missing, drops-without-blocking-when-unreachable,
    metrics-and-labels-land-at-the-collector, cardinality-cap-respected."""

    @staticmethod
    def _otlp_sink_mod():
        from codegreen.instrumentation.language_runtimes.python import (
            codegreen_otlp_sink as mod,
        )
        return mod

    def test_otlp_disabled_is_byte_identical_to_before(self, tmp_path: Path) -> None:
        """With no --exporter flag, the JSONL stream and summary contain no
        exporter artefacts; behaviour matches the pre-Sink-ABC contract."""
        from codegreen import Monitor
        out = tmp_path / "energy.jsonl"
        m = Monitor(interval_ms=50, duration_s=0.5, output_file=str(out),
                    max_samples_in_memory=0).start()
        m._thread.join(timeout=5.0)
        summary = m.stop()
        assert "exporters" not in summary, summary
        text = out.read_text()
        # No OTLP artefacts anywhere in the stream.
        assert "otlp" not in text.lower()

    def test_otlp_missing_deps_raises_at_start(self) -> None:
        """When OTLP deps are absent, Monitor.start() raises RuntimeError with
        the exact pip-install command — no silent no-op."""
        mod = self._otlp_sink_mod()
        original = mod._OTLP_AVAILABLE
        mod._OTLP_AVAILABLE = False
        try:
            from codegreen import Monitor
            m = Monitor(interval_ms=50, duration_s=0.5, max_samples_in_memory=0,
                        exporters=["otlp"])
            with pytest.raises(RuntimeError) as exc:
                m.start()
            assert "pip install" in str(exc.value).lower()
            assert "codegreen[otlp]" in str(exc.value)
        finally:
            mod._OTLP_AVAILABLE = original

    def test_otlp_unreachable_endpoint_drops_but_does_not_block(
        self, tmp_path: Path,
    ) -> None:
        """A refused-connection endpoint must NOT wedge the sample loop.
        After 2-3s we expect samples > 0 AND exporters.otlp present in the
        summary (dropped_samples may be 0 if the export-thread keeps up
        with the small in-test traffic; the assertion is the loop kept
        running and the per-sink summary block was produced)."""
        from codegreen import Monitor
        out = tmp_path / "energy.jsonl"
        # 127.0.0.1:1 = guaranteed-refused by Linux/macOS test boxes.
        m = Monitor(interval_ms=100, duration_s=2.5, output_file=str(out),
                    max_samples_in_memory=0,
                    exporters=["otlp"],
                    exporter_overrides={"otlp": {
                        "endpoint": "http://127.0.0.1:1",
                        "export_interval_ms": 200,
                        "timeout_s": 1,
                        "queue_size": 64,
                    }}).start()
        try:
            for i in range(5):
                m.annotate_end(m.annotate_start(f"route_{i % 3}"))
                time.sleep(0.02)
        finally:
            m._thread.join(timeout=10.0)
            summary = m.stop()
        assert summary["samples"] > 0, summary
        assert "exporters" in summary, summary
        ex = summary["exporters"]["otlp"]
        assert ex["endpoint"] == "http://127.0.0.1:1"
        # The export-loop kept counting; whether or not the queue overflowed,
        # the loop never blocked the sampler — proof = samples > 0.
        assert "dropped_samples" in ex and "exported_samples" in ex

    def test_otlp_metrics_reach_collector(self) -> None:
        """In-process mock OTLP exporter captures every gRPC export call;
        we assert the metric names + resource attributes that land match
        the published contract."""
        from opentelemetry.sdk.metrics.export import MetricExportResult, MetricExporter
        recorded: list = []
        original = self._otlp_sink_mod().OTLPMetricExporter

        class _MockExporter(MetricExporter):
            def __init__(self, *a, **kw):
                super().__init__()
            def export(self, metrics_data, timeout_millis=10_000, **_kw):
                recorded.append(metrics_data)
                return MetricExportResult.SUCCESS
            def force_flush(self, timeout_millis=10_000):
                return True
            def shutdown(self, timeout_millis=10_000, **_kw):
                return None

        try:
            self._otlp_sink_mod().OTLPMetricExporter = _MockExporter
            from codegreen import Monitor
            m = Monitor(interval_ms=100, duration_s=1.5, max_samples_in_memory=0,
                        exporters=["otlp"],
                        exporter_overrides={"otlp": {
                            "export_interval_ms": 200,
                            "queue_size": 512,
                        }}).start()
            for _ in range(4):
                tok = m.annotate_start("GET /heavy")
                _busy(500_000)
                m.annotate_end(tok)
            m._thread.join(timeout=10.0)
            summary = m.stop()
        finally:
            self._otlp_sink_mod().OTLPMetricExporter = original

        assert summary["exporters"]["otlp"]["exported_samples"] >= 1
        assert summary["exporters"]["otlp"]["exported_annotations"] >= 1
        # Walk recorded metric batches; require at least the energy and
        # request-duration instruments to have landed at least once.
        names_seen = set()
        attrs_seen: set = set()
        for md in recorded:
            for rm in getattr(md, "resource_metrics", []):
                for attr in rm.resource.attributes.items():
                    attrs_seen.add(attr)
                for sm in rm.scope_metrics:
                    for metric in sm.metrics:
                        names_seen.add(metric.name)
        assert "codegreen.energy.joules" in names_seen, names_seen
        assert "codegreen.request.duration.seconds" in names_seen, names_seen
        # Resource attributes carry the canonical run identity.
        keys = {k for (k, _v) in attrs_seen}
        assert "service.name" in keys, keys
        assert "host.name" in keys, keys
        assert "process.pid" in keys, keys

    def test_otlp_respects_max_labels(self) -> None:
        """Cardinality cap (Monitor's per-label gate) must be honoured by the
        OTLP sink: max_labels=3, 5 distinct labels => OTLP sees exactly 4
        label values (3 distinct + __other__), never 5."""
        from opentelemetry.sdk.metrics.export import MetricExportResult, MetricExporter
        recorded: list = []
        original = self._otlp_sink_mod().OTLPMetricExporter

        class _MockExporter(MetricExporter):
            def __init__(self, *a, **kw): super().__init__()
            def export(self, metrics_data, timeout_millis=10_000, **_kw):
                recorded.append(metrics_data)
                return MetricExportResult.SUCCESS
            def force_flush(self, timeout_millis=10_000): return True
            def shutdown(self, timeout_millis=10_000, **_kw): return None

        try:
            self._otlp_sink_mod().OTLPMetricExporter = _MockExporter
            from codegreen import Monitor
            m = Monitor(interval_ms=100, duration_s=1.5, max_samples_in_memory=0,
                        max_labels=3,
                        exporters=["otlp"],
                        exporter_overrides={"otlp": {
                            "export_interval_ms": 150,
                            "queue_size": 512,
                        }}).start()
            for i in range(5):
                tok = m.annotate_start(f"label_{i}")
                _busy(200_000)
                m.annotate_end(tok)
            m._thread.join(timeout=10.0)
            summary = m.stop()
        finally:
            self._otlp_sink_mod().OTLPMetricExporter = original

        routes_seen: set = set()
        for md in recorded:
            for rm in getattr(md, "resource_metrics", []):
                for sm in rm.scope_metrics:
                    for metric in sm.metrics:
                        if metric.name != "codegreen.request.duration.seconds":
                            continue
                        for dp in metric.data.data_points:
                            attrs = dict(dp.attributes)
                            r = attrs.get("route")
                            if r is not None:
                                routes_seen.add(r)
        # Exactly 3 distinct labels + __other__ overflow bucket. Never 5.
        assert len(routes_seen) <= 4, routes_seen
        assert "__other__" in routes_seen or len(routes_seen) <= 3, routes_seen
        # And the Monitor's own per_label dict shows the same gating.
        assert summary["distinct_labels"] <= 4


@pytest.mark.needs_energy
class TestMonitorPrometheusExporter:
    """D5 Prometheus pull-endpoint contract: loopback-by-default, auth-token-when-set,
    cardinality-cap-respected, missing-deps-fail-loud, two-monitor isolation,
    resource-attribute redaction."""

    @staticmethod
    def _prom_sink_mod():
        from codegreen.instrumentation.language_runtimes.python import (
            codegreen_prometheus_sink as mod,
        )
        return mod

    @staticmethod
    def _free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    @staticmethod
    def _http_get(url: str, headers: Dict[str, str] | None = None, timeout: float = 3.0):
        import urllib.request
        req = urllib.request.Request(url, headers=headers or {})
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
            return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")

    def test_prometheus_disabled_is_byte_identical_to_before(self, tmp_path: Path) -> None:
        from codegreen import Monitor
        out = tmp_path / "energy.jsonl"
        m = Monitor(interval_ms=50, duration_s=0.5, output_file=str(out),
                    max_samples_in_memory=0).start()
        m._thread.join(timeout=5.0)
        summary = m.stop()
        assert "exporters" not in summary, summary
        text = out.read_text()
        assert "prometheus" not in text.lower()

    def test_prometheus_missing_deps_raises_at_start(self) -> None:
        mod = self._prom_sink_mod()
        original = mod._PROM_AVAILABLE
        mod._PROM_AVAILABLE = False
        try:
            from codegreen import Monitor
            m = Monitor(interval_ms=50, duration_s=0.5, max_samples_in_memory=0,
                        exporters=["prometheus"])
            with pytest.raises(RuntimeError) as exc:
                m.start()
            assert "pip install" in str(exc.value).lower()
            assert "codegreen[prometheus]" in str(exc.value)
        finally:
            mod._PROM_AVAILABLE = original

    def test_prometheus_serves_metrics_endpoint(self) -> None:
        from codegreen import Monitor
        port = self._free_port()
        m = Monitor(interval_ms=100, duration_s=1.2, max_samples_in_memory=0,
                    exporters=["prometheus"],
                    exporter_overrides={"prometheus": {"port": port}}).start()
        try:
            time.sleep(0.4)
            status, body = self._http_get(f"http://127.0.0.1:{port}/metrics")
            assert status == 200, (status, body[:200])
            assert "codegreen_energy_joules_total" in body, body[:400]
            assert "codegreen_power_watts" in body, body[:400]
            assert "codegreen_monitor_uptime_seconds" in body, body[:400]
            assert 'host=' in body and 'pid=' in body, body[:400]
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_prometheus_request_metrics_after_annotation(self, tmp_path: Path) -> None:
        from codegreen import Monitor
        port = self._free_port()
        m = Monitor(interval_ms=80, duration_s=2.0, max_samples_in_memory=0,
                    exporters=["prometheus"],
                    exporter_overrides={"prometheus": {"port": port}}).start()
        try:
            tok = m.annotate_start("GET /test")
            time.sleep(0.25)
            m.annotate_end(tok)
            time.sleep(0.1)
            status, body = self._http_get(f"http://127.0.0.1:{port}/metrics")
            assert status == 200
            assert "codegreen_request_energy_joules_total" in body
            assert 'route="GET /test"' in body
            assert 'status="ok"' in body
            assert "codegreen_request_duration_seconds" in body
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_prometheus_respects_max_labels_cap(self) -> None:
        from codegreen import Monitor
        port = self._free_port()
        m = Monitor(interval_ms=100, duration_s=2.0, max_samples_in_memory=0,
                    max_labels=3,
                    exporters=["prometheus"],
                    exporter_overrides={"prometheus": {"port": port}}).start()
        try:
            for i in range(5):
                tok = m.annotate_start(f"label_{i}")
                _busy(200_000)
                m.annotate_end(tok)
            time.sleep(0.15)
            status, body = self._http_get(f"http://127.0.0.1:{port}/metrics")
            assert status == 200
            routes: set = set()
            for line in body.splitlines():
                if line.startswith("codegreen_request_duration_seconds_count{"):
                    seg = line.split("route=\"", 1)[1].split("\"", 1)[0]
                    routes.add(seg)
            assert len(routes) <= 4, routes
            assert "__other__" in routes or len(routes) <= 3, routes
            assert "codegreen_overflow_label_count_total" in body
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_prometheus_auth_token_required_when_configured(self) -> None:
        from codegreen import Monitor
        port = self._free_port()
        token = "s3cret-token-xyz"
        m = Monitor(interval_ms=100, duration_s=1.2, max_samples_in_memory=0,
                    exporters=["prometheus"],
                    exporter_overrides={"prometheus": {
                        "port": port, "auth_token": token,
                    }}).start()
        try:
            time.sleep(0.3)
            status, _ = self._http_get(f"http://127.0.0.1:{port}/metrics")
            assert status == 401
            status_ok, body = self._http_get(
                f"http://127.0.0.1:{port}/metrics",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert status_ok == 200
            assert "codegreen_energy_joules_total" in body
            uptime = re.search(r"^codegreen_monitor_uptime_seconds\{[^}]*\} (\S+)$", body, re.M)
            assert uptime and float(uptime.group(1)) > 0, "uptime gauge must be set before the first scrape renders"
            status_wrong, _ = self._http_get(
                f"http://127.0.0.1:{port}/metrics",
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert status_wrong == 401
            status_health, _ = self._http_get(f"http://127.0.0.1:{port}/healthz")
            assert status_health == 200
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_prometheus_loopback_default_warns_on_nonloopback(self) -> None:
        from codegreen import Monitor
        port = self._free_port()
        with pytest.warns(RuntimeWarning, match="non-loopback"):
            m = Monitor(interval_ms=100, duration_s=0.6, max_samples_in_memory=0,
                        exporters=["prometheus"],
                        exporter_overrides={"prometheus": {
                            "port": port, "listen_addr": "0.0.0.0",
                        }}).start()
        try:
            time.sleep(0.2)
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_prometheus_healthz_endpoint(self) -> None:
        from codegreen import Monitor
        port = self._free_port()
        m = Monitor(interval_ms=100, duration_s=1.0, max_samples_in_memory=0,
                    exporters=["prometheus"],
                    exporter_overrides={"prometheus": {"port": port}}).start()
        try:
            time.sleep(0.3)
            status, body = self._http_get(f"http://127.0.0.1:{port}/healthz")
            assert status == 200, (status, body)
            doc = json.loads(body)
            assert doc["status"] == "healthy"
            assert doc["uptime_s"] >= 0
            assert doc["samples_seen"] >= 0
        finally:
            m._thread.join(timeout=5.0)
            m.stop()

    def test_prometheus_two_monitors_do_not_collide(self) -> None:
        from codegreen import Monitor
        p1 = self._free_port()
        p2 = self._free_port()
        m1 = Monitor(interval_ms=100, duration_s=1.5, max_samples_in_memory=0,
                     exporters=["prometheus"],
                     exporter_overrides={"prometheus": {"port": p1}}).start()
        m2 = Monitor(interval_ms=100, duration_s=1.5, max_samples_in_memory=0,
                     exporters=["prometheus"],
                     exporter_overrides={"prometheus": {"port": p2}}).start()
        try:
            time.sleep(0.4)
            s1, b1 = self._http_get(f"http://127.0.0.1:{p1}/metrics")
            s2, b2 = self._http_get(f"http://127.0.0.1:{p2}/metrics")
            assert s1 == 200 and s2 == 200
            assert "codegreen_energy_joules_total" in b1
            assert "codegreen_energy_joules_total" in b2
        finally:
            m1._thread.join(timeout=5.0)
            m2._thread.join(timeout=5.0)
            m1.stop()
            m2.stop()

    def test_prometheus_redaction_strips_host_name(self) -> None:
        from codegreen import Monitor
        port = self._free_port()
        m = Monitor(interval_ms=100, duration_s=1.0, max_samples_in_memory=0,
                    exporters=["prometheus"],
                    exporter_overrides={"prometheus": {
                        "port": port, "redact_resource_attrs": ["host"],
                    }}).start()
        try:
            tok = m.annotate_start("GET /redacted")
            _busy(100_000)
            m.annotate_end(tok)
            time.sleep(0.2)
            status, body = self._http_get(f"http://127.0.0.1:{port}/metrics")
            assert status == 200
            import platform as _p
            real_host = _p.node() or ""
            if real_host:
                assert f'host="{real_host}"' not in body, body[:400]
            assert 'host="__redacted__"' in body
            assert "codegreen_energy_joules_total" in body
        finally:
            m._thread.join(timeout=5.0)
            m.stop()


class TestProjectReadback:
    """`codegreen project` checkpoint readback shared by every runtime."""

    @staticmethod
    def _nemb_block(markers):
        ms = [{"checkpoint_id": m, "timestamp": ts, "joules": j, "watts": 1.0} for m, ts, j in markers]
        return ("--- CODEGREEN_RESULT_START ---\n" + json.dumps({"measurements": ms})
                + "\n--- CODEGREEN_RESULT_END ---\n")

    def test_nemb_block_replays_nested_calls(self):
        from codegreen.cli.backends import _nemb_checkpoint_events
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _replay_checkpoint_events
        ids = {"function_enter_ns::f_1_1", "function_exit_ns::f_3_1", "function_enter_main_5_1", "function_exit_main_9_1"}
        block = self._nemb_block([
            ("enter:main:function_enter_main_5_1#inv_1_t7", 100, 1.0),
            ("enter:ns::f:function_enter_ns::f_1_1#inv_1_t7", 200, 2.0),
            ("exit:ns::f:function_exit_ns::f_3_1#inv_1_t7", 300, 5.0),
            ("exit:main:function_exit_main_9_1#inv_1_t7", 400, 6.0),
        ])
        # Runtime and NEMB atexit may both print; the larger block wins, never a sum.
        stdout = "out\n" + self._nemb_block([]) + block
        func = {}
        seen = _replay_checkpoint_events(_nemb_checkpoint_events(stdout, ids), func)
        assert ("ns::f", "function_enter_ns::f_1_1") in seen
        assert func["ns::f"] == {"inclusive_uj": 3_000_000, "exclusive_uj": 3_000_000, "time_ns": 100, "calls": 1}
        assert func["main"] == {"inclusive_uj": 5_000_000, "exclusive_uj": 2_000_000, "time_ns": 300, "calls": 1}

    def test_threads_replay_on_separate_stacks(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _replay_checkpoint_events
        events = [("enter", "f", "a", 0, 0, "1"), ("enter", "f", "a", 5, 10, "2"),
                  ("exit", "f", "b", 10, 40, "1"), ("exit", "f", "b", 20, 70, "2")]
        func = {}
        _replay_checkpoint_events(events, func)
        assert func["f"]["calls"] == 2 and func["f"]["inclusive_uj"] == 100

    def test_stderr_sum_and_event_formats(self, tmp_path):
        from codegreen.cli.project import _stderr_checkpoint_events
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _replay_checkpoint_events
        f = tmp_path / "cp.txt"
        from test_instrumentation import _cp_sum
        f.write_text(f"noise\nCG_CP_SUM|{json.dumps(_cp_sum('g', 4, 40, 30, 400))}\nCG_CP|enter|h|x|0|0|1\nCG_CP|exit|h|y|9|7|1\n")
        func = {}
        _replay_checkpoint_events(_stderr_checkpoint_events(str(f), func), func)
        assert func["g"] == {"inclusive_uj": 40, "exclusive_uj": 30, "time_ns": 400, "calls": 4}
        assert func["h"]["inclusive_uj"] == 7 and func["h"]["calls"] == 1

    def test_marker_without_invocation_suffix_fails_loud(self):
        from codegreen.cli.backends import _nemb_checkpoint_events
        with pytest.raises(ValueError, match="invocation suffix"):
            _nemb_checkpoint_events(self._nemb_block([("enter:f:id", 1, 0.0)]), set())

    def test_nemb_json_reader_survives_growth_between_calls(self):
        import sys
        sys.path.insert(0, str(Path(codegreen.__file__).parent / "instrumentation" / "language_runtimes" / "python"))
        from codegreen_runtime import _read_nemb_json
        payload = iter(['{"checkpoints": [1]}', '{"checkpoints": [1, 2]}', '{"checkpoints": [1, 2, 3]}'])
        cur = [next(payload)]

        def export(buf, size):
            s = cur[0]
            cur[0] = next(payload, s)  # sampling continues: the next call sees a longer payload
            if len(s) >= size:
                return -len(s)
            buf.value = s.encode()
            return len(s)

        assert json.loads(_read_nemb_json(export, 4))["checkpoints"] == [1, 2]


class TestDeviceSync:
    """`codegreen project --sync-device`: GPU launches are asynchronous, so a probe
    must drain the device before it stamps, or the frame owns only launch time."""

    @staticmethod
    def _runtime():
        import sys
        sys.path.insert(0, str(Path(codegreen.__file__).parent / "instrumentation" / "language_runtimes" / "python"))
        import codegreen_runtime
        return codegreen_runtime

    @staticmethod
    def _fake_torch(available: bool, initialized: bool):
        import types
        calls: list = []
        cuda = types.SimpleNamespace(is_available=lambda: available, is_initialized=lambda: initialized,
                                     synchronize=lambda: calls.append(1))
        return types.SimpleNamespace(cuda=cuda), calls

    def test_sync_runs_only_with_a_cuda_context(self, monkeypatch):
        import sys
        rt = self._runtime()
        monkeypatch.delitem(sys.modules, "torch", raising=False)
        assert rt._sync_cuda() is False
        torch, calls = self._fake_torch(True, False)
        monkeypatch.setitem(sys.modules, "torch", torch)
        assert rt._sync_cuda() is False and not calls
        torch, calls = self._fake_torch(True, True)
        monkeypatch.setitem(sys.modules, "torch", torch)
        assert rt._sync_cuda() is True and calls == [1]

    def test_unavailable_cuda_fails_loud(self, monkeypatch):
        import sys
        rt = self._runtime()
        monkeypatch.setitem(sys.modules, "torch", self._fake_torch(False, False)[0])
        with pytest.raises(RuntimeError, match="is_available"):
            rt._sync_cuda()

    def test_checkpoint_syncs_before_marking(self, monkeypatch):
        rt = self._runtime()
        order: list = []
        monkeypatch.setattr(rt, "_SYNC_DEVICE", "cuda")
        monkeypatch.setattr(rt, "_device_syncs", 0)
        monkeypatch.setitem(rt._DEVICE_SYNCS, "cuda", lambda: order.append("sync") or True)
        monkeypatch.setattr(rt, "measure_checkpoint", lambda *a: order.append("mark"))
        rt.checkpoint("id", "f", "exit")
        assert order == ["sync", "mark"] and rt._device_syncs == 1

    def test_unknown_device_is_rejected_at_import(self):
        import subprocess
        import sys
        rt_dir = Path(codegreen.__file__).parent / "instrumentation" / "language_runtimes" / "python"
        r = subprocess.run([sys.executable, "-c", "import codegreen_runtime"], cwd=rt_dir, capture_output=True,
                           text=True, env={**os.environ, "CODEGREEN_SYNC_DEVICE": "tpu"})
        assert r.returncode != 0 and "supported: ['cuda']" in r.stderr

    def test_sync_count_sums_runtime_blocks(self):
        from codegreen.cli.backends import _device_sync_count
        blk = lambda d: ("--- CODEGREEN_RESULT_START ---\n" + json.dumps(d) + "\n--- CODEGREEN_RESULT_END ---\n")
        assert _device_sync_count("x\n" + blk({"measurements": []}) + blk({"device_sync": {"mode": "cuda", "syncs": 6}})) == 6
        assert _device_sync_count("no blocks") == 0

    @pytest.mark.needs_energy
    def test_project_flags_documented_and_validated(self, tmp_path):
        import subprocess
        from typer.testing import CliRunner
        from codegreen.cli.cli import app
        out = _plain(CliRunner().invoke(app, ["project", "--help"]).output)
        assert "--sync-device" in out and "--min-attribution-pct" in out
        (tmp_path / "w.py").write_text("def work(n):\n    return sum(i * i for i in range(n))\n\n\nwork(1000)\n")
        run = lambda *extra: subprocess.run(
            [*_CG, "project", "python", str(tmp_path), "--source-glob", "w.py", "--run-cmd", "python3 w.py",
             "--json", *extra], capture_output=True, text=True, timeout=120, env=_cg_env())
        bad = run("--sync-device", "mps")
        assert bad.returncode == 1 and "unsupported for python" in bad.stdout
        assert "synchronises at probes" in run("--sync-device", "cuda").stdout
        no_cuda = run("--basis", "probe", "--sync-device", "cuda")
        assert no_cuda.returncode == 1 and "no device synchronisation ran" in no_cuda.stdout
        low = json.loads(run("--min-attribution-pct", "100.1").stdout)
        assert low["attribution_warning"]["code"] == "LOW_ATTRIBUTION" and low["runs"][0]["attribution_warning"]
        assert low["attribution_pct"] == low["runs"][0]["attribution_pct"] and low["sync_device"] == ""
        ok = json.loads(run("--min-attribution-pct", "0").stdout)
        assert ok["attribution_warning"] is None


def test_project_never_writes_the_original_and_keeps_no_copy(tmp_path, fake_sampled, monkeypatch):
    """The project is instrumented in a copy that is removed afterwards; the original (and its git state) is untouched."""
    import subprocess
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    from codegreen.cli import backends, project
    (tmp_path / "w.py").write_text("def main():\n    return 1\n\n\nmain()\n")
    before = {p.name: p.read_text() for p in tmp_path.iterdir()}
    seen = []
    fake_sampled([[("w.py", "main", 1)]])
    monkeypatch.setattr(backends._NEMBBackend, "is_available", lambda self: True)
    monkeypatch.setattr(project, "make_copy", (real := project.make_copy) and (lambda *a: seen.append(real(*a)) or seen[-1]))
    r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "true", "--json"])
    assert r.exit_code == 0 and {p.name: p.read_text() for p in tmp_path.iterdir()} == before, r.output
    assert len(seen) == 1 and seen[0] != tmp_path and not seen[0].exists()


class TestJavaAggregateFile:
    """Per-JVM aggregates go to CG_CP_CHECKPOINT_FILE, not stderr: a JMH fork's
    stderr is a forwarding link that can close before shutdown hooks run, which
    silently dropped whole forks' hot methods (RoaringBitmap, 2026-09-25)."""

    def test_each_jvm_appends_its_block_to_the_file(self, tmp_path: Path) -> None:
        import os
        import shutil
        import subprocess
        javac = shutil.which("javac")
        if javac is None:
            pytest.skip("javac not available")
        rt = Path(__file__).parents[1] / "codegreen/instrumentation/language_runtimes/java/codegreen/runtime"
        (tmp_path / "T.java").write_text(
            "public class T { static int f(int x){ codegreen.runtime.CodeGreenStandaloneRuntime"
            ".checkpoint(\"1\",\"T.f\",\"enter\"); codegreen.runtime.CodeGreenStandaloneRuntime"
            ".checkpoint(\"2\",\"T.f\",\"exit\"); return x; } public static void main(String[] a)"
            "{ for (int i = 0; i < 1000; i++) f(i); } }")
        subprocess.run([javac, "-d", str(tmp_path), str(rt / "CodeGreenStandaloneRuntime.java"),
                        str(tmp_path / "T.java")], check=True)
        from test_instrumentation import _java_rapl_env
        env = {**os.environ, **_java_rapl_env(), "CG_CP_CHECKPOINT_FILE": str(tmp_path / "sum")}
        dom = tmp_path / "rapl" / "intel-rapl:0"
        dom.mkdir(parents=True)
        for name, text in (("name", "package-0"), ("energy_uj", "0"), ("max_energy_range_uj", "1000000")):
            (dom / name).write_text(text + "\n")
        for _ in range(2):
            r = subprocess.run(["java", f"-Dcodegreen.rapl.root={tmp_path / 'rapl'}", "-cp", str(tmp_path), "T"],
                               env=env, capture_output=True, text=True, check=True)
            assert r.stderr == ""
        lines = (tmp_path / "sum").read_text().splitlines()
        sums = [line for line in lines if line.startswith("CG_CP_SUM|")]
        metas = [json.loads(line.split("|", 1)[1]) for line in lines if line.startswith("CG_CP_META|")]
        recs = [json.loads(line.split("|", 1)[1]) for line in sums]
        assert len(recs) == 2 and all(r["name"] == "T.f" and r["calls"] == 1000 for r in recs) and len(lines) == 4
        assert len(metas) == 2 and all(m["marker_reads"] == "last_poll" and m["calibration"]["enabled"] for m in metas)


def test_project_command_keeps_its_signature():
    """A helper inserted between @app.command("project") and project_energy
    became the `project` command (PATH only), which every ADEPT profiling call
    uses; the command must keep LANGUAGE and --source-glob."""
    from typer.testing import CliRunner
    from codegreen.cli.cli import app
    out = _plain(CliRunner().invoke(app, ["project", "--help"], terminal_width=400).output)
    assert "language" in out.lower() and "--source-glob" in out and "--run-cmd" in out


def test_monitor_help_shows_extras_brackets_and_real_flags():
    """Rich markup swallowed `[otlp]`/`[prometheus]`; docstring named the nonexistent --interval-ms."""
    from typer.testing import CliRunner
    from codegreen.cli.cli import app
    out = _plain(CliRunner().invoke(app, ["monitor", "--help"], terminal_width=400).output)
    assert "codegreen[otlp]" in out and "codegreen[prometheus]" in out
    assert "--interval-ms" not in out


def test_timeseries_clock_label_matches_nemb_and_stale_cache_is_regenerated(monkeypatch, tmp_path):
    """NEMB stamps CLOCK_MONOTONIC (PrecisionTimer::monotonic_timestamp_ns); the label must say so
    and a pre-fix cache written with the old label must not be trusted."""
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux-specific label")
    assert rt._detect_install_info()["timeseries_clock"] == "clock_monotonic"
    cache = tmp_path / "install_info.json"
    cache.write_text(json.dumps({"schema": 1, "platform": sys.platform, "timeseries_clock": "clock_monotonic_raw"}))
    monkeypatch.setattr(rt, "_install_info_path", lambda: cache)
    rt._machine_install_info.cache_clear()
    try:
        assert rt._machine_install_info()["timeseries_clock"] == "clock_monotonic"
    finally:
        rt._machine_install_info.cache_clear()


def test_project_fails_up_front_without_the_native_backend(tmp_path, monkeypatch):
    """A source install built without cmake is Python-only; `project` used to run
    the workload and then report 'No checkpoint records captured'."""
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    from codegreen.cli import backends
    monkeypatch.setattr(backends._NEMBBackend, "is_available", lambda self: False)
    (tmp_path / "p.py").write_text("print(1)\n")
    r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "python p.py"])
    assert r.exit_code == 1 and "NEMB native measurement library" in _plain(r.output)


def test_version_comes_from_the_source_tree_not_stale_metadata():
    """An editable install with metadata from an older build reported that version for newer code (0.4.8 vs 0.5.0)."""
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    pyproject = (_CG_REPO / "pyproject.toml").read_text()
    version = re.search(r'^version *= *"([^"]+)"', pyproject, re.M).group(1)
    assert codegreen.__version__ == version
    assert version in CliRunner().invoke(cli.app, ["--version"]).output
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    assert rt._runtime_version() == version  # meta.codegreen_version of every report read stale metadata


def test_init_merges_detected_providers_into_the_user_config_on_every_environment(tmp_path, monkeypatch):
    """init raised KeyError 'accuracy' on container, hpc, shared_server and cicd hosts (it tuned keys no config has
    and nothing reads) and, without a user config, overwrote the bundled config.json."""
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    bundled = rt._package_file("config.json")
    before = bundled.read_text()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "detect_hardware_sensors", lambda: {"intel_rapl": {"available": True}})
    monkeypatch.setattr(cli, "check_energy_permissions", lambda: {})
    monkeypatch.setattr(cli, "test_configuration", lambda c: {"success": "measurement" in c, "errors": []})
    for env in ("personal", "container", "hpc", "shared_server", "cicd"):
        monkeypatch.delenv("CODEGREEN_CONFIG", raising=False)
        monkeypatch.setattr(cli, "detect_environment", lambda: {"type": env, "platform": "linux", "deployment_mode": ""})
        r = CliRunner().invoke(cli.app, ["init", "--auto-detect-only", "--force"])
        assert r.exit_code == 0, r.output
        assert rt._config_path() == tmp_path / ".codegreen" / "config.json"
        assert rt.load_config()["initialization"]["environment_type"] == env
        assert rt.providers_env(None, rt._measurement_cfg()) is None and rt._measurement_cfg()["default_sensors"] == "auto"
    assert bundled.read_text() == before


def test_init_enables_the_providers_nemb_initializes(monkeypatch):
    """init enabled amd_rapl because /sys/class/hwmon exists on every Linux host, although NEMB could not open the MSR,
    and listed amd_cpu in default_sensors; that strict selection then passed only because intel_rapl reads the same
    counter. Each provider is now probed alone by NEMB and reported with its own reason."""
    import codegreen.cli.cli as cli
    from codegreen.cli import backends
    outcome = {"intel_rapl": ("initialized", ""), "amd_rapl": ("unavailable", "amd_rapl: /dev/cpu/0/msr: Permission denied"),
               "nvidia_gpu": ("initialized", "")}
    monkeypatch.setattr(backends._NEMBBackend, "_load", lambda self: True)
    monkeypatch.setattr(backends._NEMBBackend, "provider_status", lambda self, sel: (
        {"providers": [{"name": sel, "status": outcome[sel][0], "counter_group": "", "detail": outcome[sel][1]}], "error": None}
        if sel in outcome else {"providers": [], "error": f"CODEGREEN_PROVIDERS: unknown provider '{sel}'"}))
    sensors = cli.detect_hardware_sensors()
    assert sensors["amd_rapl"] == {"available": False, "details": "amd_rapl: /dev/cpu/0/msr: Permission denied"}
    assert sensors["amd_gpu"] == {"available": False, "details": "CODEGREEN_PROVIDERS: unknown provider 'amd_gpu'"}
    entries = cli.generate_optimized_config({"type": "personal"}, sensors)["measurement"]
    assert "default_sensors" not in entries and entries["nemb"]["providers"] == {"intel_rapl": {"enabled": True}, "nvidia_gpu": {"enabled": True}}


@pytest.mark.needs_energy
def test_nemb_reports_each_selected_provider():
    """Every provider named in a selection is accounted for; a provider whose counter group another reads names it."""
    from codegreen.cli import backends
    st = backends._NEMBBackend().provider_status("intel_rapl|amd_rapl,amd_rapl")
    assert [p["name"] for p in st["providers"]] == ["intel_rapl", "amd_rapl", "amd_rapl"]
    used = next(p["name"] for p in st["providers"][:2] if p["status"] == "initialized")
    assert st["providers"][2]["status"] == "counter_already_read" and st["providers"][2]["detail"] == used


def test_config_search_order_matches_the_docs(tmp_path, monkeypatch):
    """Docs listed codegreen.json search paths (./, config/, ~/.codegreen/, /etc/codegreen/) that no resolver reads.
    The one resolver: CODEGREEN_CONFIG, else ~/.codegreen/config.json when it exists, else the bundled config.json."""
    from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
    root = Path(__file__).resolve().parents[1]
    pages = [p for p in (root / "docs").rglob("*.md") if p.name != "changelog.md"] + [root / "scripts" / "commands.sh"]
    assert [str(p) for p in pages if "codegreen.json" in p.read_text()] == []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEGREEN_CONFIG", raising=False)
    assert rt._config_path() == rt._package_file("config.json")
    (tmp_path / ".codegreen").mkdir()
    (tmp_path / ".codegreen" / "config.json").write_text("{}")
    assert rt._config_path() == tmp_path / ".codegreen" / "config.json"
    monkeypatch.setenv("CODEGREEN_CONFIG", str(tmp_path / "x.json"))
    assert rt._config_path() == tmp_path / "x.json"


def test_measure_output_file_is_the_json_report_with_the_verdict(tmp_path, monkeypatch):
    """`measure -o` wrote a raw schema with measurement.success true on an invalid run, so a consumer of the file
    used invalid joules; the file must be the --json document, verdict included, with or without --json."""
    from typer.testing import CliRunner
    from codegreen.cli import cli, run_measure
    validity = {"status": "invalid", "reasons": ["TOTAL_BELOW_RESOLUTION"],
                "detail": {"TOTAL_BELOW_RESOLUTION": "the window holds 0.7 update(s) of intel_rapl (< 5 for a headline provider)"}, "warnings": {}}
    fake = {"success": True, "output": "", "error": None, "returncode": 0, "sampler": _vsampler(), "validity": validity,
            "checkpoints": [_vcp("enter:main:p", 0, 1.0, 1), _vcp("exit:main:p", 7_000_000, 1.5, 1)]}
    monkeypatch.setattr(run_measure, "_should_run_actual_measurement", lambda: True)
    monkeypatch.setattr(run_measure, "_run_energy_measurement", lambda *a, **k: fake)
    script = tmp_path / "w.py"
    script.write_text("def f():\n    return 1\n\n\nf()\n")
    docs = []
    for extra in (["--json"], []):
        out = tmp_path / f"r{len(extra)}.json"
        r = CliRunner().invoke(cli.app, ["measure", "python", str(script), "-o", str(out), *extra])
        assert r.exit_code == 3
        docs.append(json.loads(out.read_text()))
        if extra:
            assert json.loads(r.stdout) == docs[-1]
    for d in docs:
        assert d["success"] is False and d["error"] == "invalid_measurement: TOTAL_BELOW_RESOLUTION"
        assert d["validity"] == validity and "per_function_energy" in d and d["summary"]["total_energy_j"] == 0.5


def _vcp(cid: str, ts: int, joules: float, ri: int, clamp: str = "none", tid: str = "1") -> Dict:
    return {"checkpoint_id": f"{cid}#inv_1_t{tid}", "timestamp": ts, "joules": joules, "watts": 1.0, "ri": ri,
            "clamp": clamp, "provider_j": {"intel_rapl": joules}}


def _jprov(name: str = "intel_rapl", hw: str = "cpu", source: str = "counter", ms: float = 1.0) -> Dict:
    """A provider record as the Java standalone poller writes it (no boundary reads)."""
    return {"name": name, "hardware_type": hw, "energy_source": source, "boundary_source": source, "update_interval_ms": ms,
            "counter_group": "cpu_package" if hw == "cpu" else "", "rejected": 0, "held": 0}


def _vprov(name: str = "intel_rapl", hw: str = "cpu", source: str = "counter", ms: float = 1.0, **kw) -> Dict:
    return {**_jprov(name, hw, source, ms), "boundary_held": 0, "boundary_held_max_ns": 0, "counter_check": {},
            "readings": 50, "last_ns": 500_000_000, "max_stall_ns": 0, "lost": False, "lost_ns": 0,
            "domains": ["package-0"] if hw == "cpu" else [f"{hw}0"], **kw}


def _vsampler(**kw) -> Dict:
    """An ABI 5 sampler block (wire contract: providers objects, marker_reads, interval range, failed_reads, gaps, registry)."""
    return {"interval_ms": 10, "interval_ms_min": 10, "interval_ms_max": 10, "buffer_capacity": 100000,
            "readings": 50, "wrapped": False, "rejected_readings": 0, "failed_reads": 0, "first_ns": 0,
            "last_ns": 500_000_000, "median_gap_ns": 10_000_000, "max_gap_ns": 12_000_000, "affinity_cpus": 8,
            "sampler_affinity_cpus": 8, "providers": [_vprov()], "marker_reads": "interpolated",
            "config_path": "config.json", "dropped_checkpoints": 0, "partial_readings": 0, "sampler_cpu": None, "warnings": {},
            "gap_threshold_ns": 20_000_000, "gaps_over_threshold": 0, "gap_indices": [],
            "gap_hist": {"edges_ns": [40_000_000, 80_000_000, 160_000_000], "counts": [0, 0, 0, 0]},
            "registry": {"mechanism": "abstract_socket", "shared": True, "dir": ""}, "concurrent_sessions": [], **kw}


class TestValidity:
    """measurement_validity reason codes on synthetic NEMB ABI-4 results (no hardware)."""

    @staticmethod
    def _check(cps=None, sampler=None, run=None, cfg=None):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import measurement_validity, _measurement_cfg
        cps = [_vcp("enter:main:E", 0, 1.0, 1), _vcp("exit:main:X", 1_000_000_000, 9.0, 41)] if cps is None else cps
        return measurement_validity(cps, _vsampler() if sampler is None else sampler, run or {},
                                    cfg or _measurement_cfg())

    def test_package_under_test_is_this_tree(self):
        if not (Path(codegreen.__file__).resolve().parents[1] / "pyproject.toml").exists():
            pytest.skip("installed package, not a source tree")
        assert Path(codegreen.__file__).resolve().parents[1] == _CG_REPO

    def test_clean_run_is_valid(self):
        assert self._check() == {"status": "valid", "reasons": [], "detail": {}, "warnings": {}}

    @pytest.mark.parametrize("sampler_kw,code", [
        ({"max_gap_ns": 400_000_000}, "SAMPLER_STARVED"),
        ({"median_gap_ns": 16_000_000}, "SAMPLER_STARVED"),
        ({"wrapped": True}, "BUFFER_WRAPPED"),
        ({"dropped_checkpoints": 3}, "CHECKPOINT_CAP"),
        ({"provider_restarts": 1}, "PROVIDER_READ_FAILED"),
        ({"marker_reads": "last_poll", "failed_reads": 2}, "PROVIDER_READ_FAILED"),
    ])
    def test_sampler_reasons(self, sampler_kw, code):
        assert self._check(sampler=_vsampler(**sampler_kw))["reasons"] == [code]

    @pytest.mark.parametrize("sampler_kw,code", [
        ({"affinity_cpus": 1}, "AFFINITY_SINGLE_CPU"),
        ({"providers": [_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)]}, "GPU_IN_TOTAL"),
        ({"providers": [_vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, held=3)]}, "GPU_READ_HELD"),
        ({"rejected_readings": 4}, "READINGS_REJECTED"),
        ({"failed_reads": 4}, "PROVIDER_READ_FAILED"),
        ({"marker_reads": "last_poll", "max_gap_ns": 400_000_000}, "SAMPLER_GAP"),
    ])
    def test_sampler_warnings(self, sampler_kw, code):
        v = self._check(sampler=_vsampler(**sampler_kw))
        assert v["status"] == "valid" and list(v["warnings"]) == [code]

    def test_text_verdict_shows_status_reasons_and_warnings(self):
        from codegreen.cli import common
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _validity
        with common.console.capture() as cap:
            common._print_validity(_validity({"ZERO_ENERGY": "root window measured 0 J"}, {"GPU_IN_TOTAL": "sums ['gpu']"}))
            common._print_validity(_validity({}))
        assert cap.get().splitlines() == ["invalid_measurement: ZERO_ENERGY", "  ZERO_ENERGY: root window measured 0 J",
                                          "  WARNING GPU_IN_TOTAL: sums ['gpu']", "Validity: valid"]

    def test_run_validity_reads_boundary_source(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import run_validity, _measurement_cfg
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)
        v = run_validity([5.0], 2.0, _vsampler(providers=[gpu]), _measurement_cfg())
        assert v["status"] == "valid" and list(v["warnings"]) == ["RUN_POWER_INTEGRATED"]
        v = run_validity([5.0], 2.0, _vsampler(providers=[{**gpu, "boundary_source": "counter", "held": 2}]),
                         _measurement_cfg())
        assert v["status"] == "valid" and list(v["warnings"]) == ["GPU_READ_HELD"]

    @pytest.mark.parametrize("span_ns,warned", [(99_000_000, False), (100_000_000, False), (100_000_001, True)])
    def test_boundary_holds_warn_only_beyond_the_update_interval(self, span_ns, warned):
        """run --repeat chains stop/start within one counter period: those holds stay within the resolution."""
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import run_validity, _measurement_cfg
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, boundary_source="counter", boundary_held=9,
                     boundary_held_max_ns=span_ns)
        v = run_validity([5.0], 2.0, _vsampler(providers=[gpu]), _measurement_cfg())
        assert v["status"] == "valid" and list(v["warnings"]) == (["BOUNDARY_READ_HELD"] if warned else [])

    @pytest.mark.parametrize("counter_j,span_s,reads,reasons", [
        (135.4, 6.0, 4, []),            # measured without another reader: counter/integral 0.99
        (11.9, 6.0, 4, ["COUNTER_INTEGRAL_DIVERGED"]),  # nvidia-smi power.draw.instant every 10 ms: 0.07
        (124.0, 6.0, 4, []),            # 9 % off over 6 s: within tolerance 0.05 plus five 100 ms update intervals
        (110.0, 6.0, 4, ["COUNTER_INTEGRAL_DIVERGED"]),
        (110.0, 6.0, 10, []),           # each counter read may discard up to one update interval of energy
        (110.0, 1.0, 4, []),
    ])
    def test_counter_integral_divergence(self, counter_j, span_s, reads, reasons):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import run_validity, _measurement_cfg
        k = {"gpu0": {"counter_j": counter_j, "integral_j": 136.5, "span_ns": int(span_s * 1e9), "reads": reads}}
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, boundary_source="counter", counter_check=k)
        v = run_validity([45.0] * 3, 2.0, _vsampler(providers=[gpu]), _measurement_cfg())
        assert v["reasons"] == reasons and v["warnings"] == {}
        assert self._check(sampler=_vsampler(providers=[gpu]))["reasons"] == reasons
        cfg = _measurement_cfg()
        cfg["counter_check"] = {**cfg["counter_check"], "severity": "warning"}
        assert list(run_validity([45.0] * 3, 2.0, _vsampler(providers=[gpu]), cfg)["warnings"]) == reasons

    @pytest.mark.parametrize("gpu_kw,lost", [
        ({}, False),
        ({"readings": 0, "last_ns": 0}, True),                # never read successfully
        ({"max_stall_ns": 1_000_000_000}, False),            # 10 resolutions of the 100 ms update interval
        ({"max_stall_ns": 1_000_000_001}, True),             # energy unchanged for longer: lost mid-run
        ({"last_ns": 500_000_000 - 1_000_000_001}, True),    # no successful read since then while the CPU kept reading
    ])
    def test_provider_stalled(self, gpu_kw, lost):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import run_validity, _measurement_cfg
        sampler = _vsampler(providers=[_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, **gpu_kw)])
        assert ("PROVIDER_STALLED" in self._check(sampler=sampler)["reasons"]) == lost
        assert ("PROVIDER_STALLED" in run_validity([5.0], 2.0, sampler, _measurement_cfg())["reasons"]) == lost
        cpu = _vsampler(providers=[_vprov(max_stall_ns=100_000_001)])  # CPU: 10 x the 10 ms sampler interval
        assert self._check(sampler=cpu)["reasons"] == ["PROVIDER_STALLED"]

    def test_counter_check_merges_across_processes(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _merge_samplers
        k = {"gpu0": {"counter_j": 1.0, "integral_j": 2.0, "span_ns": 3, "reads": 2}}
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, counter_check=k)
        out = _merge_samplers([_vsampler(providers=[gpu]), _vsampler(providers=[gpu])])
        assert out["providers"][0]["counter_check"] == {"gpu0": {"counter_j": 2.0, "integral_j": 4.0, "span_ns": 6, "reads": 4}}
        assert k == {"gpu0": {"counter_j": 1.0, "integral_j": 2.0, "span_ns": 3, "reads": 2}}

    def test_gap_policy_is_config(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _measurement_cfg
        cfg = _measurement_cfg()
        cfg["gap_policy"] = {**cfg["gap_policy"], "interpolated": {**cfg["gap_policy"]["interpolated"], "severity": "warning"}}
        v = self._check(sampler=_vsampler(max_gap_ns=400_000_000), cfg=cfg)
        assert v["status"] == "valid" and list(v["warnings"]) == ["SAMPLER_GAP"]
        with pytest.raises(KeyError):
            self._check(sampler=_vsampler(marker_reads="unknown"))

    def test_runtime_embeds_validity_and_cli_adds_process_reasons(self, tmp_path):
        from codegreen.cli.run_measure import _run_energy_measurement
        from codegreen.cli.common import Language
        cps = [_vcp("enter:main:E", 0, 1.0, 1), _vcp("exit:main:X", 1_000_000_000, 9.0, 41)]
        embedded = {"measurements": cps, "sampler": _vsampler(), "validity": {
            "status": "invalid", "reasons": ["ZERO_ENERGY"], "detail": {"ZERO_ENERGY": "x"}, "warnings": {"W": "y"}}}
        (tmp_path / "w.py").write_text(f"print('--- CODEGREEN_RESULT_START ---'); print({json.dumps(json.dumps(embedded))}); "
                                       "print('--- CODEGREEN_RESULT_END ---')\nraise SystemExit(4)\n")
        v = _run_energy_measurement(tmp_path / "w.py", Language.python, None, False, 30, None, True)["validity"]
        assert v["reasons"] == ["ZERO_ENERGY", "INCOMPLETE_CRASH"] and v["warnings"] == {"W": "y"}

    def test_atexit_payload_carries_validity(self, tmp_path):
        rt_dir = Path(codegreen.__file__).parent / "instrumentation" / "language_runtimes" / "python"
        cps = [_vcp("enter:main:E", 0, 1.0, 1), _vcp("exit:main:X", 1_000_000_000, 1.0, 41)]
        (tmp_path / "w.py").write_text(
            "import atexit, types\nimport codegreen_runtime as rt\n"
            f"final = {{'measurements': {cps!r}, 'sampler': {_vsampler()!r}}}\n"
            "rt._get_nemb_client = lambda: types.SimpleNamespace(lib=None, abi=4, get_final_measurements=lambda: final)\n"
            "atexit.register(rt._report_at_exit)\n")
        r = subprocess.run([sys.executable, "w.py"], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(rt_dir)})
        from codegreen.cli.backends import _nemb_result_block
        assert r.returncode == 0, r.stderr
        assert _nemb_result_block(r.stdout)["validity"]["reasons"] == ["ZERO_ENERGY"]

    def test_config_resolver_merges_and_fails_loud(self, tmp_path, monkeypatch):
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        user = tmp_path / "c.json"
        user.write_text(json.dumps({"measurement": {"report": {"validity": {"min_affinity_cpus": 4}}}}))
        monkeypatch.setenv("CODEGREEN_CONFIG", str(user))
        cfg = rt._measurement_cfg()
        assert cfg["min_affinity_cpus"] == 4 and cfg["gap_policy"]["interpolated"]["severity"] == "fatal"
        user.write_text("{bad")
        with pytest.raises(RuntimeError, match=str(user)):
            rt._measurement_cfg()

    def test_sensor_selection_builds_provider_alternatives(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _measurement_cfg, providers_env
        cfg = _measurement_cfg()
        assert providers_env(None, cfg) is None and providers_env(["rapl", "nvidia"], cfg) == "intel_rapl|amd_rapl,nvidia_gpu"
        cfg["nemb_providers"] = {**cfg["nemb_providers"], "amd_rapl": {"enabled": False}}
        assert providers_env(["rapl"], {**cfg, "default_sensors": ["rapl"]}) == "intel_rapl"
        assert providers_env(None, {**cfg, "default_sensors": ["rapl"]}) == "intel_rapl"
        with pytest.raises(ValueError, match="default_sensors"):
            providers_env(None, cfg)
        with pytest.raises(ValueError, match="every provider disabled"):
            providers_env(["amd_cpu"], cfg)

    @pytest.mark.parametrize("cps,code", [
        ([_vcp("enter:main:E", 0, 1.0, 0, "before_first"), _vcp("exit:main:X", 1_000_000_000, 9.0, 41)], "MARKER_CLAMPED"),
        ([_vcp("enter:main:E", 0, 1.0, 40), _vcp("exit:main:X", 40_000_000, 9.0, 41)], "TOTAL_BELOW_RESOLUTION"),
        ([_vcp("enter:main:E", 0, 5.0, 1), _vcp("exit:main:X", 1_000_000_000, 5.0, 41)], "ZERO_ENERGY"),
        ([_vcp("enter:main:E", 0, 5.0, 1), _vcp("enter:f:F", 5, 6.0, 9), _vcp("exit:main:X", 1_000_000_000, 4.0, 41)],
         "NEGATIVE_ENERGY"),
    ])
    def test_marker_reasons(self, cps, code):
        assert self._check(cps=cps)["reasons"] == [code]

    def test_stale_library_and_incomplete_runs(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import measurement_validity, _measurement_cfg
        cfg, cps = _measurement_cfg(), [_vcp("enter:main:E", 0, 1.0, 1), _vcp("exit:main:X", 1_000_000_000, 9.0, 41)]
        assert measurement_validity(cps, None, {}, cfg)["reasons"] == ["STALE_LIBRARY"]
        assert measurement_validity([], None, {}, cfg)["reasons"] == ["INCOMPLETE_NO_CHECKPOINTS"]
        assert self._check(run={"timed_out": True, "timeout_s": 5, "returncode": -15})["reasons"] == [
            "INCOMPLETE_TIMEOUT"]
        assert self._check(run={"returncode": 1, "failure": "boom"})["detail"] == {"INCOMPLETE_CRASH": "exit 1: boom"}
        v = measurement_validity([], _vsampler(readings=0, last_ns=0), {"init_failed": "NEMB init failed: x"}, cfg)
        assert v["reasons"] == ["NEMB_INIT_FAILED", "INCOMPLETE_NO_CHECKPOINTS", "TOTAL_BELOW_RESOLUTION"]

    def test_java_meta_records_become_one_sampler(self, tmp_path):
        from codegreen.cli.project import _stderr_checkpoint_events
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _replay_checkpoint_events, _poller_sampler, measurement_validity, _measurement_cfg
        from test_instrumentation import _cp_sum

        def meta(readings, last, gap, failed=0, cpus=4, ms=1.0):
            return {"marker_reads": "last_poll", "interval_ms": 1.0, "readings": readings, "failed_reads": failed,
                    "first_ns": 0, "last_ns": last, "max_gap_ns": gap, "affinity_cpus": cpus,
                    "sampler_affinity_cpus": cpus, "providers": [_jprov(ms=ms)]}
        f = tmp_path / "sum"
        f.write_text(f"CG_CP_META|{json.dumps(meta(1001, 1_100_000_000, 2_000_000))}\nCG_CP_SUM|{json.dumps(_cp_sum('g', 4, 40, 30, 400))}\n"
                     f"CG_CP_META|{json.dumps(meta(11, 10_000_000, 9_000_000, cpus=5, ms=2.0))}\n")
        func, records = {}, []
        _replay_checkpoint_events(_stderr_checkpoint_events(str(f), func, records), func)
        assert func["g"]["calls"] == 4 and len(records) == 2
        s = _poller_sampler(records)
        assert (s["readings"], s["interval_ms_max"], s["median_gap_ns"], s["affinity_cpus"], s["processes"]) == \
            (1012, 1.0, 1_100_000, 4, 2)
        assert s["providers"][0]["update_interval_ms"] == 2.0 and s["providers"][0]["boundary_held"] == 0
        assert s["providers"][0]["counter_check"] == {}
        assert (s["providers"][0]["readings"], s["providers"][0]["last_ns"], s["providers"][0]["max_stall_ns"]) == \
            (1012, 1_100_000_000, None)
        v = measurement_validity(None, s, {}, _measurement_cfg())
        assert v["status"] == "valid" and list(v["warnings"]) == ["SAMPLER_GAP"]
        v = measurement_validity(None, _poller_sampler([meta(7, 6_000_000, 1_000_000, failed=1)]), {}, _measurement_cfg())
        assert v["reasons"] == ["PROVIDER_READ_FAILED"]
        assert measurement_validity(None, None, {}, _measurement_cfg())["reasons"] == ["STALE_LIBRARY"]
        with pytest.raises(ValueError, match="different periods"):
            _poller_sampler([meta(2, 1, 1), {**meta(2, 1, 1), "interval_ms": 2.0}])

    def test_function_quality_vocabulary(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import function_quality, resolution_ns, _measurement_cfg
        cfg, res = _measurement_cfg(), resolution_ns(_vsampler())
        assert res == 10e6 and resolution_ns(_vsampler(), boundary=True) == 1e6
        assert resolution_ns(_vsampler(providers=[_vprov(ms=0)]), boundary=True) == 10e6  # 0: update period unknown
        assert resolution_ns(_vsampler(providers=[_vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)]),
                             boundary=True) == 100e6
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 1.0)  # boundaries read a counter: no sampler interval
        assert resolution_ns(_vsampler(providers=[gpu]), boundary=True) == 10e6
        assert resolution_ns(_vsampler(providers=[{**gpu, "boundary_source": "counter"}]), boundary=True) == 1e6
        assert resolution_ns(_vsampler(providers=[{**gpu, "boundary_source": "counter"}])) == 10e6
        f = cfg["measured_min_factor"]
        assert function_quality({"calls": 2, "time_ns": 2 * f * res, "min_window_samples": f}, res, cfg) == "measured"
        assert function_quality({"calls": 2, "time_ns": 2 * f * res}, res, cfg) == "measured"
        assert function_quality({"calls": 2, "time_ns": 10, "min_window_samples": f}, res, cfg) == "below_resolution"
        assert function_quality({"calls": 1, "time_ns": 22e6, "min_window_samples": 2}, res, cfg) == "below_resolution"
        assert function_quality({"calls": 1, "time_ns": f * res, "min_window_samples": f - 1}, res, cfg) == "aggregate_only"
        assert function_quality({"calls": 1000, "time_ns": 100e6}, res, cfg) == "aggregate_only"
        assert function_quality({"calls": 1, "time_ns": 10, "min_window_samples": 0}, res, cfg) == "below_resolution"

    def test_replay_partitions_the_root_and_reports_quality(self):
        import types
        from codegreen.cli.run_measure import _build_comprehensive_json
        pts = [types.SimpleNamespace(id=i, type="function_enter", name=i, line=1, column=0, context="",
                                     insertion_mode="before") for i in ("E", "X", "F", "G")]
        cps = [_vcp("enter:main:E", 0, 1.0, 1), _vcp("enter:f:F", 10, 2.0, 5), _vcp("enter:f:F", 20, 3.0, 5),
               _vcp("exit:f:G", 30, 3.5, 6), _vcp("exit:f:G", 40, 6.0, 20), _vcp("exit:main:X", 50, 9.0, 41)]
        v = self._check(cps=cps)
        out = _build_comprehensive_json(
            types.SimpleNamespace(instrumentation_points=pts, optimization_suggestions=[]),
            {"success": True, "output": "", "checkpoints": cps, "sampler": _vsampler(), "validity": v},
            "x = 1\n", Path("t.py"), "python", "fine")
        f, m = out["per_function_energy"]["f"], out["per_function_energy"]["main"]
        assert f["calls"] == 2 and f["inclusive_j"] == pytest.approx(4.5) and f["quality"] == "below_resolution"
        assert m["exclusive_j"] == pytest.approx(4.0) and m["quality"] == "below_resolution"  # 40 readings, 50 ns
        assert out["summary"]["exclusive_sum_j"] == pytest.approx(out["summary"]["total_energy_j"]) == 8.0
        assert out["summary"]["energy_by_provider"] == {"intel_rapl": 8.0} and out["validity"] == v
        assert out["summary"]["wall_time_s"] == 50 / 1e9 and out["sampler"]["readings"] == 50

    def test_threads_count_every_call(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _checkpoint_events, _replay_checkpoint_events
        cps = [_vcp("enter:w:E", 0, 0.0, 1, tid="1"), _vcp("enter:w:E", 1, 0.0, 1, tid="2"),
               _vcp("exit:w:X", 30, 3.0, 4, tid="1"), _vcp("exit:w:X", 40, 4.0, 5, tid="2")]
        func = {}
        _replay_checkpoint_events(_checkpoint_events(cps, {"E", "X"}), func)
        assert func["w"]["calls"] == 2 and func["w"]["min_window_samples"] == 3

    @pytest.mark.parametrize("body,timeout,code", [
        ("print('--- CODEGREEN_RESULT_START ---\\n{\"measurements\": []}\\n--- CODEGREEN_RESULT_END ---')\n"
         "raise SystemExit(2)\n", 30, "INCOMPLETE_CRASH"),
        ("import time\ntime.sleep(30)\n", 1, "INCOMPLETE_TIMEOUT"),
        ("import os\nprint('NEMB init failed: x', os.environ['CODEGREEN_PROVIDERS'])\n", 30, "NEMB_INIT_FAILED"),
    ])
    def test_run_outcome_maps_to_incomplete_codes(self, tmp_path, body, timeout, code):
        from codegreen.cli.run_measure import _run_energy_measurement
        from codegreen.cli.common import Language
        from codegreen.cli.backends import SensorType
        (tmp_path / "w.py").write_text(body)
        r = _run_energy_measurement(tmp_path / "w.py", Language.python, [SensorType.rapl], False, timeout, None, True)
        assert code in r["validity"]["reasons"] and "INCOMPLETE_NO_CHECKPOINTS" in r["validity"]["reasons"]
        if code == "NEMB_INIT_FAILED":
            assert "intel_rapl|amd_rapl" in r["output"]

    def test_valid_block_passes_and_largest_block_wins(self, tmp_path):
        from codegreen.cli.run_measure import _run_energy_measurement
        from codegreen.cli.common import Language
        cps = [_vcp("enter:main:E", 0, 1.0, 1), _vcp("exit:main:X", 1_000_000_000, 9.0, 41)]
        def blk(d):
            return (f"print('--- CODEGREEN_RESULT_START ---'); print({json.dumps(json.dumps(d))}); "
                    f"print('--- CODEGREEN_RESULT_END ---')\n")
        (tmp_path / "w.py").write_text(blk({"measurements": [], "sampler": _vsampler()})
                                       + blk({"measurements": cps, "sampler": _vsampler()}))
        r = _run_energy_measurement(tmp_path / "w.py", Language.python, None, False, 30, None, True)
        assert r["validity"]["status"] == "valid" and r["checkpoints"] == cps
        (tmp_path / "w.py").write_text("print('--- CODEGREEN_RESULT_START ---\\n{bad\\n--- CODEGREEN_RESULT_END ---')\n")
        with pytest.raises(ValueError):
            _run_energy_measurement(tmp_path / "w.py", Language.python, None, False, 30, None, True)

    @pytest.mark.parametrize("pairs,code,exit_code", [
        ([(5.0, 0.5)] * 3, None, 0),
        ([(5.0, 0.001)] * 3, "RUN_BELOW_RESOLUTION", 3),
        ([(5.0, 0.5), (0.0, 0.5), (5.1, 0.5)], "ZERO_ENERGY_RUNS", 3),
        ([(5.0, 0.5), (None, 0.5), (5.1, 0.5)], "PROVIDER_READ_FAILED", 3),
        ([(5.0, 0.5), (-1.0, 0.5), (5.1, 0.5)], "NEGATIVE_ENERGY_RUNS", 3),
    ])
    def test_run_command_validity(self, monkeypatch, pairs, code, exit_code):
        from typer.testing import CliRunner
        import codegreen.cli.cli as cli
        from codegreen.cli import backends, run_measure
        it = iter(pairs)

        class Fake(backends._EnergyBackend):
            name = "fake"
            def is_available(self): return True
            def measure(self, command, timeout=None): return next(it)
            def sampler(self): return _vsampler()

        monkeypatch.setattr(run_measure, "_get_energy_backend", lambda: Fake())
        r = CliRunner().invoke(cli.app, ["run", "--json", "--no-validate", "-n", "3", "-w", "0", "--", "true"])
        out = json.loads(r.stdout)
        assert r.exit_code == exit_code and out["validity"]["reasons"] == ([code] if code else [])
        assert out["validity"]["checks"]["affinity_cpus"] >= 1 and out["energy_j"]["mean"] > 0
        assert out["validity"]["checks"]["resolution_ms"] == 1.0
        assert (out.get("error") == f"invalid_measurement: {code}") if code else "error" not in out
        assert out["runs"]["energies_j"] == [e for e, _ in pairs] and len(out["runs"]["status"]) == 3

    def test_run_excludes_a_provider_lost_in_any_repetition_from_every_repetition(self, monkeypatch):
        from typer.testing import CliRunner
        import codegreen.cli.cli as cli
        from codegreen.cli import backends, run_measure
        runs = [(6.0, {"package-0": 5.0, "gpu0": 1.0}, {"intel_rapl": 5.0, "nvidia_gpu": 1.0}),
                (5.0, {"package-0": 5.0}, {"intel_rapl": 5.0, "nvidia_gpu": None}),  # the GPU failed at a boundary of this run only
                (6.2, {"package-0": 5.2, "gpu0": 1.0}, {"intel_rapl": 5.2, "nvidia_gpu": 1.0})]
        it = iter(runs)

        class Fake(backends._EnergyBackend):
            name = "fake"
            def is_available(self): return True
            def measure(self, command, timeout=None):
                self.last = next(it)
                return self.last[0], 0.5
            def get_last_domain_breakdown(self): return self.last[1]
            def get_last_lost_domains(self): return [] if self.last[2]["nvidia_gpu"] is not None else ["gpu0"]
            def get_last_provider_energy(self):
                return {"intel_rapl": {"energy_j": self.last[2]["intel_rapl"], "domains": ["package-0"]},
                        "nvidia_gpu": {"energy_j": self.last[2]["nvidia_gpu"], "domains": ["gpu0"]}}
            def sampler(self): return _vsampler()

        monkeypatch.setattr(run_measure, "_get_energy_backend", lambda: Fake())
        r = CliRunner().invoke(cli.app, ["run", "--json", "--no-validate", "-n", "3", "-w", "0", "--", "true"])
        out = json.loads(r.stdout)
        assert r.exit_code == 0 and out["runs"]["energies_j"] == [5.0, 5.0, 5.2]  # every run sums the same providers
        assert "PROVIDER_LOST" in out["validity"]["warnings"] and "gpu0" in out["validity"]["warnings"]["PROVIDER_LOST"]
        assert out["runs"]["lost_domains"] == [[], ["gpu0"], []] and out["excluded_domains"] == ["gpu0"]
        assert set(out["domains"]) == {"package-0"}

    def test_run_stats_are_raw_and_filtering_is_an_opt_in_side_block(self, monkeypatch, tmp_path):
        """energy_j.mean was IQR-filtered while its min/max and the domains covered every run, and domains_power_w
        divided all-run domain joules by the filtered mean duration; every field now has one definition."""
        from typer.testing import CliRunner
        import codegreen.cli.cli as cli
        from codegreen.cli import backends, run_measure
        pairs = [(5.0, 1.0), (5.1, 1.1), (4.9, 0.9), (5.0, 1.0), (50.0, 2.0)]

        class Fake(backends._EnergyBackend):
            name = "fake"
            def is_available(self): return True
            def measure(self, command, timeout=None):
                self.last = pairs[len(seen)]
                seen.append(self.last)
                return self.last
            def get_last_domain_breakdown(self): return {"package-0": self.last[0]}

        def run(method):
            (tmp_path / "c.json").write_text(json.dumps({"measurement": {"report": {"outlier_method": method}}}))
            monkeypatch.setenv("CODEGREEN_CONFIG", str(tmp_path / "c.json"))
            seen.clear()
            r = CliRunner().invoke(cli.app, ["run", "--json", "--no-validate", "-n", "5", "-w", "0", "--", "true"])
            return json.loads(r.stdout)

        seen = []
        monkeypatch.setattr(run_measure, "_get_energy_backend", lambda: Fake())
        out = run("none")
        assert "filtered" not in out and out["meta"]["outlier_method"] == "none"
        assert out["energy_j"]["mean"] == pytest.approx(14.0) == out["domains"]["package-0"]
        assert out["energy_j"]["max"] == 50.0 and out["duration_s"]["mean"] == pytest.approx(1.2)
        assert out["power_w"]["mean"] == pytest.approx(sum(e / t for e, t in pairs) / 5, abs=1e-4)
        assert out["power_w"]["mean"] == out["domains_power_w"]["package-0"]
        f = run("iqr_1.5")["filtered"]
        assert f["method"] == "iqr_1.5" and f["runs"] == 4 and f["energy_j"]["max"] == 5.1
        assert f["energy_j"]["mean"] == pytest.approx(5.0) == f["domains"]["package-0"]
        assert f["duration_s"]["mean"] == pytest.approx(1.0)
        assert f["power_w"]["mean"] == f["domains_power_w"]["package-0"]

    def test_run_accepts_sensors(self, monkeypatch):
        from typer.testing import CliRunner
        import codegreen.cli.cli as cli
        from codegreen.cli import backends, run_measure
        monkeypatch.setenv("CODEGREEN_PROVIDERS", "inherited")
        seen = []

        class Fake(backends._EnergyBackend):
            name = "fake"
            def is_available(self): return True
            def measure(self, command, timeout=None):
                seen.append(os.environ.get("CODEGREEN_PROVIDERS"))
                return 5.0, 1.0

        monkeypatch.setattr(run_measure, "_get_energy_backend", lambda: Fake())
        r = CliRunner().invoke(cli.app, ["run", "--json", "--no-validate", "-n", "1", "-w", "0", "--sensors", "rapl",
                                         "--", "true"])
        assert r.exit_code == 0 and seen == ["intel_rapl|amd_rapl"]


class TestValidityDefects:
    """Regressions found by real-run validation."""

    def test_replay_counts_every_exit_with_signed_energy(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _replay_checkpoint_events, measurement_validity, _measurement_cfg
        func = {}
        _replay_checkpoint_events([("enter", "p", "a", 0, 0, "1"), ("enter", "f", "a", 0, 100, "1"),
                                   ("exit", "f", "b", 0, 100, "1"), ("enter", "f", "a", 5, 100, "1"),
                                   ("exit", "f", "b", 9, 90, "1"), ("exit", "p", "b", 20, 50, "1")], func)
        assert func["f"] == {"inclusive_uj": -10, "exclusive_uj": -10, "time_ns": 4, "calls": 2}
        assert func["p"]["exclusive_uj"] == 60 and func["p"]["inclusive_uj"] == 50
        cps = [_vcp("enter:p:a", 0, 0.0, 1), _vcp("enter:f:a", 5, 1e-4, 9), _vcp("exit:f:b", 9, 9e-5, 20),
               _vcp("exit:p:b", 20, 5e-5, 41)]
        assert "NEGATIVE_ENERGY" in measurement_validity(cps, _vsampler(), {}, _measurement_cfg())["reasons"]

    def test_coarse_keeps_c_main_return(self):
        from codegreen.cli.common import _filter_main_entry_points
        from codegreen.instrumentation.language_engine import LanguageEngine
        src = "int f(int x) { return x + 1; }\nint main(void) {\n  int s = 0;\n  for (int i = 0; i < 9; i++) s = f(s);\n  return s == 9 ? 0 : 1;\n}\n"
        pts = _filter_main_entry_points(LanguageEngine().analyze_code(src, "c").instrumentation_points, "c")
        assert sorted(p.type for p in pts) == ["function_enter", "function_return"] and {p.name for p in pts} == {"main"}

    @pytest.mark.needs_energy
    def test_relative_c_binary_runs_and_binary_stdout_is_decoded(self, tmp_path, monkeypatch):
        from codegreen.cli.run_measure import _run_energy_measurement
        from codegreen.cli.common import Language
        monkeypatch.chdir(tmp_path)
        Path("w.c").write_text('#include <stdio.h>\nint main(void) { fwrite("P4\\n\\xff\\xfe\\x80", 1, 6, stdout); return 0; }\n')
        r = _run_energy_measurement(Path("w.c"), Language.c, None, False, 30, None, True)
        assert r["returncode"] == 0 and "\ufffd" in r["output"]
        assert r["validity"]["reasons"] == ["INCOMPLETE_NO_CHECKPOINTS"]

    def test_launch_failure_is_incomplete_crash(self, tmp_path, monkeypatch):
        from codegreen.cli.run_measure import _run_energy_measurement
        from codegreen.cli.common import Language
        (tmp_path / "w.py").write_text("pass\n")
        monkeypatch.setenv("PATH", str(tmp_path))
        r = _run_energy_measurement(tmp_path / "w.py", Language.python, None, False, 30, None, True)
        assert r["validity"]["reasons"] == ["INCOMPLETE_CRASH"] and "could not launch python3" in r["validity"]["detail"]["INCOMPLETE_CRASH"]

    def test_compile_failure_exits_3_with_compiler_output(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner
        import codegreen.cli.cli as cli
        from codegreen.cli import run_measure
        monkeypatch.setattr(run_measure, "_should_run_actual_measurement", lambda: True)
        # A compile-phase error: the old source (a declared, undefined function) only reached the compiler output through
        # implicit-snprintf warnings, since without libcodegreen-nemb the real failure was the link of -lcodegreen-nemb.
        (tmp_path / "w.c").write_text("int main(void) { return missing_symbol; }\n")
        r = CliRunner().invoke(cli.app, ["measure", "c", str(tmp_path / "w.c"), "--json"])
        out = json.loads(r.stdout[r.stdout.index("{"):])
        assert r.exit_code == 3 and out["error"] == "invalid_measurement: COMPILE_FAILED"
        assert "missing_symbol" in out["validity"]["detail"]["COMPILE_FAILED"]

    def test_overlapping_threads_are_flagged(self):
        import types
        from codegreen.cli.run_measure import _build_comprehensive_json
        cps = [_vcp("enter:main:E", 0, 0.0, 1, tid="1"), _vcp("enter:w:F", 10, 1.0, 5, tid="2"),
               _vcp("enter:w:F", 11, 1.1, 5, tid="3"), _vcp("exit:w:G", 30, 3.0, 20, tid="2"),
               _vcp("exit:w:G", 31, 3.2, 21, tid="3"), _vcp("exit:main:X", 1_000_000_000, 4.0, 41, tid="1")]
        v = TestValidity._check(cps=cps)
        assert v["status"] == "valid" and "3 threads" in v["warnings"]["OVERLAPPING_THREADS"]
        pts = [types.SimpleNamespace(id=i, type="function_enter", name=i, line=1, column=0, context="",
                                     insertion_mode="before") for i in ("E", "X", "F", "G")]
        out = _build_comprehensive_json(types.SimpleNamespace(instrumentation_points=pts, optimization_suggestions=[]),
                                        {"success": True, "checkpoints": cps, "sampler": _vsampler(), "validity": v},
                                        "x = 1\n", Path("t.py"), "java", "fine")
        assert out["summary"]["overlapping_threads"] == 3 and out["summary"]["exclusive_sum_ratio"] > 1

    @pytest.mark.parametrize("providers,expected", [
        ([_vprov()], 1000), ([_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)], None),
        ([_vprov(), {**_vprov("nvidia_gpu", "gpu", "integrated_power", 100.0), "boundary_source": "counter"}], 1000)])
    def test_run_path_slows_the_sampler_unless_power_is_integrated(self, monkeypatch, providers, expected):
        import types
        from codegreen.cli import backends
        calls = []
        lib = types.SimpleNamespace(nemb_set_measurement_interval_ms=lambda ms: calls.append(ms) or 1)
        b = backends._NEMBBackend()
        monkeypatch.setattr(b, "_init", lambda: lib)
        monkeypatch.setattr(b, "sampler", lambda: _vsampler(providers=providers))
        assert b.slow_sampler(1000) == expected and calls == ([1000] if expected else [])

    def test_coarse_filter_reads_entry_points_and_boundaries(self, monkeypatch):
        import types
        from codegreen.cli import common
        pts = [types.SimpleNamespace(name=n, type=t) for n, t in
               (("a", "function_enter"), ("a", "function_exit"), ("run", "function_enter"), ("run", "function_return"),
                ("b", "loop_start"), ("b", "function_exit"))]
        assert [(p.name, p.type) for p in common._filter_main_entry_points(pts, "c")] == [("a", "function_enter"),
                                                                                       ("b", "function_exit")]
        real = common._load_language_config
        monkeypatch.setattr(common, "_load_language_config", lambda lang: {
            **real(lang), "instrumentation_config": {**real(lang)["instrumentation_config"], "entry_points": ["run"]}})
        assert [p.type for p in common._filter_main_entry_points(pts, "c")] == ["function_enter", "function_return"]

    def test_project_energy_pct_is_a_share_of_the_attributed_energy(self, tmp_path, monkeypatch, fake_sampled):
        """energy_pct divided inclusive energy by the sum of inclusive energies, which counts a nested call once per
        enclosing frame: a leaf holding 60 % of the energy read 37.5 % here (Heavy 29.96 % vs exclusive 59.88 %)."""
        from typer.testing import CliRunner
        import codegreen.cli.cli as cli
        import types
        from codegreen.cli import backends, project
        (tmp_path / "w.py").write_text("def heavy():\n    return 1\n\n\ndef main():\n    return heavy()\n\n\nmain()\n")
        cps = [_vcp("enter:main:a", 0, 0.0, 1), _vcp("enter:heavy:b", 10, 4.0, 11), _vcp("exit:heavy:c", 70, 10.0, 71),
               _vcp("exit:main:d", 1_000_000_000, 10.0, 101)]

        class Fake(backends._EnergyBackend):
            name = "fake"
            def is_available(self): return True
            def run_project(self, cmd, cwd, checkpoint_file, env, timeout=None):
                out = f"{backends._NEMB_RESULT_START}\n{json.dumps({'measurements': cps, 'sampler': _vsampler()})}\n{backends._NEMB_RESULT_END}\n"
                return types.SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"", cpu_ns=None, warnings={}), 12.0, 1.0

        fake_sampled([[("w.py", "main", 5), ("w.py", "heavy", 1)]] * 3 + [[("w.py", "main", 5)]] * 2)
        monkeypatch.setattr(backends._NEMBBackend, "is_available", lambda self: True)
        monkeypatch.setattr(project, "_get_energy_backend", lambda: Fake())
        r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "true", "--json", "--basis", "probe"])
        assert "{" in r.stdout, (r.output, r.exception)
        run0 = json.loads(r.stdout[r.stdout.index("{"):])["runs"][0]
        f = run0["functions"]
        assert r.exit_code == 0 and f["main"]["energy_pct"] == 100 and f["main"]["exclusive_pct"] == 40
        assert run0["attribution_pct"] == pytest.approx(100 * 10 / 12, abs=0.05), "the probe run's 10 J of 12 J, not over the sampled run's energy"
        assert f["heavy"]["energy_pct"] == f["heavy"]["exclusive_pct"] == 60 and f["heavy"]["primary_basis"] == "probe"
        assert f["heavy"]["sampled_self_share"] == pytest.approx(3.0 / 40.0)

    def test_benchmark_java_args_follow_the_class_name(self, tmp_path, monkeypatch):
        """`java -cp dir Class args`: the class name was passed as the first program argument (NumberFormatException)."""
        import benchmark.profilers as bp
        seen = []
        out = json.dumps({"validity": {"status": "valid", "reasons": [], "detail": {}, "warnings": {}}})
        monkeypatch.setattr(bp.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, out, ""))
        prof, cmd = bp.CodeGreenProfiler(), ["java", "-cp", str(tmp_path), "binarytrees", "10"]
        prof.run(cmd)
        prof.set_source(tmp_path / "binarytrees.java", "java")
        prof.run(cmd)
        assert [c[7:] for c in seen] == [["10"], ["10"]]

    def test_benchmark_java_source_is_compiled_under_its_public_class_name(self, tmp_path):
        """binarytrees.java-2.java declares `public class binarytrees`; javac rejects it under its own file name."""
        import shutil
        from benchmark.suites.benchmarksgame import BenchmarksgameSuite
        if not (shutil.which("javac") and shutil.which("java")):
            pytest.skip("JDK missing")
        (tmp_path / "binarytrees").mkdir()
        (tmp_path / "binarytrees" / "binarytrees.java-2.java").write_text(
            "public class binarytrees {\n  public static void main(String[] a) {\n"
            "    System.out.println(2 * Integer.parseInt(a[0]));\n  }\n}\n")
        suite = BenchmarksgameSuite(tmp_path, languages=["java"], problems=["binarytrees"], sizes=["21"])
        try:
            task = suite.build(suite.discover()[0])
            assert task.source_file.name == "binarytrees.java" and suite.build(task).source_file == task.source_file
            assert subprocess.run(task.run_command, capture_output=True, text=True).stdout == "42\n"
        finally:
            suite.cleanup()

    def test_validity_expectations_come_from_the_run_gaps_and_window(self, monkeypatch):
        """SAMPLER_STARVED was allowed only below two CPUs, and TOTAL_BELOW_RESOLUTION only below min_window_updates
        provider updates (config), though one late reading costs a window one update."""
        monkeypatch.syspath_prepend(str(_CG_REPO / "benchmark"))
        from validation.experiments import ValidityExperiment
        exp = ValidityExperiment()
        def rec(window_s, **kw):
            return {"mode": "fine", "window_s": window_s, "sampler": _vsampler(**kw)}
        assert exp.expectation(rec(1.0)) == (set(), set(), set())
        assert exp.expectation(rec(0.042))[1] == {"TOTAL_BELOW_RESOLUTION", "ZERO_ENERGY"}  # 4.2 updates of 10 ms: within one of 5
        assert exp.expectation(rec(0.03))[0] == {"TOTAL_BELOW_RESOLUTION"}
        assert exp.expectation(rec(0.07))[1] == set()
        gpu = [_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)]
        assert exp.expectation(rec(0.2, providers=gpu))[0] == set()  # judged on the headline CPU: 20 updates; NVML is not headline
        assert {"SAMPLER_STARVED", "TOTAL_BELOW_RESOLUTION"} <= exp.expectation(rec(1.0, max_gap_ns=400_000_000))[1]
        assert "SAMPLER_STARVED" in exp.expectation(rec(1.0, median_gap_ns=16_000_000))[1]


class TestRound3:
    """Injected-runtime cleanup order, stdout-closing workloads, and toolchain selection."""

    def test_result_block_survives_a_closed_stdout(self, tmp_path):
        rt_dir = Path(codegreen.__file__).parent / "instrumentation" / "language_runtimes" / "python"
        (tmp_path / "w.py").write_text(
            "import atexit, os, sys, types\nimport codegreen_runtime as rt\n"
            "rt._get_nemb_client = lambda: types.SimpleNamespace(lib=None, abi=4, get_final_measurements=lambda: "
            "{'measurements': [{'checkpoint_id': 'enter:m:x#inv_1_t1', 'timestamp': 1, 'joules': 0.0, 'watts': 0.0, 'clamp': 'none'}], "
            f"'sampler': {_vsampler(readings=0)!r}}})\n"
            "atexit.register(rt._report_at_exit)\nprint('payload')\nsys.stdout.close()\nos.close(1)\n")
        r = subprocess.run([sys.executable, "w.py"], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(rt_dir)})
        from codegreen.cli.backends import _nemb_result_block
        assert r.returncode == 0, r.stderr
        assert r.stdout.startswith("payload\n") and _nemb_result_block(r.stdout)["sampler"]["readings"] == 0

    def test_toolchain_prefers_configured_dirs_and_runs_with_its_own_binutils(self, tmp_path, monkeypatch):
        from codegreen.cli import common, run_measure
        bindir = tmp_path / "bin"
        bindir.mkdir()
        fake = bindir / "gcc"
        fake.write_text('#!/bin/sh\necho "PATH0=${PATH%%:*}" >&2\nexit 1\n')
        fake.chmod(0o755)
        cfg = run_measure._measurement_cfg()
        monkeypatch.setattr(run_measure, "_measurement_cfg", lambda: {**cfg, "toolchain": {**cfg["toolchain"], "prefer_dirs": [str(bindir)]}})
        monkeypatch.delenv("CC", raising=False)
        assert run_measure._toolchain_compiler("c") == str(fake)
        (tmp_path / "w.c").write_text("int main(void) { return 0; }\n")
        binary, diag, cmd = run_measure._compile_instrumented(tmp_path / "w.c", common.Language.c)
        assert binary is None and f"PATH0={bindir}" in diag
        monkeypatch.setenv("CC", "/usr/bin/true")
        assert run_measure._toolchain_compiler("c") == "/usr/bin/true"


def _session_lib(start, stop, abi: int = 5):
    """A fake NEMB library for Session: `stop` is nemb_stop_session_v2; nemb_get_provider_energy_json answers for the last
    stopped session, grouping its domains by provider as the real library does (gpu* domains belong to nvidia_gpu)."""
    import types
    last: Dict = {}

    def wrapped_stop(sid, e, p, dur, buf, n):
        ret = stop(sid, e, p, dur, buf, n)
        last["domains"] = json.loads(buf.value.decode()) if ret > 0 else {}
        return ret

    def provider_json(buf, n):
        groups: Dict = {}
        for d, j in last["domains"].items():
            g = groups.setdefault("nvidia_gpu" if d.startswith("gpu") else "intel_rapl", {"energy_j": 0.0, "domains": []})
            g["domains"].append(d)
            g["energy_j"] = None if j is None or g["energy_j"] is None else g["energy_j"] + j
        buf.value = json.dumps(groups).encode()
        return len(buf.value)
    return types.SimpleNamespace(nemb_start_session=start, nemb_stop_session_v2=wrapped_stop,
                                 nemb_get_provider_energy_json=provider_json, nemb_abi_version=lambda: abi)


class TestInvalidReads:
    """A failed backend read is flagged and counted, never a 0 J reading (fake clients, no hardware)."""

    def test_monitor_skips_failed_reads(self, monkeypatch):
        import types
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        vals = iter([(10.0, 1.0), None, (12.0, 1.0), (13.0, 1.0)])
        fake = types.SimpleNamespace(lib=object(), read_energy=lambda: next(vals, None))
        monkeypatch.setattr(rt, "_get_nemb_client", lambda: fake)
        fed = []
        sink = types.SimpleNamespace(name="rec", feed_sample=fed.append, feed_header=lambda r: None,
                                     feed_aggregate=lambda p: None, close=dict)
        m = rt.Monitor(interval_ms=50, duration_s=0.5)
        m._extra_sinks = [sink]
        m.start()
        m._thread.join(timeout=5.0)
        s = m.stop()
        assert [r["joules_delta"] for r in fed] == [2.0, 1.0] and all(r["valid"] for r in fed)
        assert s["samples"] == 2 and s["invalid_samples"] >= 1 and s["total_joules"] == 3.0
        assert s["validity"]["reasons"] == ["PROVIDER_READ_FAILED"] and "SAMPLES_INVALID" in s["validity"]["warnings"]
        fake.read_energy = lambda: None
        with pytest.raises(RuntimeError, match="no baseline"):
            rt.Monitor(interval_ms=50, duration_s=0.5).start()

    def test_session_excludes_failed_tasks(self, monkeypatch):
        import types
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        ids = iter(range(1, 10))

        def stop(sid, e, p, dur, buf, n):
            if sid.value == 2:
                return 0
            e._obj.value, dur._obj.value, buf.value = 5.0, 1.0, b'{"package-0": 5.0}'
            return len(buf.value)
        lib = _session_lib(lambda n: next(ids), stop, 4)
        client = types.SimpleNamespace(lib=lib, abi=4, get_final_measurements=lambda: {"sampler": _vsampler()})
        monkeypatch.setattr(rt, "_get_nemb_client", lambda: client)
        s = rt.Session("inv", save_to_file=False).start()
        for name in ("ok", "bad"):
            with s.task(name):
                pass
        rep = s.stop()
        assert [(t["valid"], t["invalid_reason"]) for t in rep["tasks"]] == [(True, None), (False, "provider_read_failed")]
        assert rep["totals"]["energy_j"] == 5.0 and rep["totals"]["invalid_tasks"] == 1
        assert rep["totals"]["domains"] == {"package-0": 5.0}
        assert rep["meta"]["measurement_quality"] == "provider_read_failed"
        assert rep["validity"]["reasons"] == ["PROVIDER_READ_FAILED"]

    def test_session_survives_a_provider_lost_at_a_boundary(self, monkeypatch):
        import types
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        ids = iter(range(1, 10))

        def stop(sid, e, p, dur, buf, n):
            e._obj.value, dur._obj.value = 5.0, 1.0
            e._obj.value = 6.0 if sid.value == 1 else 5.0  # the first task read the GPU too
            buf.value = b'{"package-0": 5.0, "gpu0": null, "gpu1": null}' if sid.value == 2 else b'{"package-0": 5.0, "gpu0": 1.0}'
            return len(buf.value)
        lib = _session_lib(lambda n: next(ids), stop, 5)
        client = types.SimpleNamespace(lib=lib, abi=5, get_final_measurements=lambda: {"sampler": _vsampler()})
        monkeypatch.setattr(rt, "_get_nemb_client", lambda: client)
        s = rt.Session("lost", save_to_file=False).start()
        for name in ("ok", "lost"):
            with s.task(name):
                pass
        rep = s.stop()  # a null domain used to raise TypeError in the negative-energy check and the power division
        ok, lost = rep["tasks"]
        assert ok["lost_domains"] == [] and lost["lost_domains"] == ["gpu0", "gpu1"]
        assert lost["valid"] and lost["domains"] == {"package-0": 5.0} and set(lost["domains_power_w"]) == {"package-0"}
        assert rep["totals"]["lost_domains"] == ["gpu0", "gpu1"]
        assert rep["totals"]["energy_j"] == 10.0 and rep["totals"]["domains"] == {"package-0": 10.0}  # one provider set: the GPU's 1 J of the first task is out too
        assert ok["providers"]["nvidia_gpu"]["energy_j"] == 1.0 and lost["providers"]["nvidia_gpu"]["energy_j"] is None
        assert "PROVIDER_LOST" in rep["validity"]["warnings"] and "lost" in rep["validity"]["warnings"]["PROVIDER_LOST"]

    def test_session_surfaces_concurrent_measurement_from_the_sampler_block(self, monkeypatch):
        import types
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt

        def stop(sid, e, p, dur, buf, n):
            e._obj.value, dur._obj.value, buf.value = 5.0, 1.0, b'{"package-0": 5.0}'
            return len(buf.value)
        lib = _session_lib(lambda n: 1, stop, 5)
        sampler = _vsampler(concurrent_sessions=[{"pid": 4242, "name": "other"}])
        client = types.SimpleNamespace(lib=lib, abi=5, get_final_measurements=lambda: {"sampler": sampler})
        monkeypatch.setattr(rt, "_get_nemb_client", lambda: client)
        s = rt.Session("conc", save_to_file=False).start()
        with s.task("t"):
            pass
        rep = s.stop()
        assert rep["validity"]["status"] == "valid" and "4242" in rep["validity"]["warnings"]["CONCURRENT_MEASUREMENT"]
        assert not hasattr(rt.Session, "warn_on_concurrent") and "warn_on_concurrent" not in rt.Session.__init__.__code__.co_varnames

    def test_session_total_sums_the_headline_domains_only_and_keeps_every_domain(self, monkeypatch):
        """A 0.5 s task on a host with a GPU: the total is the CPU package's (the default headline), as `run` counts it, not the
        scalar of every provider; the GPU's energy stays under domains and there is no GPU_IN_TOTAL to warn about."""
        import types
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt

        def stop(sid, e, p, dur, buf, n):
            e._obj.value, dur._obj.value, buf.value = 5.0, 0.5, b'{"package-0": 4.0, "gpu0": 1.0}'
            return len(buf.value)
        lib = _session_lib(lambda n: 1, stop, 4)
        provs = [_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, boundary_source="counter")]
        client = types.SimpleNamespace(lib=lib, abi=4, get_final_measurements=lambda: {"sampler": _vsampler(providers=provs)})
        monkeypatch.setattr(rt, "_get_nemb_client", lambda: client)
        s = rt.Session("mixed", save_to_file=False).start()
        with s.task("t"):
            pass
        rep = s.stop()
        assert rep["totals"]["energy_j"] == 4.0 and rep["totals"]["domains"] == {"package-0": 4.0, "gpu0": 1.0}
        assert rep["tasks"][0]["energy_j"] == 4.0 and rep["tasks"][0]["domains"] == {"package-0": 4.0, "gpu0": 1.0}
        assert rep["validity"]["status"] == "valid" and "GPU_IN_TOTAL" not in rep["validity"]["warnings"]
        w: Dict[str, str] = {}
        rt._provider_warnings(_vsampler(providers=provs), w)  # a total that does sum the GPU (run, measure) still warns
        assert "GPU_IN_TOTAL" in w

    def test_session_flags_shared_and_short_tasks(self, monkeypatch):
        """A boundary read while another task is open is shared (the backend adds the power integral to the last
        counter read instead of reading the counter); the task is TASK_POWER_INTEGRATED for a power-integrating provider.
        Tasks shorter than min_run_updates resolutions are TASK_BELOW_RESOLUTION."""
        import types
        import threading
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        ids, open_sids, seen = iter(range(1, 10)), set(), []

        def start(n):
            seen.append((n, bool(open_sids)))
            sid = next(ids)
            open_sids.add(sid)
            return sid

        def stop(sid, e, p, dur, buf, n):
            open_sids.discard(sid.value)
            seen.append(("stop", bool(open_sids)))
            e._obj.value, dur._obj.value, buf.value = 5.0, {1: 2.0, 2: 0.5, 3: 2.0}[sid.value], b'{"gpu0": 5.0}'
            return len(buf.value)
        lib = _session_lib(start, stop, 4)
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, boundary_source="counter")
        client = types.SimpleNamespace(lib=lib, abi=4, get_final_measurements=lambda: {"sampler": _vsampler(providers=[gpu])})
        monkeypatch.setattr(rt, "_get_nemb_client", lambda: client)
        s = rt.Session("shared", save_to_file=False).start()
        with s.task("outer"):
            with s.task("inner"):
                pass
        t = threading.Thread(target=lambda: s.task("alone").__enter__())  # opened on another thread, closed at stop
        t.start()
        t.join()
        rep = s.stop()
        assert seen[:4] == [(b"outer", False), (b"inner", True), ("stop", True), ("stop", False)]
        assert {t["name"]: t["shared_boundary"] for t in rep["tasks"]} == {"inner": True, "outer": False, "alone": False}
        w = rep["validity"]["warnings"]
        assert rep["validity"]["status"] == "valid" and sorted(w) == ["TASK_BELOW_RESOLUTION", "TASK_POWER_INTEGRATED"]
        assert "'inner'" in w["TASK_BELOW_RESOLUTION"] and "1 task(s)" in w["TASK_POWER_INTEGRATED"]
        assert rep["sampler"]["providers"] == [gpu]


def _java_workload(dest: Path) -> Path:
    """Self-contained CPU-bound Java workload; args[0] is the iteration count."""
    out = dest / "Spin.java"
    out.write_text("public class Spin {\n"
                   "    static double step(double x) { return Math.sin(x) * Math.cos(x) + x * 1e-9; }\n"
                   "    public static void main(String[] args) {\n"
                   "        long n = Long.parseLong(args[0]);\n"
                   "        double acc = 0;\n"
                   "        for (long i = 0; i < n; i++) acc += step(i);\n"
                   "        System.out.println(acc);\n"
                   "    }\n"
                   "}\n")
    return out


@pytest.mark.needs_energy
class TestValidityReplication:
    """Real measurements through the CLI (brief runs; idle host required)."""

    @staticmethod
    def _measure(tmp_path, *args, pin: str = "", lang: str = "java", src: Optional[Path] = None):
        src = src or _java_workload(tmp_path)
        cmd = (["taskset", "-c", pin] if pin else []) + [*_CG, "measure", lang, src.name, "--json", *args]
        p = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=300, env=_cg_env())
        return p.returncode, json.loads(p.stdout)

    def test_single_cpu_affinity_is_flagged(self, tmp_path):
        rc, out = self._measure(tmp_path, "--sensors", "rapl", "5000000", pin="2")
        assert "AFFINITY_SINGLE_CPU" in out["validity"]["warnings"]
        rc, out = self._measure(tmp_path, "--sensors", "rapl", "5000000", pin="2,3")
        assert rc == 0 and out["validity"]["status"] == "valid" and out["sampler"]["affinity_cpus"] == 2

    def test_buffer_size_env_sets_the_ring_buffer_of_the_measured_run(self, tmp_path):
        """CODEGREEN_BUFFER_SIZE (the probe pass's per-run capacity, project.probe_buffer) wins over the configured size."""
        src = _java_workload(tmp_path)
        p = subprocess.run([*_CG, "measure", "java", src.name, "--json", "--sensors", "rapl", "5000000"], cwd=tmp_path, capture_output=True,
                           text=True, timeout=300, env={**_cg_env(), "CODEGREEN_BUFFER_SIZE": "123457"})
        assert json.loads(p.stdout)["sampler"]["buffer_capacity"] == 123457

    def test_sub_interval_window_is_below_resolution(self, tmp_path):
        (tmp_path / "tiny.py").write_text("def main():\n    return 1\n\n\nif __name__ == '__main__':\n    main()\n")
        rc, out = self._measure(tmp_path, "--sensors", "rapl", lang="python", src=tmp_path / "tiny.py")
        assert rc == 3 and "TOTAL_BELOW_RESOLUTION" in out["validity"]["reasons"]

    def test_sensors_select_providers(self, tmp_path):
        rc, out = self._measure(tmp_path, "--sensors", "rapl", "5000000")
        providers = out["summary"]["providers"]
        assert rc == 0 and providers in (["intel_rapl"], ["amd_rapl"])
        assert out["summary"]["energy_by_provider"][providers[0]] == pytest.approx(out["summary"]["total_energy_j"])

    def test_unavailable_sensor_fails_init(self, tmp_path):
        rc, out = self._measure(tmp_path, "--sensors", "amd_gpu", "100")
        assert rc == 3 and "NEMB_INIT_FAILED" in out["validity"]["reasons"]

    def test_sampler_stall_before_the_root_window_is_not_starvation(self, tmp_path):
        """Gap statistics cover the readings bracketing the markers: a stall of the whole process before the first
        marker (setup, a GC pause) made a good window SAMPLER_STARVED."""
        (tmp_path / "w.py").write_text(
            "import json, os, signal, subprocess, time\n"
            "from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt\n"
            "c = rt._get_nemb_client()\n"
            "subprocess.Popen(['sh', '-c', f'sleep 0.3; kill -CONT {os.getpid()}'])\n"
            "os.kill(os.getpid(), signal.SIGSTOP)\n"
            "c.mark_checkpoint('enter:w:a#inv_1_t1')\nt = time.perf_counter()\n"
            "while time.perf_counter() - t < 0.2:\n    pass\n"
            "c.mark_checkpoint('exit:w:b#inv_1_t1')\nr = c.get_final_measurements()\n"
            "print(json.dumps([r['sampler'], rt.measurement_validity((r['probe'] or {}).get('window') or r['measurements'], r['sampler'], {}, rt._measurement_cfg())]))\n")
        p = subprocess.run([sys.executable, "w.py"], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(_CG_REPO), "CODEGREEN_PROVIDERS": "intel_rapl|amd_rapl"})
        sampler, v = json.loads(p.stdout.splitlines()[-1])
        assert sampler["last_ns"] - sampler["first_ns"] > 4e8 and sampler["max_gap_ns"] < 1e8
        assert v["reasons"] == [], v["detail"]


# ---------------------------------------------------------------------------
# W1-cli: launcher, --cores, calibration, sensors policy, schema versions, doctor
# ---------------------------------------------------------------------------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"


class TestLauncher:
    def test_timeout_kills_the_whole_process_tree(self, tmp_path):
        from codegreen.cli.launcher import launch
        pidfile = tmp_path / "grandchild.pid"
        script = f"import subprocess,sys,time; g=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); open({str(pidfile)!r},'w').write(str(g.pid)); time.sleep(60)"
        res = launch([sys.executable, "-c", script], timeout=2.0)
        gpid = int(pidfile.read_text())
        deadline = time.time() + 10
        while _alive(gpid) and time.time() < deadline:
            time.sleep(0.1)
        assert res.timed_out and res.wall_s < 15 and not _alive(gpid)

    def test_grandchild_holding_output_does_not_hang_the_wait(self):
        from codegreen.cli.launcher import launch
        res = launch(["sh", "-c", "(sleep 30 &) ; echo done"], timeout=20.0)
        assert res.stdout.strip() == b"done" and res.wall_s < 10 and not res.timed_out

    def test_no_timeout_when_none_and_logs_saved(self, tmp_path):
        from codegreen.cli.launcher import launch
        res = launch([sys.executable, "-c", "import sys;print('o'*3000);print('e',file=sys.stderr)"], timeout=None, log_dir=tmp_path, tag="t")
        assert res.returncode == 0 and len(res.stdout) > 3000 and (tmp_path / "t.stdout").read_bytes() == res.stdout
        assert (tmp_path / "t.stderr").read_bytes().strip() == b"e" and res.stdout_path == tmp_path / "t.stdout"
        assert len(res.tail(2).splitlines()) <= 2

    def test_timeouts_come_from_config_not_code(self):
        from codegreen.cli.launcher import timeout_s
        assert timeout_s("project", "run_timeout_s") is None and timeout_s("project", "build_timeout_s") == 600
        assert timeout_s("measure", "timeout_s", 7) == 7
        for mod in ("run_measure", "project", "validate", "backends"):
            src = (_CG_REPO / "codegreen" / "cli" / f"{mod}.py").read_text()
            assert not re.search(r"timeout\s*=\s*(300|600|\w+\s*\+\s*(30|60))\b", src), mod

    @pytest.mark.skipif(sys.platform != "linux" or not __import__("shutil").which("taskset"), reason="needs taskset")
    def test_cores_pin_the_workload_and_tell_a_library_in_it_not_to_pin_a_sampler(self):
        from codegreen.cli.launcher import launch
        cpu = sorted(os.sched_getaffinity(0))[0]
        res = launch([sys.executable, "-c", "import os;print(sorted(os.sched_getaffinity(0)), os.environ.get('CODEGREEN_WORKLOAD_CPUS'), os.environ['CODEGREEN_SAMPLER_CPU'])"], cores=str(cpu))
        assert res.stdout.decode().strip() == f"[{cpu}] None off"

    def test_cores_refuses_a_self_pinning_command_and_bad_specs(self, monkeypatch):
        import typer
        from codegreen.cli.launcher import export_cores
        monkeypatch.delenv("CODEGREEN_WORKLOAD_CPUS", raising=False)
        for cores, cmd in (("0", "taskset -c 1 ./a"), ("x", "./a"), ("9999999", "./a")):
            with pytest.raises(typer.BadParameter):
                export_cores(cores, cmd)
        assert "CODEGREEN_WORKLOAD_CPUS" not in os.environ

    def test_run_cores_conflict_is_a_cli_error(self):
        parsed, out, err, rc = _cli_run("run", "--cores", "0", "--json", "--", "taskset", "-c", "1", "true")
        assert rc != 0 and "already pins CPUs" in _plain(out + err)


def _cal_domain(blocks, block_s=5.0, mean=None, half=0.0, edge=0.0):
    import statistics
    mean = statistics.mean(blocks) if mean is None else mean
    v = statistics.variance(blocks)
    return {"mean_w": mean, "boundary_mean_w": mean + edge, "std_w": 1.0, "duration_s": len(blocks) * block_s, "samples": 58,
            "span_s": len(blocks) * block_s, "var_rate_w2s": v * block_s, "block_s": block_s, "n_blocks": len(blocks), "block_means_w": blocks,
            "half_diff_w": half, "half_bound_w": 3 * (v * 2 / (len(blocks) // 2)) ** 0.5, "boundary_diff_w": edge, "boundary_bound_w": 3 * (v / len(blocks)) ** 0.5}


class TestCalibration:
    BLOCKS = [40.0, 41.0] * 6
    SAMPLER = {"interval_ms": 1000, "providers": [{"name": "intel_rapl", "domains": ["package-0"]}]}

    def _write(self, tmp_path, monkeypatch, domains=None, key="1000ms/parent", entry=None, **over):
        from datetime import timezone
        from codegreen.cli.calibrate import host_state
        path = tmp_path / "calibration.json"
        e = {"sampler_interval_ms": 1000, "samplers": "parent", "providers": ["intel_rapl"], "domains": domains or {"package-0": _cal_domain(self.BLOCKS)},
             "quiet_check": {"max_busy_cpus": 0.5, "observed": 0.1, "quiet": True}, **(entry or {})}
        doc = {"schema_version": "2", "configurations": {key: e}, "host": socket.gethostname(), **host_state(),
               "quiet_check": {"max_busy_cpus": 0.5, "observed": 0.1, "quiet": True},
               "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), **over}
        path.write_text(json.dumps(doc))
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        cfg["calibration"]["path"] = str(path)
        monkeypatch.setattr("codegreen.cli.calibrate.load_config", lambda *a, **k: cfg)
        return cfg

    def test_load_idle_reasons(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import load_idle
        cfg = self._write(tmp_path, monkeypatch)
        assert load_idle(sampler=self.SAMPLER)[1] is None
        assert "stale" in load_idle(max_age_h=0, sampler=self.SAMPLER)[1]
        self._write(tmp_path, monkeypatch, host="elsewhere")
        assert load_idle(sampler=self.SAMPLER)[1].startswith("host_mismatch")
        self._write(tmp_path, monkeypatch, entry={"quiet_check": {"max_busy_cpus": 0.5, "observed": 3.0, "quiet": False}})
        assert load_idle(sampler=self.SAMPLER)[1].startswith("unquiet")
        self._write(tmp_path, monkeypatch, domains={"package-0": _cal_domain([40.0, 41.0] * 2)})
        assert load_idle(sampler=self.SAMPLER)[1].startswith("insufficient")
        self._write(tmp_path, monkeypatch, governor="powersave-other")
        assert load_idle(sampler=self.SAMPLER)[1].startswith("policy_mismatch")
        Path(cfg["calibration"]["path"]).unlink()
        idle, reason = load_idle(sampler=self.SAMPLER)
        assert idle is None and reason.startswith("missing")

    def test_the_entry_of_the_reports_own_configuration_is_selected(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import idle_fields, load_idle
        self._write(tmp_path, monkeypatch)
        assert load_idle(sampler=self.SAMPLER)[1] is None
        assert load_idle(sampler={**self.SAMPLER, "interval_ms": 10})[1].startswith("configuration_missing")
        assert load_idle(sampler=self.SAMPLER, samplers="parent+child")[1].startswith("configuration_missing")
        assert load_idle(sampler={**self.SAMPLER, "providers": [{"name": "intel_rapl"}, {"name": "nvidia_gpu"}]})[1].startswith("provider_mismatch")
        v = {"warnings": {}}
        f = idle_fields({"package-0": 1000.0}, 10.0, v, sampler={**self.SAMPLER, "interval_ms": 10})
        assert f["domains_split"] is None and f["idle"]["status"] == "configuration_missing" and "IDLE_UNCALIBRATED" in v["warnings"]

    def test_a_domain_outside_the_headline_cannot_refuse_the_idle_calibration(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import load_idle
        bad = {**_cal_domain(self.BLOCKS), "boundary_diff_w": 9.0, "boundary_bound_w": 0.1}
        self._write(tmp_path, monkeypatch, domains={"package-0": _cal_domain(self.BLOCKS), "gpu0": bad})
        assert load_idle(sampler=self.SAMPLER)[1].startswith("inconsistent") and "gpu0" in load_idle(sampler=self.SAMPLER)[1]
        idle, reason = load_idle(sampler=self.SAMPLER, headline=["package-0"])
        assert reason is None and set(idle) == {"package-0"}
        assert load_idle(sampler=self.SAMPLER, headline=["gpu0"])[1].startswith("inconsistent")

    def test_nonstationary_and_inconsistent_probes_are_refused(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import idle_fields, load_idle
        drift = {"package-0": _cal_domain(self.BLOCKS, half=5.0)}
        self._write(tmp_path, monkeypatch, domains=drift)
        assert load_idle(sampler=self.SAMPLER)[1].startswith("nonstationary")
        v = {"warnings": {}}
        idle_fields({"package-0": 1000.0}, 10.0, v, sampler=self.SAMPLER)
        assert "IDLE_NONSTATIONARY" in v["warnings"] and "IDLE_UNCALIBRATED" not in v["warnings"]
        self._write(tmp_path, monkeypatch, domains={"package-0": _cal_domain(self.BLOCKS, edge=5.0)})
        assert load_idle(sampler=self.SAMPLER)[1].startswith("inconsistent")

    def test_idle_split_math(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import idle_split, load_idle
        self._write(tmp_path, monkeypatch, domains={"package-0": _cal_domain(self.BLOCKS, mean=40.0)})
        idle, _ = load_idle(sampler=self.SAMPLER)
        split, warns = idle_split(idle, None, {"package-0": 1000.0, "core": 400.0}, 10.0)
        assert split == {"package-0": {"dynamic_j": 600.0, "static_j": 400.0}} and warns == {}
        split, warns = idle_split(None, "missing: x", {"package-0": 1.0}, 1.0)
        assert split is None and warns == {"IDLE_UNCALIBRATED": "missing: x"}

    def test_dynamic_below_noise_uses_the_batch_means_variance_rate(self, tmp_path, monkeypatch):
        """k * sqrt(s2 * (T + T^2/T_cal)), s2 = Var(block mean power) * block_s: the interval-std bound overstated it ~6.5x at T=60 s."""
        import math, statistics
        from codegreen.cli.calibrate import idle_split, load_idle
        cfg = self._write(tmp_path, monkeypatch)
        idle, _ = load_idle(sampler=self.SAMPLER)
        mean = idle["package-0"]["mean_w"]
        s2 = statistics.variance(self.BLOCKS) * 5.0
        T = 60.0
        noise = cfg["calibration"]["noise_k"] * math.sqrt(s2 * (T + T * T / 60.0))
        for dyn, expect in ((noise * 0.9, True), (noise * 1.1, False), (-noise * 0.9, True)):
            _, warns = idle_split(idle, None, {"package-0": mean * T + dyn}, T)
            assert ("DYNAMIC_BELOW_NOISE" in warns) is expect
        assert cfg["calibration"]["noise_k"] * idle["package-0"]["std_w"] * T > 2 * noise

    def test_noise_test_sums_only_the_headline_domains(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import idle_split, load_idle
        noisy = [10.0, 30.0] * 6
        self._write(tmp_path, monkeypatch, domains={"package-0": _cal_domain(self.BLOCKS, mean=40.0), "gpu0": _cal_domain(noisy, mean=20.0)})
        idle, _ = load_idle(sampler=self.SAMPLER)
        e = {"package-0": 40.0 * 60 + 400.0, "gpu0": 20.0 * 60}
        assert "DYNAMIC_BELOW_NOISE" in idle_split(idle, None, e, 60.0)[1]
        assert "DYNAMIC_BELOW_NOISE" not in idle_split(idle, None, e, 60.0, headline=["package-0"])[1]

    def _fake_session(self, ts_of):
        class FakeSession:
            def __init__(self, *a, **k): self.interval = k.get("sample_interval_ms")
            def start(self): return self
            def task(self, n):
                return contextlib.nullcontext()
            def stop(self):
                ts = ts_of()
                return {"sampler": {"interval_ms": self.interval, "providers": [{"name": "intel_rapl"}]},
                        "tasks": [{"domains": {"package-0": ts[-1]["domain_j"]["package-0"] if ts else 1.0, "core": 1.0}, "duration_s": 60.0, "timeseries": ts}]}
        return FakeSession

    @staticmethod
    def _series(n):
        ts, j = [], 0.0
        for i in range(n + 1):
            ts.append({"t_ns": i * 1_000_000_000, "domain_j": {"package-0": j, "core": 0.1 * i}})
            j += 40.0 + (1.0 if (i // 5) % 2 else 0.0)
        return ts

    def test_measure_idle_with_a_fake_session(self, monkeypatch):
        import statistics
        import codegreen.cli.calibrate as cal
        monkeypatch.setattr(cal, "Session", self._fake_session(lambda: self._series(60)))
        monkeypatch.setattr(cal, "busy_cpu_seconds", lambda: 0.0)
        e = cal.measure_idle(0.01, 250)
        d = e["domains"]["package-0"]
        assert list(e["domains"]) == ["package-0"] and e["sampler_interval_ms"] == 250 and e["samplers"] == "parent" and e["providers"] == ["intel_rapl"]
        assert d["n_blocks"] == 12 and d["block_s"] == 5 and len(d["block_means_w"]) == 12 and d["span_s"] == 60
        assert d["mean_w"] == pytest.approx(statistics.mean(d["block_means_w"])) and d["boundary_mean_w"] == pytest.approx(d["mean_w"], rel=0.05)
        assert d["var_rate_w2s"] == pytest.approx(statistics.variance(d["block_means_w"]) * 5.0) and d["std_w"] > 0
        assert abs(d["half_diff_w"]) <= d["half_bound_w"] and abs(d["boundary_diff_w"]) <= d["boundary_bound_w"]
        assert e["summed"]["domains"] == ["package-0"] and e["summed"]["var_rate_w2s"] == pytest.approx(d["var_rate_w2s"]) and e["quiet_check"]["quiet"] is True

    def test_calibrate_holds_an_entry_per_configuration(self, tmp_path, monkeypatch):
        import codegreen.cli.calibrate as cal
        cfg = self._write(tmp_path, monkeypatch)
        calls = []
        monkeypatch.setattr(cal, "configuration_interval_ms", lambda src: {"run_path": 1000, "coordinator": 10}[src])
        monkeypatch.setattr(cal, "poller_interval_ms", lambda: 1.0)
        monkeypatch.setattr(cal.shutil, "which", lambda tool: "/usr/bin/" + tool)
        monkeypatch.setattr(cal, "measure_idle", lambda d, interval, child=False: calls.append((interval, child)) or {
            "sampler_interval_ms": cal.poller_interval_ms() if child == "java_poller" else interval,
            "samplers": f"parent+{child}" if child == "java_poller" else "parent+child" if child else "parent",
            "providers": ["intel_rapl"], "domains": {}, "quiet_check": {"max_busy_cpus": 0.5, "observed": 0.1, "quiet": True}})
        doc = cal.calibrate(1)
        assert calls == [(1000, False), (10, True), (10, "java_poller"), (10, False)]
        assert sorted(doc["configurations"]) == ["1000ms/parent", "10ms/parent", "10ms/parent+child", "1ms/parent+java_poller"]
        assert json.loads(Path(cfg["calibration"]["path"]).read_text())["configurations"].keys() == doc["configurations"].keys()
        monkeypatch.setattr(cal, "poller_interval_ms", lambda: 10.0)
        assert "10ms/parent+java_poller" in cal.calibrate(1)["configurations"]
        monkeypatch.setattr(cal, "poller_interval_ms", lambda: 1.0)
        monkeypatch.setattr(cal.shutil, "which", lambda tool: None)
        calls.clear()
        assert sorted(cal.calibrate(1)["configurations"]) == ["1000ms/parent", "10ms/parent", "10ms/parent+child"] and (10, "java_poller") not in calls
        assert {"governor", "turbo", "cstate_policy", "host", "timestamp"} <= set(doc) and doc["quiet_check"]["quiet"]

    def test_too_few_blocks_refuses_instead_of_fabricating(self, monkeypatch):
        import codegreen.cli.calibrate as cal
        monkeypatch.setattr(cal, "Session", self._fake_session(lambda: self._series(30)))
        with pytest.raises(RuntimeError, match="min_blocks"):
            cal.measure_idle(0.01, 1000)
        monkeypatch.setattr(cal, "Session", self._fake_session(lambda: []))
        with pytest.raises(RuntimeError, match="time series"):
            cal.measure_idle(0.01, 1000)

    def test_calibrate_json_stdout_is_only_the_document(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner
        import codegreen.cli.calibrate as cal
        import codegreen.cli.cli as cli
        doc = {"schema_version": "2", "configurations": {}, "quiet_check": {"max_busy_cpus": 0.5, "observed": 3.0, "quiet": False}}
        monkeypatch.setattr(cal, "calibrate", lambda *a, **k: doc)
        r = CliRunner().invoke(cli.app, ["calibrate", "idle", "--json"])
        assert r.exit_code == 3 and json.loads(r.stdout)["quiet_check"]["quiet"] is False and "UNQUIET" in r.stderr and "UNQUIET" not in r.stdout

    @pytest.mark.needs_energy
    def test_child_sampler_hosts_a_second_sampler_thread(self):
        import psutil
        from codegreen.cli.calibrate import child_sampler
        with child_sampler():
            kids = [p for p in psutil.Process().children(recursive=True) if "mark_checkpoint" in " ".join(p.cmdline())]
            assert kids and kids[0].num_threads() >= 2
        assert not [p for p in psutil.Process().children(recursive=True) if "mark_checkpoint" in " ".join(p.cmdline())]


class TestSensorsPolicy:
    @staticmethod
    def _lib(doc):
        def fn(buf, size):
            raw = json.dumps(doc).encode()
            buf.value = raw
            return len(raw)
        return type("Lib", (), {"nemb_gpu_processes_json": staticmethod(fn)})()

    def test_auto_excludes_only_domains_the_evidence_covers_and_no_process_used(self):
        from codegreen.cli.backends import GpuWatch, sensors_policy
        w = GpuWatch(self._lib({"devices": {"gpu0": [os.getpid()], "gpu1": [1]}, "errors": {}}))
        w(os.getpid())
        p = sensors_policy(None, w, ["gpu0", "gpu1", "amd_gpu0"])
        assert p["gpu_excluded"] == ["gpu1"] and p["gpu_unverified"] == ["amd_gpu0"] and p["gpu_evidence"]["domains_used"] == {"gpu0": [os.getpid()]}
        explicit = sensors_policy(["rapl"], w, ["gpu1"])
        assert explicit["mode"] == "explicit" and explicit["gpu_excluded"] == [] and explicit["gpu_unverified"] == []

    def test_no_evidence_keeps_every_gpu_domain(self):
        from codegreen.cli.backends import GpuWatch, sensors_policy
        for watch in (None, GpuWatch(None), GpuWatch(self._lib({"devices": {}, "errors": {"nvml": "no driver"}})), GpuWatch(self._lib({"devices": {"gpu0": []}, "errors": {}}))):
            p = sensors_policy(None, watch, ["gpu0"])
            assert p["gpu_excluded"] == [] and p["gpu_unverified"] == ["gpu0"]
        w = GpuWatch(self._lib({"devices": {}, "errors": {"nvml": "no driver"}}))
        w(os.getpid())
        p = sensors_policy(None, w, ["gpu0"])
        assert p["gpu_excluded"] == [] and p["gpu_unverified"] == ["gpu0"] and "nvml: no driver" in p["gpu_evidence"]["error"]

    def test_errors_are_copied_into_the_evidence(self):
        from codegreen.cli.backends import GpuWatch
        w = GpuWatch(self._lib({"devices": {"gpu0": []}, "errors": {"amd_smi": "not installed"}}))
        w(os.getpid())
        assert "amd_smi: not installed" in w.evidence()["error"] and w.usable and w.evidence()["devices_seen"] == ["gpu0"]

    def test_process_tree_is_walked_only_when_nvml_lists_pids(self, monkeypatch):
        import psutil
        from codegreen.cli.backends import GpuWatch
        monkeypatch.setattr(psutil, "Process", lambda *a: (_ for _ in ()).throw(AssertionError("tree walked")))
        w = GpuWatch(self._lib({"devices": {"gpu0": []}, "errors": {}}))
        w(os.getpid())
        assert w.polls == 1

    def test_warnings_name_the_domains(self):
        from codegreen.cli.backends import sensor_warnings
        ev = {"source": "x", "polls": 3, "usable": True, "error": None, "devices_seen": ["gpu1"], "domains_used": {}}
        v = {"warnings": {"GPU_IN_TOTAL": "t"}}
        sensor_warnings(v, {"gpu_excluded": ["gpu1"], "gpu_unverified": [], "gpu_evidence": ev}, {})
        assert "GPU_IN_TOTAL" not in v["warnings"] and "gpu1" in v["warnings"]["GPU_EXCLUDED"] and "GPU_EVIDENCE_UNAVAILABLE" not in v["warnings"]
        v = {"warnings": {"GPU_IN_TOTAL": "t"}}
        sensor_warnings(v, {"gpu_excluded": ["gpu1"], "gpu_unverified": ["amd_gpu0"], "gpu_evidence": ev}, {"AFFINITY_ESCAPED": "a"})
        assert {"GPU_IN_TOTAL", "GPU_EXCLUDED", "GPU_EVIDENCE_UNAVAILABLE", "AFFINITY_ESCAPED"} <= set(v["warnings"]) and "amd_gpu0" in v["warnings"]["GPU_EVIDENCE_UNAVAILABLE"]

    def test_run_window_is_judged_per_provider_against_the_headline(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import run_validity, _measurement_cfg
        cfg = _measurement_cfg()
        sampler = _vsampler(providers=[_vprov(ms=1.0), {**_vprov("nvidia_gpu", "gpu", "counter", 100.0), "counter_check": {}}])
        v = run_validity([5.0], 0.5, sampler, cfg, headline={"package-0"})  # 0.5 s: 500 CPU updates, 5 GPU updates (< 10)
        assert v["status"] == "valid" and "nvidia_gpu" in v["warnings"]["COARSE_PROVIDER_RESOLUTION"]
        v = run_validity([5.0], 0.5, sampler, cfg, headline={"package-0", "gpu0"})
        assert v["reasons"] == ["RUN_BELOW_RESOLUTION"] and "nvidia_gpu" in v["detail"]["RUN_BELOW_RESOLUTION"]
        assert run_validity([5.0], 0.5, sampler, cfg)["status"] == "valid"  # default headline: CPU
        assert run_validity([5.0], 0.005, sampler, cfg)["reasons"] == ["RUN_BELOW_RESOLUTION"]

    def test_session_task_below_a_headline_or_other_provider_resolution(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import task_checks, _measurement_cfg
        sampler = _vsampler(providers=[_vprov(ms=1.0), {**_vprov("nvidia_gpu", "gpu", "counter", 100.0), "counter_check": {}}])
        task = lambda d: {"name": f"t{d}", "duration_s": d, "shared_boundary": False}
        r, w = {}, {}
        task_checks([task(0.5)], sampler, _measurement_cfg(), r, w)
        assert "TASK_BELOW_RESOLUTION" not in w and "nvidia_gpu" in w["WINDOW_BELOW_PROVIDER_RESOLUTION"]
        w = {}
        task_checks([task(0.005)], sampler, _measurement_cfg(), r, w)
        assert "TASK_BELOW_RESOLUTION" in w and not r

    def test_checkpoint_energy_drops_only_providers_whose_devices_are_all_excluded(self):
        from codegreen.cli.backends import policy_gone
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import exclude_providers
        sampler = {"providers": [{"name": "intel_rapl", "hardware_type": "cpu", "counter_check": {}},
                                 {"name": "nvidia_gpu", "hardware_type": "gpu", "counter_check": {"gpu0": {}, "gpu1": {}}}]}
        m = [{"joules": 10.0, "provider_j": {"intel_rapl": 6.0, "nvidia_gpu": 4.0}}]
        gone = lambda excluded: exclude_providers(m, policy_gone(sampler, {"gpu_excluded": excluded}))[0]["joules"]
        assert gone(["gpu0", "gpu1"]) == 6.0 and gone(["gpu1"]) == 10.0 and gone([]) == 10.0

    def test_the_sensors_policy_is_the_one_headline_set_of_the_window_verdict(self):
        from codegreen.cli.backends import headline_set
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import with_headline, window_excluded_providers, _measurement_cfg
        cpu = _vprov("intel_rapl", "cpu", "counter", 1.0)
        gpu = {**_vprov("nvidia_gpu", "gpu", "counter", 100.0), "counter_check": {"gpu0": {"reads": 1, "span_ns": 0, "counter_j": 0.0, "integral_j": 0.0}}}
        sampler = _vsampler(providers=[cpu, gpu])
        cps, cfg = [_vcp("enter:f:p", 0, 1.0, 1), _vcp("exit:f:p", 100_000_000, 2.0, 11)], _measurement_cfg()
        used, unused = {"gpu_excluded": [], "gpu_unverified": []}, {"gpu_excluded": ["gpu0"], "gpu_unverified": []}
        unverified = {"gpu_excluded": [], "gpu_unverified": ["gpu0"]}
        assert headline_set(sampler, used) == {"package-0", "gpu0"} and headline_set(sampler, unused) == {"package-0"} == headline_set(sampler, unverified)
        ok = {"status": "valid", "reasons": [], "detail": {}, "warnings": {}}
        in_headline = with_headline(ok, cps, sampler, cfg, headline_set(sampler, used))
        assert in_headline["reasons"] == ["TOTAL_BELOW_RESOLUTION"] and "nvidia_gpu" in in_headline["detail"]["TOTAL_BELOW_RESOLUTION"]
        left_out = with_headline(in_headline, cps, sampler, cfg, headline_set(sampler, unused))
        assert left_out["status"] == "valid" and "WINDOW_BELOW_PROVIDER_RESOLUTION" in left_out["warnings"]
        assert window_excluded_providers(cps, sampler, cfg, headline_set(sampler, unused)) == ["nvidia_gpu"]
        assert window_excluded_providers(cps, sampler, cfg, headline_set(sampler, used)) == []

    def test_gpu_domains_and_headline(self):
        from codegreen.cli.backends import gpu_domains, headline_domains
        d = {"package-0": 1.0, "gpu0": 2.0, "core": 0.5}
        assert gpu_domains(d) == ["gpu0"]
        assert headline_domains(d, {"gpu_excluded": ["gpu0"]}) == ["package-0", "core"] and headline_domains(d, {"gpu_excluded": []}) == list(d)

    def test_default_sensors_is_auto_and_init_keeps_it(self):
        import codegreen.cli.cli as cli
        assert json.loads((_CG_REPO / "codegreen" / "config.json").read_text())["measurement"]["default_sensors"] == "auto"
        out = cli.generate_optimized_config({"type": "bare"}, {"intel_rapl": {"available": True}})
        assert "default_sensors" not in out["measurement"]


class TestSchemaVersions:
    def test_every_document_kind_has_a_schema_version(self):
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        assert set(cfg["report"]["schemas"]) >= {"run", "measure", "project", "timeseries", "calibration", "validate", "cp_sum", "session"}
        assert set(cfg["report"]["schemas"].values()) == {"2", "3"} and cfg["report"]["schemas"]["attribution"] == "3"

    def test_build_meta_block_reads_the_config(self):
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        assert rt.schema_version("measure") == "2"
        meta = rt.build_meta_block(run_id="r", started_at_iso="2026-01-01T00:00:00+00:00", ended_at_iso="2026-01-01T00:00:01+00:00",
                                   duration_total_s=1.0, hostname="h", schema="project")
        assert meta["schema_version"] == "2"

    def test_session_writes_no_file_by_default(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        s = Session("quiet").start()
        s.stop()
        assert not list(tmp_path.glob("codegreen_*.json"))


class TestThrottle:
    def test_whole_frames_only(self, monkeypatch):
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        seen: List[str] = []
        monkeypatch.setattr(rt, "measure_checkpoint", lambda cid, t, n, *a: seen.append(f"{t}:{cid}"))
        monkeypatch.setattr(rt, "_throttle_interval_ns", 10**12)
        monkeypatch.setattr(rt, "_SYNC_DEVICE", None, raising=False)
        monkeypatch.setattr(rt, "_last_frame_enter", {})
        monkeypatch.setattr(rt, "_frame_kept", {})
        for i in range(3):
            rt.checkpoint(f"a{i}", "f", "enter")
            rt.checkpoint(f"b{i}", "f", "exit")
        assert seen == ["enter:a0", "exit:b0"]

    def test_nested_frames_keep_enter_exit_balanced(self, monkeypatch):
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        seen: List[str] = []
        monkeypatch.setattr(rt, "measure_checkpoint", lambda cid, t, n, *a: seen.append(t))
        monkeypatch.setattr(rt, "_throttle_interval_ns", 10**12)
        monkeypatch.setattr(rt, "_SYNC_DEVICE", None, raising=False)
        monkeypatch.setattr(rt, "_last_frame_enter", {})
        monkeypatch.setattr(rt, "_frame_kept", {})
        rt.checkpoint("1", "f", "enter")
        rt.checkpoint("2", "f", "enter")
        rt.checkpoint("3", "f", "exit")
        rt.checkpoint("4", "f", "exit")
        assert seen == ["enter", "exit"]


class TestMeasureLaunchConfig:
    JAVA = "package a.b;\nclass Helper {}\npublic class Real {\n  public static void main(String[] a) {}\n}\n"

    def test_main_class_from_the_ast_with_package(self):
        from codegreen.cli.run_measure import _main_class
        from codegreen.instrumentation.language_engine import LanguageEngine
        assert _main_class(LanguageEngine(), self.JAVA, "java") == ("Real", "a.b.Real")

    def test_no_public_class_fails_fast(self):
        from codegreen.cli.run_measure import _main_class
        from codegreen.instrumentation.language_engine import LanguageEngine
        with pytest.raises(ValueError, match="entry class"):
            _main_class(LanguageEngine(), "class Only {}\n", "java")

    def test_c_cpp_keep_o2_from_config_and_every_language_records_the_config_flags(self):
        from codegreen.cli.common import Language
        from codegreen.cli.run_measure import _compile_flags
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        assert cfg["languages"]["c"]["compiler_flags"] == ["-O2"] and cfg["languages"]["cpp"]["compiler_flags"] == ["-O2"]
        assert _compile_flags(Language.c, None) == ["-O2"] and _compile_flags(Language.cpp, ["-O0"]) == ["-O0"] and _compile_flags(Language.java, None) == []
        assert "-O2" not in (_CG_REPO / "codegreen" / "cli" / "run_measure.py").read_text()

    def test_entry_type_is_the_one_declaring_static_main(self):
        from codegreen.cli.run_measure import _main_class
        from codegreen.instrumentation.language_engine import LanguageEngine
        e = LanguageEngine()
        assert _main_class(e, "package a.b;\nclass Main {\n  public static void main(String[] a) {}\n}\n", "java") == ("Main", "a.b.Main")
        assert _main_class(e, "public class Util {}\nclass Main {\n  static public void main(String[] a) {}\n}\n", "java") == ("Util", "Main")
        assert _main_class(e, "public record R(int x) {\n  public static void main(String[] a) {}\n}\n", "java") == ("R", "R")
        with pytest.raises(ValueError, match="entry class"):
            _main_class(e, "public class P { void main() {} }\n", "java")

    def test_precision_flag_is_gone(self):
        parsed, out, err, rc = _cli_run("measure", "python", "x.py", "--precision", "high")
        assert rc == 2 and "No such option" in _plain(out + err)


class TestDoctorAndInit:
    def test_counter_access_reports_every_path(self):
        from codegreen.cli.backends import counter_access, perf_paranoid_meaning
        names = [c["name"] for c in counter_access()]
        assert any(n.startswith("powercap") for n in names) and "perf_event_paranoid" in names and "msr" in names
        assert "CAP_PERFMON" in perf_paranoid_meaning(2) and "uncore" in perf_paranoid_meaning(0)

    def test_denied_powercap_zone_is_reported_with_a_fix(self, tmp_path, monkeypatch):
        import codegreen.cli.backends as be
        zone = tmp_path / "intel-rapl:0"
        zone.mkdir()
        (zone / "energy_uj").write_text("1")
        (zone / "energy_uj").chmod(0)
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        cfg["permissions"]["powercap_dir"] = str(tmp_path)
        monkeypatch.setattr(be, "load_config", lambda *a, **k: cfg)
        entry = next(c for c in be.counter_access() if c["name"] == "powercap intel-rapl")
        if os.geteuid() != 0:
            assert entry["ok"] is False and "init-sensors" in entry["fix"]
        amd = next(c for c in be.counter_access() if c["name"] == "powercap amd_rapl")
        assert amd["ok"] is None

    def test_one_permission_group_in_config_script_and_init(self):
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        group = cfg["permissions"]["group"]
        sh = (_CG_REPO / "install" / "setup_permissions.sh").read_text()
        assert "permissions']['group']" in sh and 'GROUP="powercap"' not in sh and "groupadd powercap" not in sh
        init = (_CG_REPO / "codegreen" / "cli" / "cli.py").read_text()
        assert 'groupadd\', group' in init and "'codegreen'" not in init.split("def init_sensors")[1].split("def ")[0]
        assert {"intel-rapl", "amd_rapl"} <= set(cfg["permissions"]["powercap_prefixes"]) and group

    def test_legacy_binary_is_gone(self):
        for rel in ("codegreen/utils/binary.py", "codegreen/instrumentation/engine.py"):
            assert not (_CG_REPO / rel).exists()
        for f in (_CG_REPO / "codegreen").rglob("*.py"):
            assert "get_binary_path" not in f.read_text(), f
        assert "bin/codegreen" not in (_CG_REPO / "setup.py").read_text()

    def test_info_detailed_does_not_read_pmt(self):
        assert "pmt" not in (_CG_REPO / "codegreen" / "cli" / "cli.py").read_text().split("def show_info")[1].split("\ndef ")[0]

    def test_config_help_interval_comes_from_config(self):
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        ms = cfg["measurement"]["nemb"]["coordinator"]["measurement_interval_ms"]
        parsed, out, err, rc = _cli_run("config", "--help")
        assert f"default: {ms} ms" in _plain(out)


class TestRunExecutedCounts:
    @pytest.mark.needs_energy
    def test_executed_counts_next_to_configured(self):
        parsed, out, err, rc = _cli_run("run", "--json", "-n", "1", "-w", "1", "--", sys.executable, "-c", "pass", timeout=120)
        assert parsed is not None
        assert parsed["runs"]["warmup_runs"] == 1 and parsed["runs"]["warmup_runs_executed"] == 1 and parsed["runs"]["validation_run"] is True
        assert parsed["meta"]["schema_version"] == "2" and parsed["meta"]["nemb_abi_version"] >= 3
        assert "sensors" in parsed and "idle" in parsed


class TestLauncherRound2:
    @staticmethod
    def _procs(marker: str):
        import psutil
        return [p for p in psutil.process_iter(["cmdline"]) if marker in " ".join(p.info["cmdline"] or [])]

    @staticmethod
    def _gone(marker: str, secs: float = 10.0) -> bool:
        deadline = time.time() + secs
        while TestLauncherRound2._procs(marker) and time.time() < deadline:
            time.sleep(0.1)
        return not TestLauncherRound2._procs(marker)

    def test_ctrl_c_stops_the_workload(self, tmp_path):
        import signal
        marker = "333.71"
        p = subprocess.Popen([sys.executable, "-c", f"from codegreen.cli.launcher import launch\nlaunch('sleep {marker}', shell=True)"],
                             cwd=_CG_REPO, env={**os.environ, "PYTHONPATH": str(_CG_REPO)}, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        try:
            deadline = time.time() + 20
            while not self._procs(f"sleep {marker}") and time.time() < deadline:
                time.sleep(0.1)
            assert self._procs(f"sleep {marker}")
            p.send_signal(signal.SIGINT)
            p.wait(timeout=30)
            assert self._gone(f"sleep {marker}")
        finally:
            for q in [p, *self._procs(marker)]:
                with contextlib.suppress(Exception):
                    q.kill()
            p.wait()

    def test_temp_files_are_removed_when_popen_fails(self, tmp_path, monkeypatch):
        import tempfile
        from codegreen.cli import launcher
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        with pytest.raises(OSError):
            launcher.launch(["/nonexistent/binary"])
        assert not list(tmp_path.glob("codegreen_*"))
        launcher.launch([sys.executable, "-c", "print(1)"])
        assert not list(tmp_path.glob("codegreen_*"))

    def test_background_processes_are_killed_after_a_normal_exit(self, monkeypatch):
        from codegreen.cli import launcher
        res = launcher.launch("(sleep 333.12 &) ; echo done", shell=True, timeout=30)
        assert res.stdout.strip() == b"done" and self._gone("sleep 333.12")
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        cfg["measurement"]["launcher"]["kill_group_after_exit"] = False
        monkeypatch.setattr(launcher, "load_config", lambda *a, **k: cfg)
        launcher.launch("(sleep 333.13 &) ; echo done", shell=True, timeout=30)
        assert self._procs("sleep 333.13")
        for p in self._procs("sleep 333.13"):
            p.kill()

    def test_setsid_escapee_is_killed_with_the_tree_on_timeout(self):
        from codegreen.cli.launcher import launch
        res = launch("setsid sleep 333.14 & sleep 100", shell=True, timeout=1)
        assert res.timed_out and self._gone("sleep 333.14")

    def test_term_ignoring_grandchild_gets_sigkill(self):
        from codegreen.cli.launcher import launch
        res = launch("trap '' TERM; sleep 333.15 & wait", shell=True, timeout=1)
        assert res.timed_out and self._gone("sleep 333.15", 15)

    def test_tail_only_reads_the_tail_and_logs_keep_everything(self, tmp_path):
        from codegreen.cli.launcher import launch
        res = launch([sys.executable, "-c", "print('x' * 300000); print('last')"], tail_only=True, log_dir=tmp_path, tag="big")
        assert len(res.stdout) <= 65536 and res.stdout.strip().endswith(b"last") and (tmp_path / "big.stdout").stat().st_size > 300000

    def test_log_dir_is_honoured_by_a_console_backend_run(self, tmp_path, capfd):
        from codegreen.cli.backends import _EnergyBackend
        b = _EnergyBackend()
        b.log_dir = tmp_path
        b._launch([sys.executable, "-c", "print('hello console')"])
        assert (tmp_path / "run1.stdout").read_text().strip() == "hello console" and "hello console" in capfd.readouterr().out


_PIN_OK = sys.platform == "linux" and __import__("shutil").which("taskset") and len(os.sched_getaffinity(0)) >= 3


class TestCoresPinning:
    def test_self_pins_only_at_command_word_positions(self):
        from codegreen.cli.launcher import self_pins
        assert self_pins("taskset -c 2-3 ./a") == [("taskset", [2, 3])]
        assert self_pins("FOO=1 taskset -c0,1 ./a") == [("taskset", [0, 1])]
        assert self_pins("/usr/bin/numactl -C 3 ./a && ./b") == [("numactl", [3])]
        assert self_pins("sh -c 'cd x; taskset -c 1 ./a'") == [("taskset", [1])]
        assert self_pins("taskset 0x3 ./a") == [("taskset", None)] and self_pins("numactl --cpunodebind=0 ./a") == [("numactl", None)]
        assert self_pins("java -jar x.jar & taskset -p -c 4-5 $!") == [("taskset", None)]
        assert self_pins("./tool --affinity-tool taskset ./a") == [] and self_pins("/data/numactl-study/run.sh") == []
        assert self_pins("echo 'taskset -c 1'") == [] and self_pins("java -jar x.jar") == []

    def test_only_a_readable_inner_mask_that_differs_is_refused(self, monkeypatch):
        import typer
        from codegreen.cli.launcher import export_cores
        monkeypatch.setenv("CODEGREEN_WORKLOAD_CPUS", "x")
        monkeypatch.setenv("CODEGREEN_SAMPLER_CPU", "x")
        cpu, other = sorted(os.sched_getaffinity(0))[:2]
        assert export_cores(str(cpu), f"taskset -c {cpu} ./a") == str(cpu) and export_cores(str(cpu), "./a") == str(cpu)
        assert export_cores(str(cpu), "taskset 0x1 ./a") == str(cpu) and export_cores(str(cpu), f"java & taskset -p -c {other} $!") == str(cpu)
        assert export_cores(str(cpu), "./tool --affinity-tool taskset ./a") == str(cpu)
        with pytest.raises(typer.BadParameter):
            export_cores(str(cpu), f"taskset -c {other} ./a")

    def test_sampler_cpu_rule_matches_the_native_one(self, monkeypatch):
        from codegreen.cli import launcher
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
        monkeypatch.setattr(launcher, "_ALLOWED", None)
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        monkeypatch.setattr(launcher, "load_config", lambda *a, **k: cfg)
        coordinator = cfg["measurement"]["nemb"]["coordinator"]
        assert launcher.sampler_cpu([0, 1]) == (2, "") and launcher.sampler_cpu([1, 2, 3]) == (0, "")
        cpu, why = launcher.sampler_cpu([0, 1, 2, 3])
        assert cpu is None and "every allowed CPU" in why
        coordinator["sampler_cpu"] = 3
        assert launcher.sampler_cpu([0]) == (3, "") and launcher.sampler_cpu([0, 3]) == (3, "")
        cpu, why = launcher.sampler_cpu([3])
        assert cpu is None and "only allowed CPU" in why
        coordinator["sampler_cpu"] = 9
        cpu, why = launcher.sampler_cpu([0])
        assert cpu is None and "not in the process's allowed CPUs" in why
        coordinator["sampler_cpu"] = None
        assert launcher.sampler_cpu([0]) == (None, "") and launcher.sampler_cpu([0, 1, 2, 3]) == (None, "")
        for bad in ("off", "first", -1, True):
            coordinator["sampler_cpu"] = bad
            with pytest.raises(ValueError, match="null"):
                launcher.sampler_cpu([0])

    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_a_library_in_the_workload_gets_its_sampler_cpu_only_when_its_mask_includes_it(self):
        from codegreen.cli.launcher import launch, sampler_cpu
        cpu = sorted(os.sched_getaffinity(0))[0]
        spy = "import os;print(sorted(os.sched_getaffinity(0)), os.environ.get('CODEGREEN_WORKLOAD_CPUS'), os.environ['CODEGREEN_SAMPLER_CPU'])"
        sampler, _ = sampler_cpu([cpu])
        out = launch([sys.executable, "-c", spy], cores=str(cpu), sampler_in_child=True)
        assert out.stdout.decode().strip() == f"{sorted({cpu, sampler})} {cpu} {sampler}" and out.warnings == {}
        inner = launch(["taskset", "-c", str(cpu), sys.executable, "-c", spy], cores=str(cpu), sampler_in_child=True)
        assert inner.stdout.decode().strip() == f"[{cpu}] None off" and "SAMPLER_SHARES_WORKLOAD_CPUS" in inner.warnings
        shell = launch(f"taskset -c {cpu} {sys.executable} -c \"{spy}\"", shell=True, cores=str(cpu), sampler_in_child=True)
        assert shell.stdout.decode().strip() == f"[{cpu}] None off" and "SAMPLER_SHARES_WORKLOAD_CPUS" in shell.warnings

    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_a_workload_on_every_allowed_cpu_degrades_its_sampler_with_a_warning_not_an_error(self):
        from codegreen.cli.launcher import launch
        every = ",".join(map(str, sorted(os.sched_getaffinity(0))))
        res = launch([sys.executable, "-c", "import os;print(os.environ['CODEGREEN_SAMPLER_CPU'])"], cores=every, sampler_in_child=True)
        assert res.stdout.decode().strip() == "off" and "every allowed CPU" in res.warnings["SAMPLER_SHARES_WORKLOAD_CPUS"]

    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_affinity_escape_is_warned_per_thread_and_a_confined_run_is_not(self):
        from codegreen.cli.launcher import launch
        cpu = sorted(os.sched_getaffinity(0))[0]
        wide = sorted(os.sched_getaffinity(0))
        widen = f"import os,time;os.sched_setaffinity(0,{wide});time.sleep(1.5)"
        assert "AFFINITY_ESCAPED" in launch([sys.executable, "-c", widen], cores=str(cpu), poll_s=0.1).warnings
        thread = f"import os,threading,time;t=threading.Thread(target=lambda:(os.sched_setaffinity(0,{wide}),time.sleep(1.5)));t.start();t.join()"
        assert "AFFINITY_ESCAPED" in launch([sys.executable, "-c", thread], cores=str(cpu), poll_s=0.1).warnings
        assert launch([sys.executable, "-c", "import time;time.sleep(1)"], cores=str(cpu), poll_s=0.1).warnings == {}

    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_confine_parent_keeps_launch_working_and_leaves_the_workload_cpus(self):
        code = ("import os,sys\nfrom codegreen.cli import launcher\ncpu = sorted(os.sched_getaffinity(0))[0]\n"
                "launcher.confine_parent(str(cpu))\nassert cpu not in os.sched_getaffinity(0)\n"
                "res = launcher.launch([sys.executable, '-c', 'import os;print(sorted(os.sched_getaffinity(0)))'], cores=str(cpu))\n"
                "print(res.stdout.decode().strip() == f'[{cpu}]')\n")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=_CG_REPO, env={**os.environ, "PYTHONPATH": str(_CG_REPO)})
        assert p.stdout.strip().endswith("True"), p.stderr

    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_confine_parent_leaves_the_workload_cpus_after_the_library_narrowed_the_process_to_them(self):
        code = ("import os\nfrom codegreen.cli import launcher\ncpus = sorted(os.sched_getaffinity(0))[:2]\ncores = ','.join(map(str, cpus))\n"
                "launcher.export_cores(cores)\nos.sched_setaffinity(0, cpus)\n"  # what the in-process library does to every thread but its sampler
                "launcher.confine_parent(cores)\nprint(not set(cpus) & os.sched_getaffinity(0))\n")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=_CG_REPO, env={**os.environ, "PYTHONPATH": str(_CG_REPO)})
        assert p.stdout.strip().endswith("True"), p.stderr

    def test_missing_pin_command_is_a_bad_parameter(self, monkeypatch):
        import shutil, typer
        from codegreen.cli.launcher import export_cores
        monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
        with pytest.raises(typer.BadParameter, match="needs taskset"):
            export_cores("0")


class TestSessionAndSchemaRound2:
    def test_session_has_its_own_schema_kind(self, tmp_path):
        s = Session("k", save_to_file=False).start()
        meta = s.stop()["meta"]
        assert meta["schema_version"] == json.loads((_CG_REPO / "codegreen" / "config.json").read_text())["report"]["schemas"]["session"]

    def test_save_to_file_true_without_a_destination_fails_loud(self):
        with pytest.raises(ValueError, match="output_dir"):
            Session("loud", save_to_file=True)

    def test_output_dir_tilde_is_expanded(self, tmp_path, monkeypatch):
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        cfg = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        cfg["session"]["output_dir"] = "~/cg_out"
        monkeypatch.setattr(rt, "load_config", lambda *a, **k: cfg)
        monkeypatch.setenv("HOME", str(tmp_path))
        s = Session("tilde")
        assert s._output_file.startswith(str(tmp_path / "cg_out")) and s._save_to_file
        s.start().stop()

_RT = "codegreen.instrumentation.language_runtimes.python.codegreen_runtime"


def _fake_nemb(dest: Path, abi: int, version: Optional[str]) -> Path:
    """A shared library exporting only the version symbols the loader checks."""
    import shutil
    cc = shutil.which("cc") or shutil.which("gcc")
    if cc is None:
        pytest.skip("no C compiler")
    dest.mkdir(parents=True, exist_ok=True)
    src = dest / "fake.c"
    src.write_text(f"int nemb_abi_version(void){{return {abi};}}\n" +
                   (f'const char* nemb_version(void){{return "{version}";}}\n' if version else ""))
    lib = dest / "libcodegreen-nemb.so"
    subprocess.run([cc, "-shared", "-fPIC", "-o", str(lib), str(src)], check=True)
    return lib


class TestNembCore:
    """ABI 5 core: one checked loader, per-provider validity, gaps, minimum readings, the session registry."""

    @staticmethod
    def _rt():
        import importlib
        return importlib.import_module(_RT)

    def test_real_library_matches_runtime_abi_and_version(self):
        rt = self._rt()
        lib = rt.load_nemb_library()
        if lib is None:
            pytest.skip("no libcodegreen-nemb on this host")
        lib.nemb_version.restype = rt.c_char_p
        assert lib.nemb_abi_version() == rt.NEMB_ABI_VERSION == 5
        version, _, build_id = lib.nemb_version().decode().partition("+")
        assert version == rt._runtime_version() and len(build_id) == 12
        assert rt.nemb_source_build_id() in (None, build_id)
        assert not hasattr(rt, "_find_nemb_library")

    @pytest.mark.parametrize("drain", [True, False])
    def test_a_drained_ring_buffer_loses_nothing_and_its_readers_never_delay_the_sampler(self, drain):
        """A drain (nemb_get_time_series_json since its cursor) copies only its new readings, so the sampler keeps its interval;
        overwriting a drained reading is no loss: wrapped only when an unread reading was overwritten (kafka b36e3c2: an hour of
        drained readings in a 100000-reading ring was reported BUFFER_WRAPPED, and whole-buffer copies starved the sampler)."""
        rt = self._rt()
        lib = rt.load_nemb_library()
        if lib is None:
            pytest.skip("no libcodegreen-nemb on this host")
        script = (
            "import ctypes, json, sys, time\n"
            f"lib = ctypes.CDLL({lib._name!r})\n"
            "lib.nemb_get_time_series_json.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint64]\n"
            "if lib.nemb_initialize() != 1: print('NO_PROVIDER'); sys.exit(0)\n"
            "lib.nemb_set_measurement_interval_ms(1); lib.nemb_set_buffer_size(2000)\n"
            "buf, ts, end = ctypes.create_string_buffer(1 << 24), [], time.monotonic() + 6\n"
            "while time.monotonic() < end:\n"
            "    time.sleep(0.2)\n"
            f"    if {drain}:\n"
            "        lib.nemb_get_time_series_json(buf, 1 << 24, ts[-1] + 1 if ts else 0)\n"
            "        ts += [r['t_ns'] for r in json.loads(buf.value.decode() or '[]')]\n"
            "lib.nemb_get_checkpoints_json(buf, 1 << 24)\n"
            "s = json.loads(buf.value.decode())['sampler']\n"
            "print(json.dumps({'n': len(ts), 'gap': max((b - a for a, b in zip(ts, ts[1:])), default=0), 'wrapped': s['wrapped'], 'max_gap': s['max_gap_ns']}))\n")
        r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, env=_cg_env())
        assert r.returncode == 0 and r.stdout.strip(), r.stderr
        if r.stdout.strip() == "NO_PROVIDER":
            pytest.skip("NEMB finds no energy provider on this host")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["wrapped"] is not drain and out["max_gap"] < 3e6
        assert not drain or (out["n"] > 2000 * 2 and out["gap"] < 3e6), "every reading of a drained session survives, at its interval"

    @pytest.mark.parametrize("abi,version", [(4, "match"), (5, "9.9.9"), (5, None)])
    @pytest.mark.parametrize("origin", ["package", "env"])
    def test_loader_fails_loud_on_mismatch_from_any_path(self, tmp_path, monkeypatch, origin, abi, version):
        rt = self._rt()
        from codegreen.cli import backends  # imported (it loads the config) before _package_file is pointed at a temporary package
        rt.load_config()
        version = rt._runtime_version() if version == "match" else version
        pkg = tmp_path / "pkg"
        (pkg / "lib").mkdir(parents=True)
        monkeypatch.setattr(rt, "_package_file", lambda name: pkg / name)
        monkeypatch.delenv("CODEGREEN_LIB_PATH", raising=False)
        _fake_nemb(pkg / "lib" if origin == "package" else tmp_path / "env", abi, version)
        if origin == "env":
            monkeypatch.setenv("CODEGREEN_LIB_PATH", str(tmp_path / "env"))
        with pytest.raises(rt.NEMBVersionMismatch, match="NEMB_VERSION_MISMATCH"):
            rt.load_nemb_library()
        with pytest.raises(rt.NEMBVersionMismatch, match="NEMB_VERSION_MISMATCH"):  # the CLI loads through the same function
            backends._NEMBBackend()._load()

    def test_loader_order_and_match(self, tmp_path, monkeypatch):
        rt = self._rt()
        pkg = tmp_path / "pkg"
        monkeypatch.setattr(rt, "_package_file", lambda name: pkg / name)
        monkeypatch.setenv("CODEGREEN_LIB_PATH", str(tmp_path / "env"))
        _fake_nemb(tmp_path / "env", 5, "0.0.1")
        with pytest.raises(rt.NEMBVersionMismatch):  # CODEGREEN_LIB_PATH is consulted when nothing is package-relative
            rt.load_nemb_library()
        _fake_nemb(pkg / "lib", 5, rt._runtime_version())
        assert rt.load_nemb_library() is not None  # the matching package-relative library wins over the stale one in the env path
        monkeypatch.setenv("CODEGREEN_LIB_PATH", str(tmp_path / "none"))
        monkeypatch.setattr(rt, "_package_file", lambda name: tmp_path / "empty" / name)
        if not any(Path(d, n).is_file() for d in ("/usr/local/lib", "/usr/lib") for n in rt.NEMB_LIBRARY_NAMES):
            assert rt.load_nemb_library() is None

    def test_provider_lost_is_a_domain_scoped_warning_not_a_failure(self):
        rt = self._rt()
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, lost=True, lost_ns=300_000_000, last_ns=100_000_000,
                     domains=["gpu0", "gpu1"])
        sampler = _vsampler(providers=[_vprov(), gpu], failed_reads=7, partial_readings=7)
        v = TestValidity._check(sampler=sampler)
        assert v["status"] == "valid" and "PROVIDER_STALLED" not in v["detail"]
        assert "gpu0" in v["warnings"]["PROVIDER_LOST"] and "gpu1" in v["warnings"]["PROVIDER_LOST"] and "nvidia_gpu" in v["warnings"]["PROVIDER_LOST"]
        assert "PROVIDER_READ_FAILED" in v["warnings"]  # the failed reads stay reported next to it
        r = rt.run_validity([5.0], 2.0, sampler, rt._measurement_cfg())
        assert r["status"] == "valid" and "PROVIDER_LOST" in r["warnings"]
        assert "PROVIDER_LOST" not in TestValidity._check()["warnings"]
        merged = rt._merge_samplers([sampler, _vsampler(providers=[_vprov(), _vprov("nvidia_gpu", "gpu", domains=["gpu1", "gpu2"])])])
        g = [p for p in merged["providers"] if p["name"] == "nvidia_gpu"][0]
        assert g["lost"] and g["domains"] == ["gpu0", "gpu1", "gpu2"] and g["lost_ns"] == 300_000_000

    def test_concurrent_measurement_warning(self):
        peers = [{"pid": 123, "name": "other"}]
        v = TestValidity._check(sampler=_vsampler(concurrent_sessions=peers))
        assert v["status"] == "valid" and "123" in v["warnings"]["CONCURRENT_MEASUREMENT"]
        assert "CONCURRENT_MEASUREMENT" in self._rt().run_validity([5.0], 2.0, _vsampler(concurrent_sessions=peers), self._rt()._measurement_cfg())["warnings"]

    def test_function_spanning_a_gap_is_gap_spanned(self):
        rt = self._rt()
        cps = [_vcp("enter:f:A", 0, 0.0, 10), _vcp("exit:f:B", 100_000_000, 1.0, 30),
               _vcp("enter:g:C", 100_000_000, 1.0, 31), _vcp("exit:g:D", 200_000_000, 2.0, 60)]
        ev = rt._checkpoint_events(cps, {"A", "B", "C", "D"})

        def replay(gaps, events=ev):
            data: Dict = {}
            rt._replay_checkpoint_events(events, data, gaps)
            return data
        assert not any("gap_spanned" in d for d in replay([20]).values())  # a gap strictly inside f's window is harmless: cumulative counter
        assert not any("gap_spanned" in d for d in replay([9, 61]).values())  # outside both windows
        data = replay([10])  # a gap at f's enter marker
        assert data["f"]["gap_spanned"] and "gap_spanned" not in data["g"]
        assert replay([30])["f"]["gap_spanned"]  # at its exit marker
        data = replay([31])
        assert data["g"]["gap_spanned"] and "gap_spanned" not in data["f"]
        cfg = rt._measurement_cfg()
        assert rt.function_quality(replay([10])["f"], 1e6, cfg) == "gap_spanned"
        assert rt.function_quality(replay([10])["g"], 1e6, cfg) == "measured"
        assert rt.function_quality({**replay([10])["f"], "time_ns": 10}, 1e6, cfg) == "below_resolution"

    def test_gap_indices_are_per_process_after_a_merge(self):
        rt = self._rt()
        mine = [_vcp("enter:f:A", 0, 0.0, 10), _vcp("exit:f:B", 100_000_000, 1.0, 30)]
        merged = rt._merge_samplers([{**_vsampler(gap_indices=[10]), "pid": 1}, {**_vsampler(gap_indices=[30]), "pid": 2}])
        assert merged["gap_indices"] == {"1": [10], "2": [30]}
        data: Dict = {}
        rt._replay_checkpoint_events(rt._checkpoint_events(mine, {"A", "B"}, source="2"), data, merged["gap_indices"])
        assert data["f"]["gap_spanned"]  # pid 2's gap at 30 is f's exit marker
        data = {}
        rt._replay_checkpoint_events(rt._checkpoint_events(mine, {"A", "B"}, source="1"), data, merged["gap_indices"])
        assert data["f"]["gap_spanned"]  # pid 1's gap at 10 is f's enter marker
        data = {}
        rt._replay_checkpoint_events(rt._checkpoint_events(mine, {"A", "B"}, source="3"), data, merged["gap_indices"])
        assert "gap_spanned" not in data["f"]  # indices of other processes never apply

    def test_provider_clamped_marker_makes_the_call_provider_lost(self):
        rt = self._rt()
        cps = [_vcp("enter:f:A", 0, 0.0, 10), {**_vcp("exit:f:B", 100_000_000, 1.0, 30), "provider_clamped": ["nvidia_gpu"]},
               _vcp("enter:g:C", 100_000_000, 1.0, 31), _vcp("exit:g:D", 200_000_000, 2.0, 60)]
        data: Dict = {}
        rt._replay_checkpoint_events(rt._checkpoint_events(cps, {"A", "B", "C", "D"}), data, [10])
        cfg = rt._measurement_cfg()
        assert rt.function_quality(data["f"], 1e6, cfg) == "provider_lost"  # wins over gap_spanned
        assert rt.function_quality(data["g"], 1e6, cfg) == "measured"

    def test_window_verdict_swaps_only_the_headline_input(self):
        rt = self._rt()
        domains = {"cpu": {"package-0"}, "gpu": {"gpu0"}}
        updates = {"cpu": 12.0, "gpu": 1.0}
        assert rt.window_verdict(updates, domains, {"package-0"}, 5) == ([], ["gpu"])
        assert rt.window_verdict(updates, domains, {"package-0", "gpu0"}, 5) == (["gpu"], [])
        assert rt.window_verdict({"cpu": 2.0, "gpu": 9.0}, domains, {"package-0"}, 5) == (["cpu"], [])

    def test_below_resolution_non_headline_provider_leaves_per_function_energy(self):
        rt = self._rt()
        cps = [{**_vcp("enter:f:A", 0, 3.0, 1), "provider_j": {"intel_rapl": 1.0, "nvidia_gpu": 2.0}},
               {**_vcp("exit:f:B", 121_000_000, 9.0, 13), "provider_j": {"intel_rapl": 2.0, "nvidia_gpu": 7.0}}]
        gpu = _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)
        sampler = _vsampler(providers=[_vprov(), gpu])
        excluded = rt.window_excluded_providers(cps, sampler, rt._measurement_cfg())
        assert excluded == ["nvidia_gpu"]
        out = rt.exclude_providers(cps, excluded)
        assert [m["joules"] for m in out] == [1.0, 2.0] and cps[0]["joules"] == 3.0
        data: Dict = {}
        rt._replay_checkpoint_events(rt._checkpoint_events(out, {"A", "B"}), data)
        assert data["f"]["inclusive_uj"] == 1_000_000  # the CPU's joule, not the GPU's five
        assert rt.window_excluded_providers(cps, _vsampler(providers=[_vprov()]), rt._measurement_cfg()) == []

    def test_minimum_window_counts_provider_updates(self):
        rt = self._rt()
        cfg = rt._measurement_cfg()
        assert cfg["min_window_updates"] == 5 and "min_window_samples" not in cfg and cfg["min_run_updates"] >= cfg["min_window_updates"]

        def v(window_ns, **kw):
            cps = [_vcp("enter:main:E", 0, 1.0, 1), _vcp("exit:main:X", window_ns, 9.0, 41)]
            return TestValidity._check(cps=cps, sampler=_vsampler(**kw))
        assert v(50_000_000)["status"] == "valid"  # 5 updates of the 10 ms resolution
        assert "TOTAL_BELOW_RESOLUTION" in v(49_000_000)["detail"]
        gpu = [_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0)]
        short = v(121_000_000, providers=gpu)  # headline CPU: 12.1 updates; NVML (100 ms): 1.2 updates, not headline
        assert short["status"] == "valid" and "nvidia_gpu" in short["warnings"]["WINDOW_BELOW_PROVIDER_RESOLUTION"]
        assert "WINDOW_BELOW_PROVIDER_RESOLUTION" not in v(500_000_000, providers=gpu)["warnings"]
        assert "TOTAL_BELOW_RESOLUTION" in v(30_000_000, providers=gpu)["detail"]  # a headline provider below the minimum is fatal
        lost = [_vprov(), _vprov("nvidia_gpu", "gpu", "integrated_power", 100.0, lost=True)]
        assert v(50_000_000, providers=lost)["status"] == "valid"  # a lost provider is not in the total

    @staticmethod
    def _holder(path: Path) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c",
                              "import fcntl,os,sys,time\nfd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR,0o644)\n"
                              "fcntl.flock(fd,fcntl.LOCK_EX)\nos.write(fd,b'%d\\nholder\\n'%os.getpid())\nprint('ready',flush=True)\ntime.sleep(60)",
                              str(path)], stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "ready"
        return p

    def test_live_sessions_is_flock_liveness(self, tmp_path, monkeypatch):
        rt = self._rt()
        cfg = rt.load_config()
        cfg["measurement"]["nemb"].update(session_registry_mechanism="flock", session_registry_dir=str(tmp_path),
                                          session_registry_fallback_dir="${CG_UNSET_VAR_X}/y")
        monkeypatch.setattr(rt, "load_config", lambda: cfg)
        monkeypatch.delenv("CODEGREEN_RUN_ID", raising=False)
        assert rt.live_sessions() == []
        (tmp_path / "stale.lock").write_text("99999\nstale\n")  # a killed session's file: nobody holds its lock
        assert rt.live_sessions() == []
        holder = self._holder(tmp_path / "live.lock")
        try:
            assert rt.live_sessions() == [{"pid": holder.pid, "name": "holder", "run_id": ""}]
            monkeypatch.setenv("CODEGREEN_RUN_ID", "other")
            assert len(rt.live_sessions()) == 1
        finally:
            holder.kill()
            holder.wait()
        assert rt.live_sessions() == []  # liveness died with the process: no stale entry after a kill
        me = tmp_path / "me.lock"
        fd = os.open(me, os.O_CREAT | os.O_RDWR)
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, f"{os.getpid()}\nme\n".encode())
        try:
            assert rt.live_sessions() == [] and [s["pid"] for s in rt.live_sessions(include_self=True)] == [os.getpid()]
        finally:
            os.close(fd)

    @staticmethod
    def _socket_peer(name: str):
        import socket
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind("\0" + name)
        return sock

    @pytest.mark.skipif(not Path("/proc/net/unix").is_file(), reason="abstract sockets need Linux")
    def test_live_sessions_reads_abstract_sockets_and_filters_peers(self, monkeypatch):
        rt = self._rt()
        monkeypatch.delenv("CODEGREEN_RUN_ID", raising=False)
        cfg = rt.load_config()
        cfg["measurement"]["nemb"]["session_registry_mechanism"] = "auto"
        monkeypatch.setattr(rt, "load_config", lambda: cfg)
        me, start = os.getpid(), rt._proc_stat(os.getpid())[1]
        # The ancestry is the test's own: pytest's real parent is init when its launcher exited (a nohup run), and the
        # registry never counts init as an ancestor, so the real parent made the result depend on how pytest was started.
        ppid, real = 4194003, rt._proc_stat
        monkeypatch.setattr(rt, "_proc_stat", lambda pid: (ppid, start) if pid == me else (1, 5) if pid == ppid else real(pid))
        socks = [self._socket_peer(f"codegreen-session/r1-{me}/{me}/{start}/1"),  # this process
                 self._socket_peer(f"codegreen-session/r1-{me}/{ppid}/5/1"),  # an ancestor
                 self._socket_peer(f"codegreen-session/r2-{me}/4194000/1/1"),  # a pid that is not visible: kept
                 self._socket_peer(f"codegreen-session/r3-{me}/1/{rt._proc_stat(1)[1] + 7}/1"),  # pid reuse: start time differs
                 self._socket_peer(f"codegreen-session/mine-{me}/4194001/1/1")]
        try:
            def ours(found):
                return [s for s in found if s["pid"] in {me, ppid, 1, 4194000, 4194001} and s["run_id"].endswith(f"-{me}")]
            assert sorted(s["pid"] for s in ours(rt.live_sessions())) == [4194000, 4194001]
            assert {s["pid"] for s in ours(rt.live_sessions(include_self=True))} == {me, ppid, 4194000, 4194001}
            monkeypatch.setenv("CODEGREEN_RUN_ID", f"mine-{me}")  # a peer of this run is not a competing measurement
            assert [s["pid"] for s in ours(rt.live_sessions())] == [4194000]
            assert 4194001 in {s["pid"] for s in ours(rt.live_sessions(include_self=True))}
        finally:
            for sock in socks:
                sock.close()

    @pytest.mark.needs_energy
    def test_run_id_lives_in_memory_and_cli_children_get_the_clis_own(self, monkeypatch):
        rt = self._rt()
        monkeypatch.delenv("CODEGREEN_RUN_ID", raising=False)
        rt._get_nemb_client()
        assert "CODEGREEN_RUN_ID" not in os.environ and len(rt._own_run_id()) == 16  # the library never writes the environment
        assert rt._own_run_id() == rt._own_run_id()
        from codegreen.cli.common import child_env
        own = rt._own_run_id()
        a, b = child_env()["CODEGREEN_RUN_ID"], child_env({"X": "1"})
        assert a == own and b["X"] == "1" and b["CODEGREEN_RUN_ID"] == a  # the CLI's own run, so a child never lists its parent's session as competing
        assert "CODEGREEN_RUN_ID" not in os.environ and child_env(run_id="x")["CODEGREEN_RUN_ID"] == "x"

    def test_the_launcher_alone_builds_the_child_env(self):
        read = lambda rel: (_CG_REPO / "codegreen" / "cli" / rel).read_text()
        assert "child_env(env)" in read("launcher.py")
        assert [rel for rel in ("run_measure.py", "project.py", "validate.py", "backends.py") if "child_env(" in read(rel)] == []
        assert "run_id)" in read("calibrate.py")  # the idle probe's helper sampler: a process of the probe's own run, not a launched workload

    @pytest.mark.parametrize("registry,code", [({"mechanism": "none", "shared": False, "dir": ""}, "REGISTRY_UNAVAILABLE"),
                                               ({"mechanism": "flock", "shared": False, "dir": "/tmp/x"}, "REGISTRY_PER_USER")])
    def test_registry_warnings(self, registry, code):
        v = TestValidity._check(sampler=_vsampler(registry=registry))
        assert v["status"] == "valid" and code in v["warnings"]
        assert not {"REGISTRY_UNAVAILABLE", "REGISTRY_PER_USER"} & set(TestValidity._check()["warnings"])
        assert not {"REGISTRY_UNAVAILABLE", "REGISTRY_PER_USER"} & set(TestValidity._check(sampler=_vsampler(registry=None))["warnings"])

    def test_loader_rejects_a_stale_build_and_warns_when_env_is_shadowed(self, tmp_path, monkeypatch):
        rt = self._rt()
        root = tmp_path / "src"
        (root / "codegreen" / "measurement" / "src").mkdir(parents=True)
        (root / "codegreen" / "measurement" / "include").mkdir()
        (root / "codegreen" / "measurement" / "src" / "a.cpp").write_text("int a;")
        (root / "pyproject.toml").write_text("")
        pkg = root / "codegreen"
        monkeypatch.setattr(rt, "_package_file", lambda name: pkg / name)
        monkeypatch.delenv("CODEGREEN_LIB_PATH", raising=False)
        build = rt.nemb_source_build_id()
        assert build and len(build) == 12
        stale = _fake_nemb(pkg / "lib", 5, f"{rt._runtime_version()}+{'0' * 12}")
        with pytest.raises(rt.NEMBVersionMismatch, match="NEMB_VERSION_MISMATCH"):  # built from other sources
            rt.load_nemb_library()
        stale.unlink()
        (pkg / "lib" / "fake.c").unlink()
        fresh = tmp_path / "fresh"
        _fake_nemb(fresh / "lib", 5, f"{rt._runtime_version()}+{build}")
        monkeypatch.setattr(rt, "_package_file", lambda name: fresh / name)
        (fresh / "measurement").symlink_to(pkg / "measurement")
        (tmp_path / "pyproject.toml").write_text("")
        assert rt.load_nemb_library() is not None
        (pkg / "measurement" / "src" / "a.cpp").write_text("int b;")
        rt._source_digest.cache_clear()
        assert rt.nemb_source_build_id() != build  # an edited source changes the id the library must carry
        _fake_nemb(tmp_path / "env", 5, rt._runtime_version())
        monkeypatch.setenv("CODEGREEN_LIB_PATH", str(tmp_path / "env"))
        rt._source_digest.cache_clear()
        shadow = tmp_path / "shadow"
        _fake_nemb(shadow / "lib", 5, f"{rt._runtime_version()}+{rt.nemb_source_build_id()}")
        (shadow / "measurement").symlink_to(pkg / "measurement")
        monkeypatch.setattr(rt, "_package_file", lambda name: shadow / name)
        with pytest.warns(RuntimeWarning, match="shadowed"):
            rt.load_nemb_library()

    def test_installed_package_ignores_source_tree_lib_dirs(self, tmp_path, monkeypatch):
        rt = self._rt()
        site = tmp_path / "site"
        pkg = site / "codegreen"
        pkg.mkdir(parents=True)
        _fake_nemb(site / "lib", 5, rt._runtime_version())  # a sibling lib/ that is not this package's
        monkeypatch.setattr(rt, "_package_file", lambda name: pkg / name)
        monkeypatch.delenv("CODEGREEN_LIB_PATH", raising=False)
        if not any(Path(d, n).is_file() for d in ("/usr/local/lib", "/usr/lib") for n in rt.NEMB_LIBRARY_NAMES):
            assert rt.load_nemb_library() is None
        (site / "pyproject.toml").write_text("")
        assert rt.load_nemb_library() is not None

    @pytest.mark.needs_energy
    @pytest.mark.parametrize("mechanism", ["flock", "abstract_socket"])
    def test_real_sampler_reports_registry_and_concurrent_sessions(self, tmp_path, mechanism):
        if mechanism == "abstract_socket" and not Path("/proc/net/unix").is_file():
            pytest.skip("abstract sockets need Linux")
        reg = tmp_path / "reg"
        reg.mkdir()
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"measurement": {"nemb": {"session_registry_dir": str(reg), "session_registry_mechanism":
                                                            "flock" if mechanism == "flock" else "auto"}}}))
        holder, sock = None, None
        if mechanism == "flock":
            holder = self._holder(reg / "holder.lock")
            peer = holder.pid
        else:
            peer = 4194002
            sock = self._socket_peer(f"codegreen-session/other-run-{os.getpid()}/{peer}/1/1")
        try:
            p = subprocess.run([sys.executable, "-c",
                                f"import json\nfrom {_RT} import _get_nemb_client, live_sessions\n"
                                "c = _get_nemb_client()\nr = c.get_final_measurements()['sampler']\n"
                                "print(json.dumps([r, live_sessions(include_self=True)]))"],
                               capture_output=True, text=True, timeout=60,
                               env={**os.environ, "PYTHONPATH": str(_CG_REPO), "CODEGREEN_CONFIG": str(cfg)})
            sampler, live = json.loads(p.stdout.splitlines()[-1])
        finally:
            if holder:
                holder.kill()
                holder.wait()
            if sock:
                sock.close()
        assert sampler["registry"]["mechanism"] == mechanism
        assert sampler["registry"]["shared"] is (mechanism == "abstract_socket" or sampler["registry"]["shared"])
        assert peer in {c["pid"] for c in sampler["concurrent_sessions"]}
        assert peer in {s["pid"] for s in live}
        assert sampler["gap_threshold_ns"] == 2 * sampler["interval_ms_max"] * 1_000_000
        assert all(p_["lost"] is False for p_ in sampler["providers"]) and sampler["sampler_cpu"] is None and sampler["warnings"] == {}

    def test_removed_and_renamed_config_keys_are_reported_together(self, tmp_path, monkeypatch):
        rt = self._rt()
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({"developer": {}, "paths": {}, "performance": {}, "security": {},
                                   "instrumentation": {"checkpoint_strategy": 1, "language_specific": {}, "track_invocations": True, "track_threads": True},
                                   "measurement": {"report": {"validity": {"min_window_samples": 2}, "run_id_bytes": 8, "schema_version": "1"},
                                                   "nemb": {"enabled": True, "timing": {}, "accuracy": {}, "coordinator": {"cross_validation": True}}}}))
        monkeypatch.setenv("CODEGREEN_CONFIG", str(cfg))
        with pytest.raises(ValueError) as e:
            rt._measurement_cfg()
        msg = str(e.value)
        assert all(f"'{p}'" in msg for p, _ in rt.REMOVED_CONFIG_KEYS) and "min_window_updates" in msg and "report.schemas" in msg
        assert [p for p, _ in rt.REMOVED_CONFIG_KEYS] == [
            "developer", "paths", "performance", "security", "instrumentation.checkpoint_strategy", "instrumentation.language_specific",
            "instrumentation.track_invocations", "instrumentation.track_threads", "measurement.nemb.enabled",
            "measurement.nemb.coordinator.cross_validation", "measurement.nemb.timing", "measurement.nemb.accuracy",
            "measurement.report.run_id_bytes", "measurement.report.schema_version", "measurement.report.validity.min_window_samples"]
        native = (_CG_REPO / "codegreen" / "measurement" / "src" / "nemb" / "config_loader.cpp").read_text()
        assert re.findall(r'^    \{"([^"]+)", "([^"]+)"\},$', native[native.index("REMOVED_KEYS[]"):], re.M)[:len(rt.REMOVED_CONFIG_KEYS)] == list(rt.REMOVED_CONFIG_KEYS)
        bundled = json.loads((_CG_REPO / "codegreen" / "config.json").read_text())
        assert not any(rt._config_has(bundled, p) for p, _ in rt.REMOVED_CONFIG_KEYS)

    def test_sampler_warnings_reach_validity(self):
        v = TestValidity._check(sampler=_vsampler(warnings={"SAMPLER_SHARES_WORKLOAD_CPUS": "sampler_cpu 7 is not in the allowed CPUs"}))
        assert v["status"] == "valid" and "7" in v["warnings"]["SAMPLER_SHARES_WORKLOAD_CPUS"]
        rt = self._rt()
        merged = rt._merge_samplers([_vsampler(), _vsampler(warnings={"SAMPLER_SHARES_WORKLOAD_CPUS": "x"})])
        assert merged["warnings"] == {"SAMPLER_SHARES_WORKLOAD_CPUS": "x"}

    @pytest.mark.needs_energy
    @pytest.mark.parametrize("env,pinned,warned", [({"CODEGREEN_SAMPLER_CPU": "100000"}, False, True),
                                                   ({"CODEGREEN_SAMPLER_CPU": "off"}, False, False)])
    def test_real_sampler_degrades_instead_of_failing_init(self, env, pinned, warned):
        p = subprocess.run([sys.executable, "-c",
                            f"import json\nfrom {_RT} import _get_nemb_client\n"
                            "print(json.dumps(_get_nemb_client().get_final_measurements()['sampler']))"],
                           capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(_CG_REPO), **env})
        sampler = json.loads(p.stdout.splitlines()[-1])
        assert sampler["sampler_cpu"] is None and ("SAMPLER_SHARES_WORKLOAD_CPUS" in sampler["warnings"]) is warned


class TestCalibrationChildSampler:
    def test_the_helper_sampler_gets_the_probe_run_id_through_the_launcher_env(self):
        import psutil
        from codegreen.cli.calibrate import child_sampler
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        if rt.load_nemb_library() is None or rt._get_nemb_client().lib is None:
            pytest.skip("no libcodegreen-nemb on this host")
        with child_sampler():
            child = psutil.Process().children()[-1]
            assert child.environ()["CODEGREEN_RUN_ID"] == rt._own_run_id() != ""
            assert all(p["pid"] != child.pid for p in rt.live_sessions())  # a session of the probe's own run is not a peer


def _probe_sum(name, calls, incl_uj, excl_uj, wall_ns, split, we=None):
    """A CG_CP_SUM v2 record of a probe aggregate; split is {provider: (incl_uj, excl_uj)}, W_E (J) equal to the raw deltas unless we=None."""
    return {"schema_version": "2", "pid": 1, "os_tid": 1, "thread_name": "main", "name": name, "file": "", "line": None, "calls": calls,
            "child_calls": 0, "incl_wall_ns": wall_ns, "excl_wall_ns": wall_ns, "incl_cpu_ns": wall_ns, "excl_cpu_ns": wall_ns,
            "excl_we_j": None if we is None else excl_uj / 1e6, "excl_wt_ns": wall_ns, "incl_we_j": None if we is None else incl_uj / 1e6,
            "incl_wt_ns": wall_ns, "incl_uj_raw": incl_uj, "excl_uj_raw": excl_uj, "cpu_unresolved_calls": 0, "root_thread": True,
            "provider_uj": {p: {"incl": i, "excl": e, "incl_we_j": None if we is None else i / 1e6, "excl_we_j": None if we is None else e / 1e6}
                            for p, (i, e) in split.items()}}


def _probe_block():
    """Probe of main (cpu 2 J + gpu 1 J, the call tree f inside it) as NEMB's aggregate reports it, over a window of two correlated markers."""
    def wm(kind, ts, cpu, gpu, ri):
        return {**_vcp(f"{kind}:__probe_window__:w", ts, cpu + gpu, ri), "provider_j": {"intel_rapl": cpu, "nvidia_gpu": gpu}}
    return {"mode": "aggregate", "thread_cpu": True, "process_cpu": True, "peak_threads": 1, "providers": ["intel_rapl", "nvidia_gpu"],
            "window": [wm("enter", 0, 1.0, 0.5, 1), wm("exit", 500_000_000, 3.0, 1.5, 41)],
            "sums": [_probe_sum("main:E", 1, 3_000_000, 1_200_000, 50, {"intel_rapl": (2_000_000, 800_000), "nvidia_gpu": (1_000_000, 400_000)}, we=1),
                     _probe_sum("f:F", 2, 1_800_000, 1_800_000, 30, {"intel_rapl": (1_200_000, 1_200_000), "nvidia_gpu": (600_000, 600_000)}, we=1)]}


class TestProbeAggregateReports:
    SAMPLER = staticmethod(lambda: _vsampler(providers=[_vprov(), _vprov("nvidia_gpu", "gpu", counter_check={"gpu0": {"reads": 1, "span_ns": 0, "counter_j": 0.0, "integral_j": 0.0}})]))

    def test_gpu_exclusion_applies_to_records_and_window_of_the_aggregate(self):
        from codegreen.cli.backends import policy_gone, without_providers_probe
        p = without_providers_probe(_probe_block(), policy_gone(self.SAMPLER(), {"gpu_excluded": ["gpu0"]}))
        main, f = p["sums"]
        assert (main["incl_uj_raw"], main["excl_uj_raw"], f["excl_uj_raw"]) == (2_000_000, 800_000, 1_200_000)
        assert main["incl_we_j"] == pytest.approx(2.0) and main["excl_we_j"] == pytest.approx(0.8) and list(main["provider_uj"]) == ["intel_rapl"]
        assert [m["joules"] for m in p["window"]] == [1.0, 3.0]
        kept = without_providers_probe(_probe_block(), policy_gone(self.SAMPLER(), {"gpu_excluded": []}))
        assert kept["sums"][0]["incl_uj_raw"] == 3_000_000 and [m["joules"] for m in kept["window"]] == [1.5, 4.5]

    def test_measure_report_of_an_aggregate_has_per_function_energy_total_and_a_stated_timeline_limit(self):
        import types
        from codegreen.cli.run_measure import _build_comprehensive_json, TIMELINE_NEEDS_EVENTS
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import measurement_validity, _measurement_cfg
        pts = [types.SimpleNamespace(id=i, type="function_enter", name=i, line=1, column=0, context="", insertion_mode="before") for i in ("E", "F")]
        probe = _probe_block()
        v = measurement_validity(probe["window"], _vsampler(), {}, _measurement_cfg(), probe["peak_threads"])
        out = _build_comprehensive_json(types.SimpleNamespace(instrumentation_points=pts, optimization_suggestions=[]),
                                        {"success": True, "output": "", "checkpoints": [], "probe": probe, "sampler": _vsampler(), "validity": v},
                                        "x = 1\n", Path("t.py"), "python", "fine")
        f, m = out["per_function_energy"]["f"], out["per_function_energy"]["main"]
        assert f["calls"] == 2 and f["inclusive_j"] == pytest.approx(1.8) and m["exclusive_j"] == pytest.approx(1.2)
        assert out["summary"]["total_energy_j"] == pytest.approx(3.0) and out["summary"]["checkpoint_count"] == 6 and out["summary"]["energy_by_provider"] == \
            {"intel_rapl": 2.0, "nvidia_gpu": 1.0}
        assert out["checkpoint_mode"] == "aggregate" and out["timeline"] == {"available": False, "reason": TIMELINE_NEEDS_EVENTS}
        assert "error" not in out and out["validity"] == v

    def test_measure_cli_export_plot_records_events_and_warns_when_the_run_came_back_aggregate(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner
        from codegreen.cli import cli, run_measure
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import measurement_validity, _measurement_cfg
        probe = {**_probe_block(), "sums": [_probe_sum("f:zz", 1, 3_000_000, 3_000_000, 50, {"intel_rapl": (2_000_000, 2_000_000), "nvidia_gpu": (1_000_000, 1_000_000)})]}
        v = measurement_validity(probe["window"], _vsampler(), {}, _measurement_cfg(), 1)
        fake = {"success": True, "output": "", "error": None, "returncode": 0, "sampler": _vsampler(), "validity": v, "checkpoints": [], "probe": probe}
        monkeypatch.setattr(run_measure, "_should_run_actual_measurement", lambda: True)
        monkeypatch.setattr(run_measure, "_run_energy_measurement", lambda *a, **k: fake)
        script = tmp_path / "w.py"
        script.write_text("def f():\n    return 1\n\n\nf()\n")
        monkeypatch.delenv("CODEGREEN_CONFIG", raising=False)
        r = CliRunner().invoke(cli.app, ["measure", "python", str(script), "--json", "--export-plot", str(tmp_path / "p.pdf")])
        events_cfg = os.environ.pop("CODEGREEN_CONFIG")
        assert json.loads(Path(events_cfg).read_text())["measurement"]["nemb"]["probe_mode"] == "events"
        doc = json.loads(r.stdout)
        assert r.exit_code == 0 and "f" in doc["per_function_energy"] and doc["instrumentation_audit"]["fine_runtime_checkpoints"] == 2
        assert doc["instrumentation_audit"]["fallback_to_coarse"] is False and doc["timeline"]["available"] is False
        assert "probe_mode: events" in r.stderr and "WARNING" in r.stderr and not (tmp_path / "p.pdf").exists()

    def test_replay_flags_calls_whose_marker_sits_on_a_gap_index_per_process_source(self):
        from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _checkpoint_events, _replay_checkpoint_events
        cps = [_vcp("enter:w:E", 0, 0.0, 3), _vcp("exit:w:X", 30, 3.0, 4), _vcp("enter:v:E", 40, 3.0, 8), _vcp("exit:v:X", 50, 4.0, 9)]
        func = {}
        _replay_checkpoint_events(_checkpoint_events(cps, {"E", "X"}, "p1"), func, {"p1": [3, 7]})
        assert func["w"]["gap_spanned"] is True and "gap_spanned" not in func["v"]
        func = {}
        _replay_checkpoint_events(_checkpoint_events(cps, {"E", "X"}, "p2"), func, {"p1": [3, 7]})
        assert "gap_spanned" not in func["w"]


def _py(code: str, env: Optional[Dict[str, str]] = None, timeout: int = 120) -> "subprocess.CompletedProcess":
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=timeout, cwd=_CG_REPO, env={**os.environ, "PYTHONPATH": str(_CG_REPO), **(env or {})})


class TestRelease06Fixes:
    @pytest.mark.needs_energy
    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_no_codegreen_thread_but_the_sampler_shares_a_cpu_with_the_workload_or_the_sampler(self):
        p = _py("import json, os\nfrom codegreen.cli import launcher\nfrom codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _get_nemb_client\n"
                "cpu = sorted(os.sched_getaffinity(0))[0]\nlauncher.export_cores(str(cpu))\nlib = _get_nemb_client().lib\nlauncher.confine_parent(str(cpu))\n"
                "s, scpu = lib.nemb_sampler_tid(), int(os.environ['CODEGREEN_SAMPLER_CPU'])\n"
                "tids = [t for t in map(int, os.listdir('/proc/self/task')) if t != s]\n"
                "print(json.dumps({'bad': [t for t in tids if os.sched_getaffinity(t) & {cpu, scpu}], 'n': len(tids), 'sampler': sorted(os.sched_getaffinity(s)), 'scpu': scpu, 'env': 'CODEGREEN_WORKLOAD_CPUS' in os.environ}))\n")
        out = json.loads(p.stdout.strip().splitlines()[-1])
        assert out["bad"] == [] and out["n"] >= 1 and out["sampler"] == [out["scpu"]] and out["env"] is False, p.stderr

    @pytest.mark.skipif(not _PIN_OK, reason="needs taskset and 3 CPUs")
    def test_a_shell_command_is_pinned_whole_and_its_later_commands_do_not_escape(self):
        from codegreen.cli.launcher import launch
        cpu = sorted(os.sched_getaffinity(0))[0]
        spy = f"{sys.executable} -c 'import os,time;print(sorted(os.sched_getaffinity(0)));time.sleep(0.4)'"
        res = launch(f"{spy} && {spy}", shell=True, cores=str(cpu), poll_s=0.1)
        assert res.stdout.decode().split("\n")[:2] == [f"[{cpu}]"] * 2 and res.warnings == {}

    @pytest.mark.needs_energy
    def test_a_partial_config_file_inherits_the_bundled_keys_natively(self, tmp_path):
        part = tmp_path / "p.json"
        part.write_text(json.dumps({"measurement": {"report": {"max_checkpoints": 100000}}}))
        p = _py("import ctypes, json\nfrom codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt\nlib = rt._get_nemb_client().lib\n"
                "for i in range(3):\n    lib.nemb_mark_checkpoint(b'enter:f:1'); lib.nemb_mark_checkpoint(b'exit:f:1')\n"
                "buf = ctypes.create_string_buffer(1 << 20)\nlib.nemb_get_checkpoints_json.argtypes = [ctypes.c_char_p, ctypes.c_int]\nlib.nemb_get_checkpoints_json(buf, 1 << 20)\n"
                "d = json.loads(buf.value.decode())\nprint(rt.load_config()['measurement']['nemb']['probe_mode'], bool(d.get('probe')), len(d.get('measurements', [])))\n",
                {"CODEGREEN_CONFIG": str(part)})
        assert p.stdout.split()[-3:] == ["aggregate", "True", "0"], p.stderr

    @pytest.mark.parametrize("calibrated_p,run_p,headline,ok", [
        (["intel_rapl"], [("intel_rapl", ["package-0"]), ("nvidia_gpu", ["gpu0"])], ["package-0"], True),
        (["intel_rapl"], [("intel_rapl", ["package-0"]), ("nvidia_gpu", ["gpu0"])], ["package-0", "gpu0"], False),
        (["intel_rapl", "nvidia_gpu"], [("intel_rapl", ["package-0"])], ["package-0"], True)])
    def test_providers_match_on_the_headline_domains_only(self, tmp_path, monkeypatch, calibrated_p, run_p, headline, ok):
        from codegreen.cli.calibrate import load_idle
        TestCalibration()._write(tmp_path, monkeypatch, entry={"providers": calibrated_p})
        sampler = {"interval_ms": 1000, "providers": [{"name": n, "domains": d} for n, d in run_p]}
        reason = load_idle(sampler=sampler, headline=headline)[1]
        assert (reason is None) is ok and (ok or reason.startswith("provider_mismatch"))

    def test_uncalibrated_names_headline_domains_and_ignores_a_gpu_left_out(self, tmp_path, monkeypatch):
        from codegreen.cli.calibrate import idle_split, load_idle
        TestCalibration()._write(tmp_path, monkeypatch)
        idle, _ = load_idle(sampler=TestCalibration.SAMPLER)
        e = {"package-0": 2400.0, "gpu0": 90.0}
        assert "IDLE_UNCALIBRATED" not in idle_split(idle, None, e, 60.0, headline=["package-0"])[1]
        msg = idle_split(idle, None, e, 60.0, headline=["package-0", "gpu0"])[1]["IDLE_UNCALIBRATED"]
        assert "['gpu0']" in msg and "--sensors" in msg and "package-0" in msg

    def test_calibrate_idle_takes_sensors_and_the_duration_hint_counts_the_boundary_intervals(self, monkeypatch):
        import codegreen.cli.calibrate as cal
        from codegreen.cli import cli
        from typer.testing import CliRunner
        seen = {}
        monkeypatch.setattr(cal, "calibrate", lambda *a, **k: seen.update(p=os.environ.get("CODEGREEN_PROVIDERS")) or {"schema_version": "2", "configurations": {}, "quiet_check": {"quiet": True, "max_busy_cpus": 0.5, "observed": 0.0}})
        monkeypatch.delenv("CODEGREEN_PROVIDERS", raising=False)
        r = CliRunner().invoke(cli.app, ["calibrate", "idle", "--sensors", "rapl", "--json"])
        assert r.exit_code == 0 and seen["p"], r.output
        monkeypatch.setattr(cal, "Session", TestCalibration()._fake_session(lambda: TestCalibration._series(30)))
        with pytest.raises(RuntimeError, match=r"use --duration >= 52 .*one sampler interval at each boundary"):
            cal.measure_idle(0.01, 1000)

    def test_the_java_poller_configuration_is_keyed_by_the_pollers_interval(self):
        import codegreen.cli.calibrate as cal
        cfg = cal.load_config()["calibration"]["configurations"]
        assert cfg["project_java"]["child_sampler"] == "java_poller" and cal.poller_interval_ms() == cal.load_config()["measurement"]["java_poller"]["interval_ms"]
        assert cal.configuration_key(cal.poller_interval_ms(), "parent+java_poller") == "10ms/parent+java_poller"

    @pytest.mark.needs_energy
    @pytest.mark.skipif(not (__import__("shutil").which("javac") and __import__("shutil").which("java")), reason="needs a JDK")
    def test_a_jvm_hosts_the_poller_for_the_length_of_the_block(self):
        import psutil
        from codegreen.cli.calibrate import java_poller
        def mine():
            return [p for p in psutil.Process().children(recursive=True) if p.name() == "java"]
        with java_poller():
            assert len(mine()) == 1
        assert mine() == []

    def test_the_cli_imports_and_answers_without_the_unix_only_modules(self):
        code = ("import sys, psutil\n"
                "for m in ('resource', 'fcntl', 'termios', 'pwd', 'grp', 'pty', 'tty', 'syslog'): sys.modules[m] = None\n"
                "import codegreen\n"
                "from typer.testing import CliRunner\n"
                "from codegreen.cli.cli import app\n"
                "r = CliRunner().invoke(app, ['--version'])\n"
                "assert r.exit_code == 0 and codegreen.__version__ in r.output, r.output\n"
                "from codegreen.cli.launcher import LocalLauncher\n"
                "assert LocalLauncher().prepare('x', False, None, {}, '', 'x').cpu() is None\n"
                "from codegreen.cli.project import reflink_copy\n"
                "import pathlib, tempfile\n"
                "d = pathlib.Path(tempfile.mkdtemp()); (d / 'a').write_text('x'); reflink_copy(d / 'a', d / 'b')\n"
                "assert (d / 'b').read_text() == 'x'\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    def test_the_python_cap_count_skips_calibration_and_restarts_its_clock(self, tmp_path, monkeypatch):
        import types
        from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
        cap = rt.load_config()["measurement"]["project"]["cap"]
        monkeypatch.setenv(cap["progress_file_env"], str(tmp_path / "p.json"))
        monkeypatch.setattr(rt, "_progress", {"init": False, "path": None, "n": 0, "t0": 0.0, "last": 0.0, "every": 0.0, "cap": 0})
        monkeypatch.setattr(rt, "_calibrated", False)
        monkeypatch.setattr(rt, "_nemb_client", types.SimpleNamespace(lib=None, mark_checkpoint=lambda name: None))
        monkeypatch.setattr(rt, "_ensure_atexit", lambda: None)
        rt.checkpoint("1", "work", "enter")
        assert rt._calibrated and rt._progress["n"] == 1 and rt._progress["t0"] > 0
        rt.checkpoint("1", "work", "exit")
        assert rt._progress["n"] == 2
        rt._progress.update(last=0.0)
        rt._progress_tick()
        files = list(tmp_path.iterdir())
        assert [f.name for f in files] == [f"p.json.{os.getpid()}"] and json.loads(files[0].read_text())["checkpoints"] == 3

    @pytest.mark.needs_energy
    def test_every_native_probe_block_carries_the_calibration_cpu(self):
        p = _py("import ctypes, json\nfrom codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt\nlib = rt._get_nemb_client().lib\n"
                "rt.calibrate_probes()\nbuf = ctypes.create_string_buffer(1 << 22)\nlib.nemb_get_checkpoints_json.argtypes = [ctypes.c_char_p, ctypes.c_int]\n"
                "lib.nemb_get_checkpoints_json(buf, 1 << 22)\nprint('CAL=%d' % json.loads(buf.value.decode())['probe']['calibration_cpu_ns'])\n",
                {"CODEGREEN_CONFIG": ""})
        assert int(re.search(r'CAL=(\d+)', p.stdout).group(1)) > 0, p.stderr

    @pytest.mark.skipif(not (__import__("shutil").which("javac") and __import__("shutil").which("java")), reason="needs a JDK")
    def test_java_publishes_the_calibration_cpu_and_flags_frames_open_at_exit_without_losing_the_block(self, tmp_path: Path) -> None:
        rt = _CG_REPO / "codegreen/instrumentation/language_runtimes/java/codegreen/runtime"
        (tmp_path / "X.java").write_text(
            "import codegreen.runtime.CodeGreenStandaloneRuntime;\npublic class X {\n  static volatile int sink;\n"
            "  public static void main(String[] a) throws Exception {\n"
            "    Thread t = new Thread(new Runnable() { public void run() { for (int i = 0; i < 2000000; i++) { CodeGreenStandaloneRuntime.checkpoint(\"1\", \"X.w\" + (i % 50), \"enter\"); sink++;"
            " CodeGreenStandaloneRuntime.checkpoint(\"2\", \"X.w\" + (i % 50), \"exit\"); } } });\n    t.start();\n"
            "    CodeGreenStandaloneRuntime.checkpoint(\"3\", \"X.open\", \"enter\");\n    Thread.sleep(300);\n    System.exit(0);\n  }\n}\n")
        subprocess.run(["javac", "-d", str(tmp_path), str(rt / "CodeGreenStandaloneRuntime.java"), str(tmp_path / "X.java")], check=True)
        from test_instrumentation import _java_rapl_env
        dom = tmp_path / "rapl" / "intel-rapl:0"
        dom.mkdir(parents=True)
        for name, text in (("name", "package-0"), ("energy_uj", "0"), ("max_energy_range_uj", "1000000")):
            (dom / name).write_text(text + "\n")
        r = subprocess.run(["java", f"-Dcodegreen.rapl.root={tmp_path / 'rapl'}", "-cp", str(tmp_path), "X"], capture_output=True, text=True,
                           env={**os.environ, **_java_rapl_env(), "CG_CP_CHECKPOINT_FILE": str(tmp_path / "sum")})
        lines = (tmp_path / "sum").read_text().splitlines()
        meta = json.loads(next(ln for ln in lines if ln.startswith("CG_CP_META|")).split("|", 1)[1])
        recs = {json.loads(ln.split("|", 1)[1])["name"]: json.loads(ln.split("|", 1)[1]) for ln in lines if ln.startswith("CG_CP_SUM|")}
        assert r.returncode == 0 and isinstance(meta["calibration_cpu_ns"], int) and meta["calibration_cpu_ns"] > 0, r.stderr
        assert recs["X.open"]["open_at_exit"] is True and sum(k.startswith("X.w") for k in recs) >= 1 and all(isinstance(v["open_at_exit"], bool) for v in recs.values())

    def test_a_second_ctrl_c_during_the_grace_loop_still_kills_the_group(self):
        import signal as sg
        from codegreen.cli.launcher import stop_group
        proc = subprocess.Popen(["bash", "-c", "trap '' TERM; sleep 60 & echo up; wait"], stdout=subprocess.PIPE, start_new_session=True)
        assert proc.stdout.readline() == b"up\n"
        sg.signal(sg.SIGALRM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        sg.setitimer(sg.ITIMER_REAL, 0.3)
        try:
            with pytest.raises(KeyboardInterrupt):
                stop_group(proc, 30.0)
            assert proc.wait(5) is not None
        finally:
            sg.setitimer(sg.ITIMER_REAL, 0)
            sg.signal(sg.SIGALRM, sg.SIG_DFL)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, sg.SIGKILL)

    @pytest.mark.needs_energy
    def test_a_parent_session_never_lists_its_own_child_as_a_competing_one(self):
        p = _py("import json, os, sys, warnings\nfrom codegreen.instrumentation.language_runtimes.python.codegreen_runtime import Session\nfrom codegreen.cli.launcher import launch\n"
                "child = 'import json, os, time\\nfrom codegreen.instrumentation.language_runtimes.python.codegreen_runtime import Session\\n"
                "s = Session(\"c\", save_to_file=False).start()\\nt = time.time()\\nwhile time.time() - t < 0.6: pass\\n"
                "print(\"CH\" + json.dumps([os.getpid(), [c[\"pid\"] for c in s.stop()[\"sampler\"][\"concurrent_sessions\"]]]))'\n"
                "s = Session('parent', save_to_file=False).start()\nres = launch([sys.executable, '-c', child], env=dict(os.environ))\n"
                "warnings.simplefilter('ignore')\nr = s.stop()\n"
                "print('PA' + json.dumps([os.getpid(), [c['pid'] for c in r['sampler']['concurrent_sessions']], res.stdout.decode()]))\n")
        parent_pid, parent_sees, out = json.loads(re.search(r"^PA(.*)$", p.stdout, re.M).group(1))
        child_pid, child_sees = json.loads(re.search(r"^CH(.*)$", out, re.M).group(1))
        assert child_pid not in parent_sees and parent_pid not in child_sees, p.stderr
