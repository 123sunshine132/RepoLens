"""Run Phase 3 apples-to-apples G2 vs G3 evaluation and source-verified graph audit."""

import argparse
import ast
import importlib.util
import json
import os
import random
import re
import subprocess
import symtable
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def load_helper(filename: str, module_name: str):
    helper = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(module_name, helper)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load runtime helper: {helper}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runtime0 = load_helper("verify_phase0_runtime.py", "phase0_runtime_helper")
runtime2 = load_helper("verify_phase2_runtime.py", "phase2_runtime_helper")
DATA = runtime0.PROJECT_ROOT / "docs" / "evaluations"
BASE: str = os.environ.get("PHASE3_API_URL") or str(
    runtime0.build_service_urls()[0]
).removesuffix("/health")
PARSER_VERSION = "v1.3-phase3.5"
REPO_MAP_BUDGET = 1500
CATEGORY_INTENT = {
    "跨文件": "CALL_FLOW",
    "定位": "SYMBOL_LOOKUP",
    "逻辑": "CODE_QA",
    "无答案": "CODE_QA",
}


def api(method: str, path: str, payload=None):
    req = Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(req, timeout=210) as result:
            return json.load(result)
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path}: HTTP {exc.code} {body[:300]}") from None


def wait_build(task: dict, *expected: str):
    deadline = time.monotonic() + 3600
    while time.monotonic() < deadline:
        job = api("GET", f"/index-jobs/{task['job_id']}")
        if job["status"] in {"SUCCESS", "FAILED", "CANCELLED"}:
            assert job["status"] == "SUCCESS" and job["build_status"] in expected, job
            return job
        time.sleep(2)
    raise TimeoutError(f"Build has not finished: {task['build_id']}")


def get_version(repo_id: str, version_id: str) -> dict:
    return next(
        v
        for v in api("GET", f"/repositories/{repo_id}/versions")
        if v["id"] == version_id
    )


def ensure_phase3_build(
    name: str, repo: dict, *, reuse_builds: bool
) -> tuple[str, str, dict]:
    imported = api(
        "POST",
        "/repositories",
        {"git_url": repo["url"], "ref": repo["commit_sha"], "parse_only": True},
    )
    rid, vid = imported["repository_id"], imported["version_id"]
    version = get_version(rid, vid)
    if version["snapshot_status"] != "READY":
        wait_build(imported, "PARSED", "READY")
        version = get_version(rid, vid)
    previous_active = version["active_build_id"]

    existing = next(
        (
            b
            for b in version["builds"]
            if b["purpose"] == "EVALUATION"
            and b["chunk_strategy"] == "ast"
            and b["status"] == "READY"
            and b["parser_version"] == PARSER_VERSION
        ),
        None,
    )
    if reuse_builds and existing is not None:
        print(f"{name} reusing Phase 3 AST build {existing['id']}", flush=True)
        return rid, vid, existing

    task = api(
        "POST",
        f"/repositories/{rid}/versions/{vid}/reindex",
        {"purpose": "EVALUATION", "chunk_strategy": "ast"},
    )
    print(f"{name} Phase 3 AST build {task['build_id']} started", flush=True)
    wait_build(task, "READY")
    version = get_version(rid, vid)
    assert version["active_build_id"] == previous_active
    build = next(b for b in version["builds"] if b["id"] == task["build_id"])
    assert build["parser_version"] == PARSER_VERSION
    return rid, vid, build


class LockedRepoBlobs:
    """Read-only cache of Python source blobs and ASTs from a locked git commit."""

    def __init__(
        self,
        checkout: Path,
        commit_sha: str,
        *,
        in_memory: dict[str, str] | None = None,
    ):
        self.checkout = checkout
        self.commit_sha = commit_sha
        self._in_memory = in_memory
        self._blobs: dict[str, str | None] = {}
        self._asts: dict[str, ast.Module | None] = {}
        self._scope_tables: dict[str, dict[tuple[str, int], symtable.SymbolTable]] = {}

    def text(self, rel_path: str) -> str | None:
        if rel_path not in self._blobs:
            if self._in_memory is not None:
                self._blobs[rel_path] = self._in_memory.get(rel_path)
            else:
                try:
                    out = subprocess.check_output(
                        [
                            "git",
                            "-C",
                            str(self.checkout),
                            "show",
                            f"{self.commit_sha}:{rel_path}",
                        ],
                        text=True,
                        stderr=subprocess.DEVNULL,
                    )
                except subprocess.CalledProcessError:
                    out = None
                self._blobs[rel_path] = out
        return self._blobs[rel_path]

    def lines(self, rel_path: str) -> list[str]:
        txt = self.text(rel_path)
        return txt.splitlines() if txt is not None else []

    def tree(self, rel_path: str) -> ast.Module | None:
        if rel_path not in self._asts:
            txt = self.text(rel_path)
            if txt is None:
                self._asts[rel_path] = None
            else:
                try:
                    self._asts[rel_path] = ast.parse(txt)
                except SyntaxError:
                    self._asts[rel_path] = None
        return self._asts[rel_path]

    def scope_table(self, rel_path: str, node: ast.AST) -> symtable.SymbolTable | None:
        if rel_path not in self._scope_tables:
            tables: dict[tuple[str, int], symtable.SymbolTable] = {}
            self._scope_tables[rel_path] = tables
            text = self.text(rel_path)
            if text is not None:
                try:
                    root = symtable.symtable(text, rel_path, "exec")
                except SyntaxError:
                    return None
                pending = [root]
                while pending:
                    table = pending.pop()
                    tables[table.get_name(), table.get_lineno()] = table
                    pending.extend(table.get_children())
        tables = self._scope_tables[rel_path]
        if isinstance(node, ast.Module):
            return tables.get(("top", 0))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return tables.get((node.name, node.lineno))
        return None


def _module_from_path(rel_path: str) -> str:
    p = rel_path.replace("\\", "/").removeprefix("src/")
    if p.endswith("/__init__.py"):
        p = p.removesuffix("/__init__.py")
    elif p.endswith(".py"):
        p = p.removesuffix(".py")
    return p.replace("/", ".")


def _candidate_paths_for_module(mod_name: str) -> list[str]:
    rel = mod_name.replace(".", "/")
    return [
        f"{rel}.py",
        f"src/{rel}.py",
        f"{rel}/__init__.py",
        f"src/{rel}/__init__.py",
    ]


def _find_module_path(blobs: LockedRepoBlobs, mod_name: str) -> str | None:
    for cand in _candidate_paths_for_module(mod_name):
        if blobs.text(cand) is not None:
            return cand
    return None


def _resolve_ast_import_module(
    cur_path: str, level: int, module: str | None
) -> str | None:
    if level == 0:
        return module
    cur_mod = _module_from_path(cur_path)
    is_init = (
        cur_path.replace("\\", "/").endswith("/__init__.py")
        or cur_path == "__init__.py"
    )
    parts = cur_mod.split(".") if cur_mod else []
    base = list(parts) if is_init else parts[:-1]
    ascend = level - 1
    if ascend > len(base):
        return None
    if ascend:
        base = base[:-ascend]
    if module:
        base.extend(module.split("."))
    return ".".join(base) if base else None


