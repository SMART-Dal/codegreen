"""Lightweight project-wide call graph via tree-sitter, for Java, Python and the C family (C, C++).
Language is inferred from the file suffixes; a mixed set is refused (C and C++ files may mix).

Scalable: tree-sitter queries (C-level matching) extract method and
constructor declarations and their call sites across all files, resolved by
name. Handles large projects (1000+ files) in seconds.

Methods are keyed by package-qualified name (`pkg.Outer.Inner.method`), with
`@L<line>` added only to tell overloads in one type apart, so same-named types
in different packages and overloads never overwrite each other.

Edges: method invocations, method references (`X::m`, `X::new`), object
creation (`new X(...)` -> X's constructors) and `this(...)` delegation.

Two edge sets:
- `callees`/`callers`: name-based, every same-named method is a candidate.
  This over-approximates, the safe direction for "what can reach this method"
  (reflection and `super(...)` targets excepted).
- `typed_callees`/`typed_callers`: {target: confidence}, resolved from the
  receiver's declared type (parameter, local, field, `this`, a type name for
  static calls, `new T`) through imports and the same package, widened to the
  type's supertypes (inherited declarations) and subtypes (overrides reached
  by dynamic dispatch). A call on a type outside the project (java.util.List)
  gets no typed edge. Confidence follows Codebase-Memory (arXiv 2603.27277,
  s3.4) through the `call_graph.confidence` table in config.json: `resolved` an
  import or same-package type, `name_match` a simple-name type match,
  `unique_name` a receiver of unknown type whose method name is unique,
  `ambiguous` otherwise.

Python keys are module-qualified (`pkg.mod.Class.method`). Typed edges follow
the same cascade on names: `resolved` through the file's imports (including
relative ones) or a `self.`/`cls.`/`super()` call resolved on the enclosing
class, its bases and its subclasses; `same_scope` a name defined in the same
module; then `unique_name` and `ambiguous`. A call on a name bound to a module
or class outside the project gets no typed edge. A recursive call is not an
edge: it sets `MethodInfo.recursive`.

C and C++ are driven by each language config's `node_types.call_graph`, `declarator` and the ast_config scope types
(no language branch here). Keys are the record names the instrumentation emits (`ns::Class::method`, a C function is
its bare name; same-file repeats `name@line`, names several files hold `name@file`), so hotspots join call-graph nodes.
Name-based edges cover calls, member calls (`o.f()`, `p->f()`), qualified calls and `new T`. Typed edges: `resolved` a
qualified call, an unqualified/`this` call on the enclosing class and its bases and subclasses, a member call whose
receiver's declared type (parameter, local, field) is a project class, and `new T`; `same_scope` a function defined in
the same file; `name_match` a type matched by simple name only; then `unique_name` and `ambiguous`. A name bound to a
local callable and a receiver type outside the project get no typed edge.
"""

from __future__ import annotations
import functools
import re
from dataclasses import dataclass, field
from pathlib import Path

from codegreen.analysis._ts_java import LANG as _LANG, HAS_TS as _HAS_TS, parse as _parse

if _HAS_TS:
    from tree_sitter import Query, QueryCursor
    _Q_DECLS = Query(_LANG, """
        (method_declaration name: (identifier) @name) @decl
        (constructor_declaration name: (identifier) @name) @decl
    """)
    _Q_CALLS = Query(_LANG, """
        (method_invocation name: (identifier) @call)
        (method_reference (identifier) @call .)
        (object_creation_expression type: (type_identifier) @call)
        (object_creation_expression type: (generic_type (type_identifier) @call))
        (method_reference (type_identifier) @call "::" "new")
    """)
    _Q_THIS = Query(_LANG, '(explicit_constructor_invocation constructor: (this) @this)')
    _Q_PKG = Query(_LANG, "(package_declaration (_) @pkg)")
    _Q_IMPORT = Query(_LANG, "(import_declaration (scoped_identifier) @imp)")

@functools.lru_cache(maxsize=None)
def _conf() -> dict[str, float]:
    """call_graph.confidence in config.json: resolved (import, same package, qualified, enclosing class or declared
    receiver type), same_scope (same module or file), name_match (type matched by simple name), unique_name, ambiguous."""
    from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config
    return load_config()["call_graph"]["confidence"]


_TYPES = ("class_declaration", "interface_declaration", "enum_declaration",
          "record_declaration", "annotation_type_declaration")


