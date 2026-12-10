"""C and C++ call resolution: scope-qualified keys, name-based and typed edges (confidences from callgraph.py's
docstring), no typed edge into external types or local callables, config-driven (node_types.call_graph)."""
import pytest

from codegreen.analysis.cfg.callgraph import build_call_graph, transitive_callers

FILES = {
    "a.hpp": (
        "namespace app {\n"
        "class Base { public: virtual int run(int x); int helper(); };\n"
        "class Foo : public Base {\n"
        "public:\n"
        "  int run(int x) override { return helper() + x; }\n"
        "  int helper();\n"
        "  void go(Foo* o, Base& b, std::vector<int>& v) { o->run(1); b.run(2); v.push_back(1); this->helper(); }\n"
        "  Base m_;\n"
        "  void viaField() { m_.run(1); }\n"
        "};\n"
        "}\n"),
    "a.cpp": (
        "#include \"a.hpp\"\n"
        "int app::Base::run(int x) { return x; }\n"
        "int app::Base::helper() { return 1; }\n"
        "int app::Foo::helper() { return util(2); }\n"
        "static int util(int a) { return a; }\n"
        "int free_fn(int a) { return a; }\n"
        "int main() {\n"
        "  app::Foo f; f.go(&f, f, {}); app::Base::run(1); free_fn(2);\n"
        "  void (*cb)(int) = 0; cb(1);\n"
        "  return 0;\n"
        "}\n"),
    "u.c": "int util(int a) { return a; }\nint free_fn(int a) { return 0; }\n",
}


@pytest.fixture(scope="module")
def cg():
    return build_call_graph(FILES)


def typed(cg, q):
    return cg.methods[q].typed_callees


def test_keys_are_the_record_names_the_instrumentation_emits(cg):
    """Same-file repeats take `@line`, names several files hold take `@file`, so hotspots join call-graph nodes."""
    assert set(cg.methods) == {
        "app::Base::run", "app::Base::helper", "app::Foo::run", "app::Foo::helper", "app::Foo::go", "app::Foo::viaField",
        "main", "util@a.cpp", "util@u.c", "free_fn@a.cpp", "free_fn@u.c"}


def test_member_calls_resolve_on_the_receivers_declared_type_and_its_hierarchy(cg):
    go = typed(cg, "app::Foo::go")
    assert go == {"app::Foo::run": 0.95, "app::Base::run": 0.95, "app::Foo::helper": 0.95, "app::Base::helper": 0.95}
    assert typed(cg, "app::Foo::viaField") == {"app::Base::run": 0.95, "app::Foo::run": 0.95}
    assert cg.methods["app::Foo::go"].callees == {"app::Base::helper", "app::Base::run", "app::Foo::helper", "app::Foo::run", "push_back"}


def test_unqualified_and_qualified_calls(cg):
    assert typed(cg, "app::Foo::run") == {"app::Foo::helper": 0.95, "app::Base::helper": 0.95}
    assert typed(cg, "app::Foo::helper") == {"util@a.cpp": 0.90}
    assert typed(cg, "main") == {"app::Base::run": 0.95, "app::Foo::go": 0.95, "free_fn@a.cpp": 0.90}


def test_name_based_edges_over_approximate_and_callers_are_linked(cg):
    assert cg.methods["main"].callees == {"app::Base::run", "app::Foo::go", "app::Foo::run", "cb", "free_fn@a.cpp", "free_fn@u.c"}
    assert cg.methods["free_fn@a.cpp"].callers == {"main"} and cg.methods["free_fn@a.cpp"].typed_callers == {"main": 0.90}
    assert {"main", "app::Foo::go"} <= transitive_callers(cg, {"app::Foo::run"})


def test_same_line_static_helpers_in_two_files_are_two_keys():
    cg = build_call_graph({"a.c": "static int helper(int x) { return x; }\nint fa(void) { return helper(1); }\n",
                           "b.c": "static int helper(int x) { return x + 1; }\nint fb(void) { return helper(2); }\n"})
    assert set(cg.methods) == {"helper@a.c", "helper@b.c", "fa", "fb"}
    assert cg.methods["fa"].typed_callees == {"helper@a.c": 0.90} and cg.methods["fb"].typed_callees == {"helper@b.c": 0.90}


