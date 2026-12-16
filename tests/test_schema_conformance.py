"""Every report kind of config report.schemas, produced by its real emitter code path on fake backends (no hardware),
validates against its JSON Schema in codegreen/schemas, and the schemas reject the violations they exist to catch."""
import copy
import json
import time

import jsonschema
import pytest
from typer.testing import CliRunner

from codegreen import Session, schemas
from codegreen.analysis import attribution as at, gpu_attribution
from codegreen.cli import backends, calibrate as cal, run_measure, validate as V
from codegreen.cli.backends import _NEMBBackend
from codegreen.cli.cli import app
from codegreen.instrumentation.language_runtimes.python import codegreen_runtime as rt
from test_attribution import CP_LINE, CP_META, KW, RUN5, S, SERIES, smp, wall

SAMPLE_PY = "def spin(n):\n    return sum(range(n))\n\n\ndef main():\n    spin(10)\n\n\nif __name__ == '__main__':\n    main()\n"


def conforms(kind: str, doc) -> None:
    jsonschema.Draft202012Validator(schemas.load(kind)).validate(json.loads(json.dumps(doc)))


class FakeLib:
    """NEMB library double: every session reads 3 J over 0.5 s, the time series has one sample at the moment of the call."""
    def nemb_abi_version(self):
        return 5

    sessions = 0

    def nemb_start_session(self, name):
        self.sessions += 1
        return self.sessions

    def nemb_stop_session_v2(self, sid, e, p, d, buf, n):
        e._obj.value, p._obj.value, d._obj.value = 3.0, 6.0, 0.5
        buf.value = json.dumps({"package-0": 3.0}).encode()
        return len(buf.value)

    def nemb_get_provider_energy_json(self, buf, n):
        buf.value = json.dumps({"intel_rapl": {"energy_j": 3.0, "domains": ["package-0"]}}).encode()
        return len(buf.value)

    def nemb_get_time_series_json(self, buf, n, since):
        buf.value = json.dumps([{"t_ns": time.monotonic_ns() - 100_000, "energy_j": 1.0, "power_w": 5.0, "domain_j": {"package-0": 1.0}, "domain_w": {"package-0": 5.0}}]).encode()
        return len(buf.value)

    def nemb_set_buffer_size(self, n):
        return 0

    def nemb_set_measurement_interval_ms(self, n):
        return 0


class FakeClient:
    abi, lib, _has_timeseries = 5, FakeLib(), True

    def get_final_measurements(self):
        return {"measurements": [], "sampler": None}

    def read_energy(self):
        return 1.0, 5.0

    def mark_checkpoint(self, name):
        pass


class FakeBackend(backends._EnergyBackend):
    """Energy backend double: `run` reads 2.5 J per run."""
    name, priority = "fake", 500

    def is_available(self):
        return True

    def measure(self, command, timeout=None):
        self._check_exit(self._launch(command, timeout))
        return 2.5, 0.3

    def get_last_domain_breakdown(self):
        return {"package-0": 2.5}


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "_nemb_client", FakeClient())
    monkeypatch.setattr(_NEMBBackend, "is_available", lambda self: True)
    monkeypatch.setattr(backends, "_ENERGY_BACKENDS", [FakeBackend()])
    (tmp_path / "w.py").write_text(SAMPLE_PY)
    return tmp_path


def cli_json(*args):
    res = CliRunner().invoke(app, [*args])
    return json.loads(res.output)


def session_report():
    s = Session("conformance", save_to_file=False, record_time_series=True).start()
    with s.task("outer"):
        with s.task("inner"):
            time.sleep(0.02)
    return s.stop()


def calibration_report(monkeypatch, tmp_path):
    """The document `calibrate` writes, with the idle probe replaced by a fixed entry and the file under tmp_path."""
    domains = {"package-0": {"mean_w": 20.0, "boundary_mean_w": 20.0, "std_w": 0.5, "duration_s": 60.0, "samples": 6000, "span_s": 60.0, "var_rate_w2s": 0.1, "block_s": 5.0,
                             "n_blocks": 12, "block_means_w": [20.0] * 12, "half_diff_w": 0.0, "half_bound_w": 0.2, "boundary_diff_w": 0.0, "boundary_bound_w": 0.1}}
    entry = {"sampler_interval_ms": 10, "samplers": "parent", "providers": ["rapl"], "domains": domains,
             "summed": {"domains": ["package-0"], "var_rate_w2s": 0.1, "block_s": 5.0, "n_blocks": 12, "half_diff_w": 0.0, "half_bound_w": 0.2},
             "quiet_check": {"max_busy_cpus": 0.5, "observed": 0.1, "quiet": True}}
    cfg = cal.load_config()
    monkeypatch.setitem(cfg["calibration"], "path", str(tmp_path / "cal.json"))
    monkeypatch.setattr(cal, "load_config", lambda: cfg)
    monkeypatch.setattr(cal, "configuration_interval_ms", lambda source: {"run_path": 10, "coordinator": 20}[source])
    monkeypatch.setattr(cal, "poller_interval_ms", lambda: 1.0)
    monkeypatch.setattr(cal.shutil, "which", lambda tool: "/usr/bin/" + tool)
    monkeypatch.setattr(cal, "measure_idle", lambda duration, interval, child=False: {**entry, "samplers": f"parent+{child}" if child == "java_poller" else "parent+child" if child else "parent",
                                                                                      "sampler_interval_ms": cal.poller_interval_ms() if child == "java_poller" else interval})
    return cal.calibrate(1.0)


