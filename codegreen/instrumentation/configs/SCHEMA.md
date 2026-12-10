# CodeGreen Language Configuration Schema

This document defines the structure of the language configuration JSON files used by CodeGreen. Adding support for a new language requires creating a `<language>.json` file in this directory.

## Top-Level Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `name` | `string` | Internal identifier for the language (e.g., "python"). |
| `extensions` | `array[string]` | List of file extensions associated with this language. |
| `tree_sitter_name` | `string` | The name of the Tree-sitter parser to load. |
| `ast_config` | `object` | Defines how to navigate the language's AST. |
| `query_config` | `object` | Maps Tree-sitter capture names to instrumentation actions. |
| `instrumentation_config` | `object` | Defines the actual code snippets to be injected. |
| `node_types` | `object` | Maps generic categories to language-specific AST node names. |

---

## `ast_config` Details

This object tells the `ASTProcessor` how to find body blocks and insertion points.

* **`body_field`**: The field name in Tree-sitter used for the body (e.g., "body" in Python, "declarator" in C).
* **`block_type`**: The node type that represents a scope block (e.g., "block" or "compound_statement").
* **`insertion_rules`**: A dictionary where keys are `function_enter`, `function_exit`, etc.
 * **`mode`**: Strategy for insertion. Options: `"inside_start"`, `"inside_end"`, `"before"`, `"after"`.
 * **`find_first_statement`**: (Boolean) If true, walks inside the block to find the first real code line.
 * **`skip_docstrings`**: (Boolean) If true, skips nodes identified as documentation.

---

## `query_config` Details

CodeGreen executes the Tree-sitter queries in the language config's `custom_queries`. That is the only source: the
`third_party/nvim-treesitter` submodule is not consulted for instrumentation, so results do not depend on whether it is
checked out. Indentation of inserted probes is equally explicit: `instrumentation.indent_queries_path` in `config.json` (null by
default, meaning the source file's own line-based indentation) names an nvim-treesitter checkout to read `indents.scm` from;
the working directory is never searched. The source is logged once per language. The engine logs one info line per language naming the source (`<lang> instrumentation queries: config
custom_queries (<names>)`).

* **`capture_mapping`**: Maps the capture tag in the `.scm` file to an internal action.
 * *Example:* `"function.definition": "function_enter"`
* **`priority_order`**: An array defining which captures should "win" if they overlap.

---

## `instrumentation_config` Details

* **`import_statement`**: The line to add at the top of the file (e.g., `import codegreen`).
* **`templates`**: A dictionary of code templates. Use `{checkpoint_id}` and `{name}` as placeholders.
 * *Example:* `"_codegreen_rt.checkpoint('{checkpoint_id}', '{name}', 'enter')"`
* **`record_name_field`**: The point field the templates emit as the function's record name (`qualified_name` in Java, Python, C and C++; templates use `{qualified_name}`). Same-named functions of one file become `<name>@<decl_line>` records, and `codegreen project` renames a record held by several files (a C `static` helper in two files, one `main` per binary) to `<name>@<project-relative path>` (`<name>@<path>@<line>` where the file also repeats it) and gives colliding point ids a file-index suffix (`disambiguated_names`); without the field, or without declaration lines, they stay one record flagged `merged_declarations`. C++ qualified names come from `ast_config.class_types`, `namespace_types` and `scope_separator` plus the qualifier written in an out-of-class definition (`void ns::A::f()`).
* **`identifier_pattern`**: Regular expression (full match, Unicode-aware for languages that allow Unicode identifiers) a function name must match to be recorded; C and C++ also allow `::` qualification.
* **`string_escape`**: Character to replacement map applied to every name and id emitted into a template, so the runtime sees exactly the recorded name inside the target's string literal (backslash, the quote of the template's literal and newline). A function name is never length-limited, only checked against `identifier_pattern`.
* **`exit_strategy`**: How a function frame is closed on every exit path (return, fall-through, exception), after the return value is evaluated. Without it the legacy per-return and implicit-exit probes are used.
 * `try_finally` (Python, Java, JavaScript): the template `function_frame` (`{indent}`, `{unit}`, `{enter}`, `{body}`, `{exit}`) wraps the body as one atomic edit. Indentation-sensitive languages re-indent the body, leaving lines that start inside a literal (`node_types.literal_types`) untouched.
 * `scope_guard` (C++): `function_enter` is an RAII declaration whose destructor exits.
 * `return_rewrite` (C): `return v;` becomes `{ T tmp = v; exit; return tmp; }` via `function_return_value`, `function_return_void` (`void` function returning an expression) and `function_return_bare`; `ast_config.return_type` locates the declared type, and a function whose type cannot be written as a declaration, or that follows a non-function node the parser could not read (a healthy function after a refused one is still framed; a macro specifier such as `static INLINE double f()`), is refused. The returned value is declared from the definition's own declarator with the name-bearing `function_declarator` replaced by `ast_config.return_type.result_name` (`{type} {declarator} = {value}`; `int (*g(int))(char)` declares `int (*cg_ret)(char)`).

