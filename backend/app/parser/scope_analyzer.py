"""Finite lexical scope analysis and shadowing guard for Python ASTs."""

from dataclasses import dataclass, field
from uuid import UUID

from tree_sitter import Node


@dataclass(frozen=True)
class ImportSpec:
    """Single import binding extracted from a Python scope."""

    module: str
    imported_name: str | None
    alias: str | None
    local_name: str
    dots: int
    line: int
    is_from: bool = False


@dataclass
class ScopeInfo:
    """Lexical bindings and shadowing facts for one symbol scope."""

    symbol_id: UUID
    kind: str
    parent_symbol_id: UUID | None
    enclosing_class_id: UUID | None
    receiver_name: str | None = None
    parameters: set[str] = field(default_factory=set)
    local_bindings: set[str] = field(default_factory=set)
    nested_defs: dict[str, UUID] = field(default_factory=dict)
    local_imports: dict[str, ImportSpec] = field(default_factory=dict)
    local_dotted_imports: dict[str, ImportSpec] = field(default_factory=dict)
    own_shadowed_names: set[str] = field(default_factory=set)
    shadowed_names: set[str] = field(default_factory=set)
    enclosing_scope_ids: tuple[UUID, ...] = ()
    enclosing_nested_defs: dict[str, UUID] = field(default_factory=dict)
    enclosing_local_imports: dict[str, ImportSpec] = field(default_factory=dict)
    enclosing_dotted_imports: dict[str, ImportSpec] = field(default_factory=dict)