@dataclass
class MethodInfo:
    name: str
    qualified: str  # class.method
    file: str
    start_line: int
    end_line: int
    callees: set[str] = field(default_factory=set)
    callers: set[str] = field(default_factory=set)
    typed_callees: dict[str, float] = field(default_factory=dict)
    typed_callers: dict[str, float] = field(default_factory=dict)
    recursive: bool = False  # calls itself (by name or by resolved type); self-calls are never edges


@dataclass
class CallGraph:
    methods: dict[str, MethodInfo] = field(default_factory=dict)  # qualified_name -> info
    _by_short_name: dict[str, list[str]] = field(default_factory=dict)  # short_name -> [qualified]

    def add_method(self, info: MethodInfo):
        self.methods[info.qualified] = info
        self._by_short_name.setdefault(info.name, []).append(info.qualified)

    def resolve(self, short_name: str) -> list[str]:
        return self._by_short_name.get(short_name, [])

    def callers_of(self, qualified: str) -> set[str]:
        m = self.methods.get(qualified)
        return m.callers if m else set()

    def callees_of(self, qualified: str) -> set[str]:
        m = self.methods.get(qualified)
        return m.callees if m else set()

    def methods_in_file(self, file_path: str) -> list[MethodInfo]:
        return [m for m in self.methods.values() if m.file == file_path]

    def methods_at_lines(self, file_path: str, start: int, end: int) -> list[MethodInfo]:
        return [m for m in self.methods.values()
                if m.file == file_path and m.start_line <= end and m.end_line >= start]


def _extract_class_name(node) -> str:
    """Enclosing type chain of `node`, outermost first (`Outer.Inner`)."""
    names, p = [], node.parent
    while p is not None:
        if p.type in _TYPES and p.child_by_field_name("name") is not None:
            names.append(p.child_by_field_name("name").text.decode("utf8"))
        p = p.parent
    return ".".join(reversed(names))


def _simple_type(text: str) -> str:
    """`java.util.Map<K, V>[]` -> `Map`; `var` and primitives stay as written."""
    return text.split("<")[0].split("[")[0].replace("...", "").strip().split(".")[-1]


def _bindings(decl) -> dict[str, str]:
    """name -> declared simple type for parameters and locals of `decl`
    (`var` and lambda parameters are left out: their type is not written)."""
    out: dict[str, str] = {}
    stack = [decl]
    while stack:
        n = stack.pop()
        t = n.child_by_field_name("type")
        if n.type in ("formal_parameter", "spread_parameter", "enhanced_for_statement",
                      "catch_formal_parameter") and t is not None:
            nm = n.child_by_field_name("name")
            if nm is None:
                nm = next((c for c in n.children if c.type in ("identifier", "variable_declarator")), None)
            if nm is not None:
                out[(nm.child_by_field_name("name") or nm).text.decode()] = _simple_type(t.text.decode())
        elif n.type == "local_variable_declaration" and t is not None:
            for d in n.children:
                if d.type == "variable_declarator":
                    out[d.child_by_field_name("name").text.decode()] = _simple_type(t.text.decode())
        stack.extend(n.children)
    return {k: v for k, v in out.items() if v != "var"}


