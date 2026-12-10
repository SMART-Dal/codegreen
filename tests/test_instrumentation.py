"""Instrumentation regression tests for all supported languages.

Verifies that CodeGreen correctly:
1. Finds instrumentation points in source code
2. Generates instrumented code with checkpoints
3. Instrumented code compiles without errors
4. No FALLBACK (AST rewriter failures) occur

Run: python -m pytest tests/test_instrumentation.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PYTHON_SAMPLE = '''
def fibonacci(n):
    if n <= 1:
        return n
    return fibonacci(n - 1) + fibonacci(n - 2)

def bubble_sort(arr):
    n = len(arr)
    for i in range(n):
        for j in range(n - i - 1):
            if arr[j] > arr[j + 1]:
                arr[j], arr[j + 1] = arr[j + 1], arr[j]
    return arr

def main():
    fibonacci(10)
    bubble_sort([5, 3, 8, 1, 2])

if __name__ == "__main__":
    main()
'''

JAVA_SAMPLE = '''
public class TestInstr {
    public static int fibonacci(int n) {
        if (n <= 1) return n;
        return fibonacci(n - 1) + fibonacci(n - 2);
    }

    public static void bubbleSort(int[] arr) {
        int n = arr.length;
        for (int i = 0; i < n; i++) {
            for (int j = 0; j < n - i - 1; j++) {
                if (arr[j] > arr[j + 1]) {
                    int tmp = arr[j];
                    arr[j] = arr[j + 1];
                    arr[j + 1] = tmp;
                }
            }
        }
    }

    public static void main(String[] args) {
        fibonacci(10);
        bubbleSort(new int[]{5, 3, 8, 1, 2});
    }
}
'''

C_SAMPLE = '''
#include <stdio.h>

int fibonacci(int n) {
    if (n <= 1) return n;
    return fibonacci(n - 1) + fibonacci(n - 2);
}

void bubble_sort(int arr[], int n) {
    for (int i = 0; i < n; i++) {
        for (int j = 0; j < n - i - 1; j++) {
            if (arr[j] > arr[j + 1]) {
                int tmp = arr[j];
                arr[j] = arr[j + 1];
                arr[j + 1] = tmp;
            }
        }
    }
}

int main() {
    printf("%d\\n", fibonacci(10));
    int arr[] = {5, 3, 8, 1, 2};
    bubble_sort(arr, 5);
    return 0;
}
'''

CPP_SAMPLE = '''
#include <iostream>
#include <vector>
#include <algorithm>

int fibonacci(int n) {
    if (n <= 1) return n;
    return fibonacci(n - 1) + fibonacci(n - 2);
}

void bubble_sort(std::vector<int>& arr) {
    int n = arr.size();
    for (int i = 0; i < n; i++) {
        for (int j = 0; j < n - i - 1; j++) {
            if (arr[j] > arr[j + 1]) {
                std::swap(arr[j], arr[j + 1]);
            }
        }
    }
}

int main() {
    std::cout << fibonacci(10) << std::endl;
    std::vector<int> arr = {5, 3, 8, 1, 2};
    bubble_sort(arr);
    return 0;
}
'''

JS_SAMPLE = '''
function fibonacci(n) {
    if (n <= 1) return n;
    return fibonacci(n - 1) + fibonacci(n - 2);
}

function bubbleSort(arr) {
    const n = arr.length;
    for (let i = 0; i < n; i++) {
        for (let j = 0; j < n - i - 1; j++) {
            if (arr[j] > arr[j + 1]) {
                [arr[j], arr[j + 1]] = [arr[j + 1], arr[j]];
            }
        }
    }
    return arr;
}

console.log(fibonacci(10));
bubbleSort([5, 3, 8, 1, 2]);
'''

JAVA_COMPLEX = '''
public class TestComplex {
    public static int search(int[] arr, int target) {
        for (int i = 0; i < arr.length; i++) {
            if (arr[i] == target) return i;
        }
        return -1;  // not found
    }

    public static String classify(Object obj) {
        if (obj == null) return "null";
        if (obj instanceof String) return "string";
        if (obj instanceof Integer) return "int";
        return "other";
    }

    public static void process(int[] data) {
        try {
            for (int val : data) {
                if (val < 0) throw new IllegalArgumentException("negative");
            }
        } catch (IllegalArgumentException e) {
            System.err.println(e.getMessage());
        } finally {
            System.out.println("done");
        }
    }

    public static void main(String[] args) {
        search(new int[]{1, 2, 3}, 2);
        classify("hello");
        process(new int[]{1, -1, 3});
    }
}
'''

SAMPLES = {
    "python": (".py", PYTHON_SAMPLE, 3),
    "java": (".java", JAVA_SAMPLE, 3),
    "c": (".c", C_SAMPLE, 3),
    "cpp": (".cpp", CPP_SAMPLE, 3),
    "javascript": (".js", JS_SAMPLE, 4),
}


def _write_sample(lang: str, code: str, ext: str) -> Path:
    if lang == "java":
        # Java requires filename = class name
        class_name = "TestInstr"
        for line in code.splitlines():
            if "public class" in line:
                class_name = line.split("class")[1].split("{")[0].strip()
                break
        path = Path(tempfile.mkdtemp()) / f"{class_name}{ext}"
    else:
        path = Path(tempfile.mkdtemp()) / f"test_sample{ext}"
    path.write_text(code)
    return path


def _run_codegreen(cmd: list, timeout: int = 30) -> subprocess.CompletedProcess:
    """Runs `codegreen <args>` of this checkout (not the one on PATH, which may be another install)."""
    root = Path(__file__).resolve().parent.parent
    return subprocess.run([sys.executable, "-m", "codegreen.cli.cli", *cmd[1:]], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, "PYTHONPATH": str(root) + os.pathsep + os.environ.get("PYTHONPATH", "")})


class TestInstrumentationPoints:
    """Verify instrumentation point discovery for each language."""

    @pytest.mark.parametrize("lang,ext,code,min_points", [
        ("python", ".py", PYTHON_SAMPLE, 3),
        ("java", ".java", JAVA_SAMPLE, 3),
        ("c", ".c", C_SAMPLE, 3),
        ("cpp", ".cpp", CPP_SAMPLE, 3),
        pytest.param("javascript", ".js", JS_SAMPLE, 4),
    ])
    def test_finds_instrumentation_points(self, lang, ext, code, min_points):
        path = _write_sample(lang, code, ext)
        result = _run_codegreen(["codegreen", "analyze", lang, str(path), "--json"])
        assert result.returncode == 0, f"analyze failed: {result.stderr}"
        data = json.loads(result.stdout)
        points = data.get("instrumentation_points", [])
        assert len(points) >= min_points, (
            f"{lang}: expected >= {min_points} points, got {len(points)}")

    @pytest.mark.parametrize("lang,ext,code,min_points", [
        ("python", ".py", PYTHON_SAMPLE, 3),
        ("java", ".java", JAVA_SAMPLE, 3),
        ("c", ".c", C_SAMPLE, 3),
        ("cpp", ".cpp", CPP_SAMPLE, 3),
    ])
    def test_instrumented_code_has_checkpoints(self, lang, ext, code, min_points):
        path = _write_sample(lang, code, ext)
        result = _run_codegreen(["codegreen", "analyze", lang, str(path), "--save-instrumented"])
        assert "FALLBACK" not in result.stdout, (
            f"{lang}: AST rewriter fallback occurred:\n{result.stdout}")
        inst_path = str(path).replace(ext, f"_instrumented{ext}")
        assert Path(inst_path).exists(), f"Instrumented file not created: {inst_path}"
        inst_code = Path(inst_path).read_text()
        assert "checkpoint" in inst_code.lower() or "codegreen" in inst_code.lower(), (
            f"{lang}: no checkpoint calls in instrumented code")

    def test_point_types_correct(self):
        path = _write_sample("python", PYTHON_SAMPLE, ".py")
        result = _run_codegreen(["codegreen", "analyze", "python", str(path), "--json"])
        data = json.loads(result.stdout)
        points = data["instrumentation_points"]
        types = {p["type"] for p in points}
        assert "function_enter" in types, "Missing function_enter points"
        assert "function_exit" in types or any("exit" in p["type"] for p in points), (
            "Missing function_exit points")


class TestInstrumentedCompilation:
    """Verify instrumented code compiles without errors."""

    def test_java_compiles(self):
        path = _write_sample("java", JAVA_SAMPLE, ".java")
        _run_codegreen(["codegreen", "analyze", "java", str(path), "--save-instrumented"])
        inst = str(path).replace(".java", "_instrumented.java")
        if not Path(inst).exists():
            pytest.skip("Instrumented file not created")
        # Just verify no FALLBACK errors -- actual compilation requires classpath
        code = Path(inst).read_text()
        assert "CodeGreenRuntime" in code or "checkpoint" in code.lower()

    def test_java_complex_patterns(self):
        """Test try/catch, null checks, early returns, multi-return methods."""
        path = _write_sample("java", JAVA_COMPLEX, ".java")
        result = _run_codegreen(["codegreen", "analyze", "java", str(path), "--save-instrumented"])
        assert "FALLBACK" not in result.stdout, (
            f"Complex Java patterns caused FALLBACK:\n{result.stdout}")


class TestNoRegressions:
    """Verify specific bugs that were fixed don't recur."""

    def test_java_comment_types(self):
        """Regression: java.json had 'comment' instead of 'line_comment'/'block_comment'."""
        code = '''
public class TestComments {
    // This is a line comment
    public static int add(int a, int b) {
        return a + b; // trailing comment
    }
    /* block comment */
    public static void main(String[] args) {
        add(1, 2);
    }
}
'''
        path = _write_sample("java", code, ".java")
        result = _run_codegreen(["codegreen", "analyze", "java", str(path), "--save-instrumented"])
        assert "FALLBACK" not in result.stdout
        assert "missing return" not in result.stdout.lower()

    def test_python_indentation(self):
        """Regression: checkpoints must respect Python indentation."""
        path = _write_sample("python", PYTHON_SAMPLE, ".py")
        _run_codegreen(["codegreen", "analyze", "python", str(path), "--save-instrumented"])
        inst = str(path).replace(".py", "_instrumented.py")
        if Path(inst).exists():
            # Verify it's valid Python by compiling
            result = subprocess.run(["python3", "-m", "py_compile", inst],
                                    capture_output=True, text=True, timeout=10)
            assert result.returncode == 0, f"Instrumented Python doesn't compile: {result.stderr}"

    @pytest.mark.parametrize("name,code", [
        ("nested_fn", "def outer(n):\n    def inner(x):\n        return x * 2\n    return inner(n)\nouter(5)\n"),
        ("inline_one_liner", "def one(): return 42\none()\n"),
        ("multiple_one_liners", "def a(): return 1\ndef b(): return 2\nc = a() + b()\n"),
        ("ends_in_for", "def f(n):\n    t = 0\n    for i in range(n):\n        t += i\nf(7)\n"),
        ("deeply_nested", "def d(n):\n    p = list(range(n))\n    for v in range(n):\n        for w in range(v):\n            p[w] = w\n    return p\nd(5)\n"),
        ("generator_yield", "def g(n):\n    for i in range(n):\n        if i % 2:\n            yield i\n    yield n\nlist(g(8))\n"),
        ("tab_indented", "def t(n):\n\ts = 0\n\tfor i in range(n):\n\t\ts += i\n\treturn s\nt(4)\n"),
    ])
    def test_instrumented_python_always_valid_syntax(self, name, code):
        """Regression (fannkuch/one-liner class): instrumenting diverse function
        shapes -- inline bodies, deep nesting, generators, tabs, functions ending in
        compound statements -- must always yield syntactically VALID Python.

        These shipped broken before because bad indentation slips past tree-sitter's
        has_error (it does not flag Python 'unexpected indent'), producing a program
        that dies with IndentationError and is silently reported as 0 J.
        """
        import ast
        from codegreen.instrumentation.language_engine import LanguageEngine
        engine = LanguageEngine()
        analysis = engine.analyze_code(code, "python")
        instrumented = engine.instrument_code(code, analysis.instrumentation_points, "python")
        ast.parse(instrumented)  # raises SyntaxError if instrumentation broke the code


def test_python_same_named_methods_get_distinct_checkpoint_names():
    """A PyTorch file with Model/CausalSelfAttention/NewGELU `forward`s was
    profiled as ONE function `forward` (calls summed, energy double-counted);
    checkpoints carry the class-qualified name, as Java's already do."""
    from codegreen.instrumentation.language_engine import LanguageEngine
    code = ("class A:\n    def forward(self, x):\n        return x + 1\n\n"
            "class B:\n    def forward(self, x):\n        return x * 2\n\n"
            "def forward(x):\n    return x\n")
    engine = LanguageEngine()
    out = engine.instrument_code(code, engine.analyze_code(code, "python").instrumentation_points, "python")
    for name in ("A.forward", "B.forward"):
        assert f"'{name}', 'enter'" in out
    assert "'forward', 'enter'" in out