---

## `node_types` Details

Beyond the standard `function_types`, `body_types`, `class_types`, and `return_types`, several optional fields control advanced instrumentation behaviour:

* **`declarator`** (C family): How a definition's declarator is walked to its name, found through pointer, reference, array and parenthesized declarators. `wrappers` are the nesting node types, `names` the node types that end the walk on a name, `qualified` maps a qualified-name node type to `[scope_field, name_field]`, `unsupported_names` maps a declarator form that cannot be recorded (destructors, operators) to the reason listed in `skipped_functions`, and `scope_names` maps a scope node type to the child that names it (`template_type` to `name`, so `Box<T>::f` and in-class members share `Box`). `ast_config.scope_exempt_parents` lists parents under which a definition belongs to the enclosing namespace, not the class (`friend_declaration`). The `definitions` query matches every `function_definition` with a body and leaves name resolution to this section.
* **`parameter_signature`**: Typed parameter list of each `function_enter` point. Java: `skip_types`, `variadic_types` (parameter type to suffix), `suffix_field` (dimensions). C family: `declarator_field` (a `parameter_types` node is its specifiers plus its declarator with the `strip_types` names removed, so `const char *s` reads `const char*`; any other node, a K&R identifier or a macro, leaves the function without a signature), `literal_types` (named or anonymous nodes standing for themselves, `...`), `tight_punctuation` (characters written without surrounding spaces).
* **`call_graph`**: Drives `analysis/cfg/callgraph.py` for a language: `call_nodes` (call node type to the field holding the callee), `callee_nodes` (how a callee expression yields name, scope and receiver), `this_types`, `binding_nodes` and `field_nodes` (declarations that bind a name to a type), `base_clause_types` and `type_name_types` (inheritance), `type_keywords` (dropped from written types), `template_open` (where template arguments start) and `inferred_types` (`auto`, no declared type). Confidences come from `call_graph.confidence` in `config.json`. A language without it has no C-family call graph.
* **`terminating_types`**: Node types that unconditionally end control flow (e.g. `return_statement`, `throw_statement`). Used to detect whether an implicit function-exit checkpoint would be unreachable.
* **`constructor_invocation_types`**: Node types for delegating constructor calls that must remain the first statement in a body (e.g. Java's `explicit_constructor_invocation`). The `inside_start` insertion rule skips past these before placing its checkpoint.
* **`import_after_node_types`**: Top-level node types after which the runtime import should be placed (e.g. `package_declaration`). When set, the import insertion uses tree-sitter AST lookup instead of line-based scanning.
* **`unsupported_bodies`**: Body node types a frame cannot wrap (a C++ function-try-block) mapped to the reason listed in `skipped_functions`. `uninstrumented_name_fields` lists the fields that name a function held by its parent (`declarator` for a C++ lambda bound with `auto f = ...`).
* **`unsupported_function_tokens`**, **`unsupported_body_nodes`**, **`unsupported_scope_boundaries`**: Functions that cannot hold a frame (async, generators, coroutines, constexpr) are not instrumented and are listed in `AnalysisResult.metadata["skipped_functions"]` with the reason (Python's reads "energy via sampled basis; probe counts unsupported for generators/coroutines"; `codegreen project` surfaces them, and files whose analysis failed, as `skipped_functions` and `skipped_files`). The first two map a function child token / a body node type to the reason; the third lists nested scopes whose bodies are not scanned.
* **`uninstrumented_function_types`**: Map of function node types that no query captures (JS arrow functions and function expressions, generator declarations) to the reason. Each such function that has a name (its own, or its `variable_declarator`'s) is listed in `skipped_functions`; anonymous callbacks are not.
* **Inline bodies**: Before analysis, a function body whose first statement shares a line with the signature or `{` (`def f(): a; b`, `int f() { return 1; }`), or whose statement follows a `constructor_invocation_types` node on the same line, has its statements split onto their own lines (whitespace, `;` separators and line breaks only), so a frame can wrap them. A body that still cannot hold a frame is listed in `skipped_functions`.
* **`non_braced_body_parents`**: Control-flow parent node types whose body field(s) may be a bare statement instead of a block. Used by the `BraceNormaliser` pre-pass to wrap such bodies with `{ ... }` before instrumentation, so probe insertion never escapes its enclosing scope. Each entry is `{"type": <parent>, "fields": [<field>...]}`. Example for Java: `{"type": "if_statement", "fields": ["consequence", "alternative"]}`. Empty array disables the pass for the language.

---

## Step-by-Step: Adding a Language

1. **Clone Template**: Copy `TEMPLATE.json` to `yourlang.json`.
2. **Define Nodes**: Use `tree-sitter parse` on a sample file to find the node names for functions and blocks.
3. **Set Strategy**: Decide if the language uses braces (like Java) or whitespace (like Python) and set `insertion_rules` accordingly.
4. **Add Templates**: Copy the language's "print" or "log" syntax into the `templates` section.
5. **Install**: Run `./install.sh` to sync the new config.
