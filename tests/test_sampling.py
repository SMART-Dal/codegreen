import pytest
from pathlib import Path

from codegreen.analysis import sampling
from codegreen.analysis.sampling import java_agent_command, java_agent_option, jfr_to_collapsed, parse_collapsed


def test_collapsed_shares_self_total_and_inlining(tmp_path):
    f = tmp_path / "1.collapsed"
    f.write_text("java.lang.Thread.run;org/rb/RoaringBitmap.checkedAdd_[j];org/rb/Util.lowbits_[i] 30\n"
                 "java.lang.Thread.run;org/rb/RoaringBitmap.checkedAdd_[j] 60\n"
                 "java.lang.Thread.run;org/rb/RoaringBitmap.checkedAdd_[j];org/rb/Util.lowbits_[j] 10\n")
    r = parse_collapsed([f])
    m = r["methods"]
    assert r["samples"] == 100
    assert m["org.rb.RoaringBitmap.checkedAdd"]["self_pct"] == 60.0
    assert m["org.rb.RoaringBitmap.checkedAdd"]["total_pct"] == 100.0
    assert m["org.rb.Util.lowbits"]["self_pct"] == 40.0
    assert m["org.rb.Util.lowbits"]["inlined_pct"] == 75.0


def test_empty_profile_and_missing_profiler_fail_loud(tmp_path, monkeypatch):
    (tmp_path / "e.collapsed").write_text("")
    with pytest.raises(ValueError, match="no samples"):
        parse_collapsed([tmp_path / "e.collapsed"])
    monkeypatch.delenv("CODEGREEN_ASYNC_PROFILER", raising=False)
    with pytest.raises(RuntimeError, match="CODEGREEN_ASYNC_PROFILER"):
        java_agent_option(tmp_path, 997)


def test_agent_output_path_is_absolute_and_no_files_fails_loud(tmp_path, monkeypatch):
    """A relative file= path resolved against the JVM's cwd wrote no profile
    at all (ADEPT RoaringBitmap run, 2026-09-29)."""
    lib = tmp_path / "ap" / "lib"
    lib.mkdir(parents=True)
    (lib / "libasyncProfiler.so").write_text("")
    monkeypatch.chdir(tmp_path)
    opt = java_agent_option(Path("rel") / "sampling", 997, root=str(tmp_path / "ap"))
    assert f"file={tmp_path}/rel/sampling/%p.collapsed" in opt
    with pytest.raises(ValueError, match="no collapsed profile files"):
        parse_collapsed([])


def test_jmh_forks_get_the_agent_once_other_jvms_via_tool_options(tmp_path):
    import zipfile
    jmh, app = tmp_path / "benchmarks.jar", tmp_path / "app.jar"
    for jar, main in ((jmh, "org.openjdk.jmh.Main"), (app, "com.example.Main")):
        with zipfile.ZipFile(jar, "w") as z:
            z.writestr("META-INF/MANIFEST.MF", f"Manifest-Version: 1.0\nMain-Class: {main}\n")
    argv, env = java_agent_command(["java", "-jar", str(jmh), "Bench"], "-agentpath:x", {"A": "1"})
    assert argv[-2:] == ["-jvmArgsAppend", "-agentpath:x"] and "JAVA_TOOL_OPTIONS" not in env
    argv, env = java_agent_command(["java", "-jar", str(app)], "-agentpath:x", {"JAVA_TOOL_OPTIONS": "-Xmx1g"})
    assert argv == ["java", "-jar", str(app)] and env["JAVA_TOOL_OPTIONS"] == "-Xmx1g -agentpath:x"
    argv, _ = java_agent_command(["java", "-jar", str(jmh), "Bench", "-jvmArgsAppend", "-Xms4g -Xmx4g", "-rf", "json"], "-agentpath:x", {})
    assert argv == ["java", "-jar", str(jmh), "Bench", "-jvmArgsAppend", "-Xms4g -Xmx4g -agentpath:x", "-rf", "json"]
    cp = ["java", "-cp", "a.jar:b.jar", "org.openjdk.jmh.Main", "^B\\.", "-jvmArgsAppend", "-Xms4g"]
    argv, env = java_agent_command(cp, "-agentpath:x", {})
    assert argv == [*cp[:-1], "-Xms4g -agentpath:x"] and "JAVA_TOOL_OPTIONS" not in env, "classpath-mode JMH: the agent goes to the fork only"



def _release(tmp_path):
    (tmp_path / "ap" / "lib").mkdir(parents=True)
    (tmp_path / "ap" / "lib" / "libasyncProfiler.so").write_text("")
    return str(tmp_path / "ap")


LINES = ("java/lang/Thread.run:829;org/rb/Bitmap.add:10;org/rb/Util.low:5 30\n"
         "java.lang.Thread.run:829;org.rb.Bitmap.add:10;org.rb.Util.low:5 20\n"
         "java.lang.Thread.run:829;org.rb.Bitmap.add:12 25\n"
         "java.lang.Thread.run:829;org.rb.Bitmap.add:12;org.rb.Bitmap$Node.lambda$add$0:0 15\n"
         "java.lang.Thread.run:829;org.rb.Bitmap.add:10;org.rb.Util.low:5;libjvm.so 6\n"
         "JavaThread::thread_main_inner 4\n")