def _file_imports_target(
    blobs: LockedRepoBlobs,
    ev_path: str,
    target_path: str,
    target_name: str,
    target_sym_name: str,
) -> tuple[bool, str]:
    """Check whether `ev_path` statically imports target module/symbol in its locked AST."""
    tree = blobs.tree(ev_path)
    if tree is None:
        return False, "cannot parse evidence file AST"
    target_mod = _module_from_path(target_path)
    leaf = target_name.split(".")[-1]
    target_top_sym = target_sym_name.split(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and "." in target_name:
            root_ref = target_name.split(".")[0]
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound != root_ref:
                    continue
                if alias.name == target_mod or target_mod.startswith(alias.name + "."):
                    return True, f"import {alias.name}" + (
                        f" as {alias.asname}" if alias.asname else ""
                    )
        elif isinstance(node, ast.ImportFrom):
            resolved_mod = _resolve_ast_import_module(ev_path, node.level, node.module)
            if resolved_mod is None:
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                if resolved_mod == target_mod and (
                    alias.name == "*"
                    or alias.name in {target_sym_name, target_top_sym, leaf}
                    or local in {target_name.split(".")[0], leaf}
                ):
                    return True, f"from {resolved_mod} import {alias.name}"
                sub_mod = f"{resolved_mod}.{alias.name}"
                if sub_mod == target_mod:
                    return True, f"from {resolved_mod} import {alias.name}"
    return False, "no matching direct import statement in evidence file"


def _init_reexports_symbol(
    blobs: LockedRepoBlobs,
    pkg_mod: str,
    exported_name: str,
    target_mod: str,
) -> str | None:
    rel_base = pkg_mod.replace(".", "/")
    for init_candidate in (f"{rel_base}/__init__.py", f"src/{rel_base}/__init__.py"):
        init_tree = blobs.tree(init_candidate)
        if init_tree is None:
            continue
        for init_node in ast.walk(init_tree):
            if not isinstance(init_node, ast.ImportFrom):
                continue
            re_mod = _resolve_ast_import_module(
                init_candidate, init_node.level, init_node.module
            )
            if re_mod != target_mod:
                continue
            for re_alias in init_node.names:
                exported = re_alias.asname or re_alias.name
                if exported == exported_name:
                    return init_candidate
    return None


def _resolve_init_reexport_target(
    blobs: LockedRepoBlobs,
    pkg_mod: str,
    exported_name: str,
) -> tuple[str, str] | None:
    """Resolve `(pkg_mod, exported_name)` through 1-level `__init__.py` to `(target_path, orig_name)`."""
    rel_base = pkg_mod.replace(".", "/")
    for init_candidate in (f"{rel_base}/__init__.py", f"src/{rel_base}/__init__.py"):
        init_tree = blobs.tree(init_candidate)
        if init_tree is None:
            continue
        for init_node in ast.walk(init_tree):
            if not isinstance(init_node, ast.ImportFrom):
                continue
            re_mod = _resolve_ast_import_module(
                init_candidate, init_node.level, init_node.module
            )
            if not re_mod:
                continue
            for re_alias in init_node.names:
                exported = re_alias.asname or re_alias.name
                if exported == exported_name:
                    tpath = _find_module_path(blobs, re_mod)
                    if tpath is not None:
                        return tpath, re_alias.name
    return None


def _file_imports_via_init_reexport(
    blobs: LockedRepoBlobs,
    ev_path: str,
    target_path: str,
    target_name: str,
    target_sym_name: str,
) -> tuple[bool, str]:
    """Verify 1-level `__init__.py` re-export (`from pkg import X` or `import pkg; pkg.X`)."""
    tree = blobs.tree(ev_path)
    if tree is None:
        return False, "cannot parse evidence file AST"
    target_mod = _module_from_path(target_path)
    target_top = target_sym_name.split(".")[0]
    leaf = target_name.split(".")[-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            pkg_mod = _resolve_ast_import_module(ev_path, node.level, node.module)
            if not pkg_mod:
                continue
            for alias in node.names:
                if alias.name not in {target_sym_name, target_top, leaf}:
                    continue
                init_file = _init_reexports_symbol(
                    blobs, pkg_mod, alias.name, target_mod
                )
                if init_file is not None:
                    return (
                        True,
                        f"from {pkg_mod} import {alias.name} -> {init_file} re-exports from {target_mod}",
                    )
        elif isinstance(node, ast.Import) and "." in target_name:
            parts = target_name.split(".")
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound != parts[0]:
                    continue
                pkg_mod = alias.name if alias.asname else parts[0]
                exported_attr = parts[1]
                init_file = _init_reexports_symbol(
                    blobs, pkg_mod, exported_attr, target_mod
                )
                if init_file is not None:
                    return (
                        True,
                        f"import {alias.name} + {target_name} -> {init_file} re-exports {exported_attr} from {target_mod}",
                    )
    return False, "no matching __init__.py re-export chain verified"


def _find_class_def(tree: ast.Module | None, class_name: str) -> ast.ClassDef | None:
    if tree is None:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node
    return None


def _dotted_expr_parts(node: ast.AST) -> list[str] | None:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        prefix = _dotted_expr_parts(node.value)
        if prefix is not None:
            return [*prefix, node.attr]
    return None


def _unwrap_type_annotation(ann: ast.AST | None) -> ast.AST | None:
    """Unwrap `Optional[T]`, `T | None`, `typing.Optional[T]`, and string forward refs."""
    if ann is None:
        return None
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            return _unwrap_type_annotation(ast.parse(ann.value, mode="eval").body)
        except SyntaxError:
            return None
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        left, right = ann.left, ann.right
        if isinstance(right, ast.Constant) and right.value is None:
            return _unwrap_type_annotation(left)
        if isinstance(left, ast.Constant) and left.value is None:
            return _unwrap_type_annotation(right)
        return None
    if isinstance(ann, ast.Subscript):
        val_parts = _dotted_expr_parts(ann.value)
        if val_parts and val_parts[-1] in {"Optional", "Annotated"}:
            if isinstance(ann.slice, ast.Tuple) and ann.slice.elts:
                return _unwrap_type_annotation(ann.slice.elts[0])
            return _unwrap_type_annotation(ann.slice)
        if val_parts and val_parts[-1] == "Union" and isinstance(ann.slice, ast.Tuple):
            non_none = [
                elt
                for elt in ann.slice.elts
                if not (isinstance(elt, ast.Constant) and elt.value is None)
            ]
            if len(non_none) == 1:
                return _unwrap_type_annotation(non_none[0])
            return None
        # Generic[T] or MyClass[T] -> MyClass
        return ann.value
    return ann


def _resolve_class_in_file(
    blobs: LockedRepoBlobs,
    cur_path: str,
    expr: ast.AST | None,
) -> tuple[str, str] | None:
    """Resolve an AST name or dotted reference in `cur_path` to `(class_file_path, class_name)`."""
    unwrapped = _unwrap_type_annotation(expr)
    if unwrapped is None:
        return None
    parts = _dotted_expr_parts(unwrapped)
    if not parts:
        return None
    tree = blobs.tree(cur_path)
    if tree is None:
        return None

    # 1) Bare class name in current file or imported via `from ... import ...`
    if len(parts) == 1:
        name = parts[0]
        if _find_class_def(tree, name) is not None:
            return cur_path, name
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = _resolve_ast_import_module(cur_path, node.level, node.module)
            if not mod:
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                if local != name:
                    continue
                tpath = _find_module_path(blobs, mod)
                if (
                    tpath is not None
                    and _find_class_def(blobs.tree(tpath), alias.name) is not None
                ):
                    return tpath, alias.name
                re_target = _resolve_init_reexport_target(blobs, mod, alias.name)
                if (
                    re_target is not None
                    and _find_class_def(blobs.tree(re_target[0]), re_target[1])
                    is not None
                ):
                    return re_target
        return None

    # 2) Dotted class reference like `httpx.DigestAuth` or `pkg.sub.Base`
    root, attr = parts[0], parts[-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound != root:
                    continue
                base_mod = alias.name if alias.asname else root
                mod_parts = [base_mod, *parts[1:-1]]
                mod_name = ".".join(mod_parts)
                tpath = _find_module_path(blobs, mod_name)
                if (
                    tpath is not None
                    and _find_class_def(blobs.tree(tpath), attr) is not None
                ):
                    return tpath, attr
                re_target = _resolve_init_reexport_target(blobs, mod_name, attr)
                if (
                    re_target is not None
                    and _find_class_def(blobs.tree(re_target[0]), re_target[1])
                    is not None
                ):
                    return re_target
        elif isinstance(node, ast.ImportFrom):
            base_mod = _resolve_ast_import_module(cur_path, node.level, node.module)
            if not base_mod:
                continue
            for alias in node.names:
                local = alias.asname or alias.name
                if local != root:
                    continue
                sub_mod = ".".join([base_mod, alias.name, *parts[1:-1]])
                tpath = _find_module_path(blobs, sub_mod)
                if (
                    tpath is not None
                    and _find_class_def(blobs.tree(tpath), attr) is not None
                ):
                    return tpath, attr
    return None


BENIGN_BASE_NAMES = frozenset(
    {
        "object",
        "Generic",
        "typing.Generic",
        "Protocol",
        "typing.Protocol",
        "ABC",
        "abc.ABC",
    }
)


def _class_defines_method(
    blobs: LockedRepoBlobs,
    cls_path: str,
    cls_name: str,
    method_name: str,
) -> bool:
    cls_node = _find_class_def(blobs.tree(cls_path), cls_name)
    if cls_node is None:
        return False
    return any(
        isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        and stmt.name == method_name
        for stmt in cls_node.body
    )


def _compute_ast_mro(
    blobs: LockedRepoBlobs,
    cls_path: str,
    cls_name: str,
    active: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[list[tuple[str, str]], bool]:
    """Compute Python C3 MRO for `(cls_path, cls_name)` over locked AST blobs."""
    key = (cls_path, cls_name)
    if key in active:
        return [], False
    cls_node = _find_class_def(blobs.tree(cls_path), cls_name)
    if cls_node is None:
        return [], False

    slots: list[tuple[str, str] | None] = []
    for base in cls_node.bases:
        unwrapped = _unwrap_type_annotation(base)
        parts = _dotted_expr_parts(unwrapped) if unwrapped is not None else None
        base_label = ".".join(parts) if parts else ""
        if base_label in BENIGN_BASE_NAMES:
            continue
        resolved = _resolve_class_in_file(blobs, cls_path, base)
        slots.append(resolved)

    if not slots:
        return [key], True
    next_active = active | {key}
    if len(slots) == 1:
        base_key = slots[0]
        if base_key is None:
            return [key], False
        base_mro, base_complete = _compute_ast_mro(
            blobs, base_key[0], base_key[1], next_active
        )
        if not base_mro:
            return [key], False
        return [key, *base_mro], base_complete

    if any(slot is None for slot in slots):
        return [key], False
    resolved_bases: list[tuple[str, str]] = [slot for slot in slots if slot is not None]
    base_mros: list[list[tuple[str, str]]] = []
    for bpath, bcls in resolved_bases:
        b_mro, b_complete = _compute_ast_mro(blobs, bpath, bcls, next_active)
        if not b_complete or not b_mro:
            return [key], False
        base_mros.append(b_mro)

    seqs: list[list[tuple[str, str]]] = [list(m) for m in base_mros] + [
        list(resolved_bases)
    ]
    result: list[tuple[str, str]] = [key]
    while True:
        seqs = [s for s in seqs if s]
        if not seqs:
            return result, True
        candidate: tuple[str, str] | None = None
        for seq in seqs:
            head = seq[0]
            if not any(head in other[1:] for other in seqs):
                candidate = head
                break
        if candidate is None:
            return [key], False
        result.append(candidate)
        for seq in seqs:
            if seq and seq[0] == candidate:
                seq.pop(0)


def _resolve_mro_method(
    blobs: LockedRepoBlobs,
    cls_path: str,
    cls_name: str,
    method_name: str,
    *,
    after: tuple[str, str] | None = None,
) -> tuple[tuple[str, str] | None, bool]:
    """Return the owner after the optional super anchor in the Python C3 MRO."""
    mro, complete = _compute_ast_mro(blobs, cls_path, cls_name)
    if after is not None and after not in mro:
        return None, complete
    search_chain = mro[mro.index(after) + 1 :] if after is not None else mro
    for cpath, ccls in search_chain:
        if _class_defines_method(blobs, cpath, ccls, method_name):
            return (cpath, ccls), True
    return None, complete


def _find_scope_ast(tree: ast.Module | None, src_detail: dict) -> ast.AST | None:
    if tree is None:
        return None
    if src_detail["kind"] == "module":
        return tree
    s_start, s_end = src_detail["start_line"], src_detail["end_line"]
    s_name = src_detail["name"]
    best: ast.AST | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name != s_name:
                continue
            n_start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            n_end = node.end_lineno or node.lineno
            if n_start <= s_start <= n_end or s_start <= node.lineno <= s_end:
                best = node
                break
    return best or tree


def _find_call_at_line(
    scope_node: ast.AST, ev_line_no: int, leaf: str, *, exact_target: str | None = None
) -> ast.Call | None:
    expected: str | None = None
    if exact_target is not None:
        try:
            expected = ast.dump(ast.parse(exact_target, mode="eval").body)
        except SyntaxError:
            return None
    candidates: list[ast.Call] = []
    for node in ast.walk(scope_node):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        matches_name = (isinstance(fn, ast.Name) and fn.id == leaf) or (
            isinstance(fn, ast.Attribute) and fn.attr == leaf
        )
        if not matches_name:
            continue
        fn_line = getattr(fn, "lineno", node.lineno)
        fn_end = getattr(fn, "end_lineno", fn_line) or fn_line
        contains_line = fn_line <= ev_line_no <= fn_end
        if expected is not None:
            if contains_line and ast.dump(fn) == expected:
                candidates.append(node)
        elif contains_line or abs(node.lineno - ev_line_no) <= 1:
            candidates.append(node)
    if not candidates:
        return None
    candidates.sort(key=lambda c: abs(getattr(c.func, "lineno", c.lineno) - ev_line_no))
    return candidates[0]


def _enclosing_class_name(detail: dict) -> str | None:
    if detail["kind"] != "method":
        return None
    parts = detail["qualified_name"].split(".")
    return parts[-2] if len(parts) >= 2 else None


def _lookup_scope_symbol(
    table: symtable.SymbolTable | None, name: str
) -> symtable.Symbol | None:
    if table is None:
        return None
    try:
        return table.lookup(name)
    except KeyError:
        return None


def _stores_name(symbol: symtable.Symbol) -> bool:
    return symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()


def _has_nonlocal_write(table: symtable.SymbolTable, name: str) -> bool:
    for child in table.get_children():
        symbol = _lookup_scope_symbol(child, name)
        if symbol is not None:
            if symbol.is_nonlocal() and _stores_name(symbol):
                return True
            if child.get_type() == "function" and symbol.is_local():
                continue
        if _has_nonlocal_write(child, name):
            return True
    return False


def _lexical_receiver_class(
    blobs: LockedRepoBlobs, path: str, scope_node: ast.AST, name: str
) -> tuple[str, str] | None:
    tree = blobs.tree(path)
    if tree is None:
        return None
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    current = scope_node
    while current in parents:
        if not isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            current = parents[current]
            continue
        parent = parents[current]
        while parent in parents and not isinstance(parent, scopes):
            parent = parents[parent]
        table = blobs.scope_table(path, current)
        symbol = _lookup_scope_symbol(table, name)
        if symbol is not None and symbol.is_global():
            return None
        if symbol is not None and symbol.is_local():
            positional = [*current.args.posonlyargs, *current.args.args]
            is_static = any(
                _dotted_expr_parts(decorator)
                in (["staticmethod"], ["builtins", "staticmethod"])
                for decorator in current.decorator_list
            )
            if (
                isinstance(parent, ast.ClassDef)
                and positional
                and positional[0].arg == name
                and not is_static
                and table is not None
                and not _stores_name(symbol)
                and not _has_nonlocal_write(table, name)
            ):
                return path, parent.name
            return None
        if table is None:
            return None
        current = parent
    return None


def _super_dispatch(
    blobs: LockedRepoBlobs, path: str, scope_node: ast.AST, call: ast.Call
) -> tuple[tuple[str, str], tuple[str, str]] | None:
    tree = blobs.tree(path)
    if tree is None or call.keywords:
        return None
    module_table = blobs.scope_table(path, tree)
    module_super = _lookup_scope_symbol(module_table, "super")
    local_super = _lookup_scope_symbol(blobs.scope_table(path, scope_node), "super")
    if (
        module_table is None
        or local_super is None
        or not local_super.is_global()
        or _stores_name(local_super)
        or (module_super is not None and _stores_name(module_super))
    ):
        return None
    if not call.args and isinstance(
        scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)
    ):
        params = [*scope_node.args.posonlyargs, *scope_node.args.args]
        recv = (
            _lexical_receiver_class(blobs, path, scope_node, params[0].arg)
            if params
            else None
        )
        return (recv, recv) if recv is not None else None
    if len(call.args) == 2 and isinstance(call.args[1], ast.Name):
        recv = _lexical_receiver_class(blobs, path, scope_node, call.args[1].id)
        anchor = _resolve_class_in_file(blobs, path, call.args[0])
        if recv is not None and anchor is not None:
            return recv, anchor
    return None


def _infer_receiver_class(
    blobs: LockedRepoBlobs,
    ev_path: str,
    scope_node: ast.AST,
    recv: ast.AST,
    ev_line_no: int,
) -> tuple[str, str] | None:
    """Statically infer receiver class `(path, class_name)` from locked AST, or `None` if dynamic."""
    # 1) self / cls inside a method
    if isinstance(recv, ast.Name) and recv.id in {"self", "cls"}:
        return _lexical_receiver_class(blobs, ev_path, scope_node, recv.id)

    # 2) Direct constructor call like `Real().work()` or `httpx.DigestAuth(...).sync_auth_flow()`
    if isinstance(recv, ast.Call):
        return _resolve_class_in_file(blobs, ev_path, recv.func)

    # 3) Named variable or class reference like `auth.sync_auth_flow()` or `Cls.method()`
    if isinstance(recv, ast.Name):
        var = recv.id
        # 3a) Direct class reference
        direct_cls = _resolve_class_in_file(blobs, ev_path, recv)
        if direct_cls is not None:
            return direct_cls
        # 3b) Scan local assignments / annotations in scope before ev_line_no
        inferred: tuple[str, str] | None = None
        if isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            all_args = [
                *scope_node.args.posonlyargs,
                *scope_node.args.args,
                *scope_node.args.kwonlyargs,
            ]
            if scope_node.args.vararg:
                all_args.append(scope_node.args.vararg)
            if scope_node.args.kwarg:
                all_args.append(scope_node.args.kwarg)
            for arg in all_args:
                if arg.arg == var and arg.annotation is not None:
                    resolved = _resolve_class_in_file(blobs, ev_path, arg.annotation)
                    if resolved is not None:
                        inferred = resolved
        for node in ast.walk(scope_node):
            lineno = getattr(node, "lineno", 10**9)
            if lineno > ev_line_no:
                continue
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == var for t in node.targets)
                and isinstance(node.value, ast.Call)
            ):
                resolved = _resolve_class_in_file(blobs, ev_path, node.value.func)
                if resolved is not None:
                    inferred = resolved
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == var
            ):
                resolved = _resolve_class_in_file(blobs, ev_path, node.annotation)
                if resolved is None and isinstance(node.value, ast.Call):
                    resolved = _resolve_class_in_file(blobs, ev_path, node.value.func)
                if resolved is not None:
                    inferred = resolved
        return inferred
    return None