def build_call_graph(files: dict[str, str]) -> CallGraph:
    """Call graph over {file_path: source} for one language (.java, .py, or C/C++):
    name-based edges plus typed edges with confidence (module docstring)."""
    suffixes = {Path(f).suffix for f in files}
    if suffixes == {".py"}:
        return _build_python(files)
    from codegreen.instrumentation.language_configs import get_language_config_manager
    mgr = get_language_config_manager()
    langs = {f: mgr.detect_language_from_filename(f) for f in files}
    if langs and all(lg and mgr.get_node_types(lg).get("call_graph") for lg in langs.values()):
        return _build_c_family(files, langs, mgr)
    if suffixes - {".java"}:
        raise ValueError(f"call graph needs one language (.java, .py, or C/C++), got {sorted(suffixes)}")
    cg = CallGraph()
    decls = []
    types: dict[str, dict] = {}        # qualified type -> {simple, supers, fields}
    for file_path, code in files.items():
        root = _parse(code).root_node
        pkg = next((n.text.decode("utf8") for _, c in QueryCursor(_Q_PKG).matches(root)
                    for n in c.get("pkg", [])), "")
        imports = {n.text.decode().split(".")[-1]: n.text.decode()
                   for _, c in QueryCursor(_Q_IMPORT).matches(root) for n in c.get("imp", [])}
        stack = [root]
        while stack:
            n = stack.pop()
            stack.extend(n.children)
            if n.type not in _TYPES or n.child_by_field_name("name") is None:
                continue
            chain = ".".join(x for x in (_extract_class_name(n), n.child_by_field_name("name").text.decode()) if x)
            supers = [_simple_type(t.text.decode()) for f in ("superclass", "interfaces") if n.child_by_field_name(f)
                      for t in _nodes_of(n.child_by_field_name(f), ("type_identifier", "scoped_type_identifier",
                                                                     "generic_type"))]
            supers += [_simple_type(t.text.decode()) for c in n.children if c.type == "extends_interfaces"
                       for t in _nodes_of(c, ("type_identifier", "scoped_type_identifier", "generic_type"))]
            body = n.child_by_field_name("body")
            fields = {d.child_by_field_name("name").text.decode(): _simple_type(f.child_by_field_name("type").text.decode())
                      for f in (body.children if body else []) if f.type == "field_declaration"
                      for d in f.children if d.type == "variable_declarator"}
            types[".".join(x for x in (pkg, chain) if x)] = {"simple": chain.split(".")[-1], "supers": supers,
                                                             "fields": fields, "pkg": pkg, "imports": imports}
        for _, captures in QueryCursor(_Q_DECLS).matches(root):
            decl, name = captures["decl"][0], captures["name"][0].text.decode("utf8")
            owner = ".".join(x for x in (pkg, _extract_class_name(decl)) if x)
            base = ".".join(x for x in (owner, name) if x)
            callees = {n.text.decode("utf8") for _, c in QueryCursor(_Q_CALLS).matches(decl)
                       for n in c.get("call", [])}
            if decl.type == "constructor_declaration" and any(QueryCursor(_Q_THIS).matches(decl)):
                callees.add(name)
            decls.append((base, owner, decl, MethodInfo(name=name, qualified=base, file=file_path,
                                                        start_line=decl.start_point[0] + 1,
                                                        end_line=decl.end_point[0] + 1, callees=callees)))
    counts: dict[str, int] = {}
    for base, *_ in decls:
        counts[base] = counts.get(base, 0) + 1
    for base, _, _, info in decls:
        if counts[base] > 1:
            info.qualified = f"{base}@L{info.start_line}"
        cg.add_method(info)

    _link_by_name(cg)
    _resolve_typed(cg, decls, types)
    return cg


def _all_of(node, kinds: tuple) -> list:
    """Every descendant of `node` whose type is in `kinds`."""
    out, stack = [], list(node.children)
    while stack:
        n = stack.pop()
        if n.type in kinds:
            out.append(n)
        stack.extend(n.children)
    return out


def _nodes_of(node, kinds: tuple) -> list:
    """Outermost descendants of `node` whose type is in `kinds`."""
    out, stack = [], list(node.children)
    while stack:
        n = stack.pop()
        if n.type in kinds:
            out.append(n)
        else:
            stack.extend(n.children)
    return out