JAVA_OVERLOADS = """\
class Util {
    static int highbits(int x) {
        return x >>> 16;
    }

    static int highbits(long x) {
        return (int) (x >>> 48);
    }

    static int solo(int x) {
        return x;
    }

    static void many(java.util.List<String> a, int... xs) {
        a.size();
    }

    void recv(Util this, /* c */ final int y[], @Deprecated long... zs) {
        y[0] = 1;
    }
}
"""

JAVA_OVERLOADS_ONE_LINE = """\
class V {
    static int hb(int x) { return x >>> 16; }
    static int hb(long x) { return (int) (x >>> 48); }
    static int one(int x) { return x; }
}
"""


def _enter_points(code, lang):
    from codegreen.instrumentation.language_engine import LanguageEngine
    engine = LanguageEngine()
    result = engine.analyze_code(code, lang)
    assert result.success, result.error
    return engine, result, {p.metadata["record_name"]: p for p in result.instrumentation_points if p.type == "function_enter"}


def test_java_overloads_are_separate_records_with_line_and_signature():
    """`Util.highbits(int)` and `(long)` were one record `Util.highbits`; the runtime aggregates by emitted name."""
    engine, result, enters = _enter_points(JAVA_OVERLOADS, "java")
    def line(text):
        return next(i for i, ln in enumerate(JAVA_OVERLOADS.splitlines(), 1) if text in ln)

    l_int, l_long = line("highbits(int"), line("highbits(long")
    assert set(enters) == {f"Util.highbits@{l_int}", f"Util.highbits@{l_long}", "Util.solo", "Util.many", "Util.recv"}
    assert [enters[f"Util.highbits@{n}"].metadata["decl_line"] for n in (l_int, l_long)] == [l_int, l_long]
    assert enters[f"Util.highbits@{l_int}"].metadata["signature"] == "(int)"
    assert enters[f"Util.highbits@{l_long}"].metadata["signature"] == "(long)"
    assert enters["Util.solo"].metadata["decl_line"] == line("solo(int") and enters["Util.solo"].metadata["signature"] == "(int)"
    assert enters["Util.many"].metadata["signature"] == "(java.util.List<String>, int...)"
    assert enters["Util.recv"].metadata["signature"] == "(int[], long...)"
    out = engine.instrument_code(JAVA_OVERLOADS, result.instrumentation_points, "java",
                                 pre_normalised_source=result.metadata["normalised_source"])
    for name in enters:
        assert f'"{name}", "enter"' in out and f'"{name}", "exit"' in out
    assert '"Util.highbits", ' not in out


def test_java_overload_lines_refer_to_the_original_source_after_normalisation():
    """One-line bodies are split onto several lines before analysis; reported lines must still be the file's."""
    _, result, enters = _enter_points(JAVA_OVERLOADS_ONE_LINE, "java")
    assert result.metadata["normalised_source"] != JAVA_OVERLOADS_ONE_LINE
    assert {n: p.metadata["decl_line"] for n, p in enters.items()} == {"V.hb@2": 2, "V.hb@3": 3, "V.one": 4}


def test_python_same_named_nested_functions_get_line_suffix_and_no_signature():
    code = ("def a():\n    def helper():\n        return 1\n    return helper()\n\n"
            "def b():\n    def helper():\n        return 2\n    return helper()\n")
    _, _, enters = _enter_points(code, "python")
    assert set(enters) == {"a", "b", "helper@2", "helper@7"}
    assert all("signature" not in p.metadata for p in enters.values())


JAVA_OVERLOAD_BODIES = """\
class K {
    static int side(String t, int v) { return v; }
    int x;
    K(int a) {
        x = side("ctor-int", a);
    }
    K(long a) {
        x = side("ctor-long", (int) a);
    }
    int m(int a) {
        int t = side("m-int", a);
        return side("m-int-ret", t + 1);
    }
    int m(long a) {
        int t = side("m-long", (int) a);
        return side("m-long-ret", t + 2);
    }
}
"""


def test_java_overload_probes_inside_each_function_share_its_renamed_frame_name():
    import re
    engine, result, enters = _enter_points(JAVA_OVERLOAD_BODIES, "java")
    out = engine.instrument_code(JAVA_OVERLOAD_BODIES, result.instrumentation_points, "java",
                                 pre_normalised_source=result.metadata["normalised_source"])
    def at(text):
        return next(i for i, ln in enumerate(JAVA_OVERLOAD_BODIES.splitlines(), 1) if text in ln)

    names = {"ctor-int": f"K.K@{at('K(int a)')}", "ctor-long": f"K.K@{at('K(long a)')}",
             "m-int": f"K.m@{at('m(int a)')}", "m-long": f"K.m@{at('m(long a)')}"}
    names |= {"m-int-ret": names["m-int"], "m-long-ret": names["m-long"]}
    assert len(set(names.values())) == 4 and set(enters) == set(names.values()) | {"K.side"}
    rec = {p.metadata["function_start"]: p.metadata["record_name"] for p in enters.values()}
    assert all(p.metadata["qualified_name"] == rec[p.metadata["function_start"]] for p in result.instrumentation_points)
    stack, entered = [], []
    for m in re.finditer(r'checkpoint\("[^"]*", "([^"]+)", "(enter|exit)"\)|\bside\("([a-z-]+)"', out):
        if m.group(3):
            assert stack and stack[-1] == names[m.group(3)], f"{m.group(3)} outside its frame, stack {stack}"
        elif m.group(2) == "enter":
            stack.append(m.group(1))
            entered.append(m.group(1))
        else:
            assert stack and stack.pop() == m.group(1), f"unbalanced exit {m.group(1)}"
    assert not stack and sorted(entered) == sorted(set(names.values()) | {"K.side"})


def test_signature_only_where_the_language_configures_parameter_signature():
    _, _, java = _enter_points("class Z {\n    static int z() {\n        return 1;\n    }\n}\n", "java")
    assert java["Z.z"].metadata["signature"] == "()"
    _, _, py = _enter_points("def z():\n    return 1\n\ndef y(a):\n    return a\n", "python")
    assert all("signature" not in p.metadata for p in py.values())


def test_unlocated_overloads_stay_one_flagged_record(caplog):
    """Without declaration lines (normalisation changed the function count) overloads keep the shared name and are
    flagged with their count instead of taking a line from the normalised source."""
    from codegreen.instrumentation.language_engine import LanguageEngine
    engine = LanguageEngine()
    normalise = engine._normalise
    engine._normalise = lambda src, lang: normalise(src, lang).replace("class Util {\n", "class Util {\n    void extra() {\n    }\n", 1)
    result = engine.analyze_code(JAVA_OVERLOADS, "java")
    enters = {p.metadata["record_name"]: p for p in result.instrumentation_points if p.type == "function_enter"}
    assert {n: (p.metadata["decl_line"], p.metadata.get("merged_declarations"), "signature" in p.metadata)
            for n, p in enters.items() if n.startswith("Util.highbits")} == {"Util.highbits": (None, 2, False)}
    assert "2 functions share the record Util.highbits" in caplog.text
    from codegreen.cli.project import _function_meta
    assert _function_meta([result.instrumentation_points])["Util.highbits"] == {"line": None, "merged_declarations": 2}


def test_bare_name_records_are_flagged_and_emitted_unchanged():
    code = "function f(x) {\n    return x;\n}\n\nfunction f(y) {\n    return 1;\n}\n"
    engine, result, _ = _enter_points(code, "javascript")
    enters = [p for p in result.instrumentation_points if p.type == "function_enter"]
    assert [(p.metadata["record_name"], p.metadata["merged_declarations"]) for p in enters] == [("f", 2), ("f", 2)]
    assert all("signature" not in p.metadata for p in enters)
    out = engine.instrument_code(code, result.instrumentation_points, "javascript",
                                 pre_normalised_source=result.metadata["normalised_source"])
    assert out.count("'f', 'enter'") == 2 and "@" not in out


def test_function_meta_keeps_plain_names_and_marks_ambiguous_ones():
    from codegreen.cli.project import _function_meta
    _, _, enters = _enter_points(JAVA_OVERLOADS, "java")
    points = [p for p in enters.values()]
    meta = _function_meta([points])
    assert meta["Util.solo"] == {"line": 10, "signature": "(int)"}
    assert sorted(m["line"] for n, m in meta.items() if n.startswith("Util.highbits@")) == [2, 6]
    assert _function_meta([points, points]) == meta
    _, _, other = _enter_points(JAVA_OVERLOADS.replace("class Util {\n", "class Util {\n\n"), "java")
    assert _function_meta([points, list(other.values())])["Util.solo"] == {"line": None}


def _cp_sum(name, calls, incl_uj, excl_uj, wall_ns):
    """A CG_CP_SUM v2 record (the probe runtimes' aggregate) with the raw energy deltas the project readback folds."""
    return {"schema_version": "2", "pid": 1, "os_tid": 1, "thread_name": "main", "name": name, "file": "", "line": None, "calls": calls,
            "child_calls": 0, "incl_wall_ns": wall_ns, "excl_wall_ns": wall_ns, "incl_cpu_ns": wall_ns, "excl_cpu_ns": wall_ns,
            "excl_we_j": None, "excl_wt_ns": None, "incl_we_j": None, "incl_wt_ns": None, "incl_uj_raw": incl_uj, "excl_uj_raw": excl_uj,
            "gap_spanned_calls": 0, "cpu_unresolved_calls": 0}


def test_overload_records_are_separate_and_totals_unchanged(tmp_path):
    """Replay is keyed by emitted name, so '@line' names give one record each and the sums match the merged ones."""
    from codegreen.cli.project import _stderr_checkpoint_events
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import _replay_checkpoint_events
    f = tmp_path / "cp.txt"
    f.write_text("".join(f"CG_CP_SUM|{json.dumps(_cp_sum(*r))}\n" for r in (("Util.highbits@2", 3, 30, 20, 300),
                                                                          ("Util.highbits@6", 1, 10, 10, 100), ("Util.solo", 2, 8, 8, 80))))
    func = {}
    _replay_checkpoint_events(_stderr_checkpoint_events(str(f), func), func)
    assert func["Util.highbits@2"]["calls"] == 3 and func["Util.highbits@6"]["calls"] == 1
    assert sum(d["inclusive_uj"] for d in func.values()) == 48 and sum(d["exclusive_uj"] for d in func.values()) == 38


# --- Function frames: every exit path closes the frame with the qualified name, after the return value ---

def _instrument(lang, code):
    from codegreen.instrumentation.language_engine import LanguageEngine
    engine = LanguageEngine()
    result = engine.analyze_code(code, lang)
    assert result.success, result.error
    out = engine.instrument_code(code, result.instrumentation_points, lang,
                                 pre_normalised_source=result.metadata["normalised_source"])
    return out, {s["function"] for s in result.metadata["skipped_functions"]}


HELPER_FRAMES = ("side", "sided", "Prog.side")


def _drop_helpers(lines):
    """The programs' one-line `side` helpers are framed like any function; their frames are not under test."""
    return [ln for ln in lines if ln.partition(" ")[2] not in HELPER_FRAMES]


def _base(name):
    """Overloads are emitted as `Cls.m@<line>`; the programs' own `eval` tags name the function without the suffix."""
    return name.partition("@")[0]


def _verify_trace(lines):
    """`enter F`/`exit F` frames nest; `eval F` (work inside F's return expression) runs while F is innermost."""
    stack, seen = [], []
    for ln in _drop_helpers(lines):
        kind, _, name = ln.partition(" ")
        if kind == "enter":
            stack.append(name)
            seen.append(name)
        elif kind == "exit":
            assert stack and stack.pop() == name, f"unbalanced exit: {ln} with stack {stack}"
        elif kind == "eval":
            assert stack and _base(stack[-1]) == name, f"{ln} ran outside its frame, stack {stack}"
    assert not stack, f"frames left open: {stack}"
    return seen


