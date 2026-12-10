"""Every Java source CodeGreen puts into a project compiles at Java 6 (netty-common 4.1 builds with -source 6)."""
import json
import subprocess
from pathlib import Path

import pytest

from codegreen.cli.launcher import _rewrite_instrumented_for_standalone
from codegreen.instrumentation.language_engine import LanguageEngine

JAVAC = Path("/usr/lib/jvm/java-11-openjdk-amd64/bin/javac")
PKG = Path(__file__).resolve().parent.parent / "codegreen" / "instrumentation"
RUNTIMES = sorted((PKG / "language_runtimes" / "java").rglob("*.java"))
# -source/-target 6 checks syntax; --release 6 also checks every API against the Java 6 class library.
FLAGS = (["-source", "6", "-target", "6"], ["--release", "6"])

SAMPLE = """\
import java.util.ArrayList;
import java.util.List;
public class Legacy {
    interface Op { int apply(int x); }
    private final int base;
    Legacy(int base) { this.base = base; }
    Legacy() { this(1); }
    static int sum(int... xs) {
        int s = 0;
        for (int x : xs) s += x;
        return s;
    }
    int early(int k) {
        if (k < 0) return -1;
        switch (k) {
            case 0: return base;
            default: break;
        }
        try {
            return k / base;
        } finally {
            base();
        }
    }
    int base() { return base; }
    static List<Integer> list(int n) {
        List<Integer> out = new ArrayList<Integer>();
        for (int i = 0; i < n; i++) out.add(i);
        return out;
    }
    static Op twice() {
        return new Op() {
            public int apply(int x) { return x * 2; }
        };
    }
    static void fail() throws Exception { throw new Exception("x"); }
    public static void main(String[] args) throws Exception {
        System.out.println(sum(1, 2) + new Legacy().early(3) + list(2).size() + twice().apply(4));
    }
}
"""

pytestmark = pytest.mark.skipif(not JAVAC.exists(), reason=f"{JAVAC} missing")


def _javac(flags, files, out):
    r = subprocess.run([str(JAVAC), *flags, "-Xlint:-options", "-d", str(out), *map(str, files)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("flags", FLAGS, ids=" ".join)
def test_injected_runtime_sources_compile_at_java6(flags, tmp_path):
    assert RUNTIMES
    _javac(flags, RUNTIMES, tmp_path)


@pytest.mark.parametrize("flags", FLAGS, ids=" ".join)
def test_instrumented_java6_method_compiles_at_java6(flags, tmp_path):
    engine = LanguageEngine()
    result = engine.analyze_code(SAMPLE, "java")
    assert result.success, result.error
    out = engine.instrument_code(SAMPLE, result.instrumentation_points, "java",
                                 pre_normalised_source=result.metadata["normalised_source"])
    assert "CodeGreenRuntime.checkpoint" in out
    rt_cfg = json.loads((PKG / "configs" / "java.json").read_text())["project_config"]["runtime_injection"]
    standalone = _rewrite_instrumented_for_standalone(out, rt_cfg)
    assert "CodeGreenStandaloneRuntime.checkpoint" in standalone
    for tag, code in (("jni", out), ("standalone", standalone)):
        src = tmp_path / tag / "Legacy.java"
        src.parent.mkdir()
        src.write_text(code)
        _javac(flags, [src, *RUNTIMES], tmp_path / tag)