def _resolve_typed(cg: CallGraph, decls: list, types: dict) -> None:
    by_simple: dict[str, list[str]] = {}
    subs: dict[str, set[str]] = {}
    for q, t in types.items():
        by_simple.setdefault(t["simple"], []).append(q)
    for q, t in types.items():
        for sup in t["supers"]:
            for sq in by_simple.get(sup, []):
                subs.setdefault(sq, set()).add(q)
    owner_methods: dict[tuple[str, str], list[str]] = {}
    for base, owner, _, info in decls:
        owner_methods.setdefault((owner, info.name), []).append(info.qualified)

    def type_qs(simple: str, ctx: dict) -> tuple[list[str], float]:
        if simple in ctx["imports"] and ctx["imports"][simple] in types:
            return [ctx["imports"][simple]], _conf()["resolved"]
        same = f"{ctx['pkg']}.{simple}" if ctx["pkg"] else simple
        if same in types:
            return [same], _conf()["resolved"]
        nested = [q for q in by_simple.get(simple, []) if q.startswith(ctx["owner"] + ".")]
        if nested:
            return nested, _conf()["resolved"]
        return by_simple.get(simple, []), _conf()["name_match"]

    def walk(q: str, step) -> set[str]:
        seen, stack = {q}, [q]
        while stack:
            for x in step(stack.pop()) - seen:
                seen.add(x)
                stack.append(x)
        return seen

    def closure(q: str) -> set[str]:
        """Declarations a call on static type q can dispatch to: q's subtypes
        (overrides) and supertypes (inherited declarations), never a sibling
        reached by going up to a shared interface and back down."""
        up = walk(q, lambda c: {x for s in types.get(c, {}).get("supers", []) for x in by_simple.get(s, [])})
        return up | walk(q, lambda c: set(subs.get(c, ())))

    for _, owner, decl, info in decls:
        t = types.get(owner, {"imports": {}, "pkg": "", "fields": {}, "supers": []})
        ctx = {"imports": t["imports"], "pkg": t["pkg"], "owner": owner}
        local = _bindings(decl)
        edges: dict[str, float] = {}

        def add(type_list: list[str], conf: float, method: str) -> int:
            found = 0
            for tq in {x for q in type_list for x in closure(q)}:
                for target in owner_methods.get((tq, method), []):
                    if target == info.qualified:
                        info.recursive = True
                        continue
                    edges[target] = max(edges.get(target, 0.0), conf)
                    found += 1
            return found

        for call in _all_of(decl, ("method_invocation", "object_creation_expression")):
            if call.type == "object_creation_expression":
                tn = call.child_by_field_name("type")
                simple = _simple_type(tn.text.decode())
                tq, conf = type_qs(simple, ctx)
                for q in tq:
                    for target in owner_methods.get((q, simple), []):
                        edges[target] = max(edges.get(target, 0.0), conf)
                continue
            method = call.child_by_field_name("name").text.decode()
            obj = call.child_by_field_name("object")
            if obj is None or obj.type == "this":
                # Not declared in the type hierarchy: a static import or an
                # enclosing type's method; fall back to the name.
                if not add([owner] if owner in types else [], _conf()["resolved"], method):
                    _fallback(cg, edges, info, method)
                continue
            if obj.type == "super":
                add([q for s in t["supers"] for q in type_qs(s, ctx)[0]], _conf()["resolved"], method)
                continue
            text = obj.text.decode()
            if obj.type == "field_access" and text.startswith("this."):
                text = text[5:]
            simple = local.get(text) or t["fields"].get(text)
            if simple is None and obj.type == "identifier" and text[:1].isupper():
                simple = text
            if simple is None:
                _fallback(cg, edges, info, method)
                continue
            tq, conf = type_qs(simple, ctx)
            add(tq, conf, method)
        info.typed_callees = edges
    for q, info in cg.methods.items():
        for target, conf in info.typed_callees.items():
            cg.methods[target].typed_callers[q] = conf


def _fallback(cg: CallGraph, edges: dict, info: MethodInfo, method: str) -> None:
    """Receiver type unknown: every same-named project method but the caller itself (a self-call sets
    `info.recursive`), at confidence `unique_name` when the name is unique project-wide, else `ambiguous`."""
    targets = [t for t in cg.resolve(method) if t != info.qualified]
    info.recursive |= len(targets) < len(cg.resolve(method))
    c = _conf()["unique_name" if len(targets) == 1 else "ambiguous"]
    for target in targets:
        edges[target] = max(edges.get(target, 0.0), c)


def _link_by_name(cg: CallGraph) -> None:
    """Resolve each method's called simple names to every same-named method."""
    for qname, info in cg.methods.items():
        resolved: set[str] = set()
        for short in info.callees:
            targets = cg.resolve(short)
            for target_q in targets:
                if target_q == qname:
                    info.recursive = True
                    continue
                resolved.add(target_q)
                cg.methods[target_q].callers.add(qname)
            if not targets:
                resolved.add(short)
        info.callees = resolved


def _c_simple_type(text: str, gc: dict, sep: str) -> str:
    """`const std::vector<int>` -> `vector`; `struct S` -> `S` (call_graph.type_keywords, template_open)."""
    text = re.sub(rf"\b({'|'.join(gc['type_keywords'])})\b", "", text)
    return text.split(gc["template_open"])[0].rpartition(sep)[2].strip()