def _verify_target_definition(
    blobs: LockedRepoBlobs,
    target_detail: dict,
) -> tuple[bool, str]:
    tpath = target_detail["path"]
    tlines = blobs.lines(tpath)
    if not tlines:
        return False, f"missing target file {tpath}"
    tstart = target_detail["start_line"]
    tend = target_detail["end_line"]
    def_line = tlines[tstart - 1].strip() if 1 <= tstart <= len(tlines) else ""
    if target_detail["kind"] == "module":
        return True, def_line or "<module>"
    tree = blobs.tree(tpath)
    if tree is None:
        return False, f"cannot parse target file {tpath}"
    tname = target_detail["name"]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name != tname:
                continue
            n_start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            n_end = node.end_lineno or node.lineno
            if n_start <= tstart <= n_end or tstart <= node.lineno <= tend:
                return True, tlines[node.lineno - 1].strip()
    return False, def_line


def verify_edge_against_source(
    blobs: LockedRepoBlobs,
    edge: dict,
    src_detail: dict,
    dst_detail: dict,
) -> dict:
    """Verify one graph edge against locked git commit blobs (`CORRECT` / `INCORRECT` / `UNVERIFIED`)."""
    ev_path = edge["evidence_file_path"]
    ev_line_no = edge["start_line"]
    ev_lines = blobs.lines(ev_path)
    ev_line = (
        ev_lines[ev_line_no - 1].strip() if 1 <= ev_line_no <= len(ev_lines) else ""
    )
    window = " ".join(
        ev_lines[max(0, ev_line_no - 2) : min(len(ev_lines), ev_line_no + 2)]
    )
    target_name = edge["target_name"]
    leaf = target_name.split(".")[-1]
    method = edge["resolution_method"]

    dst_ok, dst_def_line = _verify_target_definition(blobs, dst_detail)
    src_in_bounds = ev_path == src_detail["path"] and (
        src_detail["kind"] == "module"
        or (src_detail["start_line"] <= ev_line_no <= src_detail["end_line"])
    )
    token_present = bool(re.search(rf"\b{re.escape(leaf)}\b", window))
    ev_tree = blobs.tree(ev_path)
    scope_node = _find_scope_ast(ev_tree, src_detail)
    exact_target = (
        target_name if method in {"SELF_METHOD", "INHERITED_CANDIDATE"} else None
    )
    call_node = (
        _find_call_at_line(scope_node, ev_line_no, leaf, exact_target=exact_target)
        if scope_node is not None
        else None
    )

    verdict = "INCORRECT"
    reason = ""
    if not dst_ok:
        reason = f"target definition not found at {dst_detail['path']}:{dst_detail['start_line']}"
    elif not src_in_bounds:
        reason = (
            f"evidence {ev_path}:{ev_line_no} outside source "
            f"{src_detail['path']}:{src_detail['start_line']}-{src_detail['end_line']}"
        )
    elif not token_present:
        reason = f"token `{leaf}` not found near {ev_path}:{ev_line_no}"
    elif method == "LOCAL_LEXICAL":
        if ev_path == dst_detail["path"]:
            verdict = "CORRECT"
            reason = f"same-file lexical definition at {dst_detail['path']}:{dst_detail['start_line']}"
        else:
            reason = f"LOCAL_LEXICAL crossed files ({ev_path} -> {dst_detail['path']})"
    elif method == "SELF_METHOD":
        receiver = (
            call_node.func.value
            if call_node is not None and isinstance(call_node.func, ast.Attribute)
            else None
        )
        owner = (
            _lexical_receiver_class(blobs, ev_path, scope_node, receiver.id)
            if scope_node is not None and isinstance(receiver, ast.Name)
            else None
        )
        if owner is None:
            verdict = "UNVERIFIED"
            reason = f"cannot confirm an unrebound method receiver for `{target_name}`"
        elif (
            owner == (dst_detail["path"], _enclosing_class_name(dst_detail))
            and leaf == dst_detail["name"]
        ):
            verdict = "CORRECT"
            reason = f"lexical method receiver verified on {owner[1]}"
        else:
            reason = f"SELF_METHOD receiver belongs to {owner[1]} at {owner[0]}"
    elif method == "INHERITED_CANDIDATE":
        dst_cls = _enclosing_class_name(dst_detail)
        if dst_cls is None:
            reason = "INHERITED_CANDIDATE target is not a class method"
        else:
            dispatch_cls: tuple[str, str] | None = None
            anchor: tuple[str, str] | None = None
            if (
                call_node is not None
                and isinstance(call_node.func, ast.Attribute)
                and scope_node is not None
            ):
                receiver = call_node.func.value
                if (
                    isinstance(receiver, ast.Call)
                    and isinstance(receiver.func, ast.Name)
                    and receiver.func.id == "super"
                ):
                    dispatch = _super_dispatch(blobs, ev_path, scope_node, receiver)
                    if dispatch is not None:
                        dispatch_cls, anchor = dispatch
                else:
                    dispatch_cls = _infer_receiver_class(
                        blobs, ev_path, scope_node, receiver, ev_line_no
                    )
            if dispatch_cls is None:
                verdict = "UNVERIFIED"
                reason = f"cannot determine dispatch class for `{target_name}`"
            else:
                owner, complete = _resolve_mro_method(
                    blobs, dispatch_cls[0], dispatch_cls[1], leaf, after=anchor
                )
                if owner == (dst_detail["path"], dst_cls):
                    verdict = "CORRECT"
                    reason = (
                        f"MRO verified: {dispatch_cls[1]}.{leaf} resolves to "
                        f"{dst_detail['qualified_name']}"
                    )
                elif owner is not None:
                    verdict = "INCORRECT"
                    reason = (
                        f"MRO resolves `{leaf}` on {dispatch_cls[1]} to "
                        f"{owner[1]}.{leaf}, not {dst_cls}.{leaf}"
                    )
                elif not complete:
                    verdict = "UNVERIFIED"
                    reason = (
                        f"incomplete static MRO for {dispatch_cls[1]} "
                        f"(unresolved base prevents confirming {dst_cls}.{leaf})"
                    )
                else:
                    verdict = "INCORRECT"
                    reason = (
                        f"{dst_cls}.{leaf} not resolved by MRO of {dispatch_cls[1]}"
                    )
    elif method == "EXPLICIT_IMPORT":
        imp_ok, imp_reason = _file_imports_target(
            blobs,
            ev_path,
            dst_detail["path"],
            target_name,
            dst_detail["name"],
        )
        if imp_ok:
            verdict = "CORRECT"
            reason = f"explicit import verified: {imp_reason}"
        else:
            reason = imp_reason
    elif method == "INIT_REEXPORT":
        re_ok, re_reason = _file_imports_via_init_reexport(
            blobs,
            ev_path,
            dst_detail["path"],
            target_name,
            dst_detail["name"],
        )
        if re_ok:
            verdict = "CORRECT"
            reason = re_reason
        else:
            reason = re_reason
    elif method == "UNIQUE_GLOBAL_HEURISTIC":
        if call_node is None:
            verdict = "UNVERIFIED"
            reason = f"call AST for `{target_name}` not found at {ev_path}:{ev_line_no}"
        elif dst_detail["kind"] == "method" and isinstance(
            call_node.func, ast.Attribute
        ):
            dst_cls = _enclosing_class_name(dst_detail)
            recv_cls = (
                _infer_receiver_class(
                    blobs,
                    ev_path,
                    scope_node,
                    call_node.func.value,
                    ev_line_no,
                )
                if scope_node is not None
                else None
            )
            if dst_cls is None:
                verdict = "INCORRECT"
                reason = "target method has no enclosing class"
            elif recv_cls is None:
                verdict = "UNVERIFIED"
                reason = (
                    f"receiver type of `{target_name}` cannot be statically confirmed"
                )
            else:
                owner, complete = _resolve_mro_method(
                    blobs, recv_cls[0], recv_cls[1], leaf
                )
                if owner == (dst_detail["path"], dst_cls):
                    verdict = "CORRECT"
                    reason = f"MRO verified: receiver {recv_cls[1]} resolves `{leaf}` to {dst_cls}.{leaf}"
                elif owner is not None:
                    verdict = "INCORRECT"
                    reason = (
                        f"MRO resolves `{leaf}` on receiver {recv_cls[1]} to "
                        f"{owner[1]}.{leaf}, not {dst_cls}.{leaf}"
                    )
                elif not complete:
                    verdict = "UNVERIFIED"
                    reason = (
                        f"incomplete static MRO for receiver {recv_cls[1]} "
                        f"on `{target_name}`"
                    )
                else:
                    verdict = "INCORRECT"
                    reason = f"receiver {recv_cls[1]} MRO does not resolve `{leaf}` to {dst_cls}"
        else:
            verdict = "UNVERIFIED"
            reason = f"bare heuristic call `{target_name}` cannot be statically bound without import"
    else:
        reason = f"unhandled resolution_method={method}"

    return {
        "source_symbol": src_detail["qualified_name"],
        "target_symbol": dst_detail["qualified_name"],
        "relation_type": edge["relation_type"],
        "target_name": target_name,
        "resolution_status": edge["resolution_status"],
        "resolution_method": method,
        "heuristic_weight": edge["heuristic_weight"],
        "evidence_location": f"{ev_path}:{ev_line_no}",
        "evidence_source_line": ev_line[:160],
        "target_location": f"{dst_detail['path']}:{dst_detail['start_line']}",
        "target_def_line": dst_def_line[:160],
        "verdict": verdict,
        "reason": reason,
    }