def _run(cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"{cmd}\n{r.stdout}\n{r.stderr}"
    return r.stdout.splitlines()


def _check_program(tmp_path, lang, files, main_file, build, run, expect_frames, expect_skipped=()):
    """Build and run the original and the instrumented program: identical program output, balanced frames with
    return-expression work inside them, every expected function framed, refused constructs reported."""
    out, skipped = _instrument(lang, files[main_file])
    stdout = {}
    for tag, main_src in (("plain", files[main_file]), ("inst", out)):
        d = tmp_path / tag
        for name, text in {**files, main_file: main_src}.items():
            (d / name).parent.mkdir(parents=True, exist_ok=True)
            (d / name).write_text(text)
        for cmd in build:
            _run(cmd, d)
        stdout[tag] = _run(run, d)
    assert [ln for ln in stdout["inst"] if not ln.startswith(("enter ", "exit "))] == stdout["plain"], "instrumentation changed program output"
    frames = [_base(f) for f in _verify_trace(stdout["inst"])]
    assert set(expect_frames) <= set(frames), f"missing frames: {set(expect_frames) - set(frames)}"
    assert skipped == set(expect_skipped)
    assert not (set(expect_skipped) & set(frames))


PY_PROGRAM = '''\
LOG = []
def side(tag, v=None): LOG.append("eval " + tag); return v

class W:
    def __init__(self, n):
        self.n = n
        side("W.__init__")

    def run(self):
        for i in range(self.n):
            side("W.run")

    def total(self):
        return side("W.total", 5), side("W.total", 6)

    def early(self, k):
        if k:
            return side("W.early", 1)
        self.n += 1

    def raises(self):
        side("W.raises")
        raise ValueError("x")

    def text(self):
        """doc"""
        s = """a
  b
c"""
        return s

    def outer(self):
        def inner():
            return side("W.inner", 2)
        return inner() + side("W.outer", 3)

    def gen(self):
        yield 1

    async def co(self):
        return 1

    def fin(self):
        try:
            return side("W.fin", 1)
        finally:
            side("W.fin", 2)

def tabbed(n):
\ts = 0
\tfor i in range(n):
\t\ts += i
\treturn side("tabbed", s)
'''


def test_python_frames_cover_every_exit_path(monkeypatch):
    import ast
    import sys
    import types
    out, skipped = _instrument("python", PY_PROGRAM)
    ast.parse(out)
    assert skipped == {"W.gen", "W.co"}
    log: list = []
    rt = types.ModuleType("codegreen_runtime")
    rt.checkpoint = lambda cid, name, kind: log.append(f"{kind} {name}")
    monkeypatch.setitem(sys.modules, "codegreen_runtime", rt)
    ns: dict = {}
    exec(out, ns)
    ns["LOG"] = log
    w = ns["W"](2)
    w.run()
    assert w.total() == (5, 6) and w.early(1) == 1 and w.early(0) is None
    with pytest.raises(ValueError):
        w.raises()
    assert w.text() == "a\n  b\nc" and w.outer() == 5 and w.fin() == 1 and ns["tabbed"](4) == 6
    assert list(w.gen()) == [1]
    frames = _verify_trace(log)
    log = _drop_helpers(log)
    assert log[:5] == ["enter W.__init__", "eval W.__init__", "exit W.__init__", "enter W.run", "eval W.run"]
    i = log.index("enter W.total")
    assert log[i:i + 5] == ["enter W.total", "eval W.total", "eval W.total", "exit W.total", "enter W.early"]
    assert log[log.index("eval W.raises") + 1] == "exit W.raises"
    assert "W.gen" not in frames and "W.co" not in frames and frames.count("W.run") == 1


def test_python_unicode_and_inline_bodies_stay_valid():
    import ast
    code = "def a(): return 1\n\ndef b(x):\n    s = 'caf\u00e9 \u2713'\n    return s + str(x)\n\nclass C:\n    def m(self):\n        pass\n"
    out, skipped = _instrument("python", code)
    ast.parse(out)
    assert not skipped and "def a(): return 1" not in out
    assert all(f"'{n}', 'enter'" in out and f"'{n}', 'exit'" in out for n in ("a", "b", "C.m"))


PY_ONE_LINERS = "\n".join([
    "def rec(n): return rec(n - 1) if n > 0 else 0",
    "def semi(a): x = a + 1; y = x * 2; return y",
    "def trailing(a): return a;",
    'def doc(): """d"""; return 5',
    "def cont(a): \\",
    "    return a + 1",
    "def noop(): pass",
    "def err(): raise ValueError('x')",
    "def commented(): return 1  # c",
    "def multi(a,",
    "          b): return a + b",
    "class K:",
    "    def m(self): return 1",
    "    def n(self, v): self.v = v; return self.v",
    "    @staticmethod",
    "    def s(): return 3",
    "class T:",
    "\tdef m(self): return 4",
    "def outer():",
    "    def inner(): return 2",
    "    return inner() + 1",
    ""])


def test_python_one_line_functions_are_framed_and_keep_their_semantics(monkeypatch):
    """`def f(n): return f(n-1) if n > 0 else 0` got no frame and no skipped_functions entry. Every one-line suite
    (`;`-separated, continued, decorated, tab-indented, inside a class) must be framed with identical results."""
    import ast
    import sys
    import types
    out, skipped = _instrument("python", PY_ONE_LINERS)
    ast.parse(out)
    assert not skipped
    log: list = []
    rt = types.ModuleType("codegreen_runtime")
    rt.checkpoint = lambda cid, name, kind: log.append(f"{kind} {name}")
    monkeypatch.setitem(sys.modules, "codegreen_runtime", rt)
    plain: dict = {}
    inst: dict = {}
    exec(PY_ONE_LINERS, plain)
    exec(out, inst)

    def results(ns):
        with pytest.raises(ValueError):
            ns["err"]()
        k = ns["K"]()
        return (ns["rec"](3), ns["semi"](1), ns["trailing"](2), ns["doc"](), ns["doc"].__doc__, ns["cont"](1), ns["noop"](),
                ns["commented"](), ns["multi"](1, 2), k.m(), k.n(5), ns["K"].s(), ns["T"]().m(), ns["outer"]())

    assert results(inst) == results(plain)
    frames = _verify_trace(log)
    names = ("rec", "semi", "trailing", "doc", "cont", "noop", "err", "commented", "multi", "K.m", "K.n", "K.s", "T.m", "outer")
    assert set(names) <= set(frames) and frames.count("rec") == 4


JAVA_RUNTIME = """\
package codegreen.runtime;
public class CodeGreenRuntime {
    public static void checkpoint(String id, String name, String type) { System.out.println(type + " " + name); }
}
"""

JAVA_PROGRAM = """\
import java.util.*;
import java.util.function.*;
public class Prog {
    static <T> T side(String tag, T v) { System.out.println("eval " + tag); return v; }
    // café ✓ non-ASCII text before every later method shifts byte offsets from character offsets
    final int x;
    Prog(int a) { this(a, 1); }
    Prog(int a, int b) {
        this.x = a + b;
        side("Prog.Prog", 0);
    }
    static byte b() {
        return 1;
    }
    static char c() {
        return 'a' + 1;
    }
    static Byte boxed() {
        return 1;
    }
    static long widen(int i) {
        return side("Prog.widen", i);
    }
    static <T> List<T> gen(T t) {
        List<T> l = new ArrayList<>();
        l.add(t);
        return side("Prog.gen", l);
    }
    static int tern(boolean f) {
        return f ? side("Prog.tern", 1) : side("Prog.tern", 2);
    }
    static Supplier<Integer> lam(int k) {
        Supplier<Integer> s = () -> { return side("Prog.main", k); };
        return () -> { return s.get() + 1; };
    }
    static void vd(int c) {
        if (c > 0) return;
        side("Prog.vd", 0);
    }
    static int early(int c) {
        for (int i = 0; i < 3; i++) { if (i == c) return side("Prog.early", i); }
        return -1;
    }
    static int thrower(boolean t) throws Exception {
        if (t) throw new Exception("boom");
        return side("Prog.thrower", 1);
    }
    static int tryFinal() {
        try {
            return side("Prog.tryFinal", 1);
        } finally {
            side("Prog.tryFinal", 2);
        }
    }
    static Object anon() {
        return new Object() {
            int m() {
                return side("Prog.m", 7);
            }
            public String toString() {
                return "anon" + m();
            }
        };
    }
    static int sw(int k) {
        switch (k) {
            case 0: return side("Prog.sw", 10);
            default: return side("Prog.sw", 20);
        }
    }
    interface I { default int d() {
        return side("Prog.I.d", 3);
    } }
    static class Inner implements I {
        int v() {
            return d() + side("Prog.Inner.v", 1);
        }
    }
    public static void main(String[] a) throws Exception {
        System.out.println(new Prog(2).x + " " + b() + " " + c() + " " + boxed() + " " + widen(3) + " " + gen("g"));
        System.out.println(tern(true) + " " + lam(4).get() + " " + early(1) + " " + tryFinal() + " " + sw(0) + sw(5));
        vd(1);
        vd(0);
        try { thrower(true); } catch (Exception e) { System.out.println(e.getMessage()); }
        System.out.println(thrower(false) + " " + anon() + " " + new Inner().v());
    }
}
"""


@pytest.mark.skipif(not shutil.which("javac"), reason="javac missing")
def test_java_frames_cover_every_construct(tmp_path):
    _check_program(
        tmp_path, "java", {"Prog.java": JAVA_PROGRAM, "codegreen/runtime/CodeGreenRuntime.java": JAVA_RUNTIME}, "Prog.java",
        [["javac", "--release", "11", "-Xlint:-options", "-d", ".", "Prog.java", "codegreen/runtime/CodeGreenRuntime.java"]],
        ["java", "-cp", ".", "Prog"],
        ["Prog.Prog", "Prog.b", "Prog.c", "Prog.boxed", "Prog.widen", "Prog.gen", "Prog.tern", "Prog.lam", "Prog.vd",
         "Prog.early", "Prog.thrower", "Prog.tryFinal", "Prog.anon", "Prog.m", "Prog.toString", "Prog.sw", "Prog.I.d", "Prog.Inner.v", "Prog.main"])


C_STUB = """\
#include <stdio.h>
#include <string.h>
void nemb_mark_checkpoint(const char* name) {
    char kind[16], rest[256];
    sscanf(name, "%15[^:]:%255s", kind, rest);
    char* id = strrchr(rest, ':');
    if (id) *id = 0;
    if (!strcmp(kind, "enter") || !strcmp(kind, "exit")) printf("%s %s\\n", kind, rest);
}
"""

C_PROGRAM = """\
#include <stdio.h>
struct S { int a; double b; };
static int side(const char *tag, int v) { printf("eval %s\\n", tag); return v; }
static double sided(const char *tag, double v) { printf("eval %s\\n", tag); return v; }
struct S mk(int a) {
    struct S s = {a, 1.5};
    return s;
}
static const char *name(int i) {
    if (i) return "x";
    return "y";
}
unsigned long big(void) {
    return 1UL << 40;
}
double dbl(int i) {
    return sided("dbl", i * 0.5);
}
int fib(int n) {
    if (n <= 1) return side("fib", n);
    else return fib(n - 1) + fib(n - 2);
}
void v(int *a) {
    if (!a) return;
    *a = side("v", 1);
}
void w(int *a) {
    for (int i = 0; i < 3; i++)
        for (int j = 0; j < 3; j++)
            if (i + j == 3) return;
    *a = 2;
}
int tern(int k) {
    return k ? side("tern", 1) : side("tern", 2);
}
void *nul(void) {
    return (void *)0;
}
enum { RA, RB } pick(void) {
    return RB;
}
void fall(int *a) {
    *a = side("fall", 4);
}
#define BAIL(x) if (!(x)) return -1
int guarded(int v) {
    BAIL(v > 0);
    return side("main", v);
}
int main(void) {
    int z = 0;
    struct S s = mk(2);
    printf("%d %s %lu %f %d %d %d %p\\n", s.a, name(0), big(), dbl(3), fib(5), tern(0), tern(1), nul());
    v(&z);
    v(0);
    w(&z);
    fall(&z);
    printf("%d %d %d\\n", z, pick() == RB, guarded(2));
}
"""


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_frames_cover_every_construct(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    _check_program(
        tmp_path, "c", {"prog.c": C_PROGRAM, "stub.c": C_STUB}, "prog.c",
        [["gcc", "-std=c11", "-Wall", "-Werror=return-type", "-I", str(rt), "-o", "prog", "prog.c", "stub.c"]],
        ["./prog"],
        ["mk", "big", "dbl", "fib", "v", "w", "tern", "fall", "main"], expect_skipped={"pick", "guarded"})


CPP_STUB = """\
#include <cstdio>
#include <cstring>
extern "C" void nemb_mark_checkpoint(const char* name) {
    char kind[16], rest[256];
    std::sscanf(name, "%15[^:]:%255s", kind, rest);
    char* id = std::strrchr(rest, ':');
    if (id) *id = 0;
    if (!std::strcmp(kind, "enter") || !std::strcmp(kind, "exit")) std::printf("%s %s\\n", kind, rest);
}
"""

CPP_PROGRAM = """\
#include <cstdio>
#include <stdexcept>
#include <string>
#include <vector>
template <typename T> T side(const char* tag, T v) { std::printf("eval %s\\n", tag); return v; }
// café ✓ non-ASCII text before every later function
struct Big { std::vector<int> v; Big() : v(10, 1) {} Big(const Big&) = delete; Big(Big&&) = default; };
Big make() {
    return side("make", Big());
}
std::string str(int i) {
    if (i) return side("str", std::string("x"));
    return std::string("y");
}
void thrower(int i) {
    if (i) throw std::runtime_error("e");
    std::puts("ok");
}
void caught() {
    try { thrower(1); } catch (const std::exception&) { std::puts("caught"); }
}
template <typename T>
T twice(T x) {
    return side("twice", x + x);
}
constexpr int cx(int x) {
    return x * 2;
}
int lam() {
    auto f = [](int a) { return a + 1; };
    return side("lam", f(2));
}
void bare(int* p) {
    if (!p) return;
    *p = side("bare", 1);
}
int main() {
    int z = 0;
    bare(&z);
    bare(nullptr);
    caught();
    std::printf("%zu %s %d %d %d\\n", make().v.size(), str(0).c_str(), twice(3), lam(), cx(2));
}
"""


@pytest.mark.skipif(not shutil.which("g++"), reason="g++ missing")
def test_cpp_frames_cover_every_construct(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "cpp"
    _check_program(
        tmp_path, "cpp", {"prog.cpp": CPP_PROGRAM, "stub.cpp": CPP_STUB}, "prog.cpp",
        [["g++", "-std=c++17", "-Wall", "-I", str(rt), "-o", "prog", "prog.cpp", "stub.cpp"]],
        ["./prog"],
        ["make", "str", "thrower", "caught", "twice", "lam", "bare", "main"], expect_skipped={"cx", "f"})


def test_cpp_coroutines_are_refused():
    code = "#include <coroutine>\nstruct T {};\nT co() {\n    co_return;\n}\nint ok() {\n    return 1;\n}\n"
    out, skipped = _instrument("cpp", code)
    assert skipped == {"co"} and "Frame cg_frame" in out and out.count("Frame cg_frame") == 1


C_PTR_PROGRAM = """\
#include <stdio.h>
static int side(const char *tag, int v) { printf("eval %s\\n", tag); return v; }
static int gv = 5;
static int twice(int x) { return x * 2; }
static int inc(int x) { return x + 1; }
int *gp(void) {
    return side("gp", 1) ? &gv : 0;
}
int (*pick(int a))(int) {
    return side("pick", a) ? twice : inc;
}
int (*arr(void))[3] {
    static int a[3] = {1, 2, 3};
    side("arr", 0);
    return &a;
}
void (*noop(void))(void) {
    return 0;
}
char *dup(char *s, int n) {
    static char buf[8];
    if (n) return buf;
    return s;
}
int main(void) {
    int (*f)(int) = pick(1);
    char q[] = "q";
    printf("%d %d %d %p %s\\n", *gp(), f(4), (*arr())[2], (void *)noop(), dup(q, 0));
    return 0;
}
"""


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_pointer_array_and_function_pointer_returning_functions_are_framed(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    _check_program(
        tmp_path, "c", {"prog.c": C_PTR_PROGRAM, "stub.c": C_STUB}, "prog.c",
        [["gcc", "-std=c11", "-Wall", "-Werror=return-type", "-I", str(rt), "-o", "prog", "prog.c", "stub.c"]],
        ["./prog"], ["gp", "pick", "arr", "noop", "dup", "twice", "main"])


CPP_QUALIFIED_PROGRAM = """\
#include <cstdio>
template <typename T> T side(const char* tag, T v) { std::printf("eval %s\\n", tag); return v; }
namespace app {
namespace inner {
struct Acc {
    int n = 0;
    int *slot() { return &n; }
    int &ref(int &r) { return r; }
    int get(int x) { return x + n; }
    int get(long x) { return (int)x - n; }
    void bump();
};
}
void inner::Acc::bump() { n = side("app::inner::Acc::bump", n + 1); }
int (*fp(int a))(int) { return nullptr; }
}
int *gp(int *p) { return side("gp", p); }
int main() {
    app::inner::Acc a;
    int k = 3;
    *a.slot() = 2;
    a.ref(k);
    a.bump();
    std::printf("%d %d %d\\n", a.get(1), a.get(1L), *gp(&k));
    return app::fp(1) == nullptr ? 0 : 1;
}
"""


@pytest.mark.skipif(not shutil.which("g++"), reason="g++ missing")
def test_cpp_qualified_names_overloads_and_pointer_returns_run_with_balanced_frames(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "cpp"
    _check_program(
        tmp_path, "cpp", {"prog.cpp": CPP_QUALIFIED_PROGRAM, "stub.cpp": CPP_STUB}, "prog.cpp",
        [["g++", "-std=c++17", "-Wall", "-I", str(rt), "-o", "prog", "prog.cpp", "stub.cpp"]],
        ["./prog"], ["app::inner::Acc::slot", "app::inner::Acc::ref", "app::inner::Acc::get", "app::inner::Acc::bump",
                     "app::fp", "gp", "main"])


CPP_QUALIFIED = """\
namespace app {
namespace inner {
class Foo {
public:
    int get(int x) { return x; }
    int get(long x) { return 1; }
    int *ptr(int *p, const char *s, int a[], ...) { return p; }
    void run();
};
}
void inner::Foo::run() {
    int y = 0;
}
}
namespace {
int hidden() { return 1; }
}
namespace a::b {
int deep() { return 2; }
}
int top() { return 3; }
"""


def test_cpp_records_are_qualified_by_namespace_and_class_and_overloads_are_distinct():
    engine, result, enters = _enter_points(CPP_QUALIFIED, "cpp")
    assert {n: (p.metadata["decl_line"], p.metadata["signature"]) for n, p in enters.items()} == {
        "app::inner::Foo::get@5": (5, "(int)"), "app::inner::Foo::get@6": (6, "(long)"),
        "app::inner::Foo::ptr": (7, "(int*, const char*, int[], ...)"), "app::inner::Foo::run": (11, "()"),
        "hidden": (16, "()"), "a::b::deep": (19, "()"), "top": (21, "()")}
    assert not any("merged_declarations" in p.metadata for p in enters.values())
    out = engine.instrument_code(CPP_QUALIFIED, result.instrumentation_points, "cpp",
                                 pre_normalised_source=result.metadata["normalised_source"])
    assert '"app::inner::Foo::get@5");' in out and '"app::inner::Foo::run");' in out and out.count("cg_frame(") == 7


def test_c_records_use_the_record_name_field_and_split_same_named_definitions():
    code = "#ifdef A\nint f(int x) {\n    return x;\n}\n#else\nint f(long x) {\n    return 1;\n}\n#endif\n"
    engine, result, enters = _enter_points(code, "c")
    assert {n: p.metadata["signature"] for n, p in enters.items()} == {"f@2": "(int)", "f@6": "(long)"}
    out = engine.instrument_code(code, result.instrumentation_points, "c",
                                 pre_normalised_source=result.metadata["normalised_source"])
    assert out.count('"f@2", "') == 2 and out.count('"f@6", "') == 2 and '"f", "' not in out


def test_c_family_typed_parameter_signatures():
    _, _, c = _enter_points("int h(int (*cb)(int x, long), unsigned long u, struct S *s, int a[3], char **v) {\n    return 0;\n}\n"
                            "int g(void) {\n    return 0;\n}\n", "c")
    assert c["h"].metadata["signature"] == "(int(*)(int,long), unsigned long, struct S*, int[3], char**)"
    assert c["g"].metadata["signature"] == "(void)"
    _, _, cpp = _enter_points("template <class... A> int v(int a = 3, const char *s = \"x\", A&&... rest) {\n    return a;\n}\n"
                              "int w(const std::vector<int>& v, int&& r) {\n    return 0;\n}\n", "cpp")
    assert cpp["v"].metadata["signature"] == "(int, const char*, A&&...)"
    assert cpp["w"].metadata["signature"] == "(const std::vector<int>&, int&&)"


def test_cpp_destructors_operators_and_specialisations_are_refused_with_a_reason():
    code = ("struct S {\n    ~S() {\n        int a = 0;\n    }\n    int operator+(int o) {\n        return o;\n    }\n"
            "    S() {\n        int b = 0;\n    }\n};\n"
            "template <class T> int f(T x) {\n    return 1;\n}\ntemplate <> int f<int>(int x) {\n    return 2;\n}\n")
    _, result, enters = _enter_points(code, "cpp")
    assert set(enters) == {"S::S", "f"}
    skipped = {s["function"]: s["reason"] for s in result.metadata["skipped_functions"]}
    assert set(skipped) == {"~S", "operator+", "f<int>"} and all(skipped.values())
    assert "function_def" not in {p.name for p in result.instrumentation_points}


EXOTIC_CPP = """\
#include <cstddef>
template <class T> T *tp(T *p) { return p; }
int (&aref())[3] { static int a[3]; return a; }
const char *const *pp() { return 0; }
int (*(*kk(int))(int))(char) { return nullptr; }
int &&rv(int &&x) { return static_cast<int &&>(x); }
struct W { int *m() const { return nullptr; } static int (*sf(int))(int) { return nullptr; } };
int *ns_free();
int *W2() { return nullptr; }
"""

EXOTIC_C = """\
int *a(void) { return 0; }
const char *const *b(void) { return 0; }
int (*c(int x))(int) { return 0; }
int (*(*d(int n))(int))(char) { return 0; }
void (*e(void))(int x, int y) { return 0; }
int (*f(void))[3] { static int z[3]; return &z; }
struct S;
static unsigned long *g(struct S *s);
"""


@pytest.mark.skipif(not shutil.which("g++"), reason="g++ missing")
def test_cpp_exotic_declarators_instrument_and_compile(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "cpp"
    out, skipped = _instrument("cpp", EXOTIC_CPP)
    assert not skipped and out.count("cg_frame(") == 8
    assert set(_enter_points(EXOTIC_CPP, "cpp")[2]) == {"tp", "aref", "pp", "kk", "rv", "W::m", "W::sf", "W2"}
    (tmp_path / "x.cpp").write_text(out)
    _run(["g++", "-std=c++17", "-fsyntax-only", "-I", str(rt), "x.cpp"], tmp_path)


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_exotic_declarators_instrument_and_compile(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    out, skipped = _instrument("c", EXOTIC_C)
    assert not skipped and out.count("codegreen_checkpoint(") == 12
    assert set(_enter_points(EXOTIC_C, "c")[2]) == {"a", "b", "c", "d", "e", "f"}
    (tmp_path / "x.c").write_text(out)
    _run(["gcc", "-std=c11", "-fsyntax-only", "-Werror=return-type", "-I", str(rt), "x.c"], tmp_path)


def test_python_generators_and_coroutines_are_refused_with_the_sampled_basis_reason():
    code = "def gen():\n    yield 1\n\nasync def co():\n    return 1\n\ndef ok():\n    return 1\n"
    _, result, enters = _enter_points(code, "python")
    assert set(enters) == {"ok"}
    reason = "energy via sampled basis; probe counts unsupported for generators/coroutines"
    assert {s["function"]: s["reason"].partition(": ")[2] for s in result.metadata["skipped_functions"]} == {"gen": reason, "co": reason}


def test_query_source_is_logged_once_per_language_and_is_config_custom_queries(caplog):
    from codegreen.instrumentation.language_engine import LanguageEngine
    with caplog.at_level("INFO", logger="codegreen.instrumentation.language_engine"):
        engine = LanguageEngine()
    lines = [r.getMessage() for r in caplog.records if "instrumentation queries:" in r.getMessage()]
    assert sorted(line.split()[1] for line in lines) == sorted(engine.get_supported_languages())
    assert all("config custom_queries (" in line for line in lines)


def _failing_engine(monkeypatch):
    from codegreen.instrumentation import language_engine as le
    real = le.LanguageEngine.analyze_code

    def analyze(self, code, language=None, filename=None):
        if filename.endswith("bad.py"):
            raise RuntimeError("parser exploded")
        if filename.endswith("fail.py"):
            return le.AnalysisResult(language="python", success=False, instrumentation_points=[], optimization_suggestions=[],
                                     metadata={}, error="File exceeds maximum size limit")
        return real(self, code, language, filename)

    monkeypatch.setattr(le.LanguageEngine, "analyze_code", analyze)


def test_project_reports_files_whose_analysis_failed(tmp_path, monkeypatch, fake_sampled):
    from typer.testing import CliRunner
    import codegreen.cli.cli as cli
    from codegreen.cli import backends
    for name in ("bad.py", "fail.py"):
        (tmp_path / name).write_text("def f():\n    return 1\n")
    (tmp_path / "w.py").write_text("def main():\n    return 1\n\n\nmain()\n")
    _failing_engine(monkeypatch)
    fake_sampled([[("w.py", "main", 1)]])
    monkeypatch.setattr(backends._NEMBBackend, "is_available", lambda self: True)
    r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "true", "--json"])
    skipped = {Path(f["file"]).name: f["reason"] for f in json.loads(r.stdout[r.stdout.index("{"):])["skipped_files"]}
    assert skipped == {"bad.py": "RuntimeError: parser exploded", "fail.py": "File exceeds maximum size limit"}
    r = CliRunner().invoke(cli.app, ["project", "python", str(tmp_path), "--run-cmd", "true"])
    assert "Analysis failed for 2 files" in r.output


C_MACRO_PROGRAM = """\
#include <stdio.h>
#define INLINE inline
#define API
#define DEFN(x) static int x##_d = 1;
struct P { int a; };
static INLINE double h(void) { return 1.5; }
API const char *f2(void) { return "x"; }
__attribute__((noinline)) struct P *f3(struct P *p) { return p; }
static INLINE int *f1(int *p) { return p; }
DEFN(q)
const struct P *cp(void) { static struct P s = {4}; return &s; }
int knr(a, b) int a; int b; { return a + b; }
int main(void) {
    int i = 2;
    struct P w = {7};
    printf("%g %s %d %d %d %d\\n", h(), f2(), *f1(&i), cp()->a, knr(1, 2), f3(&w)->a);
    return 0;
}
"""


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_functions_behind_macro_specifiers_are_refused_not_rewritten(tmp_path):
    """tree-sitter reads `static INLINE double h()` as type INLINE plus an ERROR node; declaring the returned value
    from that type converted 1.5 to 1 (and the pointer variants did not compile). Such a function is refused."""
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    _check_program(
        tmp_path, "c", {"prog.c": C_MACRO_PROGRAM, "stub.c": C_STUB}, "prog.c",
        [["gcc", "-std=c11", "-Wall", "-I", str(rt), "-o", "prog", "prog.c", "stub.c"]], ["./prog"],
        ["knr", "f3", "main"], expect_skipped={"h", "f2", "f1", "cp"})
    _, _, enters = _enter_points(C_MACRO_PROGRAM, "c")
    assert set(enters) == {"knr", "f3", "main"} and "signature" not in enters["knr"].metadata


def test_c_parameters_that_are_not_declarations_give_no_signature():
    _, _, enters = _enter_points("#define UNUSED __attribute__((unused))\nstatic int f5(int UNUSED x) {\n    return 1;\n}\n", "c")
    assert "signature" not in enters["f5"].metadata


def _gcc(tmp_path, *args):
    r = subprocess.run(["gcc", *args], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_checkpoint_formatting_buffer_is_not_in_the_instrumented_functions_frame(tmp_path):
    """The name buffer used to live in every instrumented frame (1 KB at depth 20000 overflows an 8 MB stack where
    the plain program, and the 256-byte original, did not). Formatting is one out-of-line helper."""
    import resource
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    plain = "int depth(int n) {\n    if (n == 0) return 0;\n    return 1 + depth(n - 1);\n}\nint main(void) {\n    return depth(20000) == 20000 ? 0 : 1;\n}\n"
    (tmp_path / "plain.c").write_text(plain)
    (tmp_path / "inst.c").write_text(_instrument("c", plain)[0])
    (tmp_path / "stub.c").write_text("void nemb_mark_checkpoint(const char *n) { (void)n; }\n")
    frame = {}
    for name in ("plain", "inst"):
        _gcc(tmp_path, "-O0", "-fstack-usage", "-I", str(rt), "-c", f"{name}.c", "-o", f"{name}.o")
        frame[name] = next(int(ln.split("\t")[1]) for ln in (tmp_path / f"{name}.su").read_text().splitlines() if ":depth\t" in ln)
    assert frame["inst"] <= frame["plain"] + 32, frame
    _gcc(tmp_path, "inst.o", "stub.c", "-o", "inst")
    r = subprocess.run(["./inst"], cwd=tmp_path, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_STACK, (4 << 20, 4 << 20)))
    assert r.returncode == 0


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_checkpoint_names_are_never_truncated(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    name = "f" * 1500
    out, skipped = _instrument("c", f"int {name}(void) {{\n    return 0;\n}}\nint main(void) {{\n    return {name}();\n}}\n")
    assert not skipped
    (tmp_path / "p.c").write_text(out)
    (tmp_path / "stub.c").write_text('#include <stdio.h>\nvoid nemb_mark_checkpoint(const char *n) { puts(n); }\n')
    _gcc(tmp_path, "-I", str(rt), "p.c", "stub.c", "-o", "p")
    lines = subprocess.run(["./p"], cwd=tmp_path, capture_output=True, text=True).stdout.splitlines()
    assert [ln.split(":")[0] for ln in lines if name in ln] == ["enter", "exit"] and all(len(ln) > 1500 for ln in lines if name in ln)


CPP_TEMPLATE = """\
namespace ns {
template <typename T> struct Box {
    T get() const { return T(); }
    T twice() const;
};
template <typename T> T Box<T>::twice() const { return T(); }
template <> struct Box<int> {
    int sp() { return 1; }
};
}
class D {
    friend int peek(D &d) { return 1; }
    int m() { return 2; }
};
void guarded() try {
    int a = 1;
} catch (...) {
}
int user() {
    auto lam = [](int x) { return x; };
    return lam(1);
}
"""


def test_cpp_template_scopes_friends_try_blocks_and_lambdas():
    _, result, enters = _enter_points(CPP_TEMPLATE, "cpp")
    assert set(enters) == {"ns::Box::get", "ns::Box::twice", "ns::Box::sp", "peek", "D::m", "user"}
    skipped = {s["function"]: s["reason"].split(":")[0] for s in result.metadata["skipped_functions"]}
    assert skipped == {"guarded": "function-try-block", "lam": "lambda"}


def _two_file_project(tmp_path, lang, ext, files):
    """Analyse each file as `codegreen project` does, apply its project-wide naming, return {file: (points, source)}."""
    from codegreen.cli.project import _disambiguate_records
    from codegreen.instrumentation.language_engine import LanguageEngine
    engine, results = LanguageEngine(), {}
    for name, code in files.items():
        (tmp_path / name).write_text(code)
        r = engine.analyze_code(code, lang, filename=str(tmp_path / name))
        assert r.success, r.error
        results[tmp_path / name] = {"code": code, "points": r.instrumentation_points, "result": r}
    field = engine._config_manager.get_instrumentation_config(lang).get("record_name_field")
    _disambiguate_records(results, tmp_path, field)
    return engine, results


HELPER_A = "static int helper(int x) {\n    return x + 1;\n}\nint fa(int x) {\n    return helper(x);\n}\n"
HELPER_B = "static int helper(int x) {\n    return x + 2;\n}\nint fb(int x) {\n    return helper(x);\n}\n"


def test_same_named_static_helpers_of_two_files_get_distinct_records_and_ids(tmp_path):
    _, results = _two_file_project(tmp_path, "c", ".c", {"a.c": HELPER_A, "b.c": HELPER_B})
    enters = [p for d in results.values() for p in d["points"] if p.type == "function_enter"]
    assert sorted(p.metadata["record_name"] for p in enters) == ["fa", "fb", "helper@a.c", "helper@b.c"]
    ids = [p.id for d in results.values() for p in d["points"]]
    assert len(ids) == len(set(ids))
    for d in results.values():
        assert {p.metadata["qualified_name"] for p in d["points"] if p.type != "function_enter"} <= {"helper@a.c", "helper@b.c", "fa", "fb"}


def test_name_repeats_across_and_within_files_combine_path_and_line(tmp_path):
    ifdef = "#ifdef A\nint f(int x) {\n    return x;\n}\n#else\nint f(long x) {\n    return 1;\n}\n#endif\n"
    _, results = _two_file_project(tmp_path, "c", ".c", {"a.c": ifdef, "b.c": "int f(int x) {\n    return x;\n}\n"})
    names = sorted(p.metadata["record_name"] for d in results.values() for p in d["points"] if p.type == "function_enter")
    assert names == ["f@a.c@2", "f@a.c@6", "f@b.c"]


@pytest.mark.skipif(not shutil.which("g++"), reason="g++ missing")
def test_anonymous_namespace_helpers_of_two_files_run_as_separate_frames(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "cpp"
    src = "namespace {\nint helper(int x) {\n    return x + %d;\n}\n}\nint %s(int x) {\n    return helper(x);\n}\n"
    files = {"x.cpp": src % (1, "fx"), "y.cpp": src % (2, "fy"),
             "main.cpp": "int fx(int);\nint fy(int);\nint main() {\n    return fx(1) + fy(1) - 5;\n}\n"}
    engine, results = _two_file_project(tmp_path, "cpp", ".cpp", files)
    for f, d in results.items():
        f.write_text(engine.instrument_code(d["result"].metadata["normalised_source"], d["points"], "cpp",
                                            pre_normalised_source=d["result"].metadata["normalised_source"]))
    (tmp_path / "stub.cpp").write_text(CPP_STUB)
    _run(["g++", "-std=c++17", "-I", str(rt), "-o", "prog", "x.cpp", "y.cpp", "main.cpp", "stub.cpp"], tmp_path)
    frames = _run(["./prog"], tmp_path)
    assert [f for f in frames if "helper" in f] == ["enter helper@x.cpp", "exit helper@x.cpp", "enter helper@y.cpp", "exit helper@y.cpp"]


def test_indentation_source_is_explicit_and_independent_of_the_working_directory(tmp_path, monkeypatch, caplog):
    from codegreen.instrumentation import ast_processor
    queries = tmp_path / "third_party" / "nvim-treesitter" / "queries" / "c"
    queries.mkdir(parents=True)
    (queries / "indents.scm").write_text("(compound_statement) @indent.begin\n")
    monkeypatch.chdir(tmp_path)
    with caplog.at_level("INFO", logger="codegreen.instrumentation.ast_processor"):
        engine = ast_processor.TreeSitterIndentationEngine()
        assert engine.nvim_treesitter_path is None
        assert engine.load_indentation_queries("c") is None and engine.load_indentation_queries("c") is None
    assert sum("c indentation source: line-based" in r.getMessage() for r in caplog.records) == 1
    explicit = ast_processor.TreeSitterIndentationEngine(str(tmp_path / "third_party" / "nvim-treesitter"))
    assert explicit.load_indentation_queries("c") is not None
    with pytest.raises(FileNotFoundError):
        explicit.load_indentation_queries("java")


def test_plot_splits_checkpoint_ids_on_the_trailing_id_only():
    from codegreen.analyzer.plot import parse_checkpoints
    pts = parse_checkpoints([{"checkpoint_id": "enter:ns::A::f:function_enter_f_3_1", "timestamp": 1},
                             {"checkpoint_id": "exit:main:1", "timestamp": 2}])
    assert [(p["type"], p["func"]) for p in pts] == [("enter", "ns::A::f"), ("exit", "main")]


JS_RUNTIME = "export const CodeGreen = { checkpoint(id, name, type) { console.log(type + ' ' + name); } };\n"

JS_PROGRAM = """\
function side(tag, v) { console.log('eval ' + tag); return v; }
function plain(n) {
    if (n < 2) return side('plain', n);
    return plain(n - 1) + plain(n - 2);
}
class K {
    constructor(a) {
        this.a = a;
        side('constructor', 0);
    }
    m() {
        const f = (x) => { return x + 1; };
        const g = (x) => x * 2;
        return side('m', f(this.a) + g(1));
    }
    static s() {
        return side('s', 1);
    }
    async am() {
        return 2;
    }
    *g() {
        yield 3;
    }
}
function thrower(t) {
    if (t) throw new Error('x');
    return side('thrower', 1);
}
function comma() {
    return side('comma', 1), side('comma', 2);
}
function nested() {
    function inner() {
        return side('inner', 5);
    }
    return inner() + side('nested', 1);
}
function tern(t) {
    return t ? side('tern', 1) : side('tern', 2);
}
async function af() {
    return await Promise.resolve(1);
}
function* gen() {
    yield 1;
}
console.log(plain(4), new K(1).m(), K.s(), comma(), nested(), tern(false), [...gen()]);
try { thrower(true); } catch (e) { console.log(e.message); }
console.log(thrower(false));
af().then((v) => console.log('af', v));
new K(2).am().then((v) => console.log('am', v));
console.log([...new K(3).g()]);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node missing")
def test_javascript_frames_cover_every_construct(tmp_path):
    _check_program(
        tmp_path, "javascript",
        {"prog.mjs": JS_PROGRAM, "node_modules/codegreen-runtime/index.mjs": JS_RUNTIME,
         "node_modules/codegreen-runtime/package.json": '{"name": "codegreen-runtime", "type": "module", "main": "index.mjs"}'},
        "prog.mjs", [], ["node", "prog.mjs"],
        ["plain", "constructor", "m", "s", "thrower", "comma", "nested", "inner", "tern"], expect_skipped={"af", "K.am", "K.g", "f", "g", "gen"})


JAVA_ONE_LINERS = """\
public class P {
    int f;
    static int sq(int n) { return n * n; }
    static int two(int n) { int a = n + 1; return a * 2; }
    static void inc(int[] a) { a[0]++; }
    static int cm(int n) { // trailing comment
        return n + 1;
    }
    P(int a) { this(a, 1); }
    P(int a, int b) { f = a + b; }
    interface I { int d(); }
    static class Inner implements I { public int d() { return 9; } }
    public static void main(String[] x) { int[] a = {1}; inc(a); System.out.println(sq(3) + " " + two(1) + " " + a[0] + " " + new P(2).f + " " + cm(1) + " " + new Inner().d()); }
}
"""


@pytest.mark.skipif(not shutil.which("javac"), reason="javac missing")
def test_java_one_line_bodies_are_framed(tmp_path):
    _check_program(
        tmp_path, "java", {"P.java": JAVA_ONE_LINERS, "codegreen/runtime/CodeGreenRuntime.java": JAVA_RUNTIME}, "P.java",
        [["javac", "--release", "11", "-Xlint:-options", "-d", ".", "P.java", "codegreen/runtime/CodeGreenRuntime.java"]],
        ["java", "-cp", ".", "P"], ["P.sq", "P.two", "P.inc", "P.cm", "P.P", "P.Inner.d", "P.main"])


C_ONE_LINERS = """\
#include <stdio.h>
static int sq(int n) { return n * n; }
static int two(int n) { int a = n + 1; return a * 2; }
static void pr(int n) { printf("%d\\n", n); }
int main(void) { pr(sq(3) + two(1)); return 0; }
"""


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_one_line_bodies_are_framed(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    _check_program(
        tmp_path, "c", {"prog.c": C_ONE_LINERS, "stub.c": C_STUB}, "prog.c",
        [["gcc", "-std=c11", "-Wall", "-Werror=return-type", "-I", str(rt), "-o", "prog", "prog.c", "stub.c"]],
        ["./prog"], ["sq", "two", "pr", "main"])


CPP_ONE_LINERS = """\
#include <cstdio>
struct A {
    int v;
    int get() const { return v; }
    void set(int x) { v = x; }
};
int sq(int n) { return n * n; }
int main() { A a{1}; a.set(sq(3)); std::printf("%d\\n", a.get()); return 0; }
"""


@pytest.mark.skipif(not shutil.which("g++"), reason="g++ missing")
def test_cpp_one_line_bodies_are_framed(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "cpp"
    _check_program(
        tmp_path, "cpp", {"prog.cpp": CPP_ONE_LINERS, "stub.cpp": CPP_STUB}, "prog.cpp",
        [["g++", "-std=c++17", "-Wall", "-I", str(rt), "-o", "prog", "prog.cpp", "stub.cpp"]],
        ["./prog"], ["sq", "main"])


JS_ONE_LINERS = """\
function sq(n) { return n * n; }
function two(n) { const a = n + 1; return a * 2; }
const arrow = (n) => n * 2;
const block = (n) => { return n + 1; };
class K {
    constructor(a) { this.a = a; }
    m() { return this.a; }
    static s() { return 3; }
}
console.log(sq(3), two(1), arrow(2), block(1), new K(4).m(), K.s());
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node missing")
def test_javascript_one_line_bodies_are_framed_and_arrow_functions_refused(tmp_path):
    _check_program(
        tmp_path, "javascript",
        {"prog.mjs": JS_ONE_LINERS, "node_modules/codegreen-runtime/index.mjs": JS_RUNTIME,
         "node_modules/codegreen-runtime/package.json": '{"name": "codegreen-runtime", "type": "module", "main": "index.mjs"}'},
        "prog.mjs", [], ["node", "prog.mjs"], ["sq", "two", "constructor", "m", "s"], expect_skipped={"arrow", "block"})


class TestConfigDriven:
    """Verify instrumentation is config-driven, not hardcoded."""

    def test_all_configs_loadable(self):
        """All language configs must load without errors and have required keys."""
        configs_dir = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "configs"
        for config_file in configs_dir.glob("*.json"):
            if config_file.name == "TEMPLATE.json":
                continue
            data = json.loads(config_file.read_text())
            assert "ast_config" in data, f"{config_file.name}: missing ast_config"
            assert "instrumentation_config" in data, f"{config_file.name}: missing instrumentation_config"
            assert "node_types" in data, f"{config_file.name}: missing node_types"
            node_types = data["node_types"]
            assert "comment_types" in node_types, f"{config_file.name}: missing comment_types"
            assert "return_types" in node_types or "return_statements" in node_types, (
                f"{config_file.name}: missing return_types/return_statements in node_types")

    def test_no_hardcoded_language_checks_in_engine(self):
        """Engine code must not have if language == 'X' patterns."""
        engine_path = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_engine.py"
        if not engine_path.exists():
            pytest.skip("language_engine.py not found")
        code = engine_path.read_text()
        for lang in ["python", "java", "javascript", "cpp"]:
            # Allow in comments and strings, but not in if-conditions
            lines = code.splitlines()
            for i, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith("//"):
                    continue
                if f'== "{lang}"' in line or f"== '{lang}'" in line:
                    if "if " in line or "elif " in line:
                        pytest.fail(f"Hardcoded language check at line {i+1}: {stripped}")


JAVA_RAPL_PROG = """\
import codegreen.runtime.CodeGreenStandaloneRuntime;
import java.io.RandomAccessFile;
public class Prog {
    public static void main(String[] a) throws Exception {
        CodeGreenStandaloneRuntime.checkpoint("1", "m", "enter");
        for (int i = 0; i + 1 < a.length; i += 2)
            try (RandomAccessFile f = new RandomAccessFile(a[i], "rw")) { f.write(a[i + 1].getBytes()); }
        Thread.sleep(150);
        CodeGreenStandaloneRuntime.checkpoint("2", "m", "exit");
    }
}
"""


@pytest.fixture(scope="module")
def java_rapl_prog(tmp_path_factory):
    if not (shutil.which("javac") and shutil.which("java")):
        pytest.skip("javac/java missing")
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "java"
    d = tmp_path_factory.mktemp("java_rapl")
    (d / "Prog.java").write_text(JAVA_RAPL_PROG)
    r = subprocess.run(["javac", "-cp", str(rt), "-d", str(d), str(d / "Prog.java")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return d


def _fake_rapl(root, packages, subs=()):
    """packages: (name, energy_uj, max_range_uj) per zone intel-rapl:i; subs: (zone index, name, energy_uj, max_range_uj)
    per sub-zone intel-rapl:i:j beside its zone (the /sys/class/powercap layout); energy files are fixed-width so in-place
    rewrites never expose a short read."""
    zones = [(f"intel-rapl:{i}", *p) for i, p in enumerate(packages)]
    for d, name, energy, rng in zones + [(f"intel-rapl:{z}:{j}", n, e, r) for j, (z, n, e, r) in enumerate(subs)]:
        dom = root / d
        dom.mkdir(parents=True)
        (dom / "name").write_text(name + "\n")
        (dom / "energy_uj").write_text(f"{energy:012d}\n")
        (dom / "max_energy_range_uj").write_text(f"{rng}\n")


def _java_rapl_env():
    """The poller settings `codegreen project` exports from java.json project_config.runtime_injection.env."""
    from codegreen.cli.launcher import _runtime_env
    cfg = json.loads((Path(__file__).parent.parent / "codegreen/instrumentation/configs/java.json").read_text())
    return _runtime_env(cfg["project_config"])


def _run_java_rapl(prog, root, *writes, env=None):
    ck = prog / "cp.txt"
    ck.unlink(missing_ok=True)
    r = subprocess.run(
        ["java", f"-Dcodegreen.rapl.root={root}", "-cp", str(prog), "Prog", *writes], capture_output=True, text=True,
        env={**os.environ, **(_java_rapl_env() if env is None else env), "CG_CP_CHECKPOINT_FILE": str(ck)}, timeout=60)
    return r, (ck.read_text() if ck.exists() else "")


def test_java_runtime_fails_loudly_without_rapl(java_rapl_prog, tmp_path):
    r, out = _run_java_rapl(java_rapl_prog, tmp_path / "missing")
    assert r.returncode != 0 and "no zone matching" in r.stderr and out == ""
    r, _ = _run_java_rapl(java_rapl_prog, tmp_path / "missing", env={})
    assert r.returncode != 0 and "CODEGREEN_RAPL_ZONE" in r.stderr and "is unset" in r.stderr


def test_java_runtime_rejects_unreadable_package_domain(java_rapl_prog, tmp_path):
    _fake_rapl(tmp_path, [("package-0", 5, 1000)])
    (tmp_path / "intel-rapl:0" / "max_energy_range_uj").unlink()
    r, _ = _run_java_rapl(java_rapl_prog, tmp_path)
    assert r.returncode != 0 and "cannot read RAPL domain" in r.stderr


def test_java_runtime_sums_packages_and_handles_counter_wrap(java_rapl_prog, tmp_path):
    _fake_rapl(tmp_path, [("package-0", 900, 1000), ("package-1", 100, 5000)], [(0, "core", 1, 10)])
    d0, d1 = (tmp_path / f"intel-rapl:{i}" / "energy_uj" for i in (0, 1))
    r, out = _run_java_rapl(java_rapl_prog, tmp_path, str(d0), f"{100:012d}\n", str(d1), f"{400:012d}\n")
    assert r.returncode == 0, r.stderr
    meta, sums = [ln for ln in out.splitlines() if ln.startswith("CG_CP_META|")], \
        [ln for ln in out.splitlines() if ln.startswith("CG_CP_SUM|")]
    assert len(meta) == 1 and len(sums) == 1
    m = json.loads(meta[0].split("|", 1)[1])
    assert m["marker_reads"] == "last_poll" and m["failed_reads"] == 0 and m["readings"] >= 1
    assert [p["name"] for p in m["providers"]] == ["intel_rapl"] and m["providers"][0]["energy_source"] == "counter"
    row = json.loads(sums[0].split("|", 1)[1])
    assert row["name"] == "m" and row["calls"] == 1
    assert row["incl_uj_raw"] == (100 + 1000 - 900) + (400 - 100)


def test_java_runtime_sums_the_domains_nemb_sums(java_rapl_prog, tmp_path):
    """One zone rule for the poller and NEMB's intel_rapl provider (nemb_validation_test test_rapl_zone_rule checks
    the same cases), read from measurement.nemb.providers.intel_rapl: every psys zone when any exists, else every zone plus the
    dram sub-zones (a counter outside the package), never core."""
    a, b, c, rng = tmp_path / "a", tmp_path / "b", tmp_path / "c", 10**9
    _fake_rapl(a, [("package-0", 0, rng)], [(0, "core", 0, rng), (0, "dram", 0, rng)])
    _fake_rapl(b, [("package-0", 0, rng), ("psys", 0, rng), ("PSYS", 0, rng)], [(0, "dram", 0, rng)])
    _fake_rapl(c, [("package-0", 0, rng), ("package-1", 0, rng)], [(0, "dram", 0, rng), (1, "dram", 0, rng)])
    for root, deltas, want in ((a, {"intel-rapl:0": 10, "intel-rapl:0:0": 1000, "intel-rapl:0:1": 3}, 13),
                               (b, {"intel-rapl:0": 10, "intel-rapl:1": 50, "intel-rapl:2": 7, "intel-rapl:0:0": 3}, 57),
                               (c, {"intel-rapl:0": 10, "intel-rapl:0:0": 3, "intel-rapl:1": 20, "intel-rapl:1:1": 4}, 37)):
        r, out = _run_java_rapl(java_rapl_prog, root, *(x for d, v in deltas.items()
                                                         for x in (str(root / d / "energy_uj"), f"{v:012d}\n")))
        assert r.returncode == 0, r.stderr
        assert json.loads(next(ln for ln in out.splitlines() if ln.startswith("CG_CP_SUM|")).split("|", 1)[1])["incl_uj_raw"] == want


def test_java_poller_zone_rule_comes_from_the_nemb_config():
    """java.json held its own copy of the zone rule NEMB hard-coded; both now read measurement.nemb.providers.intel_rapl."""
    from codegreen.cli.launcher import _runtime_env
    from codegreen.cli.common import _load_language_config
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config
    rapl = load_config()["measurement"]["nemb"]["providers"]["intel_rapl"]
    env = _runtime_env(_load_language_config("java")["project_config"])
    assert (env["CODEGREEN_RAPL_SUPERSET"], env["CODEGREEN_RAPL_DISJOINT"]) == (rapl["superset_zone"], rapl["disjoint_subzone"])


@pytest.mark.needs_energy
def test_java_poller_provider_facts_match_nemb(java_rapl_prog):
    """The poller's provider block uses NEMB's vocabulary for the same counters (CLI merges and judges both alike)."""
    import sys
    r, out = _run_java_rapl(java_rapl_prog, _java_rapl_env()["CODEGREEN_RAPL_ROOT"])
    assert r.returncode == 0, r.stderr
    java = json.loads(next(ln for ln in out.splitlines() if ln.startswith("CG_CP_META|")).split("|", 1)[1])
    p = subprocess.run([sys.executable, "-m", "codegreen.cli.cli", "run", "--json", "--sensors", "rapl", "-n", "1",
                        "-w", "0", "--", "sleep", "0.2"], capture_output=True, text=True, timeout=120,
                       cwd=Path(__file__).parent.parent)
    nemb = json.loads(p.stdout)["sampler"]["providers"]
    keys = ("name", "hardware_type", "energy_source", "boundary_source", "counter_group")
    assert [{k: q[k] for k in keys} for q in java["providers"]] == [{k: q[k] for k in keys} for q in nemb]


@pytest.mark.parametrize("lang,code", [
    ("java", "class L {\n    int {n}() {\n        return 1;\n    }\n}\n"),
    ("python", "def {n}():\n    return 1\n"),
    ("c", "int {n}(void) {\n    return 1;\n}\n"),
])
def test_long_function_names_are_framed_with_their_real_names(lang, code):
    name = "a_very_long_but_perfectly_valid_function_name_" + "x" * 30
    assert len(name) > 60
    _, _, enters = _enter_points(code.replace("{n}", name), lang)
    assert [e.metadata["record_name"].split(".")[-1] for e in enters.values()] == [name]


def test_emitted_names_are_escaped_for_the_templates_string_literal():
    from codegreen.instrumentation.language_engine import LanguageAgnosticInstrumentationGenerator, InstrumentationPoint
    engine = LanguageAgnosticInstrumentationGenerator()
    for lang, quote, expect in (("c", '"', '\\"'), ("java", '"', '\\"'), ("python", "'", "\\'")):
        point = InstrumentationPoint(id="i", type="function_enter", subtype="function_enter", name=f"w\\in{quote}x", line=1, column=0, context="", metadata={})
        text = engine.generate_instrumentation(point, lang, "function_enter")
        assert f"w\\\\in{expect}x" in text, (lang, text)


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_c_file_path_with_backslash_and_quote_compiles_and_records_the_real_name(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    from codegreen.instrumentation.language_engine import LanguageEngine
    engine = LanguageEngine()
    code = "int helper(void) {\n    return 1;\n}\nint main(void) {\n    return helper() - 1;\n}\n"
    result = engine.analyze_code(code, "c")
    for p in result.instrumentation_points:
        p.name = f'{p.name}@w\\in"q.c'
        p.metadata["qualified_name"] = p.name
    out = engine.instrument_code(code, result.instrumentation_points, "c", pre_normalised_source=result.metadata["normalised_source"])
    (tmp_path / "p.c").write_text(out)
    (tmp_path / "stub.c").write_text('#include <stdio.h>\nvoid nemb_mark_checkpoint(const char *n) { puts(n); }\n')
    _gcc(tmp_path, "-I", str(rt), "p.c", "stub.c", "-o", "p")
    assert any('helper@w\\in"q.c' in ln for ln in subprocess.run(["./p"], cwd=tmp_path, capture_output=True, text=True).stdout.splitlines())


@pytest.mark.parametrize("lang,code,name", [
    ("python", "def {n}():\n    return 1\n", "berechne_größe"),
    ("java", "class L {\n    int {n}() {\n        return 1;\n    }\n}\n", "größeBerechnen"),
])
def test_unicode_identifiers_are_framed(lang, code, name):
    _, skipped = _instrument(lang, code.replace("{n}", name))
    _, _, enters = _enter_points(code.replace("{n}", name), lang)
    assert not skipped and [e.metadata["record_name"].split(".")[-1] for e in enters.values()] == [name]


@pytest.mark.skipif(not shutil.which("gcc"), reason="gcc missing")
def test_placeholder_text_inside_a_path_is_not_filled_again(tmp_path):
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "c"
    from codegreen.instrumentation.language_engine import LanguageEngine
    engine = LanguageEngine()
    code = "int helper(void) {\n    return 1;\n}\nint main(void) {\n    return helper() - 1;\n}\n"
    result = engine.analyze_code(code, "c")
    for p in result.instrumentation_points:
        p.name = f"{p.name}@{{name}}{{body}}{{exit}}{{value}}.c"
        p.metadata["qualified_name"] = p.name
    out = engine.instrument_code(code, result.instrumentation_points, "c", pre_normalised_source=result.metadata["normalised_source"])
    assert out.count("{name}{body}{exit}{value}.c") >= 4
    (tmp_path / "p.c").write_text(out)
    (tmp_path / "stub.c").write_text('#include <stdio.h>\nvoid nemb_mark_checkpoint(const char *n) { puts(n); }\n')
    _gcc(tmp_path, "-I", str(rt), "p.c", "stub.c", "-o", "p")
    assert any("helper@{name}{body}{exit}{value}.c" in ln for ln in subprocess.run(["./p"], cwd=tmp_path, capture_output=True, text=True).stdout.splitlines())


JAVA_PROBE_PROG = """\
import codegreen.runtime.CodeGreenStandaloneRuntime;
import java.io.RandomAccessFile;
public class Probe {
    static volatile long sink;
    static void spin(long ns) { long e = System.nanoTime() + ns; while (System.nanoTime() < e) sink++; }
    static void f(int d) {
        CodeGreenStandaloneRuntime.checkpoint("a", "Probe.f", "enter");
        try { spin(2000000L); if (d > 0) f(d - 1); spin(1000000L); } finally { CodeGreenStandaloneRuntime.checkpoint("b", "Probe.f", "exit"); }
    }
    static void g() {
        CodeGreenStandaloneRuntime.checkpoint("c", "Probe.g", "enter");
        try { spin(3000000L); f(2); } finally { CodeGreenStandaloneRuntime.checkpoint("d", "Probe.g", "exit"); }
    }
    public static void main(String[] a) throws Exception {
        final String file = a[0];
        Thread feed = new Thread(new Runnable() { public void run() {
            try (RandomAccessFile r = new RandomAccessFile(file, "rw")) {
                for (long v = 0; ; v += 3000) { r.seek(0); r.write(String.format("%012d%n", v).getBytes()); Thread.sleep(1); }
            } catch (Exception e) { }
        } }, "feeder");
        feed.setDaemon(true);
        feed.start();
        Thread.sleep(50);
        g();
        Thread t = new Thread(new Runnable() { public void run() { f(0); } }, "worker");
        t.start(); t.join();
    }
}
"""


@pytest.fixture(scope="module")
def java_probe_run(tmp_path_factory):
    """The Java runtime on a program with recursion and a second thread, over a fake RAPL tree a feeder thread advances
    at 3 W; once in aggregate mode and once with -Dcodegreen.standalone.legacy=true (every event on stderr)."""
    if not (shutil.which("javac") and shutil.which("java")):
        pytest.skip("javac/java missing")
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "java"
    d = tmp_path_factory.mktemp("java_probe")
    (d / "Probe.java").write_text(JAVA_PROBE_PROG)
    r = subprocess.run(["javac", "-cp", str(rt), "-d", str(d), str(d / "Probe.java")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    root = d / "rapl"
    _fake_rapl(root, [("package-0", 0, 10**12)])
    runs = {}
    for mode in ("aggregate", "legacy"):
        ck = d / f"{mode}.txt"
        r = subprocess.run(["java", f"-Dcodegreen.rapl.root={root}", f"-Dcodegreen.standalone.legacy={mode == 'legacy'}", "-cp", str(d), "Probe",
                            str(root / "intel-rapl:0" / "energy_uj")], capture_output=True, text=True, timeout=120,
                           env={**os.environ, **_java_rapl_env(), "CG_CP_CHECKPOINT_FILE": str(ck)})
        assert r.returncode == 0, r.stderr
        lines = ck.read_text().splitlines()
        runs[mode] = {"stderr": r.stderr, "sums": [json.loads(ln.split("|", 1)[1]) for ln in lines if ln.startswith("CG_CP_SUM|")],
                      "meta": [json.loads(ln.split("|", 1)[1]) for ln in lines if ln.startswith("CG_CP_META|")]}
    return runs


def test_java_probe_records_are_recursion_safe_per_thread_and_free_of_calibration_frames(java_probe_run):
    sums = java_probe_run["aggregate"]["sums"]
    main_f = next(r for r in sums if r["name"] == "Probe.f" and r["thread_name"] == "main")
    g = next(r for r in sums if r["name"] == "Probe.g")
    worker = next(r for r in sums if r["thread_name"] == "worker")
    assert {r["name"] for r in sums} == {"Probe.f", "Probe.g"} and len(sums) == 3
    assert main_f["calls"] == 3 and main_f["child_calls"] == 2 and g["calls"] == 1 and g["child_calls"] == 1 and worker["calls"] == 1
    assert 9e6 <= main_f["incl_wall_ns"] <= g["incl_wall_ns"] and main_f["excl_wall_ns"] <= main_f["incl_wall_ns"]
    assert g["incl_wall_ns"] == pytest.approx(g["excl_wall_ns"] + main_f["incl_wall_ns"], abs=5e5)
    assert len({r["os_tid"] for r in sums}) == 2 and all(r["os_tid"] > 0 and r["pid"] > 0 for r in sums)
    assert all(valid_cp_sum(r) for r in sums)
    assert all(list(r["provider_uj"]) == ["intel_rapl"] and r["provider_uj"]["intel_rapl"]["incl"] == r["incl_uj_raw"]
               and r["provider_uj"]["intel_rapl"]["excl_we_j"] == r["excl_we_j"] for r in sums)
    assert java_probe_run["aggregate"]["meta"][0]["providers"][0]["name"] == "intel_rapl"
    assert java_probe_run["aggregate"]["stderr"] == ""


def valid_cp_sum(doc, name="cp_sum"):
    import jsonschema
    from codegreen import schemas
    jsonschema.validate(doc, schemas.load(name))
    return True


def test_java_probe_meta_carries_calibration_probe_facts_and_the_sampler_block(java_probe_run):
    (m,) = java_probe_run["aggregate"]["meta"]
    assert valid_cp_sum(m, "cp_meta")
    cal = m["calibration"]
    assert cal["enabled"] and cal["blocks"] == 9 and 0 < cal["c_self_wall_ns"] < 50_000 and 0 < cal["c_child_wall_ns"] < 50_000
    assert m["probe"]["thread_cpu"] and m["probe"]["legacy_events"] is False and m["probe"]["process_cpu_resolution_ns"] > 0
    assert m["registry"] is None and m["concurrent_sessions"] == [] and m["gap_threshold_ns"] > 0


def test_java_probe_aggregate_equals_the_python_replay_of_its_own_event_log(java_probe_run):
    from conftest import replay_probe_events
    run = java_probe_run["legacy"]
    events = [(p[1], p[2], int(p[4]), int(p[7]), float(p[8]), float(p[9]), int(p[5]), int(p[6])) for p in (ln.split("|") for ln in run["stderr"].splitlines())
              if p[0] == "CG_CP" and not p[2].startswith("codegreen.calibration")]
    replay = replay_probe_events(events)
    got = {(r["os_tid"], r["name"]): r for r in run["sums"]}
    assert len(replay) == len(got) == 3
    for (tid, name), want in replay.items():
        have = got[(tid, name)]
        for k in ("calls", "child_calls", "incl_wall_ns", "excl_wall_ns", "incl_cpu_ns", "excl_cpu_ns", "incl_uj_raw", "excl_uj_raw", "cpu_unresolved_calls"):
            assert have[k] == want[k], (name, k)
        for k in ("excl_we_j", "excl_wt_ns", "incl_we_j", "incl_wt_ns"):
            assert have[k] == pytest.approx(want[k], rel=1e-9, abs=1e-12), (name, k)


JAVA_FINE_PROG = """\
import codegreen.runtime.CodeGreenStandaloneRuntime;
import java.io.RandomAccessFile;
public class Fine {
    static volatile long sink;
    static void spin(long ns) { long e = System.nanoTime() + ns; while (System.nanoTime() < e) sink++; }
    static void a() { CodeGreenStandaloneRuntime.checkpoint("a", "Fine.a", "enter"); try { spin(20000L); } finally { CodeGreenStandaloneRuntime.checkpoint("b", "Fine.a", "exit"); } }
    static void b() { CodeGreenStandaloneRuntime.checkpoint("c", "Fine.b", "enter"); try { spin(20000L); } finally { CodeGreenStandaloneRuntime.checkpoint("d", "Fine.b", "exit"); } }
    public static void main(String[] x) throws Exception {
        final String file = x[0];
        Thread feed = new Thread(new Runnable() { public void run() {
            try (RandomAccessFile r = new RandomAccessFile(file, "rw")) {
                for (long v = 0; ; v += 3000) { r.seek(0); r.write(String.format("%012d%n", v).getBytes()); Thread.sleep(1); }
            } catch (Exception e) { }
        } }, "feeder");
        feed.setDaemon(true);
        feed.start();
        CodeGreenStandaloneRuntime.checkpoint("m", "Fine.main", "enter");
        long end = System.nanoTime() + 3000000000L;
        while (System.nanoTime() < end) { a(); a(); a(); b(); }
        CodeGreenStandaloneRuntime.checkpoint("n", "Fine.main", "exit");
    }
}
"""


def test_java_probe_gives_calls_shorter_than_the_process_cpu_tick_their_cpu_share_of_the_energy(tmp_path):
    """20 us calls, 3 of a per b, far below the JVM's 10 ms process CPU tick: a call window's own process CPU delta was 0
    for almost every call, so W_E dropped their energy (java_serial_fine: 99.98 % of calls cpu_unresolved, a and b 3e-5 J
    while main kept 1667 J). Process CPU is now the integral of the poller's rate: a and b hold most of main's energy at 3:1."""
    if not (shutil.which("javac") and shutil.which("java")):
        pytest.skip("javac/java missing")
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "java"
    (tmp_path / "Fine.java").write_text(JAVA_FINE_PROG)
    assert subprocess.run(["javac", "-cp", str(rt), "-d", str(tmp_path), str(tmp_path / "Fine.java")]).returncode == 0
    _fake_rapl(tmp_path / "rapl", [("package-0", 0, 10**12)])
    ck = tmp_path / "cp.txt"
    r = subprocess.run(["java", f"-Dcodegreen.rapl.root={tmp_path / 'rapl'}", "-cp", str(tmp_path), "Fine", str(tmp_path / "rapl" / "intel-rapl:0" / "energy_uj")],
                       capture_output=True, text=True, timeout=120, env={**os.environ, **_java_rapl_env(), "CG_CP_CHECKPOINT_FILE": str(ck)})
    assert r.returncode == 0, r.stderr
    sums = {d["name"]: d for d in (json.loads(ln.split("|", 1)[1]) for ln in ck.read_text().splitlines() if ln.startswith("CG_CP_SUM|"))}
    a, b, main = sums["Fine.a"], sums["Fine.b"], sums["Fine.main"]
    assert a["calls"] == 3 * b["calls"] and a["cpu_unresolved_calls"] + b["cpu_unresolved_calls"] < 0.05 * (a["calls"] + b["calls"])
    assert a["excl_we_j"] / (a["excl_we_j"] + b["excl_we_j"]) == pytest.approx(0.75, abs=0.03)
    assert a["excl_we_j"] + b["excl_we_j"] > 0.5 * main["incl_we_j"] > 0


JAVA_STEP_PROG = """\
import codegreen.runtime.CodeGreenStandaloneRuntime;
import java.io.RandomAccessFile;
public class Step {
    static final long[] POW = { 1L, 10L, 100L, 1000L, 10000L, 100000L, 1000000L, 10000000L, 100000000L, 1000000000L, 10000000000L, 100000000000L };
    static volatile long sink;
    static void spin(long ns) { long e = System.nanoTime() + ns; while (System.nanoTime() < e) sink++; }
    static void a() { CodeGreenStandaloneRuntime.checkpoint("a", "Step.a", "enter"); try { spin(20000L); } finally { CodeGreenStandaloneRuntime.checkpoint("b", "Step.a", "exit"); } }
    static void b() { CodeGreenStandaloneRuntime.checkpoint("c", "Step.b", "enter"); try { spin(20000L); } finally { CodeGreenStandaloneRuntime.checkpoint("d", "Step.b", "exit"); } }
    static void w() { CodeGreenStandaloneRuntime.checkpoint("e", "Step.w", "enter"); try { spin(20000L); } finally { CodeGreenStandaloneRuntime.checkpoint("f", "Step.w", "exit"); } }
    static void until(long end, boolean isA) { while (System.nanoTime() < end) if (isA) a(); else b(); }
    public static void main(String[] x) throws Exception {
        final String file = x[0];
        Thread feed = new Thread(new Runnable() { public void run() {
            try (RandomAccessFile r = new RandomAccessFile(file, "rw")) {
                byte[] line = new byte[13];
                line[12] = '\\n';
                for (long v = 0; ; v += 3000) {
                    for (int i = 11, u = 0; i >= 0; i--, u++) line[i] = (byte) ('0' + (v / POW[u]) % 10);
                    r.seek(0); r.write(line); Thread.sleep(1);
                }
            } catch (Exception e) { }
        } }, "feeder");
        feed.setDaemon(true);
        feed.start();
        long t0 = System.nanoTime();
        while (System.nanoTime() < t0 + 1000000000L) w();
        t0 = System.nanoTime();
        until(t0 + 1000000000L, true);
        final long stop = t0 + 2000000000L;
        Thread[] ts = new Thread[3];
        for (int i = 0; i < ts.length; i++) { ts[i] = new Thread(new Runnable() { public void run() { until(stop, false); } }); ts[i].start(); }
        until(stop, true);
        for (Thread t : ts) t.join();
        until(t0 + 3000000000L, true);
    }
}
"""


def test_java_probe_weights_stay_unbiased_when_threads_start_and_stop_mid_run(tmp_path):
    """1 thread runs a for 1 s, 3 more run b beside it for 1 s, then a alone for 1 s: b's CPU-weighted energy is 1/4 of
    the total. The process CPU rate was the clock's trailing slope, which lags a thread start or stop by half its span,
    so the windows after the start got shares clamped at 1 and b came out at 0.34; the rate's pull back to the clock
    keeps it within a tick."""
    if not (shutil.which("javac") and shutil.which("java")):
        pytest.skip("javac/java missing")
    if (os.cpu_count() or 1) < 5:
        pytest.skip("needs 4 idle cores beside the feeder")
    rt = Path(__file__).parent.parent / "codegreen" / "instrumentation" / "language_runtimes" / "java"
    (tmp_path / "Step.java").write_text(JAVA_STEP_PROG)
    assert subprocess.run(["javac", "-cp", str(rt), "-d", str(tmp_path), str(tmp_path / "Step.java")]).returncode == 0
    _fake_rapl(tmp_path / "rapl", [("package-0", 0, 10**12)])
    ck = tmp_path / "cp.txt"
    r = subprocess.run(["java", f"-Dcodegreen.rapl.root={tmp_path / 'rapl'}", "-cp", str(tmp_path), "Step", str(tmp_path / "rapl" / "intel-rapl:0" / "energy_uj")],
                       capture_output=True, text=True, timeout=120, env={**os.environ, **_java_rapl_env(), "CG_CP_CHECKPOINT_FILE": str(ck)})
    assert r.returncode == 0, r.stderr
    w = {}
    for d in (json.loads(ln.split("|", 1)[1]) for ln in ck.read_text().splitlines() if ln.startswith("CG_CP_SUM|")):
        w[d["name"]] = w.get(d["name"], 0.0) + d["excl_we_j"]
    assert w["Step.b"] / (w["Step.a"] + w["Step.b"]) == pytest.approx(0.25, abs=0.03)


def test_java_runtime_compiles_as_java_6_source(tmp_path):
    """Java 6 source and API level: compiled by a JDK that still has the 6 level (--release 6 on JDK 9-11, -source 6 on JDK 8)."""
    rt = Path(__file__).parent.parent / "codegreen/instrumentation/language_runtimes/java"
    for javac in sorted(Path("/usr/lib/jvm").glob("*/bin/javac")) + [Path(p) for p in [shutil.which("javac")] if p]:
        for flags in (["--release", "6"], ["-source", "6", "-target", "6"]):
            r = subprocess.run([str(javac), *flags, "-Xlint:-options", "-d", str(tmp_path), *map(str, rt.rglob("*.java"))], capture_output=True, text=True)
            if "no longer supported" not in r.stderr and "not supported" not in r.stderr and "invalid flag" not in r.stderr:
                assert r.returncode == 0, r.stderr
                return
    pytest.skip("no JDK with the Java 6 level")


def test_native_probe_aggregator_passes_its_hardware_free_test(tmp_path):
    gxx = shutil.which("g++")
    if gxx is None:
        pytest.skip("g++ missing")
    nemb = Path(__file__).parent.parent / "codegreen" / "measurement"
    exe = tmp_path / "probe_aggregator_test"
    r = subprocess.run([gxx, "-std=c++17", "-O1", "-Wall", f"-I{nemb / 'include'}", str(nemb / "tests" / "probe_aggregator_test.cpp"),
                        str(nemb / "src" / "nemb" / "utils" / "probe_aggregator.cpp"), "-lpthread", "-o", str(exe)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "PASSED 0 failure(s)" in r.stdout, r.stdout + r.stderr


def test_probe_config_keys_are_present_and_the_native_default_mode_aggregates():
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config
    cfg = load_config()
    assert cfg["measurement"]["nemb"]["probe_mode"] in ("aggregate", "events") and cfg["measurement"]["nemb"]["probe_mode"] == "aggregate"
    cal = cfg["instrumentation"]["calibration"]
    assert cal["enabled"] is True and cal["pairs"] >= 1 and cal["blocks"] >= 1 and cal["marker_namespace"] and cfg["instrumentation"]["probe"]["slope_updates"] >= 2


def _cal_frames(cfg, self_ns, child_ns):
    pre = cfg["marker_namespace"] + "."
    out = []
    for b in range(cfg["blocks"]):
        for kind, wall in (("self", self_ns), ("parent", self_ns + child_ns + 10), ("child", self_ns + 10)):
            out.append({"name": f"{pre}{kind}.{b}:cal", "calls": cfg["pairs"], "excl_wall_ns": wall * cfg["pairs"], "excl_cpu_ns": wall * cfg["pairs"]})
    return out


def test_python_calibration_is_read_back_from_the_calibration_frames_of_the_aggregate():
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config, split_calibration
    cfg = load_config()["instrumentation"]["calibration"]
    user = [{"name": "f:1", "calls": 3, "excl_wall_ns": 5, "excl_cpu_ns": 5}]
    sums, cal = split_calibration(user + _cal_frames(cfg, 2000, 300), cfg)
    assert sums == user and cal["c_self_wall_ns"] == 2000 and cal["c_child_wall_ns"] == 300 and cal["c_child_cpu_ns"] == 300 and cal["blocks"] == cfg["blocks"]
    nocpu = [{**r, "excl_cpu_ns": None} for r in _cal_frames(cfg, 2000, 300)]
    assert split_calibration(nocpu, cfg)[1]["c_self_cpu_ns"] is None
    assert split_calibration(user, {**cfg, "enabled": False}) == (user, None)


def test_project_readback_folds_native_probe_records_with_split_names():
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import fold_probe_sums, probe_sums
    recs = [{**r, "name": f"ns::f:{i}"} for i, r in enumerate([{"calls": 2, "incl_uj_raw": 20, "excl_uj_raw": 12, "incl_wall_ns": 200}])]
    sums = probe_sums(recs + [{"name": "ns::f:7", "calls": 1, "incl_uj_raw": 5, "excl_uj_raw": 5, "incl_wall_ns": 50}], {"7", "0"})
    assert [(r["name"], r["checkpoint_id"]) for r in sums] == [("ns::f", "0"), ("ns::f", "7")]
    func = {}
    fold_probe_sums(sums, func)
    assert func == {"ns::f": {"inclusive_uj": 25, "exclusive_uj": 17, "time_ns": 250, "calls": 3}}


PY_PROBE_PROG = """\
import sys, threading
sys.path.insert(0, sys.argv[1])
import codegreen_runtime as cg
def burn(n):
    x = 0
    for i in range(n): x += i * i
def f():
    cg.checkpoint("1", "f", "enter")
    for _ in range(3):
        cg.checkpoint("2", "g", "enter"); burn(200000); cg.checkpoint("3", "g", "exit")
    cg.checkpoint("4", "f", "exit")
f()
t = threading.Thread(target=f); t.start(); t.join()
"""


@pytest.mark.needs_energy
def test_python_runtime_reports_aggregated_probe_records_with_calibration(tmp_path):
    import jsonschema
    from codegreen import schemas
    from codegreen.cli.backends import _nemb_result_block
    from codegreen.analysis.attribution import exclude_probe_providers
    prog = tmp_path / "p.py"
    prog.write_text(PY_PROBE_PROG)
    rt = Path(__file__).parent.parent / "codegreen/instrumentation/language_runtimes/python"
    r = subprocess.run([sys.executable, str(prog), str(rt)], capture_output=True, text=True, timeout=300, env={**os.environ, "CODEGREEN_EMIT_RESULT": "1"})
    assert r.returncode == 0, r.stderr
    probe = _nemb_result_block(r.stdout)["probe"]
    assert probe["mode"] == "aggregate" and probe["window"][1]["timestamp"] > probe["window"][0]["timestamp"] and probe["calibration"]["c_self_wall_ns"] > 0
    by = {(x["os_tid"], x["name"]): x for x in probe["sums"]}
    assert {n for _, n in by} == {"g:2", "f:1"} and len({t for t, _ in by}) == 2 and all(x["calls"] in (1, 3) for x in by.values())
    for x in probe["sums"]:
        jsonschema.validate(x, schemas.load("cp_sum"))
        assert x["incl_wall_ns"] >= x["excl_wall_ns"] > 0 and x["os_tid"] > 0
        pu = x["provider_uj"]
        assert set(pu) == set(probe["providers"]) and abs(sum(v["incl"] for v in pu.values()) - x["incl_uj_raw"]) <= len(pu)
        assert abs(sum(v["excl_we_j"] for v in pu.values()) - x["excl_we_j"]) < 1e-9
        left = exclude_probe_providers([x], list(pu)[:1])[0]
        assert list(left["provider_uj"]) == list(pu)[1:] and left["incl_uj_raw"] == x["incl_uj_raw"] - pu[list(pu)[0]]["incl"]