def _c_callee(node, rules: dict, sep: str):
    """(name, scope or None, receiver node or None) of a call's callee per node_types.call_graph.callee_nodes."""
    rule = rules.get(node.type) if node is not None else None
    if rule is None:
        return None
    if "inner" in rule:
        return _c_callee(node.child_by_field_name(rule["inner"]), rules, sep)
    if "scope" in rule:
        inner = _c_callee(node.child_by_field_name(rule["name"]), rules, sep)
        scope = node.child_by_field_name(rule["scope"])
        if inner is None or scope is None:
            return inner
        return inner[0], sep.join(x for x in (" ".join(scope.text.decode().split()), inner[1]) if x), inner[2]
    if "receiver" in rule:
        name = node.child_by_field_name(rule["name"])
        return (name.text.decode(), None, node.child_by_field_name(rule["receiver"])) if name is not None else None
    return node.text.decode(), None, None


def _build_c_family(files: dict[str, str], langs: dict[str, str], mgr) -> CallGraph:
    from tree_sitter_language_pack import get_parser
    from codegreen.instrumentation.ast_processor import declarator_chain, declarator_walk, enclosing_scopes
    from codegreen.instrumentation.language_engine import disambiguated_names
    cg, raw, types = CallGraph(), [], {}
    sep = next((mgr.get_ast_config(lg).get("scope_separator", ".") for lg in langs.values()
                if mgr.get_ast_config(lg).get("class_types")), ".")
    for path, code in files.items():
        lang = langs[path]
        nt, ast = mgr.get_node_types(lang), mgr.get_ast_config(lang)
        gc, dspec = nt["call_graph"], nt["declarator"]
        root = get_parser(mgr.get_config(lang).tree_sitter_name).parse(code.encode()).root_node

        def declared(node, field: str) -> dict[str, str]:
            """name -> simple declared type for the declarations (`type`, `field` declarators) under `node`."""
            out = {}
            for n in _all_of(node, tuple(gc[field])):
                t = n.child_by_field_name("type")
                for d in n.children_by_field_name("declarator") if t is not None else []:
                    end = declarator_walk(d, dspec)[1]
                    if end is not None and end.type in dspec["names"]:
                        out[end.text.decode()] = _c_simple_type(t.text.decode(), gc, sep)
            return {k: v for k, v in out.items() if v not in gc["inferred_types"]}

        for n in _all_of(root, tuple(ast.get("class_types", []))):
            name, body = n.child_by_field_name("name"), n.child_by_field_name("body")
            if name is None or body is None:
                continue
            bases = [_c_simple_type(t.text.decode(), gc, sep) for c in n.children
                     if c.type in gc["base_clause_types"] for t in c.named_children if t.type in gc["type_name_types"]]
            simple = _c_simple_type(" ".join(name.text.decode().split()), gc, sep)
            q = sep.join([*enclosing_scopes(n, ast, dspec), simple])
            types[q] = {"simple": simple, "bases": bases, "fields": declared(body, "field_nodes") if gc["field_nodes"] else {}}
        for fn in _all_of(root, tuple(nt["function_types"])):
            body = fn.child_by_field_name("body")
            _, end, quals = declarator_chain(fn, dspec)
            if end is None or body is None:
                continue
            name = " ".join(end.text.decode().split())
            callees, calls = set(), []
            for call in _all_of(body, tuple(gc["call_nodes"])):
                target = _c_callee(call.child_by_field_name(gc["call_nodes"][call.type]), gc["callee_nodes"], sep)
                if target is not None:
                    callees.add(target[0])
                    calls.append(target)
            owner = sep.join([*enclosing_scopes(fn, ast, dspec), *quals])
            raw.append((owner, name, fn, calls, gc, dspec, MethodInfo(
                name=name, qualified=sep.join(x for x in (owner, name) if x), file=path,
                start_line=fn.start_point[0] + 1, end_line=fn.end_point[0] + 1, callees=callees)))
    keys = disambiguated_names([(info.file, info.qualified, info.start_line) for *_, info in raw])
    assert len(set(keys)) == len(keys), "call graph keys must be unique"
    for (*_, info), key in zip(raw, keys):
        info.qualified = key
        cg.add_method(info)
    _link_by_name(cg)
    _resolve_typed_c(cg, raw, types, sep)
    return cg