def extract_rendered_repomap_files(rendered_map: str) -> set[str]:
    """Return the exact set of file paths displayed in `rendered_map` (`## <path>` headings)."""
    return {
        line[3:].strip()
        for line in rendered_map.splitlines()
        if line.startswith("## ") and line[3:].strip()
    }


def _precision_stats(rows: list[dict]) -> dict:
    total = len(rows)
    correct = sum(1 for r in rows if r["verdict"] == "CORRECT")
    incorrect = sum(1 for r in rows if r["verdict"] == "INCORRECT")
    unverified = sum(1 for r in rows if r["verdict"] == "UNVERIFIED")
    verified_total = correct + incorrect
    return {
        "correct": correct,
        "incorrect": incorrect,
        "unverified": unverified,
        "total": total,
        "verified_total": verified_total,
        "precision_on_verified": round(correct / verified_total, 4)
        if verified_total
        else None,
        "confirmed_rate": round(correct / total, 4) if total else None,
    }


def audit_graph_edges(
    rid: str,
    build_id: str,
    blobs: LockedRepoBlobs,
    *,
    sample_target: int = 25,
) -> tuple[dict, set[str]]:
    """Collect global RepoMap (1500 budget) and source-verify a stratified sample of graph edges."""
    # Global RepoMap under the exact same 1,500-token budget used for personalized RepoMap.
    repo_map = api(
        "GET",
        f"/repositories/{rid}/repo-map?build_id={build_id}&token_budget={REPO_MAP_BUDGET}",
    )
    assert repo_map["kind"] == "pagerank"
    assert repo_map["token_budget"] == REPO_MAP_BUDGET
    assert repo_map["token_count"] <= REPO_MAP_BUDGET
    global_rendered_files = extract_rendered_repomap_files(repo_map["rendered_map"])

    # Also verify server clamps over-limit token_budget requests back to REPO_MAP_BUDGET (1500).
    clamped_rm = api(
        "GET", f"/repositories/{rid}/repo-map?build_id={build_id}&token_budget=10000"
    )
    assert clamped_rm["token_budget"] == REPO_MAP_BUDGET
    assert clamped_rm["token_count"] <= REPO_MAP_BUDGET

    # Gather candidate edges across top 25 non-module RepoMap symbols PLUS top 25 methods
    # (so SELF_METHOD / INHERITED_CANDIDATE / UNIQUE_GLOBAL_HEURISTIC are well represented).
    seen: set[tuple[str, str, str, str, int]] = set()
    by_method_pool: dict[str, list[dict]] = defaultdict(list)
    collected_status: Counter[str] = Counter()
    collected_method: Counter[str] = Counter()

    methods_page = api(
        "GET", f"/repositories/{rid}/symbols?build_id={build_id}&kind=method&limit=25"
    )
    seed_syms: list[dict] = []
    seen_sym_ids: set[str] = set()
    for sym in [*repo_map["symbols"][:25], *methods_page["items"]]:
        if sym["kind"] == "module" or sym["id"] in seen_sym_ids:
            continue
        seen_sym_ids.add(sym["id"])
        seed_syms.append(sym)

    for sym in seed_syms:
        for rel in ("callers", "callees"):
            page = api(
                "GET",
                f"/repositories/{rid}/symbols/{sym['id']}/{rel}?build_id={build_id}&page=1",
            )
            for item in page["items"]:
                if item["resolution_status"] == "UNRESOLVED" or not item.get(
                    "peer_symbol_id"
                ):
                    continue
                if rel == "callers":
                    src_id, dst_id = item["peer_symbol_id"], sym["id"]
                else:
                    src_id, dst_id = sym["id"], item["peer_symbol_id"]
                key = (
                    src_id,
                    dst_id,
                    item["relation_type"],
                    item["evidence_file_path"],
                    item["start_line"],
                )
                if key in seen:
                    continue
                seen.add(key)
                collected_status[item["resolution_status"]] += 1
                collected_method[item["resolution_method"]] += 1
                by_method_pool[item["resolution_method"]].append(
                    {
                        "source_symbol_id": src_id,
                        "target_symbol_id": dst_id,
                        "relation_type": item["relation_type"],
                        "target_name": item["target_name"],
                        "resolution_status": item["resolution_status"],
                        "resolution_method": item["resolution_method"],
                        "heuristic_weight": item["heuristic_weight"],
                        "evidence_file_path": item["evidence_file_path"],
                        "start_line": item["start_line"],
                    }
                )

    # Deterministic stratified round-robin sampling across all resolution methods.
    rng = random.Random(42)
    ordered_methods = sorted(by_method_pool.keys())
    for m in ordered_methods:
        by_method_pool[m].sort(
            key=lambda e: (e["evidence_file_path"], e["start_line"], e["target_name"])
        )
        rng.shuffle(by_method_pool[m])

    selected: list[dict] = []
    idx = 0
    while len(selected) < sample_target:
        added_this_round = False
        for m in ordered_methods:
            pool = by_method_pool[m]
            if idx < len(pool) and len(selected) < sample_target:
                selected.append(pool[idx])
                added_this_round = True
        if not added_this_round:
            break
        idx += 1

    sym_cache: dict[str, dict] = {}

    def get_sym(sym_id: str) -> dict:
        if sym_id not in sym_cache:
            sym_cache[sym_id] = api(
                "GET", f"/repositories/{rid}/symbols/{sym_id}?build_id={build_id}"
            )
        return sym_cache[sym_id]

    audited = [
        verify_edge_against_source(
            blobs,
            edge,
            get_sym(edge["source_symbol_id"]),
            get_sym(edge["target_symbol_id"]),
        )
        for edge in selected
    ]

    by_method_audit: dict[str, dict] = {}
    for m in sorted({r["resolution_method"] for r in audited}):
        by_method_audit[m] = _precision_stats(
            [r for r in audited if r["resolution_method"] == m]
        )

    summary = {
        "repomap_token_count": repo_map["token_count"],
        "repomap_token_budget": repo_map["token_budget"],
        "repomap_rendered_file_count": len(global_rendered_files),
        "repomap_over_budget_clamped_tokens": clamped_rm["token_count"],
        "top_symbols": [
            {
                "qualified_name": s["qualified_name"],
                "path": s["path"],
                "pagerank_score": s["pagerank_score"],
            }
            for s in repo_map["symbols"][:5]
        ],
        "pool_status_counts": dict(collected_status),
        "pool_method_counts": dict(collected_method),
        "audit_summary": {
            "overall": _precision_stats(audited),
            "resolved_only": _precision_stats(
                [r for r in audited if r["resolution_status"] == "RESOLVED"]
            ),
            "candidate_only": _precision_stats(
                [r for r in audited if r["resolution_status"] == "CANDIDATE"]
            ),
            "by_method": by_method_audit,
        },
        "audited_samples": audited,
    }
    return summary, global_rendered_files