def test_template_members_share_one_qualifier_and_get_typed_edges():
    cg = build_call_graph({"b.cpp": (
        "namespace ns {\ntemplate <typename T> struct Box {\n  T get() const { return twice(); }\n  T twice() const;\n};\n"
        "template <typename T> T Box<T>::twice() const { return 1; }\n}\n"
        "int use(ns::Box<int>& b) { return b.get() + b.twice(); }\n")})
    assert set(cg.methods) == {"ns::Box::get", "ns::Box::twice", "use"}
    assert cg.methods["ns::Box::get"].typed_callees == {"ns::Box::twice": 0.95}
    assert cg.methods["use"].typed_callees == {"ns::Box::get": 0.95, "ns::Box::twice": 0.95}


def test_friend_definition_is_a_namespace_function_not_a_member():
    cg = build_call_graph({"d.cpp": "class D { friend int peek(D& d) { return 1; } int m() { return 2; } };\n"})
    assert set(cg.methods) == {"peek", "D::m"}


def test_self_calls_are_not_edges_and_set_recursive_in_every_language():
    c = build_call_graph({"r.c": "int fact(int n) { return n <= 1 ? 1 : n * fact(n - 1); }\nint plain(int n) { return fact(n); }\n"})
    cpp = build_call_graph({"r.cpp": "class R {\npublic:\n  int down(int n) { return n ? this->down(n - 1) : 0; }\n  int top(int n) { return down(n); }\n};\n"})
    java = build_call_graph({"R.java": "class R {\n  int down(int n) { return n == 0 ? 0 : down(n - 1); }\n  int top(int n) { return down(n); }\n}\n"})
    py = build_call_graph({"r.py": "def down(n):\n    return 0 if n == 0 else down(n - 1)\n\ndef top(n):\n    return down(n)\n"})
    for cg, rec, other in ((c, "fact", "plain"), (cpp, "R::down", "R::top"), (java, "R.down", "R.top"), (py, "r.down", "r.top")):
        m = cg.methods[rec]
        assert m.recursive and not cg.methods[other].recursive
        assert rec not in m.callees | m.callers | set(m.typed_callees) | set(m.typed_callers)
        assert cg.methods[other].callees == {rec} and cg.methods[other].typed_callees


def test_c_files_unique_names_and_function_pointer_locals():
    cg = build_call_graph({"m.c": "int helper(int x) { return x; }\nint apply(int (*f)(int)) { return f(1); }\n"
                                  "int main(void) { return helper(1) + apply(helper); }\n"})
    assert set(cg.methods) == {"helper", "apply", "main"}
    assert cg.methods["main"].typed_callees == {"helper": 0.90, "apply": 0.90}
    assert cg.methods["apply"].typed_callees == {} and cg.methods["apply"].callees == {"f"}


def test_confidences_come_from_the_config_table(monkeypatch):
    from codegreen.analysis.cfg import callgraph
    monkeypatch.setattr(callgraph, "_conf", lambda: {"resolved": 0.1, "same_scope": 0.2, "name_match": 0.3, "unique_name": 0.4, "ambiguous": 0.5})
    cg = build_call_graph({"m.c": "int a(void) { return 1; }\nint b(void) { return a(); }\n"})
    assert cg.methods["b"].typed_callees == {"a": 0.2}


def test_mixed_language_sets_are_refused():
    with pytest.raises(ValueError, match="one language"):
        build_call_graph({"a.c": "int f(void) { return 0; }\n", "b.java": "class B {}\n"})


def _scale_files(n: int) -> dict[str, str]:
    """n functions of one class, each making std:: and member calls: a quadratic scan per call would show in the ratio."""
    body = "".join(f"  void f{i}(Foo* o) {{ std::move(o); std::swap(o, o); o->f{(i + 1) % n}(o); }}\n" for i in range(n))
    return {"big.cpp": f"namespace app {{\nclass Foo {{\npublic:\n{body}}};\n}}\n"}


def test_call_graph_scales_linearly_with_the_number_of_calls():
    import time
    times = {}
    for n in (400, 1600):
        files = _scale_files(n)
        t = time.perf_counter()
        cg = build_call_graph(files)
        times[n] = time.perf_counter() - t
        assert len(cg.methods) == n
    assert times[1600] < 8 * times[400], times