def _resolve_typed_c(cg: CallGraph, raw: list, types: dict, sep: str) -> None:
    from codegreen.instrumentation.ast_processor import declarator_walk
    conf = _conf()
    by_simple: dict[str, list[str]] = {}
    for q, t in types.items():
        by_simple.setdefault(t["simple"], []).append(q)
    bases = {q: {x for b in t["bases"] for x in by_simple.get(b, [])} for q, t in types.items()}
    subs: dict[str, set[str]] = {}
    for q, bs in bases.items():
        for b in bs:
            subs.setdefault(b, set()).add(q)

    def owner_type(owner: str) -> str:
        """The project type an owner string names (exact, else the unique type with that simple name)."""
        found = by_simple.get(owner.rpartition(sep)[2], [])
        return owner if owner in types else found[0] if len(found) == 1 else owner

    def walk(q: str, step) -> set[str]:
        seen, stack = {q}, [q]
        while stack:
            for x in step(stack.pop()) - seen:
                seen.add(x)
                stack.append(x)
        return seen

    memo: dict[tuple[str, bool], set[str]] = {}

    def up(q: str) -> set[str]:
        if (q, False) not in memo:
            memo[(q, False)] = walk(q, lambda c: bases.get(c, set()))
        return memo[(q, False)]

    def closure(q: str) -> set[str]:
        if (q, True) not in memo:
            memo[(q, True)] = up(q) | walk(q, lambda c: subs.get(c, set()))
        return memo[(q, True)]

    methods: dict[tuple[str, str], list[str]] = {}
    by_name: dict[str, list[tuple[str, str]]] = {}
    for owner, name, *_, info in raw:
        o = owner_type(owner)
        methods.setdefault((o, name), []).append(info.qualified)
        by_name.setdefault(name, []).append((o, info.qualified))
    for owner, name, fn, calls, gc, dspec, info in raw:
        owner, edges, local = owner_type(owner), {}, {}
        for n in _all_of(fn, tuple(gc["binding_nodes"])):
            t = n.child_by_field_name("type")
            for d in n.children_by_field_name("declarator") if t is not None else []:
                end = declarator_walk(d, dspec)[1]
                if end is not None and end.type in dspec["names"]:
                    local[end.text.decode()] = _c_simple_type(t.text.decode(), gc, sep)
        fields = {k: v for q in up(owner) for k, v in types.get(q, {}).get("fields", {}).items()}

        def link(keys, c: float) -> int:
            others = [k for k in keys if k != info.qualified]
            info.recursive |= len(others) < len(keys)
            for k in others:
                edges[k] = max(edges.get(k, 0.0), c)
            return len(others)

        def add(owners: set[str], c: float, method: str) -> int:
            return link([k for q in owners for k in methods.get((q, method), [])], c)

        for method, scope, receiver in calls:
            if receiver is not None:
                text = receiver.text.decode()
                if receiver.type in gc["this_types"]:
                    if not (owner in types and add(closure(owner), conf["resolved"], method)):
                        _fallback(cg, edges, info, method)
                    continue
                simple = (local.get(text) or fields.get(text)) if receiver.type in dspec["names"] else None
                if simple is None or simple in gc["inferred_types"]:
                    _fallback(cg, edges, info, method)
                    continue
                tq = by_simple.get(simple, [])
                add({x for q in tq for x in closure(q)}, conf["resolved"] if len(tq) == 1 else conf["name_match"], method)
                continue
            if scope:
                exact, tail = owner_type(scope), scope.rpartition(sep)[2]
                if (add(up(exact) if exact in types else set(), conf["resolved"], method)
                        or add(set(by_simple.get(tail, [])), conf["name_match"], method)
                        or link([k for o, k in by_name.get(method, []) if o == scope or o.endswith(sep + scope)],
                                conf["resolved"])):
                    continue
                _fallback(cg, edges, info, method)
                continue
            if method in local:
                continue
            if method in by_simple and add(set(by_simple[method]), conf["resolved"], method):
                continue
            if owner in types and add(closure(owner), conf["resolved"], method):
                continue
            if not link([k for k in cg.resolve(method) if cg.methods[k].file == info.file], conf["same_scope"]):
                _fallback(cg, edges, info, method)
        info.typed_callees = edges
    for q, info in cg.methods.items():
        for target, c in info.typed_callees.items():
            cg.methods[target].typed_callers[q] = c