def node_text(node: Node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def extract_target_names(node: Node | None, source: bytes) -> set[str]:
    """Extract bare identifier names bound by assignment/parameter/for/with targets."""
    if node is None:
        return set()
    t = node.type
    if t == "identifier":
        return {node_text(node, source)}
    if t in {"attribute", "subscript", "call", "keyword_separator", "positional_separator"}:
        return set()
    if t in {"default_parameter", "typed_default_parameter"}:
        return extract_target_names(node.child_by_field_name("name"), source)
    if t == "typed_parameter":
        for child in node.named_children:
            if child.type != "type":
                return extract_target_names(child, source)
        return set()
    if t in {"as_pattern", "with_item"}:
        alias = node.child_by_field_name("alias")
        if alias is not None:
            return extract_target_names(alias, source)
        for child in node.named_children:
            if child.type in {"as_pattern", "as_pattern_target"}:
                return extract_target_names(child, source)
        return set()
    if t in {
        "as_pattern_target",
        "pattern_list",
        "tuple_pattern",
        "list_pattern",
        "list_splat_pattern",
        "dictionary_splat_pattern",
        "parenthesized_expression",
        "expression_list",
    }:
        names: set[str] = set()
        for child in node.named_children:
            names.update(extract_target_names(child, source))
        return names
    return set()


def extract_parameters(declaration: Node, source: bytes) -> set[str]:
    params = declaration.child_by_field_name("parameters")
    if params is None:
        return set()
    names: set[str] = set()
    for child in params.named_children:
        names.update(extract_target_names(child, source))
    return names


def _method_receiver(declaration: Node, source: bytes) -> str | None:
    wrapper = declaration.parent
    if wrapper is not None and wrapper.type == "decorated_definition":
        for decorator in wrapper.named_children:
            if decorator.type != "decorator" or not decorator.named_children:
                continue
            expression = decorator.named_children[0]
            if node_text(expression, source) in {"staticmethod", "builtins.staticmethod"}:
                return None

    params = declaration.child_by_field_name("parameters")
    if params is None:
        return None
    for child in params.named_children:
        if child.type == "comment":
            continue
        param = child.named_child(0) if child.type == "typed_parameter" else child
        if param is not None and param.type in {
            "identifier",
            "default_parameter",
            "typed_default_parameter",
        }:
            return next(iter(extract_target_names(child, source)), None)
        return None
    return None


def extract_import_specs(node: Node, source: bytes) -> list[ImportSpec]:
    """Parse one import_statement or import_from_statement into ImportSpecs."""
    line = node.start_point.row + 1
    specs: list[ImportSpec] = []
    if node.type == "import_statement":
        for child in node.named_children:
            if child.type == "dotted_name":
                mod = node_text(child, source)
                specs.append(ImportSpec(mod, None, None, mod.split(".")[0], 0, line, is_from=False))
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                alias_node = child.child_by_field_name("alias")
                if name_node is not None and alias_node is not None:
                    mod = node_text(name_node, source)
                    alias = node_text(alias_node, source)
                    specs.append(ImportSpec(mod, None, alias, alias, 0, line, is_from=False))
    elif node.type == "import_from_statement":
        mod_node = node.child_by_field_name("module_name")
        dots = 0
        mod = ""
        if mod_node is not None:
            if mod_node.type == "relative_import":
                for part in mod_node.named_children:
                    if part.type == "import_prefix":
                        dots = len(node_text(part, source))
                    elif part.type == "dotted_name":
                        mod = node_text(part, source)
            else:
                mod = node_text(mod_node, source)
        seen_import_kw = False
        for child in node.children:
            if child.type == "import":
                seen_import_kw = True
                continue
            if not seen_import_kw or not child.is_named:
                continue
            if child.type == "dotted_name":
                imported = node_text(child, source)
                specs.append(ImportSpec(mod, imported, None, imported, dots, line, is_from=True))
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                alias_node = child.child_by_field_name("alias")
                if name_node is not None and alias_node is not None:
                    imported = node_text(name_node, source)
                    alias = node_text(alias_node, source)
                    specs.append(ImportSpec(mod, imported, alias, alias, dots, line, is_from=True))
            elif child.type == "wildcard_import":
                specs.append(ImportSpec(mod, "*", None, "*", dots, line, is_from=True))
    return specs


def extract_dunder_all(root: Node, source: bytes) -> set[str] | None:
    """Extract static string names from top-level __all__ = [...] / (...) if present."""
    exported: set[str] | None = None
    for stmt in root.named_children:
        if stmt.type != "expression_statement" or not stmt.named_children:
            continue
        expr = stmt.named_children[0]
        if expr.type != "assignment":
            continue
        left = expr.child_by_field_name("left")
        right = expr.child_by_field_name("right")
        if left is None or right is None or node_text(left, source) != "__all__":
            continue
        if right.type in {"list", "tuple", "set"}:
            names: set[str] = set()
            for item in right.named_children:
                if item.type == "string":
                    raw = node_text(item, source).strip()
                    if len(raw) >= 2 and raw[0] in {"'", '"'} and raw[-1] == raw[0]:
                        names.add(raw[1:-1])
            exported = names
    return exported


def _pattern_bindings(pattern: Node, source: bytes) -> set[str]:
    """Extract capture targets without treating class names or dotted constants as bindings."""
    kind = pattern.type
    children = pattern.named_children
    if kind == "identifier":
        name = node_text(pattern, source)
        return {name} if name != "_" else set()
    if kind == "dotted_name":
        return _pattern_bindings(children[0], source) if len(children) == 1 else set()
    if kind in {"class_pattern", "keyword_pattern"}:
        children = children[1:]
    elif kind == "dict_pattern":
        children = [
            *pattern.children_by_field_name("value"),
            *(child for child in children if child.type == "splat_pattern"),
        ]
    elif kind not in {
        "case_pattern",
        "as_pattern",
        "union_pattern",
        "list_pattern",
        "tuple_pattern",
        "splat_pattern",
    }:
        return set()
    return {name for child in children for name in _pattern_bindings(child, source)}


def collect_scope_bindings(
    body: Node, source: bytes
) -> tuple[set[str], list[ImportSpec], set[str]]:
    """Collect bindings, imports and nonlocal declarations within one scope body.

    Does not descend into nested function_definition, class_definition, or lambda bodies.
    """
    bindings: set[str] = set()
    imports: list[ImportSpec] = []
    nonlocals: set[str] = set()

    def walk(node: Node) -> None:
        t = node.type
        if t in {"function_definition", "class_definition", "lambda"}:
            return
        if t == "decorated_definition":
            return
        if t in {"import_statement", "import_from_statement"}:
            specs = extract_import_specs(node, source)
            imports.extend(specs)
            return
        if t == "assignment" or t == "augmented_assignment":
            bindings.update(extract_target_names(node.child_by_field_name("left"), source))
        elif t == "named_expression":
            bindings.update(extract_target_names(node.child_by_field_name("name"), source))
        elif t in {"for_statement", "for_in_clause"}:
            bindings.update(extract_target_names(node.child_by_field_name("left"), source))
        elif t == "with_item":
            bindings.update(extract_target_names(node, source))
        elif t == "nonlocal_statement":
            nonlocals.update(
                node_text(child, source)
                for child in node.named_children
                if child.type == "identifier"
            )
        elif t == "delete_statement":
            for child in node.named_children:
                bindings.update(extract_target_names(child, source))
        elif t == "case_clause":
            for child in node.named_children:
                if child.type == "case_pattern":
                    bindings.update(_pattern_bindings(child, source))
        elif t == "except_clause":
            for child in node.named_children:
                if child.type == "as_pattern":
                    bindings.update(extract_target_names(child, source))
                elif child.type == "identifier" and node_text(child, source) != "except":
                    # Older grammar fallback: `except E as name` when `as` precedes identifier.
                    prev = child.prev_sibling
                    if prev is not None and prev.type == "as":
                        bindings.add(node_text(child, source))
        for child in node.named_children:
            walk(child)

    for child in body.named_children:
        walk(child)
    return bindings, imports, nonlocals


def _is_unaliased_pkg_import(spec: ImportSpec, root: str) -> bool:
    return (
        not spec.is_from
        and spec.alias is None
        and (spec.module == root or spec.module.startswith(f"{root}."))
    )


def build_file_scopes(
    symbols: list[tuple[UUID, str, str, UUID | None, Node]],
    source: bytes,
) -> dict[UUID, ScopeInfo]:
    """Build lexical scope and shadowing tables for all symbols in a file.

    `symbols` is ordered parent-first as `(symbol_id, kind, name, parent_id, declaration)`.
    """
    scopes: dict[UUID, ScopeInfo] = {}
    children_map: dict[UUID, dict[str, UUID]] = {}
    for sid, kind, name, parent_id, _ in symbols:
        if parent_id is not None and kind in {"function", "method", "class"}:
            children_map.setdefault(parent_id, {})[name] = sid

    parents = {sid: parent_id for sid, _, _, parent_id, _ in symbols}
    function_kinds = {"function", "method"}
    functions = {sid for sid, kind, _, _, _ in symbols if kind in function_kinds}
    parameters = {
        sid: extract_parameters(declaration, source)
        for sid, _, _, _, declaration in symbols
        if sid in functions
    }
    binding_facts: dict[UUID, tuple[set[str], list[ImportSpec], set[str]]] = {}
    declared_names: dict[UUID, set[str]] = {}
    for sid, kind, _, _, declaration in symbols:
        body = declaration if kind == "module" else declaration.child_by_field_name("body")
        facts = collect_scope_bindings(body, source) if body is not None else (set(), [], set())
        binding_facts[sid] = facts
        bindings, imports, nonlocals = facts
        declared_names[sid] = (
            bindings | set(children_map.get(sid, {})) | {spec.local_name for spec in imports}
        ) - nonlocals

    # A nonlocal store can invalidate a binding in an enclosing function or method.
    for sid, (_, _, nonlocals) in binding_facts.items():
        for name in nonlocals:
            bindings, imports, _ = binding_facts[sid]
            if (
                name not in bindings
                and name not in children_map.get(sid, {})
                and all(spec.local_name != name for spec in imports)
            ):
                continue
            outer_id = parents[sid]
            while outer_id is not None:
                if outer_id in functions and (
                    name in parameters[outer_id] or name in declared_names[outer_id]
                ):
                    binding_facts[outer_id][0].add(name)
                    break
                outer_id = parents[outer_id]

    for sid, kind, _name, parent_id, declaration in symbols:
        parent_scope = scopes.get(parent_id) if parent_id is not None else None
        if kind == "class":
            enclosing_class_id: UUID | None = sid
        elif parent_scope is not None:
            enclosing_class_id = parent_scope.enclosing_class_id
        else:
            enclosing_class_id = None

        params = parameters.get(sid, set())
        local_bindings, import_list, _ = binding_facts[sid]
        local_imports: dict[str, ImportSpec] = {}
        local_dotted_imports: dict[str, ImportSpec] = {}
        for spec in import_list:
            if spec.local_name == "*":
                continue
            local_imports[spec.local_name] = spec
            if not spec.is_from and spec.alias is None and "." in spec.module:
                local_dotted_imports[spec.module] = spec
            elif not _is_unaliased_pkg_import(spec, spec.local_name):
                root_key = spec.local_name
                local_dotted_imports = {
                    k: v
                    for k, v in local_dotted_imports.items()
                    if k != root_key and not k.startswith(f"{root_key}.")
                }

        nested_defs = dict(children_map.get(sid, {}))
        receiver = _method_receiver(declaration, source) if kind == "method" else None
        if receiver in local_bindings or receiver in local_imports or receiver in nested_defs:
            receiver = None

        # Python lexical closure: nested functions inherit enclosing function/method scopes
        # ordered nearest-to-farthest, skipping class body scopes.
        own_shadowed: set[str] = set()
        shadowed: set[str] = set()
        enclosing_nested: dict[str, UUID] = {}
        enclosing_imports: dict[str, ImportSpec] = {}
        enclosing_dotted: dict[str, ImportSpec] = {}
        if parent_scope is None or kind == "module":
            enclosing_scope_ids: tuple[UUID, ...] = ()
        elif parent_scope.kind in {"function", "method"}:
            enclosing_scope_ids = (parent_scope.symbol_id, *parent_scope.enclosing_scope_ids)
        else:
            enclosing_scope_ids = parent_scope.enclosing_scope_ids

        if kind in {"function", "method"}:
            if enclosing_scope_ids:
                nearest_fn = scopes[enclosing_scope_ids[0]]
                shadowed.update(nearest_fn.shadowed_names)
                enclosing_nested.update(nearest_fn.enclosing_nested_defs)
                enclosing_nested.update(nearest_fn.nested_defs)
                enclosing_imports.update(nearest_fn.enclosing_local_imports)
                enclosing_imports.update(nearest_fn.local_imports)
                enclosing_dotted.update(nearest_fn.enclosing_dotted_imports)
                overridden_roots = {
                    name
                    for name, pspec in nearest_fn.local_imports.items()
                    if not _is_unaliased_pkg_import(pspec, name)
                } | set(nearest_fn.nested_defs.keys())
                if overridden_roots:
                    enclosing_dotted = {
                        k: v
                        for k, v in enclosing_dotted.items()
                        if k.split(".")[0] not in overridden_roots
                    }
                enclosing_dotted.update(nearest_fn.local_dotted_imports)
            # Any parameter or non-import local assignment/for/with/except rebinding shadows
            # outer names AND invalidates static certainty of same-name local imports/defs.
            rebound = params | local_bindings
            own_shadowed.update(rebound)
            for name in rebound:
                local_imports.pop(name, None)
                nested_defs.pop(name, None)
                enclosing_nested.pop(name, None)
                enclosing_imports.pop(name, None)
            local_dotted_imports = {
                k: v for k, v in local_dotted_imports.items() if k.split(".")[0] not in rebound
            }
            enclosing_dotted = {
                k: v for k, v in enclosing_dotted.items() if k.split(".")[0] not in rebound
            }
            shadowed.update(rebound)
            # Clean (non-rebound) nested defs / local imports override outer shadowing.
            shadowed.difference_update(nested_defs.keys())
            shadowed.difference_update(local_imports.keys())
        elif kind == "module":
            # Module-level rebinding of an imported/defined name also blocks definite resolution.
            rebound_mod = local_bindings & (set(local_imports) | set(nested_defs))
            own_shadowed.update(rebound_mod)
            for name in rebound_mod:
                local_imports.pop(name, None)
                nested_defs.pop(name, None)
            local_dotted_imports = {
                k: v for k, v in local_dotted_imports.items() if k.split(".")[0] not in rebound_mod
            }
            shadowed.update(rebound_mod)

        scopes[sid] = ScopeInfo(
            symbol_id=sid,
            kind=kind,
            parent_symbol_id=parent_id,
            enclosing_class_id=enclosing_class_id,
            receiver_name=receiver,
            parameters=params,
            local_bindings=local_bindings,
            nested_defs=nested_defs,
            local_imports=local_imports,
            local_dotted_imports=local_dotted_imports,
            own_shadowed_names=own_shadowed,
            shadowed_names=shadowed,
            enclosing_scope_ids=enclosing_scope_ids,
            enclosing_nested_defs=enclosing_nested,
            enclosing_local_imports=enclosing_imports,
            enclosing_dotted_imports=enclosing_dotted,
        )
    return scopes