def test_jfr_agent_option_and_converter_command(tmp_path, monkeypatch):
    root = _release(tmp_path)
    jfr = java_agent_option(tmp_path / "o", 997, root=root, fmt="jfr")
    assert jfr.endswith(f"event=cpu,interval=997us,jfr,file={tmp_path}/o/%p.jfr")
    assert java_agent_option(tmp_path / "o", 997, root=root).endswith(f"interval=997us,ann,collapsed,file={tmp_path}/o/%p.collapsed")
    with pytest.raises(ValueError, match="unknown async-profiler output"):
        java_agent_option(tmp_path / "o", 997, root=root, fmt="flamegraph")
    seen = []

    def fake(cmd, **kw):
        import subprocess
        seen.append(cmd)
        Path(cmd[-1]).write_text("a.B.m:1 1\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr("subprocess.run", fake)
    outs = jfr_to_collapsed([tmp_path / "o" / "42.jfr"], tmp_path / "c", root=root)
    assert outs == [tmp_path / "c" / "42.collapsed"]
    assert seen == [[f"{root}/bin/jfrconv", "--cpu", "--lines", "-o", "collapsed", str(tmp_path / "o" / "42.jfr"), str(outs[0])]]


def test_jfrconv_failures_carry_the_command_and_stderr(tmp_path, monkeypatch):
    import subprocess
    root = _release(tmp_path)
    monkeypatch.setattr("subprocess.run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3, "", "bad jfr\n"))
    with pytest.raises(RuntimeError, match=r"jfrconv --cpu --lines .* exited 3: bad jfr"):
        jfr_to_collapsed([tmp_path / "1.jfr"], tmp_path / "c", root=root)

    def missing(cmd, **kw):
        raise FileNotFoundError(2, "No such file")
    monkeypatch.setattr("subprocess.run", missing)
    with pytest.raises(FileNotFoundError, match=r"jfrconv --cpu --lines .*No such file"):
        jfr_to_collapsed([tmp_path / "1.jfr"], tmp_path / "c", root=root)


def test_method_shares_accept_line_suffixed_frames_and_leave_inlining_unknown(tmp_path):
    f = tmp_path / "1.collapsed"
    f.write_text(LINES)
    m = parse_collapsed([f], annotated=False)["methods"]
    assert m["org.rb.Util.low"]["self_pct"] == 50.0 and m["org.rb.Util.low"]["total_pct"] == 56.0
    assert m["org.rb.Bitmap.add"]["self_pct"] == 25.0 and m["org.rb.Bitmap.add"]["total_pct"] == 96.0
    assert all(v["inlined_pct"] is None for v in m.values())
    assert parse_collapsed([f])["methods"]["org.rb.Util.low"]["inlined_pct"] == 0.0

def test_monotonic_minus_realtime_is_an_int_ns_offset():
    from codegreen.analysis.sampling import monotonic_minus_realtime_ns
    assert isinstance(monotonic_minus_realtime_ns(), int)


PERF = (
    "python 100/101 5.000000123:      1000 cpu-clock:\n\t    7f00 f+0x10\n\t    7f01 main+0x4\n\n"
    "python 100/102 5.5:      1000 cpu-clock:\n\n"
)


def test_perf_samples_carry_monotonic_time_pid_tid_and_root_first_frames():
    out = sampling.parse_perf_samples(PERF)
    assert out[0] == (5_000_000_123, 100, 101, "python", 1000, ("main", "f")) and out[1] == (5_500_000_000, 100, 102, "python", 1000, ("[unknown]",))
    assert sampling.parse_perf_samples("python 1000 cpu-clock:\n\t 1 f+0x1\n")[0][:3] == (None, None, None)
    assert sampling.parse_perf_script(PERF)[("main", "f")] == 1
    with pytest.raises(ValueError, match="integer period"):
        sampling.parse_perf_samples("python garbage\n")
    assert sampling.perf_record_argv(["a"], "cpu-clock", 5, Path("o"), "perf")[:8] == ["perf", "record", "-e", "cpu-clock", "-c", "5", "-g", "-k"]


def test_jfr_frames_and_timed_samples_are_rebased_onto_the_monotonic_clock(tmp_path, monkeypatch):
    m = lambda cls, name: {"type": {"name": cls}, "name": name}
    ev = lambda t, name, frames: {"values": {"startTime": t, "sampledThread": {"osThreadId": 9, "javaName": name}, "stackTrace": {"frames": frames}}}
    leaf_first = [{"method": m("org.x.Busy", "f"), "lineNumber": 4}, {"method": m("libm.so", "sin"), "lineNumber": 0}, {"method": m("org.x.Busy", "main"), "lineNumber": 0}]
    assert [sampling.jfr_frame(f) for f in leaf_first] == ["org.x.Busy.f:4", "sin", "org.x.Busy.main:0"]
    seen = []
    monkeypatch.setattr(sampling, "jfr_events", lambda *a: seen.append(a[3]) or [ev("1970-01-01T00:00:02.500000000Z", "main", leaf_first), ev("1970-01-01T00:00:03Z", "C2 CompilerThread0", [])])
    samples, roots = sampling.jfr_samples(tmp_path / "55.jfr", "jdk.ExecutionSample", "jfr", 10, 1e6, "main|DestroyJavaVM", 2048)
    assert samples[0] == (2_500_000_010, (55, 9), "main", ("org.x.Busy.main:0", "sin", "org.x.Busy.f:4"), 1e6) and roots == {(55, 9)} and samples[1][0] == 3_000_000_010
    assert seen == [2048], "jfr print reads 5 frames per stack unless told the depth"
    monkeypatch.undo()
    monkeypatch.setattr(sampling.subprocess, "run", lambda argv, **k: seen.append(argv) or type("P", (), {"returncode": 0, "stdout": '{"recording": {"events": []}}'})())
    assert sampling.jfr_events(tmp_path / "55.jfr", "jdk.ExecutionSample", "jfr", 2048) == [] and seen[-1][2:5] == ["--json", "--stack-depth", "2048"]