def _py_module(path: str) -> str:
    parts = list(Path(path).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _py_scope(node) -> list:
    """Enclosing class/function definition nodes, outermost first."""
    out, p = [], node.parent
    while p is not None:
        if p.type in ("class_definition", "function_definition"):
            out.append(p)
        p = p.parent
    return out[::-1]


def _py_imports(root, module: str, is_pkg: bool) -> dict[str, str]:
    """Local name -> fully qualified target for every import in the file;
    relative imports resolved against the file's package."""
    pkg = module if is_pkg else module.rpartition(".")[0]
    out: dict[str, str] = {}
    for n in _all_of(root, ("import_statement", "import_from_statement")):
        if n.type == "import_statement":
            for c in n.named_children:
                if c.type == "aliased_import":
                    out[c.child_by_field_name("alias").text.decode()] = c.child_by_field_name("name").text.decode()
                elif c.type == "dotted_name":
                    out[c.text.decode().split(".")[0]] = c.text.decode().split(".")[0]
            continue
        mod = n.child_by_field_name("module_name")
        text = mod.text.decode()
        if mod.type == "relative_import":
            dots = len(text) - len(text.lstrip("."))
            base = pkg.split(".")[:len(pkg.split(".")) - dots + 1] if pkg else []
            text = ".".join([*base, text.lstrip(".")] if text.lstrip(".") else base)
        for c in n.children_by_field_name("name"):
            name = (c.child_by_field_name("name") or c).text.decode()
            alias = c.child_by_field_name("alias")
            out[(alias or c).text.decode() if alias else name.split(".")[-1]] = f"{text}.{name}" if text else name
    return out


def _build_python(files: dict[str, str]) -> CallGraph:
    from tree_sitter_language_pack import get_parser
    parser = get_parser("python")
    cg, decls, classes, modules = CallGraph(), [], {}, {}
    for file_path, code in files.items():
        root = parser.parse(code.encode()).root_node
        module = _py_module(file_path)
        ctx = {"module": module, "imports": _py_imports(root, module, Path(file_path).stem == "__init__")}
        modules[module] = ctx
        for n in _all_of(root, ("class_definition", "function_definition")):
            chain = [x.child_by_field_name("name").text.decode() for x in _py_scope(n)]
            q = ".".join([module, *chain, n.child_by_field_name("name").text.decode()])
            if n.type == "class_definition":
                sup = n.child_by_field_name("superclasses")
                classes[q] = {"ctx": ctx, "bases": [b.text.decode() for b in (sup.named_children if sup else [])
                                                     if b.type in ("identifier", "attribute")]}
                continue
            scope = _py_scope(n)
            owner = ".".join([module, *chain]) if scope and scope[-1].type == "class_definition" else ""
            calls = _all_of(n, ("call",))
            callees = {(f.child_by_field_name("attribute") if f.type == "attribute" else f).text.decode()
                       for c in calls for f in [c.child_by_field_name("function")]
                       if f.type in ("identifier", "attribute")}
            decls.append((q, owner, n, ctx, MethodInfo(name=n.child_by_field_name("name").text.decode(),
                                                       qualified=q, file=file_path,
                                                       start_line=n.start_point[0] + 1,
                                                       end_line=n.end_point[0] + 1, callees=callees)))
    counts: dict[str, int] = {}
    for q, *_ in decls:
        counts[q] = counts.get(q, 0) + 1
    for q, *_, info in decls:
        if counts[q] > 1:
            info.qualified = f"{q}@L{info.start_line}"
        cg.add_method(info)
    _link_by_name(cg)
    _resolve_typed_python(cg, decls, classes, modules)
    return cg


def _resolve_typed_python(cg: CallGraph, decls: list, classes: dict, modules: dict) -> None:
    funcs: dict[str, list[str]] = {}
    for q, *_, info in decls:
        funcs.setdefault(q, []).append(info.qualified)

    def lookup(text: str, ctx: dict) -> tuple[str, float]:
        """Qualified project name `text` denotes in ctx, with its confidence."""
        head, _, rest = text.partition(".")
        if head in ctx["imports"]:
            return ".".join(x for x in (ctx["imports"][head], rest) if x), _conf()["resolved"]
        return f"{ctx['module']}.{text}", _conf()["same_scope"]

    bases = {q: {b for b in (lookup(t, c["ctx"])[0] for t in c["bases"]) if b in classes} for q, c in classes.items()}
    subs: dict[str, set[str]] = {}
    for q, bs in bases.items():
        for b in bs:
            subs.setdefault(b, set()).add(q)

    def walk(q: str, step) -> set[str]:
        seen, stack = {q}, [q]
        while stack:
            for x in step(stack.pop()) - seen:
                seen.add(x)
                stack.append(x)
        return seen

    def closure(q: str, down: bool = True) -> set[str]:
        up = walk(q, lambda c: set(bases.get(c, ())))
        return up | walk(q, lambda c: set(subs.get(c, ()))) if down else up

    for _, owner, node, ctx, info in decls:
        edges: dict[str, float] = {}

        def on_classes(cls: set[str], method: str, conf: float) -> int:
            hits = [k for c in cls for k in funcs.get(f"{c}.{method}", ())]
            for k in hits:
                if k == info.qualified:
                    info.recursive = True
                else:
                    edges[k] = max(edges.get(k, 0.0), conf)
            return len(hits)

        for call in _all_of(node, ("call",)):
            f = call.child_by_field_name("function")
            if f.type == "identifier":
                target, conf = lookup(f.text.decode(), ctx)
                if target in classes:
                    on_classes(closure(target, down=False), "__init__", conf)
                elif target in funcs:
                    on_classes({target.rpartition(".")[0]}, target.rpartition(".")[2], conf)
                elif f.text.decode() not in ctx["imports"]:
                    _fallback(cg, edges, info, f.text.decode())
                continue
            if f.type != "attribute":
                continue
            obj, method = f.child_by_field_name("object"), f.child_by_field_name("attribute").text.decode()
            if obj.type == "identifier" and obj.text.decode() in ("self", "cls") and owner in classes:
                if not on_classes(closure(owner), method, _conf()["resolved"]):
                    _fallback(cg, edges, info, method)
                continue
            if obj.type == "call" and obj.child_by_field_name("function").text.decode() == "super" \
                    and owner in classes:
                on_classes(closure(owner, down=False) - {owner}, method, _conf()["resolved"])
                continue
            if obj.type not in ("identifier", "attribute"):
                _fallback(cg, edges, info, method)
                continue
            target, conf = lookup(obj.text.decode(), ctx)
            if target in classes:
                on_classes(closure(target), method, conf)
            elif target in modules or f"{target}.{method}" in funcs:
                on_classes({target}, method, conf)
            elif obj.text.decode().partition(".")[0] not in ctx["imports"]:
                _fallback(cg, edges, info, method)
        info.typed_callees = edges
    for q, info in cg.methods.items():
        for target, conf in info.typed_callees.items():
            cg.methods[target].typed_callers[q] = conf


def build_call_graph_from_dir(root_dir: str | Path, glob: str = "**/*.java") -> CallGraph:
    """Build call graph from every file matching `glob` under a directory
    (one language: **/*.java or **/*.py)."""
    root = Path(root_dir)
    return build_call_graph({str(f.relative_to(root)): f.read_text(encoding="utf-8", errors="replace")
                             for f in root.glob(glob) if f.is_file()})


def transitive_callers(cg: CallGraph, seeds: set[str]) -> set[str]:
    """Every method that can reach one of `seeds` (qualified keys), seeds
    included. Name resolution over-approximates edges, so this is a superset
    of the true callers (reflection excepted)."""
    seen, stack = set(seeds), list(seeds)
    while stack:
        for caller in cg.callers_of(stack.pop()) - seen:
            seen.add(caller)
            stack.append(caller)
    return seen


def diff_affected_methods(cg: CallGraph, changed_files: dict[str, list[tuple[int, int]]]) -> list[MethodInfo]:
    """Find methods affected by diff line ranges across files.

    Args:
        cg: call graph
        changed_files: {file_path: [(start_line, end_line), ...]}

    Returns:
        List of MethodInfo for directly changed methods.
    """
    affected = []
    for file_path, ranges in changed_files.items():
        for start, end in ranges:
            affected.extend(cg.methods_at_lines(file_path, start, end))
    return affected


def cross_file_call_counts(cg: CallGraph, changed_methods: list[MethodInfo]) -> tuple[int, int]:
    """Count cross-file caller/callee edges among changed methods.

    Returns:
        (callee_in_diff, caller_in_diff) -- how many cross-file call edges
        connect changed methods to other changed methods.
    """
    changed_set = {m.qualified for m in changed_methods}

    callee_in_diff = 0
    caller_in_diff = 0
    for m in changed_methods:
        for callee_q in m.callees:
            target = cg.methods.get(callee_q)
            if target and target.qualified in changed_set and target.file != m.file:
                callee_in_diff += 1
        for caller_q in m.callers:
            caller = cg.methods.get(caller_q)
            if caller and caller.qualified in changed_set and caller.file != m.file:
                caller_in_diff += 1

    return callee_in_diff, caller_in_diff
