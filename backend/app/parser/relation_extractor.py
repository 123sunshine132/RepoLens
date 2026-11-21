"""Scope-aware cross-file import and symbol relation extraction."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from tree_sitter import Node

from app.ingestion.github_loader import module_name
from app.parser.scope_analyzer import (
    ImportSpec,
    ScopeInfo,
    build_file_scopes,
    extract_dunder_all,
    extract_import_specs,
    node_text,
)

AttributeResolution = tuple[UUID | None, str, str, float, Literal["external", "bound"] | None]

# Standard Python builtins and ubiquitous stdlib container methods that should not
# create noisy unresolved/heuristic edges in the repository code graph.
PYTHON_BUILTINS = frozenset(
    {
        "abs",
        "aiter",
        "all",
        "anext",
        "any",
        "ascii",
        "bin",
        "bool",
        "breakpoint",
        "bytearray",
        "bytes",
        "callable",
        "chr",
        "classmethod",
        "compile",
        "complex",
        "delattr",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "eval",
        "exec",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "hash",
        "help",
        "hex",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "locals",
        "map",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "oct",
        "open",
        "ord",
        "pow",
        "print",
        "property",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "staticmethod",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "vars",
        "zip",
        "__import__",
        "BaseException",
        "Exception",
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "EOFError",
        "FileExistsError",
        "FileNotFoundError",
        "ImportError",
        "IndexError",
        "KeyError",
        "LookupError",
        "MemoryError",
        "ModuleNotFoundError",
        "NameError",
        "NotImplementedError",
        "OSError",
        "OverflowError",
        "PermissionError",
        "RecursionError",
        "RuntimeError",
        "StopAsyncIteration",
        "StopIteration",
        "SyntaxError",
        "SystemExit",
        "TimeoutError",
        "TypeError",
        "UnicodeDecodeError",
        "UnicodeEncodeError",
        "UnicodeError",
        "ValueError",
        "ZeroDivisionError",
        "Warning",
        "DeprecationWarning",
        "UserWarning",
        "RuntimeWarning",
    }
)

COMMON_METHOD_NAMES = frozenset(
    {
        "add",
        "append",
        "capitalize",
        "clear",
        "close",
        "copy",
        "count",
        "decode",
        "discard",
        "dump",
        "dumps",
        "encode",
        "endswith",
        "exists",
        "extend",
        "find",
        "findall",
        "flush",
        "format",
        "get",
        "glob",
        "index",
        "insert",
        "is_dir",
        "is_file",
        "isalnum",
        "isalpha",
        "isdigit",
        "islower",
        "isspace",
        "isupper",
        "items",
        "join",
        "keys",
        "load",
        "loads",
        "lower",
        "lstrip",
        "match",
        "mkdir",
        "partition",
        "pop",
        "popitem",
        "read",
        "read_bytes",
        "read_text",
        "readline",
        "readlines",
        "remove",
        "removeprefix",
        "removesuffix",
        "replace",
        "resolve",
        "reverse",
        "rfind",
        "rglob",
        "rpartition",
        "rsplit",
        "rstrip",
        "search",
        "seek",
        "send",
        "set",
        "setdefault",
        "sort",
        "split",
        "splitlines",
        "startswith",
        "strip",
        "sub",
        "tell",
        "title",
        "unlink",
        "update",
        "upper",
        "values",
        "write",
        "write_bytes",
        "write_text",
    }
)


@dataclass
class IndexedSymbolInput:
    """In-memory symbol descriptor created during parse_snapshot."""

    id: UUID
    file_id: UUID
    parent_id: UUID | None
    kind: str
    name: str
    qualified_name: str
    start_line: int
    end_line: int
    is_exported: bool
    is_test: bool
    node: Node
    declaration: Node


@dataclass
class ParsedFileInput:
    """In-memory Python file descriptor passed to repository relation extraction."""

    file_id: UUID
    path: str
    is_test: bool
    source: bytes
    root: Node
    symbols: list[IndexedSymbolInput]


@dataclass(frozen=True)
class ExtractedFileImport:
    source_file_id: UUID
    target_file_id: UUID | None
    imported_module: str
    imported_name: str | None
    alias: str | None
    resolution_status: str
    line: int


@dataclass(frozen=True)
class ExtractedSymbolEdge:
    source_symbol_id: UUID
    target_symbol_id: UUID | None
    relation_type: str
    target_name: str
    resolution_status: str
    resolution_method: str
    heuristic_weight: float
    evidence_file_id: UUID
    start_line: int


@dataclass(frozen=True)
class ResolvedImportBinding:
    spec: ImportSpec
    target_file_id: UUID | None
    target_module: str | None
    target_symbol_id: UUID | None
    resolution_method: str | None  # EXPLICIT_IMPORT | INIT_REEXPORT | None
    is_module_binding: bool


def resolve_relative_module(
    current_module: str, is_package_init: bool, dots: int, suffix: str
) -> str | None:
    if dots == 0:
        return suffix or None
    parts = [] if current_module == "__root__" else current_module.split(".")
    base = list(parts) if is_package_init else parts[:-1]
    ascend = dots - 1
    if ascend > len(base):
        return None
    if ascend:
        base = base[:-ascend]
    if suffix:
        base.extend(suffix.split("."))
    return ".".join(base) if base else None


def _extract_dotted_chain(node: Node, source: bytes) -> list[str] | None:
    """Return identifier segments for a pure dotted attribute chain (e.g. `pkg.sub.work`)."""
    parts: list[str] = []
    cur: Node | None = node
    while cur is not None:
        if cur.type == "identifier":
            parts.append(node_text(cur, source))
            parts.reverse()
            return parts
        if cur.type == "attribute":
            attr_node = cur.child_by_field_name("attribute")
            if attr_node is None:
                return None
            parts.append(node_text(attr_node, source))
            cur = cur.child_by_field_name("object")
            continue
        return None
    return None


def extract_repository_relations(
    files: list[ParsedFileInput],
) -> tuple[list[ExtractedFileImport], list[ExtractedSymbolEdge]]:
    """Extract file imports and scope-aware symbol edges across a Python build."""
    module_to_file: dict[str, ParsedFileInput] = {}
    file_to_module: dict[UUID, str] = {}
    file_is_init: dict[UUID, bool] = {}
    symbol_by_id: dict[UUID, IndexedSymbolInput] = {}
    file_top_symbols: dict[UUID, dict[str, IndexedSymbolInput]] = {}
    file_module_symbol: dict[UUID, IndexedSymbolInput] = {}
    class_methods: dict[UUID, dict[str, IndexedSymbolInput]] = {}

    for pf in files:
        mod = module_name(pf.path)
        is_init = Path(pf.path).name == "__init__.py"
        module_to_file[mod] = pf
        file_to_module[pf.file_id] = mod
        file_is_init[pf.file_id] = is_init
        top: dict[str, IndexedSymbolInput] = {}
        mod_sym: IndexedSymbolInput | None = None
        for sym in pf.symbols:
            symbol_by_id[sym.id] = sym
            if sym.kind == "module":
                mod_sym = sym
            elif mod_sym is not None and sym.parent_id == mod_sym.id:
                top[sym.name] = sym
            if sym.kind == "method" and sym.parent_id is not None:
                class_methods.setdefault(sym.parent_id, {})[sym.name] = sym
        file_top_symbols[pf.file_id] = top
        if mod_sym is not None:
            file_module_symbol[pf.file_id] = mod_sym

    file_scopes = {
        pf.file_id: build_file_scopes(
            [(s.id, s.kind, s.name, s.parent_id, s.declaration) for s in pf.symbols],
            pf.source,
        )
        for pf in files
    }

    # Retain import statements as dependencies, and use the last direct module binding
    # when a definition and an import compete for the same name.
    raw_file_imports: dict[UUID, list[ImportSpec]] = {}
    module_imports: dict[UUID, dict[str, ImportSpec]] = {}
    ambiguous_module_names: dict[UUID, set[str]] = {}
    for pf in files:
        specs = [
            spec
            for stmt in pf.root.named_children
            if stmt.type in {"import_statement", "import_from_statement"}
            for spec in extract_import_specs(stmt, pf.source)
        ]
        raw_file_imports[pf.file_id] = specs
        active = {spec.local_name: spec for spec in specs if spec.local_name != "*"}
        top = file_top_symbols[pf.file_id]
        ambiguous: set[str] = set()
        for name, spec in list(active.items()):
            definition = top.get(name)
            if definition is None:
                continue
            if definition.start_line < spec.line:
                del top[name]
            elif definition.node.parent == pf.root:
                del active[name]
            else:
                ambiguous.add(name)
        mod_sym = file_module_symbol.get(pf.file_id)
        if mod_sym is not None:
            lexical_imports = file_scopes[pf.file_id][mod_sym.id].local_imports
            for name in top.keys() | active.keys():
                scoped_import = lexical_imports.get(name)
                binding_line = top[name].start_line if name in top else active[name].line
                if scoped_import is not None and scoped_import.line > binding_line:
                    ambiguous.add(name)
        module_imports[pf.file_id] = active
        ambiguous_module_names[pf.file_id] = ambiguous

    def is_module_shadowed(file_id: UUID, name: str) -> bool:
        mod_sym = file_module_symbol.get(file_id)
        if mod_sym is None:
            return False
        mod_scope = file_scopes[file_id][mod_sym.id]
        return name in mod_scope.local_bindings or name in ambiguous_module_names[file_id]

    # Build global uniqueness index for public non-test symbols (used for UNIQUE_GLOBAL_HEURISTIC).
    public_top_by_name: dict[str, list[IndexedSymbolInput]] = {}
    public_method_by_name: dict[str, list[IndexedSymbolInput]] = {}
    for sym in symbol_by_id.values():
        if not sym.is_exported or sym.is_test:
            continue
        if sym.kind in {"function", "class"}:
            parent = symbol_by_id.get(sym.parent_id) if sym.parent_id else None
            if (
                parent is not None
                and parent.kind == "module"
                and file_top_symbols[sym.file_id].get(sym.name) is sym
                and not is_module_shadowed(sym.file_id, sym.name)
            ):
                public_top_by_name.setdefault(sym.name, []).append(sym)
        elif sym.kind == "method":
            public_method_by_name.setdefault(sym.name, []).append(sym)

    unique_top_symbols: dict[str, IndexedSymbolInput] = {
        name: syms[0]
        for name, syms in public_top_by_name.items()
        if len(syms) == 1 and name not in PYTHON_BUILTINS
    }
    unique_method_symbols: dict[str, IndexedSymbolInput] = {
        name: syms[0]
        for name, syms in public_method_by_name.items()
        if len(syms) == 1 and name not in COMMON_METHOD_NAMES and name not in PYTHON_BUILTINS
    }

    # One-level __init__.py re-exports: (package_module, exported_name) -> (target_file, target_sym)
    init_reexports: dict[tuple[str, str], tuple[UUID, UUID | None]] = {}
    for pf in files:
        if not file_is_init[pf.file_id]:
            continue
        pkg_mod = file_to_module[pf.file_id]
        dunder_all = extract_dunder_all(pf.root, pf.source)
        for spec in module_imports[pf.file_id].values():
            if not spec.is_from or not spec.imported_name or spec.imported_name == "*":
                continue
            exported_name = spec.local_name
            if dunder_all is not None and exported_name not in dunder_all:
                continue
            if is_module_shadowed(pf.file_id, exported_name):
                continue
            target_mod = resolve_relative_module(pkg_mod, True, spec.dots, spec.module)
            if target_mod is None:
                continue
            # Case 1: `from .sub import Symbol` where sub is a file/module in repo
            target_pf = module_to_file.get(target_mod)
            if target_pf is not None and target_pf.file_id != pf.file_id:
                if (
                    is_module_shadowed(target_pf.file_id, spec.imported_name)
                    or spec.imported_name in module_imports[target_pf.file_id]
                ):
                    init_reexports[(pkg_mod, exported_name)] = (target_pf.file_id, None)
                    continue
                sym = file_top_symbols[target_pf.file_id].get(spec.imported_name)
                if sym is not None:
                    init_reexports[(pkg_mod, exported_name)] = (target_pf.file_id, sym.id)
                    continue
            # Case 2: `from . import submod` where pkg.submod is a submodule file
            sub_mod = f"{target_mod}.{spec.imported_name}" if target_mod else spec.imported_name
            sub_pf = module_to_file.get(sub_mod)
            if sub_pf is not None and sub_pf.file_id != pf.file_id:
                mod_sym = file_module_symbol.get(sub_pf.file_id)
                init_reexports[(pkg_mod, exported_name)] = (
                    sub_pf.file_id,
                    mod_sym.id if mod_sym else None,
                )

    def resolve_import_spec(pf: ParsedFileInput, spec: ImportSpec) -> ResolvedImportBinding:
        cur_mod = file_to_module[pf.file_id]
        is_init = file_is_init[pf.file_id]
        target_mod = resolve_relative_module(cur_mod, is_init, spec.dots, spec.module)
        if not spec.is_from:
            # `import a.b` or `import a.b as c`: resolve the actual imported module `a.b`.
            if target_mod is None:
                return ResolvedImportBinding(spec, None, None, None, None, True)
            target_pf = module_to_file.get(target_mod)
            if target_pf is not None:
                mod_sym = file_module_symbol.get(target_pf.file_id)
                return ResolvedImportBinding(
                    spec,
                    target_pf.file_id,
                    target_mod,
                    mod_sym.id if mod_sym else None,
                    "EXPLICIT_IMPORT",
                    True,
                )
            return ResolvedImportBinding(spec, None, target_mod, None, None, True)

        # `from mod import name [as alias]`
        if target_mod is None:
            return ResolvedImportBinding(spec, None, None, None, None, False)
        if spec.imported_name == "*":
            target_pf = module_to_file.get(target_mod)
            return ResolvedImportBinding(
                spec,
                target_pf.file_id if target_pf else None,
                target_mod,
                file_module_symbol[target_pf.file_id].id
                if target_pf and target_pf.file_id in file_module_symbol
                else None,
                "EXPLICIT_IMPORT" if target_pf else None,
                True,
            )

        imported = spec.imported_name or ""
        target_pf = module_to_file.get(target_mod)
        if target_pf is not None:
            if is_module_shadowed(target_pf.file_id, imported):
                return ResolvedImportBinding(spec, target_pf.file_id, target_mod, None, None, False)
            # 1) Directly defined in target module
            direct_sym = file_top_symbols[target_pf.file_id].get(imported)
            if direct_sym is not None:
                return ResolvedImportBinding(
                    spec,
                    target_pf.file_id,
                    target_mod,
                    direct_sym.id,
                    "EXPLICIT_IMPORT",
                    False,
                )
            # 2) One-level __init__.py re-export
            reexport = init_reexports.get((target_mod, imported))
            if reexport is not None:
                re_file_id, re_sym_id = reexport
                re_sym = symbol_by_id.get(re_sym_id) if re_sym_id else None
                return ResolvedImportBinding(
                    spec,
                    re_file_id,
                    file_to_module[re_file_id],
                    re_sym_id,
                    "INIT_REEXPORT" if re_sym_id is not None else None,
                    re_sym is not None and re_sym.kind == "module",
                )
            if imported in module_imports[target_pf.file_id]:
                return ResolvedImportBinding(spec, target_pf.file_id, target_mod, None, None, False)
        # 3) Submodule import: `from pkg import submod`
        sub_mod = f"{target_mod}.{imported}" if target_mod else imported
        sub_pf = module_to_file.get(sub_mod)
        if sub_pf is not None:
            mod_sym = file_module_symbol.get(sub_pf.file_id)
            return ResolvedImportBinding(
                spec,
                sub_pf.file_id,
                sub_mod,
                mod_sym.id if mod_sym else None,
                "EXPLICIT_IMPORT",
                True,
            )
        # 4) Target module exists in repo, but symbol wasn't statically resolved
        if target_pf is not None:
            return ResolvedImportBinding(spec, target_pf.file_id, target_mod, None, None, False)
        return ResolvedImportBinding(spec, None, target_mod, None, None, False)

    # Pass 2: materialize FileImport records, per-file binding tables, and IMPORTS_SYMBOL edges.
    extracted_imports: list[ExtractedFileImport] = []
    file_bindings: dict[UUID, dict[str, ResolvedImportBinding]] = {}
    file_dotted_bindings: dict[UUID, dict[str, ResolvedImportBinding]] = {}
    edge_set: set[ExtractedSymbolEdge] = set()

    def add_edge(edge: ExtractedSymbolEdge) -> None:
        if edge.target_symbol_id == edge.source_symbol_id:
            return
        edge_set.add(edge)

    repo_root_packages = {m.split(".")[0] for m in module_to_file if m != "__root__"}

    def resolve_root_package_binding(spec: ImportSpec, root_mod: str) -> ResolvedImportBinding:
        root_pf = module_to_file.get(root_mod)
        if root_pf is not None:
            root_mod_sym = file_module_symbol.get(root_pf.file_id)
            return ResolvedImportBinding(
                spec,
                root_pf.file_id,
                root_mod,
                root_mod_sym.id if root_mod_sym else None,
                "EXPLICIT_IMPORT",
                True,
            )
        return ResolvedImportBinding(spec, None, root_mod, None, None, True)

    for pf in files:
        bindings: dict[str, ResolvedImportBinding] = {}
        dotted_bindings: dict[str, ResolvedImportBinding] = {}
        mod_sym = file_module_symbol.get(pf.file_id)
        for spec in raw_file_imports[pf.file_id]:
            resolved = resolve_import_spec(pf, spec)
            display_mod = resolved.target_module or (
                "." * spec.dots + spec.module if spec.dots else spec.module
            )
            if resolved.target_file_id is not None:
                imp_status = "RESOLVED"
            elif spec.dots > 0 or (display_mod.split(".")[0] in repo_root_packages):
                imp_status = "UNRESOLVED"
            else:
                imp_status = "EXTERNAL"
            extracted_imports.append(
                ExtractedFileImport(
                    source_file_id=pf.file_id,
                    target_file_id=resolved.target_file_id,
                    imported_module=display_mod,
                    imported_name=spec.imported_name,
                    alias=spec.alias,
                    resolution_status=imp_status,
                    line=spec.line,
                )
            )
            if not spec.is_from and spec.alias is None and "." in spec.module:
                # Preserve imported module path (`pkg.sub`) and Python's local root (`pkg`).
                dotted_bindings[resolved.target_module or spec.module] = resolved
                parts = spec.module.split(".")
                for i in range(1, len(parts)):
                    prefix = ".".join(parts[:i])
                    prefix_pf = module_to_file.get(prefix)
                    if prefix_pf is not None:
                        prefix_sym = file_module_symbol.get(prefix_pf.file_id)
                        dotted_bindings.setdefault(
                            prefix,
                            ResolvedImportBinding(
                                spec,
                                prefix_pf.file_id,
                                prefix,
                                prefix_sym.id if prefix_sym else None,
                                "EXPLICIT_IMPORT",
                                True,
                            ),
                        )
                bindings[spec.local_name] = resolve_root_package_binding(spec, spec.local_name)
            elif not spec.is_from and spec.alias is None:
                bindings[spec.local_name] = resolved
            elif spec.local_name != "*":
                bindings[spec.local_name] = resolved
                root_key = spec.local_name
                dotted_bindings = {
                    k: v
                    for k, v in dotted_bindings.items()
                    if k != root_key and not k.startswith(f"{root_key}.")
                }
            if (
                mod_sym is not None
                and resolved.target_symbol_id is not None
                and resolved.resolution_method is not None
            ):
                add_edge(
                    ExtractedSymbolEdge(
                        source_symbol_id=mod_sym.id,
                        target_symbol_id=resolved.target_symbol_id,
                        relation_type="IMPORTS_SYMBOL",
                        target_name=spec.imported_name or display_mod,
                        resolution_status="RESOLVED",
                        resolution_method=resolved.resolution_method,
                        heuristic_weight=0.90,
                        evidence_file_id=pf.file_id,
                        start_line=spec.line,
                    )
                )
        file_bindings[pf.file_id] = bindings
        file_dotted_bindings[pf.file_id] = dotted_bindings

    # Pass 3: INHERITS edges and the C3 MRO inheritance graph.
    class_base_slots: dict[UUID, list[UUID | None]] = {}
    benign_base_names = frozenset(
        {"object", "Generic", "typing.Generic", "Protocol", "typing.Protocol", "ABC", "abc.ABC"}
    )

    def compute_class_mro(
        class_id: UUID, active: frozenset[UUID] = frozenset()
    ) -> tuple[list[UUID], bool]:
        """Compute Python C3 MRO for `class_id`, returning `(mro_prefix, is_complete)`.

        When multiple inheritance contains any unresolved/incomplete base or an inconsistent
        hierarchy, returns `([class_id], False)` so callers never guess a wrong method order.
        """
        if class_id in active:
            return [], False
        slots = class_base_slots.get(class_id, [])
        if not slots:
            return [class_id], True
        next_active = active | {class_id}
        if len(slots) == 1:
            base_id = slots[0]
            if base_id is None:
                return [class_id], False
            base_mro, base_complete = compute_class_mro(base_id, next_active)
            if not base_mro:
                return [class_id], False
            return [class_id, *base_mro], base_complete

        if any(slot is None for slot in slots):
            return [class_id], False
        resolved_bases: list[UUID] = [slot for slot in slots if slot is not None]
        base_mros: list[list[UUID]] = []
        for base_id in resolved_bases:
            b_mro, b_complete = compute_class_mro(base_id, next_active)
            if not b_complete or not b_mro:
                return [class_id], False
            base_mros.append(b_mro)

        seqs: list[list[UUID]] = [list(m) for m in base_mros] + [list(resolved_bases)]
        result: list[UUID] = [class_id]
        while True:
            seqs = [s for s in seqs if s]
            if not seqs:
                return result, True
            candidate: UUID | None = None
            for seq in seqs:
                head = seq[0]
                if not any(head in other[1:] for other in seqs):
                    candidate = head
                    break
            if candidate is None:
                return [class_id], False
            result.append(candidate)
            for seq in seqs:
                if seq and seq[0] == candidate:
                    seq.pop(0)

    def lookup_inherited_method(
        class_id: UUID, method_name: str, *, after: UUID | None = None
    ) -> UUID | None:
        mro, _ = compute_class_mro(class_id)
        anchor = class_id if after is None else after
        if anchor not in mro:
            return None
        for base_id in mro[mro.index(anchor) + 1 :]:
            meth = class_methods.get(base_id, {}).get(method_name)
            if meth is not None:
                return meth.id
        return None

    def lexical_scope_chain(pf: ParsedFileInput, scope: ScopeInfo) -> list[ScopeInfo]:
        """Return lexical scopes from nearest to farthest, skipping enclosing class bodies."""
        if scope.kind == "module":
            return []
        scopes_map = file_scopes.get(pf.file_id, {})
        chain = [scope]
        for eid in scope.enclosing_scope_ids:
            enc = scopes_map.get(eid)
            if enc is not None:
                chain.append(enc)
        return chain

    def receiver_class(pf: ParsedFileInput, scope: ScopeInfo, name: str) -> UUID | None:
        for binding_scope in lexical_scope_chain(pf, scope):
            if binding_scope.receiver_name == name:
                return binding_scope.enclosing_class_id
            if (
                name in binding_scope.own_shadowed_names
                or name in binding_scope.local_imports
                or name in binding_scope.nested_defs
            ):
                break
        return None

    def resolve_module_step(
        mod_file_id: UUID, attr: str
    ) -> tuple[UUID | None, UUID | None, str | None]:
        """Resolve one attribute step on a module file.

        Returns `(symbol_id, submodule_file_id_if_module, resolution_method)`.
        """
        if is_module_shadowed(mod_file_id, attr):
            return None, None, None
        direct = file_top_symbols[mod_file_id].get(attr)
        if direct is not None:
            return direct.id, None, "EXPLICIT_IMPORT"
        mod_name_str = file_to_module[mod_file_id]
        reexport = init_reexports.get((mod_name_str, attr))
        if reexport is not None:
            re_file_id, re_sym_id = reexport
            if re_sym_id is not None:
                re_sym = symbol_by_id.get(re_sym_id)
                sub_fid = re_file_id if (re_sym is not None and re_sym.kind == "module") else None
                return re_sym_id, sub_fid, "INIT_REEXPORT"
            return None, None, None
        if attr in module_imports[mod_file_id]:
            return None, None, None
        sub_pf = module_to_file.get(f"{mod_name_str}.{attr}")
        if sub_pf is not None and sub_pf.file_id in file_module_symbol:
            return file_module_symbol[sub_pf.file_id].id, sub_pf.file_id, "EXPLICIT_IMPORT"
        return None, None, None

    def resolve_name_in_scope(
        pf: ParsedFileInput, scope: ScopeInfo, name: str
    ) -> tuple[UUID | None, str, str, float]:
        """Resolve a bare identifier from nearest to farthest lexical scope."""
        # 1) Walk current & enclosing lexical scopes nearest-to-farthest
        for sc in lexical_scope_chain(pf, scope):
            if name in sc.nested_defs:
                return sc.nested_defs[name], "RESOLVED", "LOCAL_LEXICAL", 0.95
            if name in sc.local_imports:
                spec = sc.local_imports[name]
                resolved = (
                    resolve_root_package_binding(spec, name)
                    if (not spec.is_from and spec.alias is None and "." in spec.module)
                    else resolve_import_spec(pf, spec)
                )
                if resolved.target_symbol_id is not None and resolved.resolution_method is not None:
                    return resolved.target_symbol_id, "RESOLVED", resolved.resolution_method, 0.90
                return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0
            if name in sc.own_shadowed_names:
                return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0
        # 2) Module-level rebinding shadows module defs/imports
        if is_module_shadowed(pf.file_id, name):
            return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0
        # 3) Same-file top-level definition
        top_sym = file_top_symbols[pf.file_id].get(name)
        if top_sym is not None:
            return top_sym.id, "RESOLVED", "LOCAL_LEXICAL", 0.95
        # 4) Module-level import binding
        binding = file_bindings[pf.file_id].get(name)
        if binding is not None:
            if binding.target_symbol_id is not None and binding.resolution_method is not None:
                return binding.target_symbol_id, "RESOLVED", binding.resolution_method, 0.90
            return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0
        # 5) Repo-unique public top-level symbol heuristic
        unique = unique_top_symbols.get(name)
        if unique is not None:
            return unique.id, "CANDIDATE", "UNIQUE_GLOBAL_HEURISTIC", 0.45
        return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0

    def _walk_attr_chain(
        *,
        start_file_id: UUID | None,
        start_sym_id: UUID | None,
        start_method: str,
        start_weight: float,
        remaining: list[str],
    ) -> AttributeResolution:
        cur_file_id = start_file_id
        cur_sym_id = start_sym_id
        cur_method = start_method
        cur_weight = start_weight
        for idx, attr in enumerate(remaining):
            if cur_file_id is not None:
                next_sym, next_file, step_method = resolve_module_step(cur_file_id, attr)
                if next_sym is None or step_method is None:
                    return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, "bound"
                cur_sym_id = next_sym
                cur_file_id = next_file
                cur_method = step_method
                cur_weight = 0.90
                continue
            if cur_sym_id is not None:
                sym = symbol_by_id.get(cur_sym_id)
                if sym is not None and sym.kind == "class" and idx == len(remaining) - 1:
                    meth = class_methods.get(sym.id, {}).get(attr)
                    if meth is not None:
                        return meth.id, "RESOLVED", cur_method, cur_weight, None
                    inherited = lookup_inherited_method(sym.id, attr)
                    if inherited is not None:
                        return inherited, "CANDIDATE", "INHERITED_CANDIDATE", 0.75, None
            return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None
        if cur_sym_id is not None:
            return cur_sym_id, "RESOLVED", cur_method, cur_weight, None
        return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None

    def resolve_dotted_expr(
        pf: ParsedFileInput, scope: ScopeInfo, node: Node
    ) -> AttributeResolution:
        """Resolve an identifier or full attribute chain (e.g. Base, pkg.sub.work, pkg.sub.C.m).

        The final field distinguishes external names and unresolved attributes of a
        known repository module from unknown receivers. The unique-method heuristic
        only applies to unknown receivers.
        """
        if node.type == "identifier":
            name = node_text(node, pf.source)
            if name in PYTHON_BUILTINS and name not in scope.shadowed_names:
                top_sym = file_top_symbols[pf.file_id].get(name)
                if top_sym is None and name not in scope.nested_defs:
                    return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, "external"
            sid, status, method, weight = resolve_name_in_scope(pf, scope, name)
            is_ext = (
                sid is None
                and name in file_bindings[pf.file_id]
                and file_bindings[pf.file_id][name].target_file_id is None
                and name not in repo_root_packages
                and name not in scope.shadowed_names
                and not is_module_shadowed(pf.file_id, name)
            )
            return sid, status, method, weight, "external" if is_ext else None

        if node.type == "attribute":
            parts = _extract_dotted_chain(node, pf.source)
            if parts is None or len(parts) < 2:
                return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None
            root = parts[0]

            def _is_unaliased_pkg_spec(spec: ImportSpec, name: str) -> bool:
                return (
                    not spec.is_from
                    and spec.alias is None
                    and (spec.module == name or spec.module.startswith(f"{name}."))
                )

            def _resolve_from_binding(
                binding: ResolvedImportBinding, consumed: int
            ) -> AttributeResolution:
                if binding.target_file_id is None:
                    mod_root = (binding.target_module or binding.spec.module).split(".")[0]
                    is_ext = (mod_root not in repo_root_packages) and (binding.spec.dots == 0)
                    namespace = "external" if is_ext else None
                    return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, namespace
                if binding.target_symbol_id is None and not binding.is_module_binding:
                    return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, "bound"
                if binding.is_module_binding:
                    return _walk_attr_chain(
                        start_file_id=binding.target_file_id,
                        start_sym_id=binding.target_symbol_id,
                        start_method=binding.resolution_method or "EXPLICIT_IMPORT",
                        start_weight=0.90,
                        remaining=parts[consumed:],
                    )
                return _walk_attr_chain(
                    start_file_id=None,
                    start_sym_id=binding.target_symbol_id,
                    start_method=binding.resolution_method or "EXPLICIT_IMPORT",
                    start_weight=0.90,
                    remaining=parts[consumed:],
                )

            def _match_scope_imports(
                dotted_map: dict[str, ImportSpec], single_map: dict[str, ImportSpec]
            ) -> tuple[ResolvedImportBinding, int] | None:
                # Resolve root binding FIRST before consulting any dotted submodule entries.
                single = single_map.get(root)
                if single is None:
                    return None
                if _is_unaliased_pkg_spec(single, root):
                    for k in range(len(parts), 1, -1):
                        prefix = ".".join(parts[:k])
                        spec = dotted_map.get(prefix)
                        if spec is not None:
                            return resolve_import_spec(pf, spec), k
                    if "." in single.module:
                        return resolve_root_package_binding(single, root), 1
                return resolve_import_spec(pf, single), 1

            # 1) Walk current & enclosing lexical scopes nearest-to-farthest
            for sc in lexical_scope_chain(pf, scope):
                if root in sc.nested_defs:
                    return _walk_attr_chain(
                        start_file_id=None,
                        start_sym_id=sc.nested_defs[root],
                        start_method="LOCAL_LEXICAL",
                        start_weight=0.95,
                        remaining=parts[1:],
                    )
                if root in sc.local_imports:
                    matched = _match_scope_imports(sc.local_dotted_imports, sc.local_imports)
                    if matched is not None:
                        return _resolve_from_binding(matched[0], matched[1])
                    return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None
                if root in sc.own_shadowed_names:
                    return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None
            # 2) Module-level shadowing blocks module definitions/imports
            if is_module_shadowed(pf.file_id, root):
                return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None
            # 3) Same-file top-level definition
            if root in file_top_symbols[pf.file_id]:
                return _walk_attr_chain(
                    start_file_id=None,
                    start_sym_id=file_top_symbols[pf.file_id][root].id,
                    start_method="LOCAL_LEXICAL",
                    start_weight=0.95,
                    remaining=parts[1:],
                )
            # 4) Module-level import binding (resolve `root` FIRST before dotted submodules)
            binding = file_bindings[pf.file_id].get(root)
            if binding is not None:
                if _is_unaliased_pkg_spec(binding.spec, root):
                    file_dotted = file_dotted_bindings[pf.file_id]
                    for k in range(len(parts), 1, -1):
                        prefix = ".".join(parts[:k])
                        dotted_binding = file_dotted.get(prefix)
                        if dotted_binding is not None:
                            return _resolve_from_binding(dotted_binding, k)
                return _resolve_from_binding(binding, 1)
        return None, "UNRESOLVED", "SHADOWED_OR_DYNAMIC", 0.0, None

    for pf in files:
        scopes = file_scopes[pf.file_id]
        for sym in pf.symbols:
            if sym.kind != "class":
                continue
            supers = sym.declaration.child_by_field_name("superclasses")
            if supers is None:
                continue
            parent_scope = scopes.get(sym.parent_id) if sym.parent_id else scopes[sym.id]
            if parent_scope is None:
                parent_scope = scopes[sym.id]
            for base_node in supers.named_children:
                if base_node.type == "keyword_argument":
                    continue
                target_node = base_node
                # Unwrap Generic[T] -> Generic
                if target_node.type == "subscript":
                    val = target_node.child_by_field_name("value")
                    if val is not None:
                        target_node = val
                target_name = node_text(target_node, pf.source)
                tid, status, method, weight, binding_kind = resolve_dotted_expr(
                    pf, parent_scope, target_node
                )
                if tid is not None and symbol_by_id[tid].kind == "class":
                    class_base_slots.setdefault(sym.id, []).append(tid)
                    add_edge(
                        ExtractedSymbolEdge(
                            source_symbol_id=sym.id,
                            target_symbol_id=tid,
                            relation_type="INHERITS",
                            target_name=target_name,
                            resolution_status=status,
                            resolution_method=method,
                            heuristic_weight=weight,
                            evidence_file_id=pf.file_id,
                            start_line=target_node.start_point.row + 1,
                        )
                    )
                else:
                    if target_name not in benign_base_names:
                        class_base_slots.setdefault(sym.id, []).append(None)
                    if binding_kind != "external" and target_name not in PYTHON_BUILTINS:
                        add_edge(
                            ExtractedSymbolEdge(
                                source_symbol_id=sym.id,
                                target_symbol_id=None,
                                relation_type="INHERITS",
                                target_name=target_name,
                                resolution_status="UNRESOLVED",
                                resolution_method="SHADOWED_OR_DYNAMIC",
                                heuristic_weight=0.0,
                                evidence_file_id=pf.file_id,
                                start_line=target_node.start_point.row + 1,
                            )
                        )

    def resolve_super_call(
        pf: ParsedFileInput, scope: ScopeInfo, obj: Node, method_name: str
    ) -> UUID | None:
        if (
            is_module_shadowed(pf.file_id, "super")
            or "super" in file_top_symbols[pf.file_id]
            or "super" in file_bindings[pf.file_id]
            or any(
                "super" in sc.own_shadowed_names
                or "super" in sc.local_imports
                or "super" in sc.nested_defs
                for sc in lexical_scope_chain(pf, scope)
            )
        ):
            return None
        arguments = obj.child_by_field_name("arguments")
        if arguments is None:
            return None
        args = [arg for arg in arguments.named_children if arg.type != "comment"]
        if not args:
            if scope.receiver_name is None or scope.enclosing_class_id is None:
                return None
            return lookup_inherited_method(scope.enclosing_class_id, method_name)
        if len(args) != 2 or args[1].type != "identifier":
            return None
        cls_id = receiver_class(pf, scope, node_text(args[1], pf.source))
        anchor, status, _, _, _ = resolve_dotted_expr(pf, scope, args[0])
        if cls_id is None or anchor is None or status != "RESOLVED":
            return None
        return lookup_inherited_method(cls_id, method_name, after=anchor)

    def resolve_call(
        pf: ParsedFileInput,
        call_node: Node,
        cur_sym: IndexedSymbolInput,
        cur_scope: ScopeInfo,
    ) -> None:
        fn = call_node.child_by_field_name("function")
        if fn is None:
            return
        line = fn.start_point.row + 1
        raw_target = node_text(fn, pf.source)[:200]
        if fn.type == "identifier":
            name = node_text(fn, pf.source)
            if (
                name in PYTHON_BUILTINS
                and name not in cur_scope.shadowed_names
                and name not in cur_scope.nested_defs
                and name not in file_top_symbols[pf.file_id]
            ):
                return
            tid, status, method, weight = resolve_name_in_scope(pf, cur_scope, name)
            if tid is None:
                binding = file_bindings[pf.file_id].get(name)
                if (
                    binding is not None
                    and binding.target_file_id is None
                    and name not in repo_root_packages
                    and name not in cur_scope.shadowed_names
                    and not is_module_shadowed(pf.file_id, name)
                ):
                    return
            add_edge(
                ExtractedSymbolEdge(
                    source_symbol_id=cur_sym.id,
                    target_symbol_id=tid,
                    relation_type="CALLS",
                    target_name=raw_target,
                    resolution_status=status,
                    resolution_method=method,
                    heuristic_weight=weight,
                    evidence_file_id=pf.file_id,
                    start_line=line,
                )
            )
            return

        if fn.type == "attribute":
            obj = fn.child_by_field_name("object")
            attr_node = fn.child_by_field_name("attribute")
            if obj is None or attr_node is None:
                return
            attr = node_text(attr_node, pf.source)
            # Case 1: self.method() / cls.method() on the actual method receiver.
            if (
                obj.type == "identifier"
                and node_text(obj, pf.source) in {"self", "cls"}
                and cur_scope.enclosing_class_id is not None
            ):
                cls_id = receiver_class(pf, cur_scope, node_text(obj, pf.source))
                own = class_methods.get(cls_id, {}).get(attr) if cls_id is not None else None
                if own is not None:
                    add_edge(
                        ExtractedSymbolEdge(
                            source_symbol_id=cur_sym.id,
                            target_symbol_id=own.id,
                            relation_type="CALLS",
                            target_name=raw_target,
                            resolution_status="RESOLVED",
                            resolution_method="SELF_METHOD",
                            heuristic_weight=0.85,
                            evidence_file_id=pf.file_id,
                            start_line=line,
                        )
                    )
                    return
                inherited = lookup_inherited_method(cls_id, attr) if cls_id is not None else None
                if inherited is not None:
                    add_edge(
                        ExtractedSymbolEdge(
                            source_symbol_id=cur_sym.id,
                            target_symbol_id=inherited,
                            relation_type="CALLS",
                            target_name=raw_target,
                            resolution_status="CANDIDATE",
                            resolution_method="INHERITED_CANDIDATE",
                            heuristic_weight=0.75,
                            evidence_file_id=pf.file_id,
                            start_line=line,
                        )
                    )
                    return
                add_edge(
                    ExtractedSymbolEdge(
                        source_symbol_id=cur_sym.id,
                        target_symbol_id=None,
                        relation_type="CALLS",
                        target_name=raw_target,
                        resolution_status="UNRESOLVED",
                        resolution_method="SHADOWED_OR_DYNAMIC",
                        heuristic_weight=0.0,
                        evidence_file_id=pf.file_id,
                        start_line=line,
                    )
                )
                return

            # Case 2: built-in super, with an implicit receiver or an explicit MRO anchor.
            super_fn = obj.child_by_field_name("function") if obj.type == "call" else None
            if (
                super_fn is not None
                and super_fn.type == "identifier"
                and node_text(super_fn, pf.source) == "super"
            ):
                inherited = resolve_super_call(pf, cur_scope, obj, attr)
                add_edge(
                    ExtractedSymbolEdge(
                        source_symbol_id=cur_sym.id,
                        target_symbol_id=inherited,
                        relation_type="CALLS",
                        target_name=raw_target,
                        resolution_status="CANDIDATE" if inherited else "UNRESOLVED",
                        resolution_method="INHERITED_CANDIDATE"
                        if inherited
                        else "SHADOWED_OR_DYNAMIC",
                        heuristic_weight=0.75 if inherited else 0.0,
                        evidence_file_id=pf.file_id,
                        start_line=line,
                    )
                )
                return

            # Case 3: module.func() / ClassName.method()
            tid, status, method, weight, binding_kind = resolve_dotted_expr(pf, cur_scope, fn)
            if binding_kind == "external":
                return
            if tid is not None:
                add_edge(
                    ExtractedSymbolEdge(
                        source_symbol_id=cur_sym.id,
                        target_symbol_id=tid,
                        relation_type="CALLS",
                        target_name=raw_target,
                        resolution_status=status,
                        resolution_method=method,
                        heuristic_weight=weight,
                        evidence_file_id=pf.file_id,
                        start_line=line,
                    )
                )
                return

            # Case 4: Repo-unique public method heuristic
            if binding_kind is None:
                unique_m = unique_method_symbols.get(attr)
                if unique_m is not None:
                    add_edge(
                        ExtractedSymbolEdge(
                            source_symbol_id=cur_sym.id,
                            target_symbol_id=unique_m.id,
                            relation_type="CALLS",
                            target_name=raw_target,
                            resolution_status="CANDIDATE",
                            resolution_method="UNIQUE_GLOBAL_HEURISTIC",
                            heuristic_weight=0.45,
                            evidence_file_id=pf.file_id,
                            start_line=line,
                        )
                    )
                    return

            # Case 5: Unresolved attribute call (ignore noisy common stdlib methods)
            if attr not in COMMON_METHOD_NAMES:
                add_edge(
                    ExtractedSymbolEdge(
                        source_symbol_id=cur_sym.id,
                        target_symbol_id=None,
                        relation_type="CALLS",
                        target_name=raw_target,
                        resolution_status="UNRESOLVED",
                        resolution_method="SHADOWED_OR_DYNAMIC",
                        heuristic_weight=0.0,
                        evidence_file_id=pf.file_id,
                        start_line=line,
                    )
                )
            return

        # Case 6: Dynamic call like `handlers[0]()` or `factory()()`
        add_edge(
            ExtractedSymbolEdge(
                source_symbol_id=cur_sym.id,
                target_symbol_id=None,
                relation_type="CALLS",
                target_name=raw_target,
                resolution_status="UNRESOLVED",
                resolution_method="SHADOWED_OR_DYNAMIC",
                heuristic_weight=0.0,
                evidence_file_id=pf.file_id,
                start_line=line,
            )
        )

    def walk_body(
        pf: ParsedFileInput,
        decl_node_ids: dict[int, IndexedSymbolInput],
        node: Node,
        cur_sym: IndexedSymbolInput,
        cur_scope: ScopeInfo,
    ) -> None:
        if node.id in decl_node_ids and node.id != cur_sym.declaration.id:
            return
        if node.type == "decorated_definition":
            inner = node.child_by_field_name("definition")
            if inner is not None and inner.id in decl_node_ids:
                return
        if node.type in {"import_statement", "import_from_statement"}:
            return
        if node.type == "call":
            resolve_call(pf, node, cur_sym, cur_scope)
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "attribute":
                obj = fn.child_by_field_name("object")
                if obj is not None:
                    walk_body(pf, decl_node_ids, obj, cur_sym, cur_scope)
            args = node.child_by_field_name("arguments")
            if args is not None:
                walk_body(pf, decl_node_ids, args, cur_sym, cur_scope)
            return
        if node.type == "attribute":
            tid, status, method, weight, _ = resolve_dotted_expr(pf, cur_scope, node)
            if tid is not None:
                add_edge(
                    ExtractedSymbolEdge(
                        source_symbol_id=cur_sym.id,
                        target_symbol_id=tid,
                        relation_type="REFERENCES",
                        target_name=node_text(node, pf.source)[:200],
                        resolution_status=status,
                        resolution_method=method,
                        heuristic_weight=weight,
                        evidence_file_id=pf.file_id,
                        start_line=node.start_point.row + 1,
                    )
                )
                return
        if node.type == "identifier":
            parent_node = node.parent
            if parent_node is not None and (
                (
                    parent_node.type == "keyword_argument"
                    and parent_node.child_by_field_name("name") == node
                )
                or (
                    parent_node.type == "attribute"
                    and parent_node.child_by_field_name("attribute") == node
                )
                or (
                    parent_node.type == "assignment"
                    and parent_node.child_by_field_name("left") == node
                )
            ):
                return
            name = node_text(node, pf.source)
            if (
                name not in PYTHON_BUILTINS
                and name not in {"self", "cls"}
                and name not in cur_scope.shadowed_names
                and (
                    name in cur_scope.nested_defs
                    or name in cur_scope.local_imports
                    or name in cur_scope.enclosing_nested_defs
                    or name in cur_scope.enclosing_local_imports
                    or name in file_top_symbols[pf.file_id]
                    or name in file_bindings[pf.file_id]
                )
            ):
                tid, status, method, weight = resolve_name_in_scope(pf, cur_scope, name)
                if tid is not None and status == "RESOLVED":
                    add_edge(
                        ExtractedSymbolEdge(
                            source_symbol_id=cur_sym.id,
                            target_symbol_id=tid,
                            relation_type="REFERENCES",
                            target_name=name,
                            resolution_status=status,
                            resolution_method=method,
                            heuristic_weight=weight,
                            evidence_file_id=pf.file_id,
                            start_line=node.start_point.row + 1,
                        )
                    )
            return

        for child in node.named_children:
            walk_body(pf, decl_node_ids, child, cur_sym, cur_scope)

    # Pass 4: extract CALLS and REFERENCES within every symbol body (respecting scope boundaries).
    for pf in files:
        scopes = file_scopes[pf.file_id]
        decl_node_ids = {s.declaration.id: s for s in pf.symbols if s.kind != "module"}

        for sym in pf.symbols:
            scope = scopes[sym.id]
            body = (
                sym.declaration
                if sym.kind == "module"
                else sym.declaration.child_by_field_name("body")
            )

            # Decorators evaluated in enclosing scope, attributed as REFERENCES.
            if sym.node.type == "decorated_definition":
                enc_scope = scopes.get(sym.parent_id) if sym.parent_id else scope
                if enc_scope is None:
                    enc_scope = scope
                for child in sym.node.named_children:
                    if child.type == "decorator" and child.named_children:
                        dec_expr = child.named_children[0]
                        target_expr = (
                            dec_expr.child_by_field_name("function")
                            if dec_expr.type == "call"
                            else dec_expr
                        )
                        if target_expr is not None:
                            tid, status, method, weight, _ = resolve_dotted_expr(
                                pf, enc_scope, target_expr
                            )
                            if tid is not None:
                                add_edge(
                                    ExtractedSymbolEdge(
                                        source_symbol_id=sym.id,
                                        target_symbol_id=tid,
                                        relation_type="REFERENCES",
                                        target_name=node_text(target_expr, pf.source),
                                        resolution_status=status,
                                        resolution_method=method,
                                        heuristic_weight=weight,
                                        evidence_file_id=pf.file_id,
                                        start_line=target_expr.start_point.row + 1,
                                    )
                                )

            if body is None:
                continue

            for child in body.named_children:
                walk_body(pf, decl_node_ids, child, sym, scope)

    # Pass 5: derive TESTS edges from test symbols referencing/calling non-test production symbols.
    test_edges: list[ExtractedSymbolEdge] = []
    for edge in edge_set:
        if edge.target_symbol_id is None or edge.resolution_status == "UNRESOLVED":
            continue
        src = symbol_by_id.get(edge.source_symbol_id)
        dst = symbol_by_id.get(edge.target_symbol_id)
        if src is None or dst is None:
            continue
        if (
            src.is_test
            and not dst.is_test
            and edge.relation_type
            in {
                "CALLS",
                "REFERENCES",
                "IMPORTS_SYMBOL",
                "INHERITS",
            }
        ):
            test_edges.append(
                ExtractedSymbolEdge(
                    source_symbol_id=edge.source_symbol_id,
                    target_symbol_id=edge.target_symbol_id,
                    relation_type="TESTS",
                    target_name=edge.target_name,
                    resolution_status=edge.resolution_status,
                    resolution_method=edge.resolution_method,
                    heuristic_weight=edge.heuristic_weight,
                    evidence_file_id=edge.evidence_file_id,
                    start_line=edge.start_line,
                )
            )
    edge_set.update(test_edges)

    sorted_edges = sorted(
        edge_set,
        key=lambda e: (
            str(e.evidence_file_id),
            e.start_line,
            e.relation_type,
            e.target_name,
            str(e.target_symbol_id or ""),
        ),
    )
    return extracted_imports, sorted_edges