def score_at_k(question: dict, items: list[dict], *, k: int = 10) -> dict[str, float]:
    """Strictly score Top-K items (`len <= k`) using the locked Phase 2 scorer."""
    sliced = items[:k]
    assert len(sliced) <= k
    return runtime2.score(question, sliced)


def score_full_pack(question: dict, items: list[dict]) -> dict[str, float]:
    """Score a full budgeted ContextPack with distinct metric names (never mislabeled @10)."""
    raw = runtime2.score(question, items)
    return {
        "file_recall_in_pack": raw["file_recall_at_10"],
        "symbol_recall_in_pack": raw["symbol_recall_at_10"],
        "span_recall_in_pack": raw["span_recall_at_10"],
        "mrr_in_pack": raw["mrr_at_10"],
    }


def extract_focus_symbols(hits: list[dict], limit: int = 5) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for h in hits:
        qname = h.get("qualified_name") or ""
        leaf = qname.split(".")[-1] if qname else ""
        if leaf and leaf not in seen:
            seen.add(leaf)
            names.append(leaf)
        if len(names) >= limit:
            break
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-root",
        type=Path,
        default=Path.home() / "projects" / "repolens-benchmark-source",
    )
    parser.add_argument("--output", type=Path, default=DATA / "phase3_g2_vs_g3.json")
    parser.add_argument("--reuse-builds", action="store_true")
    parser.add_argument("--edge-samples-per-repo", type=int, default=25)
    args = parser.parse_args()

    dataset = json.loads((DATA / "phase2_questions.json").read_text(encoding="utf-8"))
    runtime2.verify_annotations(dataset, args.source_root)

    repo_reports = []
    all_answerable = []
    cross_file_cases = []
    all_audited_edges: list[dict] = []

    for name, repo in dataset["repositories"].items():
        rid, vid, build = ensure_phase3_build(
            name, repo, reuse_builds=args.reuse_builds
        )
        blobs = LockedRepoBlobs(args.source_root / name, repo["commit_sha"])
        graph_summary, global_rendered_files = audit_graph_edges(
            rid, build["id"], blobs, sample_target=args.edge_samples_per_repo
        )
        all_audited_edges.extend(graph_summary["audited_samples"])

        questions = [q for q in dataset["questions"] if q["repository_id"] == name]
        cases = []
        for q in questions:
            intent = CATEGORY_INTENT.get(q["category"], "CODE_QA")

            # Run A: Apples-to-apples top_k=10 (single search call -> identical reranked hits,
            # identical ContextBuilder, strict [:10] slice for both G2 and G3).
            resp_10 = api(
                "POST",
                "/search",
                {
                    "build_id": build["id"],
                    "query": q["question"],
                    "mode": "hybrid",
                    "top_k": 10,
                    "expand_graph": True,
                    "intent": intent,
                },
            )
            base_pack_10 = resp_10["baseline_context_pack"]
            g3_pack_10 = resp_10["context_pack"]
            assert base_pack_10 is not None and g3_pack_10 is not None
            assert base_pack_10["token_count"] <= base_pack_10["token_budget"]
            assert g3_pack_10["token_count"] <= g3_pack_10["token_budget"]

            # Run B: Slot-budgeted Top-10 allocation (top_k=6 core + 1-hop graph neighbors,
            # max_context_chunks=10 -> strictly <= 10 chunks for both G2_core6 and G3_core6_graph).
            resp_6 = api(
                "POST",
                "/search",
                {
                    "build_id": build["id"],
                    "query": q["question"],
                    "mode": "hybrid",
                    "top_k": 6,
                    "max_context_chunks": 10,
                    "expand_graph": True,
                    "intent": intent,
                },
            )
            base_pack_6 = resp_6["baseline_context_pack"]
            g3_pack_6 = resp_6["context_pack"]
            assert base_pack_6 is not None and g3_pack_6 is not None
            assert len(base_pack_6["items"]) <= 10 and len(g3_pack_6["items"]) <= 10

            # Query-focused Personalized PageRank RepoMap under exact same 1,500-token budget,
            # scored strictly on files actually rendered in `rendered_map`.
            focus_syms = extract_focus_symbols(resp_10["results"], limit=5)
            rm_query = urlencode(
                [
                    ("build_id", build["id"]),
                    ("token_budget", str(REPO_MAP_BUDGET)),
                    *[("focus_symbols", s) for s in focus_syms],
                ]
            )
            focused_rm = api("GET", f"/repositories/{rid}/repo-map?{rm_query}")
            assert focused_rm["kind"] == "pagerank"
            assert focused_rm["token_budget"] == REPO_MAP_BUDGET
            assert focused_rm["token_count"] <= REPO_MAP_BUDGET
            focused_rendered_files = extract_rendered_repomap_files(
                focused_rm["rendered_map"]
            )

            case = {
                "id": q["id"],
                "category": q["category"],
                "intent": intent,
                "answerability": q["answerability"],
                "g2_context_chunks": len(base_pack_10["items"]),
                "g2_context_tokens": base_pack_10["token_count"],
                "g3_expanded_count": len(resp_10["graph_expanded"]),
                "g3_context_chunks": len(g3_pack_10["items"]),
                "g3_context_tokens": g3_pack_10["token_count"],
                "core6_g2_chunks": len(base_pack_6["items"]),
                "core6_g3_chunks": len(g3_pack_6["items"]),
                "focused_repomap_tokens": focused_rm["token_count"],
                "focused_repomap_rendered_files": len(focused_rendered_files),
                "focus_symbols": focus_syms,
            }
            if q["answerability"] == "ANSWERABLE":
                case["G2_context_at_10"] = score_at_k(q, base_pack_10["items"], k=10)
                case["G3_context_at_10"] = score_at_k(q, g3_pack_10["items"], k=10)
                case["G3_full_pack"] = score_full_pack(q, g3_pack_10["items"])
                case["G2_core6_at_10"] = score_at_k(q, base_pack_6["items"], k=10)
                case["G3_core6_graph_at_10"] = score_at_k(q, g3_pack_6["items"], k=10)
                case["repomap_rendered_file_recall"] = {
                    "global": round(
                        mean(p in global_rendered_files for p in q["expected_files"]), 6
                    ),
                    "personalized": round(
                        mean(p in focused_rendered_files for p in q["expected_files"]),
                        6,
                    ),
                }
                all_answerable.append(case)
                if q["category"] == "跨文件":
                    cross_file_cases.append(case)
            cases.append(case)
            print(
                f"{q['id']} ({q['category']}): g2_chunks={case['g2_context_chunks']} "
                f"g3_chunks={case['g3_context_chunks']} expanded={case['g3_expanded_count']} "
                f"core6_g3={case['core6_g3_chunks']} rm_tok={case['focused_repomap_tokens']}",
                flush=True,
            )

        repo_reports.append(
            {
                "name": name,
                "repository_id": rid,
                "version_id": vid,
                "build_id": build["id"],
                "commit_sha": repo["commit_sha"],
                "graph_summary": graph_summary,
                "cases": cases,
            }
        )

    def summarize_at_10(items: list[dict], key: str) -> dict[str, float]:
        metrics = (
            "file_recall_at_10",
            "symbol_recall_at_10",
            "span_recall_at_10",
            "mrr_at_10",
        )
        return (
            {m: round(mean(c[key][m] for c in items), 6) for m in metrics}
            if items
            else {}
        )

    def summarize_pack(items: list[dict], key: str) -> dict[str, float]:
        metrics = (
            "file_recall_in_pack",
            "symbol_recall_in_pack",
            "span_recall_in_pack",
            "mrr_in_pack",
        )
        out = (
            {m: round(mean(c[key][m] for c in items), 6) for m in metrics}
            if items
            else {}
        )
        if items:
            out["avg_chunks"] = round(mean(c["g3_context_chunks"] for c in items), 2)
            out["avg_tokens"] = round(mean(c["g3_context_tokens"] for c in items), 1)
        return out

    def aggregate_audit(rows: list[dict]) -> dict:
        return {
            "overall": _precision_stats(rows),
            "resolved_only": _precision_stats(
                [r for r in rows if r["resolution_status"] == "RESOLVED"]
            ),
            "candidate_only": _precision_stats(
                [r for r in rows if r["resolution_status"] == "CANDIDATE"]
            ),
            "by_method": {
                m: _precision_stats([r for r in rows if r["resolution_method"] == m])
                for m in sorted({r["resolution_method"] for r in rows})
            },
        }

    report = {
        "timestamp": datetime.now(UTC).isoformat(),
        "parser_version": PARSER_VERSION,
        "evaluation_protocol": {
            "primary_comparison": (
                "Single /search call (top_k=10): G2_context_at_10 (baseline_context_pack[:10]) "
                "vs G3_context_at_10 (context_pack[:10]); identical reranked hits, identical "
                "ContextBuilder, strict <=10 item slice."
            ),
            "slot_budgeted_comparison": (
                "Single /search call (top_k=6, max_context_chunks=10): G2_core6_at_10 (<=6 core) "
                "vs G3_core6_graph_at_10 (same 6 core + <=4 1-hop graph neighbors, strictly <=10)."
            ),
            "full_pack_note": (
                "G3_full_pack scores all items in the <=12-chunk / <=8000-token ContextPack and "
                "uses *_in_pack labels so it is never conflated with @10."
            ),
            "repomap_comparison": (
                "Both global and personalized RepoMaps use identical token_budget=1500 and are "
                "scored strictly on file headers actually displayed in `rendered_map`."
            ),
            "edge_audit_protocol": (
                "Stratified deterministic audit (seed=42, 25/repo) against locked git blobs with "
                "3-way verdict (`CORRECT` / `INCORRECT` / `UNVERIFIED`) checking receiver class "
                "and AST inheritance chains."
            ),
        },
        "answerable_count": len(all_answerable),
        "cross_file_count": len(cross_file_cases),
        "overall": {
            "G2_context_at_10": summarize_at_10(all_answerable, "G2_context_at_10"),
            "G3_context_at_10": summarize_at_10(all_answerable, "G3_context_at_10"),
            "G2_core6_at_10": summarize_at_10(all_answerable, "G2_core6_at_10"),
            "G3_core6_graph_at_10": summarize_at_10(
                all_answerable, "G3_core6_graph_at_10"
            ),
            "G3_full_pack": summarize_pack(all_answerable, "G3_full_pack"),
            "repomap_rendered_file_recall": {
                "global": round(
                    mean(
                        c["repomap_rendered_file_recall"]["global"]
                        for c in all_answerable
                    ),
                    6,
                ),
                "personalized": round(
                    mean(
                        c["repomap_rendered_file_recall"]["personalized"]
                        for c in all_answerable
                    ),
                    6,
                ),
            },
        },
        "cross_file": {
            "G2_context_at_10": summarize_at_10(cross_file_cases, "G2_context_at_10"),
            "G3_context_at_10": summarize_at_10(cross_file_cases, "G3_context_at_10"),
            "G2_core6_at_10": summarize_at_10(cross_file_cases, "G2_core6_at_10"),
            "G3_core6_graph_at_10": summarize_at_10(
                cross_file_cases, "G3_core6_graph_at_10"
            ),
            "G3_full_pack": summarize_pack(cross_file_cases, "G3_full_pack"),
            "repomap_rendered_file_recall": {
                "global": round(
                    mean(
                        c["repomap_rendered_file_recall"]["global"]
                        for c in cross_file_cases
                    ),
                    6,
                ),
                "personalized": round(
                    mean(
                        c["repomap_rendered_file_recall"]["personalized"]
                        for c in cross_file_cases
                    ),
                    6,
                ),
            },
        },
        "overall_graph_audit": aggregate_audit(all_audited_edges),
        "repositories": repo_reports,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    tmp.replace(args.output)
    print(
        json.dumps(
            {
                "overall": report["overall"],
                "cross_file": report["cross_file"],
                "overall_graph_audit": report["overall_graph_audit"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