def test_every_report_kind_validates_against_its_schema(fakes, monkeypatch, fake_sampled):
    docs = {"session": session_report()}
    docs["timeseries"] = docs["session"]["tasks"][0]["timeseries"]
    docs["run"] = cli_json("run", "--json", "-n", "2", "-w", "0", "--", "python3", "-c", "pass")
    monkeypatch.setattr(run_measure, "_run_energy_measurement", lambda *a, **k: {"success": True, "output": "", "error": None, "checkpoints": [], "sampler": None, "validity": None, "build": {}})
    docs["measure"] = cli_json("measure", "python", str(fakes / "w.py"), "--json", "-g", "fine")
    fake_sampled([[("w.py", "spin", 1)]])
    docs["project"] = cli_json("project", "python", str(fakes), "-r", "true", "-s", "w.py", "--json")
    docs["project_function"] = docs["project"]["runs"][0]["functions"]["spin"]
    r = at.sampled_energy(SERIES, [smp(1, "f"), smp(S + 1, "g")], idle_w=1.0, **KW)
    docs["attribution"] = {**r, "functions": at.choose_basis(r, None, 10**5, {"min_updates_per_call": 10, "max_probe_fraction": 0.1, "min_cpu_util": 0.9, "min_excl_segment_updates": 1}, default_basis="sampled"),
                          **{k: docs["project"]["runs"][0]["attribution"][k] for k in ("call_graph", "library_calls")}}
    docs["static"] = at.static_energy(wall([("a",)]), [(0, 1, "main", ("a",))], RUN5, 1, S, S)
    docs["cp_sum"] = CP_LINE
    docs["cp_meta"] = CP_META
    docs["gpu_attribution"] = gpu_attribution.gpu_kernel_energy([(0, 0.0), (S, 30.0), (2 * S, 100.0)], [(0, S, ("main", "a")), (S, S // 2, ("main", "b"))], 1.0, max_outside_fraction=0.1)
    docs["calibration"] = calibration_report(monkeypatch, fakes)
    monkeypatch.setattr(V, "run_cli", lambda *a: (_ for _ in ()).throw(AssertionError("no program selected")))
    monkeypatch.setattr(V.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 9})())  # no GPU: the program is UNAVAILABLE
    docs["validate"] = cli_json("validate", "--json", "gpu")
    assert set(docs) == set(schemas.names())
    for kind, doc in docs.items():
        conforms(kind, doc)
    assert docs["run"]["meta"]["schema_version"] == docs["measure"]["meta"]["schema_version"] == docs["project"]["meta"]["schema_version"] == "2"


def test_schemas_reject_the_violations_they_exist_to_catch(monkeypatch, tmp_path):
    doc = calibration_report(monkeypatch, tmp_path)
    assert len(doc["configurations"]) == len(cal.load_config()["calibration"]["configurations"]) and json.loads((tmp_path / "cal.json").read_text()) == doc
    no_summed = copy.deepcopy(doc)
    del next(iter(no_summed["configurations"].values()))["summed"]
    bad = [("calibration", no_summed), ("calibration", {k: v for k, v in doc.items() if k != "configurations"}), ("calibration", {**doc, "schema_version": "1"}),
           ("validate", {"success": True, "meta": {"schema_version": "1"}, "summary": {}, "programs": {}, "criteria": []}),
           ("run", {"meta": {"schema_version": "1"}, "command": [], "backend": {"name": "n", "driver": "d", "domains_seen": []}})]
    for kind, d in bad:
        with pytest.raises(jsonschema.ValidationError):
            conforms(kind, d)


@pytest.mark.parametrize("kind", ["run", "measure", "project", "validate", "session", "calibration", "attribution", "static", "gpu_attribution", "project_function"])
def test_schema_version_is_pinned_to_the_config_value(kind):
    s = schemas.load(kind)
    meta = s["properties"].get("meta") or {"properties": s["properties"]}
    assert meta["properties"]["schema_version"]["const"] == ("3" if kind == "attribution" else "2") == cal.load_config()["report"]["schemas"][kind]


def test_standalone_documents_carry_and_pin_their_schema_version_and_embedded_blocks_emit_it(fakes, fake_sampled):
    r = at.sampled_energy(SERIES, [smp(1, "f")], idle_w=1.0, **KW)
    st = at.static_energy(wall([("a",)]), [(0, 1, "main", ("a",))], RUN5, 1, S, S)
    gpu = gpu_attribution.gpu_kernel_energy([(0, 0.0), (S, 30.0)], [(0, S // 2, ("main", "a"))], 1.0, max_outside_fraction=0.1)
    for kind, doc in (("attribution", r), ("static", st), ("gpu_attribution", gpu)):
        conforms(kind, {**doc, "schema_version": schemas.load(kind)["properties"]["schema_version"]["const"]})
        with pytest.raises(jsonschema.ValidationError):
            conforms(kind, {**doc, "schema_version": "1"})
    fake_sampled([[("w.py", "spin", 1)]])
    project = cli_json("project", "python", str(fakes), "-r", "true", "-s", "w.py", "--json")
    run = project["runs"][0]
    assert run["attribution"]["schema_version"] == "3" and project["schema_version"] == "2"
    conforms("project_function", {**run["functions"]["spin"], "schema_version": "2"})
    unmeasured = {**run["functions"]["spin"], "energy_j": None, "energy_pct": None, "exclusive_energy_j": None, "exclusive_pct": None, "self_ratio": None, "primary_basis": None, "verdict": "unmeasured", "calls": None}
    conforms("project_function", unmeasured)
    with pytest.raises(jsonschema.ValidationError):
        conforms("project_function", {**unmeasured, "calls": -1})
    conforms("project", {"success": False, "error": "x", "failure": {"code": "BUILD_FAILED"}})
    for bad in ({"success": False, "error": "x"}, {"success": True}):
        with pytest.raises(jsonschema.ValidationError):
            conforms("project", bad)
