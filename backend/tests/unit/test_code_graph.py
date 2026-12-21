"""Unit tests for Phase 3 scope shadowing, relations, PageRank RepoMap, and ContextBuilder."""

from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

from app.code_graph.repo_map import compute_pagerank_scores, render_budgeted_repo_map
from app.db.models import Symbol
from app.indexing.chunker import count_tokens, fixed_chunks
from app.parser.python_parser import parse
from app.parser.relation_extractor import (
    IndexedSymbolInput,
    ParsedFileInput,
    extract_repository_relations,
)
from app.retrieval.context_builder import RawEvidenceCandidate, build_context_pack


def _make_parsed_file(path: str, code: str, *, is_test: bool = False) -> ParsedFileInput:
    source = code.encode("utf-8")
    file_id = uuid4()
    symbols, _, _ = parse(source, path)
    ids = [uuid4() for _ in symbols]
    indexed = []
    for i, sym in enumerate(symbols):
        node = sym.node
        indexed.append(
            IndexedSymbolInput(
                id=ids[i],
                file_id=file_id,
                parent_id=ids[sym.parent] if sym.parent is not None else None,
                kind=sym.kind,
                name=sym.name,
                qualified_name=sym.qualified_name,
                start_line=node.start_point.row + 1,
                end_line=max(
                    node.start_point.row + 1,
                    node.end_point.row + (1 if node.end_point.column else 0),
                ),
                is_exported=not sym.name.startswith("_"),
                is_test=is_test or sym.name.startswith("test_"),
                node=node,
                declaration=sym.declaration,
            )
        )
    return ParsedFileInput(
        file_id=file_id,
        path=path,
        is_test=is_test,
        source=source,
        root=indexed[0].node,
        symbols=indexed,
    )


def test_shadowing_guard_blocks_parameter_local_for_with_and_closure_shadowing():
    pf = _make_parsed_file(
        "pkg/mod.py",
        """
def helper():
    return 1

def clean_caller():
    return helper()

def param_shadowed(helper):
    return helper()

def assign_shadowed():
    helper = lambda: 2
    return helper()

def loop_shadowed(items):
    for helper in items:
        helper()

def with_shadowed(cm):
    with cm as helper:
        helper()

def closure_shadowed(helper):
    def inner():
        return helper()
    return inner()

def nested_def_wins():
    def helper():
        return 3
    return helper()
""".lstrip(),
    )
    _, edges = extract_repository_relations([pf])
    by_qname = {s.qualified_name: s.id for s in pf.symbols}
    calls = [e for e in edges if e.relation_type == "CALLS"]

    def edges_from(qname: str, target: str = "helper"):
        sid = by_qname[qname]
        return [e for e in calls if e.source_symbol_id == sid and e.target_name == target]

    clean = edges_from("pkg.mod.clean_caller")
    assert len(clean) == 1
    assert clean[0].target_symbol_id == by_qname["pkg.mod.helper"]
    assert clean[0].resolution_status == "RESOLVED"
    assert clean[0].resolution_method == "LOCAL_LEXICAL"
    assert clean[0].heuristic_weight == 0.95

    for shadowed_fn in (
        "pkg.mod.param_shadowed",
        "pkg.mod.assign_shadowed",
        "pkg.mod.loop_shadowed",
        "pkg.mod.with_shadowed",
        "pkg.mod.closure_shadowed.inner",
    ):
        found = edges_from(shadowed_fn)
        assert len(found) == 1, shadowed_fn
        assert found[0].target_symbol_id is None, shadowed_fn
        assert found[0].resolution_status == "UNRESOLVED"
        assert found[0].resolution_method == "SHADOWED_OR_DYNAMIC"
        assert found[0].heuristic_weight == 0.0

    nested = edges_from("pkg.mod.nested_def_wins")
    assert len(nested) == 1
    assert nested[0].target_symbol_id == by_qname["pkg.mod.nested_def_wins.helper"]
    assert nested[0].resolution_method == "LOCAL_LEXICAL"
    assert nested[0].heuristic_weight == 0.95


def test_src_layout_init_reexport_inheritance_self_and_tests_edges():
    core = _make_parsed_file(
        "src/mylib/core.py",
        """
class BaseClient:
    def connect(self):
        return True

class HttpClient(BaseClient):
    def send_request(self):
        self.connect()
        return self.build_headers()

    def build_headers(self):
        return {}

def unique_repo_utility():
    return 42
""".lstrip(),
    )
    init = _make_parsed_file(
        "src/mylib/__init__.py",
        """
from .core import HttpClient

__all__ = ["HttpClient"]
""".lstrip(),
    )
    app = _make_parsed_file(
        "src/mylib/app.py",
        """
from mylib import HttpClient

def run_app(obj):
    client = HttpClient()
    obj.build_headers()
    return unique_repo_utility()
""".lstrip(),
    )
    tests = _make_parsed_file(
        "tests/test_app.py",
        """
from mylib import HttpClient

def test_client_flow():
    return HttpClient()
""".lstrip(),
        is_test=True,
    )
    imports, edges = extract_repository_relations([core, init, app, tests])
    sym_map = {s.qualified_name: s.id for pf in (core, init, app, tests) for s in pf.symbols}

    # Check 1-level __init__.py re-export resolved in FileImport directly to core.py
    app_imp = [
        i for i in imports if i.source_file_id == app.file_id and i.imported_name == "HttpClient"
    ]
    assert len(app_imp) == 1
    assert app_imp[0].target_file_id == core.file_id
    assert app_imp[0].resolution_status == "RESOLVED"

    # INIT_REEXPORT call from run_app -> HttpClient
    reexport_calls = [
        e
        for e in edges
        if e.source_symbol_id == sym_map["mylib.app.run_app"]
        and e.target_symbol_id == sym_map["mylib.core.HttpClient"]
        and e.relation_type == "CALLS"
    ]
    assert len(reexport_calls) == 1
    assert reexport_calls[0].resolution_method == "INIT_REEXPORT"
    assert reexport_calls[0].heuristic_weight == 0.90

    # INHERITS edge HttpClient -> BaseClient
    inherits = [e for e in edges if e.relation_type == "INHERITS"]
    assert len(inherits) == 1
    assert inherits[0].source_symbol_id == sym_map["mylib.core.HttpClient"]
    assert inherits[0].target_symbol_id == sym_map["mylib.core.BaseClient"]

    # SELF_METHOD (0.85) & INHERITED_CANDIDATE (0.75) inside HttpClient.send_request
    send_calls = {
        e.target_symbol_id: e
        for e in edges
        if e.source_symbol_id == sym_map["mylib.core.HttpClient.send_request"]
        and e.relation_type == "CALLS"
    }
    assert (
        send_calls[sym_map["mylib.core.HttpClient.build_headers"]].resolution_method
        == "SELF_METHOD"
    )
    assert send_calls[sym_map["mylib.core.HttpClient.build_headers"]].heuristic_weight == 0.85
    assert (
        send_calls[sym_map["mylib.core.BaseClient.connect"]].resolution_method
        == "INHERITED_CANDIDATE"
    )
    assert send_calls[sym_map["mylib.core.BaseClient.connect"]].resolution_status == "CANDIDATE"
    assert send_calls[sym_map["mylib.core.BaseClient.connect"]].heuristic_weight == 0.75

    # UNIQUE_GLOBAL_HEURISTIC (0.45) for both bare top-level function and unique public method
    run_calls = {
        e.target_symbol_id: e
        for e in edges
        if e.source_symbol_id == sym_map["mylib.app.run_app"] and e.relation_type == "CALLS"
    }
    assert (
        run_calls[sym_map["mylib.core.unique_repo_utility"]].resolution_method
        == "UNIQUE_GLOBAL_HEURISTIC"
    )
    assert run_calls[sym_map["mylib.core.unique_repo_utility"]].heuristic_weight == 0.45
    assert (
        run_calls[sym_map["mylib.core.HttpClient.build_headers"]].resolution_method
        == "UNIQUE_GLOBAL_HEURISTIC"
    )

    # TESTS edge from test_client_flow -> HttpClient
    test_edges = [
        e
        for e in edges
        if e.relation_type == "TESTS"
        and e.source_symbol_id == sym_map["tests.test_app.test_client_flow"]
        and e.target_symbol_id == sym_map["mylib.core.HttpClient"]
    ]
    assert len(test_edges) == 1


def test_pagerank_repomap_personalization_and_budget():
    hub_id, leaf_a, leaf_b, test_id = uuid4(), uuid4(), uuid4(), uuid4()

    def fake_sym(sid, name, qname, start, end):
        return cast(
            Symbol,
            SimpleNamespace(
                id=sid,
                parent_symbol_id=None,
                kind="function",
                name=name,
                qualified_name=qname,
                signature=f"def {name}(param_one: str, param_two: int) -> dict:",
                start_line=start,
                end_line=end,
                start_byte=start * 10,
            ),
        )

    syms = [
        (fake_sym(hub_id, "core_dispatch", "pkg.core.core_dispatch", 1, 20), "pkg/core.py", False),
        (fake_sym(leaf_a, "entry_a", "pkg.a.entry_a", 1, 10), "pkg/a.py", False),
        (fake_sym(leaf_b, "entry_b", "pkg.b.entry_b", 1, 10), "pkg/b.py", False),
        (
            fake_sym(test_id, "test_hub", "tests.test_core.test_hub", 1, 10),
            "tests/test_core.py",
            True,
        ),
    ]
    edges = [(leaf_a, hub_id, 0.95), (leaf_b, hub_id, 0.95), (test_id, hub_id, 0.90)]

    global_scores = compute_pagerank_scores(syms, edges)
    assert global_scores[hub_id] > global_scores[leaf_a]
    assert global_scores[hub_id] > global_scores[test_id]

    focused_scores = compute_pagerank_scores(syms, edges, focus_symbols=["entry_b"])
    assert focused_scores[leaf_b] > focused_scores[leaf_a]

    ranked = sorted(
        [(s, path, global_scores[s.id]) for s, path, _ in syms],
        key=lambda x: -x[2],
    )
    rendered, tokens, truncated = render_budgeted_repo_map(ranked, token_budget=55)
    assert tokens <= 55
    assert count_tokens(rendered) == tokens
    assert truncated is True
    assert "pkg/core.py" in rendered


def test_context_builder_multi_span_class_header_overlap_merge_and_budget(tmp_path: Path):
    src_file = tmp_path / "client.py"
    lines = [
        "@dataclass\n",
        "class OrderClient:\n",
        "    base_url: str\n",
        *[f"    def skipped_{i}(self): return {i}\n" for i in range(4, 20)],
        "    def create_order(self, item: str):\n",
        "        return item.upper()\n",
        "    def helper_step(self):\n",
        "        return True\n",
    ]
    src_file.write_text("".join(lines), encoding="utf-8")

    # 1) Method chunk gets class header [1, 2] prepended without including skipped lines 3..19!
    # 2) Two overlapping single-span chunks [20, 21] and [21, 23] merge cleanly to [20, 23].
    # 3) Non-contiguous class_summary preserves exact holes.
    pack = build_context_pack(
        uuid4(),
        "a" * 40,
        [
            RawEvidenceCandidate(
                path="client.py",
                qualified_name="client.OrderClient.create_order",
                chunk_type="method",
                source_spans=[[20, 21]],
                content="".join(lines[19:21]),
                source="hybrid_rerank",
                class_header_span=[1, 2],
            ),
            RawEvidenceCandidate(
                path="client.py",
                qualified_name="client.OrderClient.helper_step",
                chunk_type="method",
                source_spans=[[21, 23]],
                content="".join(lines[20:23]),
                source="graph_expansion",
                resolution_method="SELF_METHOD",
                heuristic_weight=0.85,
            ),
            RawEvidenceCandidate(
                path="client.py",
                qualified_name="client.OrderClient",
                chunk_type="class_summary",
                source_spans=[[1, 3], [20, 20]],
                content="",
                source="graph_expansion",
                navigational_only=True,
            ),
        ],
        snapshot_root=tmp_path,
        token_budget=8000,
        max_chunks=12,
    )
    assert pack.token_count <= 8000
    assert len(pack.items) >= 2
    e1 = pack.evidence_map["E1"]
    assert e1.source_spans == [[1, 2], [20, 21]]
    assert "L1: @dataclass" in e1.rendered_text
    assert "L20:     def create_order" in e1.rendered_text
    assert "skipped_5" not in e1.rendered_text
    # Ensure lines 3..19 are NOT covered by E1.source_spans
    e1_lines = {ln for a, b in e1.source_spans for ln in range(a, b + 1)}
    assert e1_lines == {1, 2, 20, 21}

    # Test strict token budget keeps core hit and drops oversized trailing graph hits
    tiny_pack = build_context_pack(
        uuid4(),
        "a" * 40,
        [
            RawEvidenceCandidate(
                path="client.py",
                qualified_name="client.OrderClient.create_order",
                chunk_type="method",
                source_spans=[[20, 21]],
                content="".join(lines[19:21]),
                source="hybrid_rerank",
            ),
            RawEvidenceCandidate(
                path="client.py",
                qualified_name="client.OrderClient.big",
                chunk_type="function",
                source_spans=[[4, 19]],
                content="".join(lines[3:19]),
                source="graph_expansion",
            ),
        ],
        snapshot_root=tmp_path,
        token_budget=110,
        max_chunks=12,
    )
    assert len(tiny_pack.items) == 1
    assert tiny_pack.items[0].source == "hybrid_rerank"
    assert tiny_pack.token_count <= 110


def test_local_import_overwritten_by_assignment_is_unresolved():
    helper = _make_parsed_file(
        "helper.py",
        "def target():\n    return 1\n",
    )
    app = _make_parsed_file(
        "app.py",
        """
def reassigned_local_import(cb):
    from helper import target
    target = cb
    return target()

def clean_local_import():
    from helper import target
    return target()

def reassigned_nested_def(cb):
    def target():
        return 2
    target = cb
    return target()
""".lstrip(),
    )
    mod_shadow = _make_parsed_file(
        "mod_shadow.py",
        """
from helper import target
target = lambda: 99

def call_rebound_module_import():
    return target()
""".lstrip(),
    )
    _, edges = extract_repository_relations([helper, app, mod_shadow])
    sym_map = {s.qualified_name: s.id for pf in (helper, app, mod_shadow) for s in pf.symbols}
    calls = [e for e in edges if e.relation_type == "CALLS"]

    def call_from(qname: str):
        sid = sym_map[qname]
        return [e for e in calls if e.source_symbol_id == sid and e.target_name == "target"]

    reassigned = call_from("app.reassigned_local_import")
    assert len(reassigned) == 1
    assert reassigned[0].target_symbol_id is None
    assert reassigned[0].resolution_status == "UNRESOLVED"
    assert reassigned[0].resolution_method == "SHADOWED_OR_DYNAMIC"
    assert reassigned[0].heuristic_weight == 0.0

    clean = call_from("app.clean_local_import")
    assert len(clean) == 1
    assert clean[0].target_symbol_id == sym_map["helper.target"]
    assert clean[0].resolution_status == "RESOLVED"
    assert clean[0].resolution_method == "EXPLICIT_IMPORT"
    assert clean[0].heuristic_weight == 0.90

    nested_rebound = call_from("app.reassigned_nested_def")
    assert len(nested_rebound) == 1
    assert nested_rebound[0].target_symbol_id is None
    assert nested_rebound[0].resolution_status == "UNRESOLVED"
    assert nested_rebound[0].resolution_method == "SHADOWED_OR_DYNAMIC"
    assert nested_rebound[0].heuristic_weight == 0.0

    mod_rebound = call_from("mod_shadow.call_rebound_module_import")
    assert len(mod_rebound) == 1
    assert mod_rebound[0].target_symbol_id is None
    assert mod_rebound[0].resolution_status == "UNRESOLVED"
    assert mod_rebound[0].resolution_method == "SHADOWED_OR_DYNAMIC"
    assert mod_rebound[0].heuristic_weight == 0.0


def test_dotted_module_import_and_chained_call_resolution():
    pkg_init = _make_parsed_file(
        "pkg/__init__.py",
        "def init_helper():\n    return 'init'\n",
    )
    pkg_sub = _make_parsed_file(
        "pkg/sub.py",
        """
def work():
    return 'work'

class Worker:
    def run(self):
        return 'run'
""".lstrip(),
    )
    pkg_other = _make_parsed_file(
        "pkg/other.py",
        "def ping():\n    return 'pong'\n",
    )
    app = _make_parsed_file(
        "app.py",
        """
import pkg.sub
import pkg.other

def run_dotted():
    pkg.sub.work()
    pkg.other.ping()
    pkg.sub.Worker.run()
    return pkg.init_helper()

def local_dotted():
    import pkg.sub
    return pkg.sub.work()

def shadowed_dotted(pkg):
    return pkg.sub.work()
""".lstrip(),
    )
    imports, edges = extract_repository_relations([pkg_init, pkg_sub, pkg_other, app])
    sym_map = {
        s.qualified_name: s.id for pf in (pkg_init, pkg_sub, pkg_other, app) for s in pf.symbols
    }

    # FileImport for `import pkg.sub` points to pkg/sub.py, NOT pkg/__init__.py!
    sub_imports = [
        i for i in imports if i.source_file_id == app.file_id and i.imported_module == "pkg.sub"
    ]
    assert len(sub_imports) == 1
    assert sub_imports[0].target_file_id == pkg_sub.file_id
    assert sub_imports[0].resolution_status == "RESOLVED"

    # IMPORTS_SYMBOL edge targets pkg.sub module symbol, NOT pkg/__init__.py
    imp_edges = [
        e
        for e in edges
        if e.source_symbol_id == sym_map["app"]
        and e.relation_type == "IMPORTS_SYMBOL"
        and e.target_name == "pkg.sub"
    ]
    assert len(imp_edges) == 1
    assert imp_edges[0].target_symbol_id == sym_map["pkg.sub"]

    calls = [e for e in edges if e.relation_type == "CALLS"]
    run_calls = {e.target_name: e for e in calls if e.source_symbol_id == sym_map["app.run_dotted"]}
    assert run_calls["pkg.sub.work"].target_symbol_id == sym_map["pkg.sub.work"]
    assert run_calls["pkg.sub.work"].resolution_status == "RESOLVED"
    assert run_calls["pkg.sub.work"].resolution_method == "EXPLICIT_IMPORT"
    assert run_calls["pkg.other.ping"].target_symbol_id == sym_map["pkg.other.ping"]
    assert run_calls["pkg.other.ping"].resolution_status == "RESOLVED"
    assert run_calls["pkg.sub.Worker.run"].target_symbol_id == sym_map["pkg.sub.Worker.run"]
    assert run_calls["pkg.sub.Worker.run"].resolution_status == "RESOLVED"
    assert run_calls["pkg.init_helper"].target_symbol_id == sym_map["pkg.init_helper"]
    assert run_calls["pkg.init_helper"].resolution_status == "RESOLVED"

    local_calls = [e for e in calls if e.source_symbol_id == sym_map["app.local_dotted"]]
    assert len(local_calls) == 1
    assert local_calls[0].target_symbol_id == sym_map["pkg.sub.work"]
    assert local_calls[0].resolution_status == "RESOLVED"

    shadowed_calls = [e for e in calls if e.source_symbol_id == sym_map["app.shadowed_dotted"]]
    assert len(shadowed_calls) == 1
    assert shadowed_calls[0].target_symbol_id is None
    assert shadowed_calls[0].resolution_status == "UNRESOLVED"
    assert shadowed_calls[0].resolution_method == "SHADOWED_OR_DYNAMIC"


def test_context_builder_preserves_line_span_part_byte_boundaries_with_class_header(
    tmp_path: Path,
):
    src_file = tmp_path / "giant.py"
    prefix = "    DATA = '" + ("x " * 1500)
    suffix = (" y" * 1500) + "'\n"
    long_line = f"{prefix}abc---def{suffix}"
    lines = [
        "@dataclass\n",
        "class GiantHolder:\n",
        "    def load(self):\n",
        long_line,
    ]
    full_bytes = "".join(lines).encode("utf-8")
    src_file.write_bytes(full_bytes)

    abc_start = full_bytes.index(b"abc")
    abc_end = abc_start + 3
    def_start = full_bytes.index(b"def")
    def_end = def_start + 3

    pack = build_context_pack(
        uuid4(),
        "a" * 40,
        [
            RawEvidenceCandidate(
                path="giant.py",
                qualified_name="giant.GiantHolder.load",
                chunk_type="line_span_part",
                source_spans=[[4, 4]],
                content="abc",
                source="hybrid_rerank",
                class_header_span=[1, 2],
                metadata={"start_byte": abc_start, "end_byte": abc_end},
            ),
            RawEvidenceCandidate(
                path="giant.py",
                qualified_name="giant.GiantHolder.load",
                chunk_type="line_span_part",
                source_spans=[[4, 4]],
                content="def",
                source="hybrid_rerank",
                class_header_span=[1, 2],
                metadata={"start_byte": def_start, "end_byte": def_end},
            ),
        ],
        snapshot_root=tmp_path,
        token_budget=180,
        max_chunks=12,
    )
    assert len(pack.items) == 2
    assert pack.token_count <= 180

    e1 = pack.evidence_map["E1"]
    assert e1.source_spans == [[1, 2], [4, 4]]
    assert e1.byte_range == [abc_start, abc_end]
    assert e1.partial_line == 4
    assert "L1: @dataclass" in e1.rendered_text
    assert "L2: class GiantHolder:" in e1.rendered_text
    assert f"L4 [bytes {abc_start}..{abc_end}]: abc" in e1.rendered_text
    assert "x x x" not in e1.rendered_text
    assert "y y y" not in e1.rendered_text
    assert "x x x" not in e1.content

    e2 = pack.evidence_map["E2"]
    assert e2.byte_range == [def_start, def_end]
    assert f"L4 [bytes {def_start}..{def_end}]: def" in e2.rendered_text
    assert "x x x" not in e2.rendered_text


def test_dotted_import_overridden_by_alias_binding_at_module_and_function_scope():
    pkg_init = _make_parsed_file("pkg/__init__.py", "def init_fn():\n    return 1\n")
    pkg_sub = _make_parsed_file("pkg/sub.py", "def work():\n    return 'pkg_sub'\n")
    other = _make_parsed_file("other.py", "def alt():\n    return 'other'\n")
    mod_override = _make_parsed_file(
        "mod_override.py",
        """
import pkg.sub
import other as pkg

def call_rebound_module():
    pkg.sub.work()
    return pkg.alt()
""".lstrip(),
    )
    fn_override = _make_parsed_file(
        "fn_override.py",
        """
def call_rebound_local():
    import pkg.sub
    import other as pkg
    pkg.sub.work()
    return pkg.alt()

def call_rebound_enclosing():
    import pkg.sub
    def middle():
        import other as pkg
        def inner():
            pkg.sub.work()
            return pkg.alt()
        return inner()
    return middle()
""".lstrip(),
    )
    _, edges = extract_repository_relations([pkg_init, pkg_sub, other, mod_override, fn_override])
    sym_map = {
        s.qualified_name: s.id
        for pf in (pkg_init, pkg_sub, other, mod_override, fn_override)
        for s in pf.symbols
    }
    calls = [e for e in edges if e.relation_type == "CALLS"]

    for caller_qname in (
        "mod_override.call_rebound_module",
        "fn_override.call_rebound_local",
        "fn_override.call_rebound_enclosing.middle.inner",
    ):
        sid = sym_map[caller_qname]
        work_calls = [
            e for e in calls if e.source_symbol_id == sid and e.target_name == "pkg.sub.work"
        ]
        assert len(work_calls) == 1, caller_qname
        assert work_calls[0].target_symbol_id is None, caller_qname
        assert work_calls[0].resolution_status == "UNRESOLVED"
        assert work_calls[0].resolution_method == "SHADOWED_OR_DYNAMIC"
        assert work_calls[0].heuristic_weight == 0.0

        alt_calls = [e for e in calls if e.source_symbol_id == sid and e.target_name == "pkg.alt"]
        assert len(alt_calls) == 1, caller_qname
        assert alt_calls[0].target_symbol_id == sym_map["other.alt"]
        assert alt_calls[0].resolution_status == "RESOLVED"
        assert alt_calls[0].resolution_method == "EXPLICIT_IMPORT"


def test_context_builder_clamps_max_chunks_to_server_cap():
    candidates = [
        RawEvidenceCandidate(
            path=f"mod_{i:02d}.py",
            qualified_name=f"mod_{i:02d}.fn_{i:02d}",
            chunk_type="function",
            source_spans=[[1, 2]],
            content=f"def fn_{i:02d}():\n    return {i}\n",
            source="hybrid_rerank",
        )
        for i in range(15)
    ]

    default_pack = build_context_pack(uuid4(), "a" * 40, candidates)
    assert default_pack.max_chunks == 12
    assert len(default_pack.items) == 12

    clamped_pack = build_context_pack(uuid4(), "a" * 40, candidates, max_chunks=20)
    assert clamped_pack.max_chunks == 12
    assert len(clamped_pack.items) == 12

    tight_pack = build_context_pack(uuid4(), "a" * 40, candidates, max_chunks=10)
    assert tight_pack.max_chunks == 10
    assert len(tight_pack.items) == 10


def test_graph_edge_auditor_rejects_unrelated_receiver_and_marks_dynamic_unverified():
    import importlib.util

    script_path = Path(__file__).resolve().parents[3] / "infra" / "verify_phase3_runtime.py"
    spec = importlib.util.spec_from_file_location("phase3_auditor_under_test", script_path)
    assert spec is not None and spec.loader is not None
    auditor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(auditor)

    src = (
        "class Other:\n"
        "    def work(self):\n"
        "        return 'other'\n\n"
        "class Child(Other):\n"
        "    pass\n\n"
        "class Real:\n"
        "    def work(self):\n"
        "        return 'real'\n\n"
        "    def bad_super(self):\n"
        "        return super().work()\n\n"
        "def bad_caller():\n"
        "    return Real().work()\n\n"
        "def good_caller():\n"
        "    c = Child()\n"
        "    return c.work()\n\n"
        "def dynamic_caller(obj):\n"
        "    return obj.work()\n"
    )
    blobs = auditor.LockedRepoBlobs(Path("."), "0" * 40, in_memory={"demo.py": src})
    other_work = {
        "path": "demo.py",
        "kind": "method",
        "name": "work",
        "qualified_name": "demo.Other.work",
        "start_line": 2,
        "end_line": 3,
    }

    # 1) Negative case: Real().work() mislinked to unrelated Other.work -> INCORRECT
    bad_res = auditor.verify_edge_against_source(
        blobs,
        {
            "relation_type": "CALLS",
            "target_name": "Real().work",
            "resolution_status": "CANDIDATE",
            "resolution_method": "UNIQUE_GLOBAL_HEURISTIC",
            "heuristic_weight": 0.45,
            "evidence_file_path": "demo.py",
            "start_line": 16,
        },
        {
            "path": "demo.py",
            "kind": "function",
            "name": "bad_caller",
            "qualified_name": "demo.bad_caller",
            "start_line": 15,
            "end_line": 16,
        },
        other_work,
    )
    assert bad_res["verdict"] == "INCORRECT"

    # 2) Positive case: Child inherits from Other, c = Child(); c.work() -> CORRECT
    good_res = auditor.verify_edge_against_source(
        blobs,
        {
            "relation_type": "CALLS",
            "target_name": "c.work",
            "resolution_status": "CANDIDATE",
            "resolution_method": "UNIQUE_GLOBAL_HEURISTIC",
            "heuristic_weight": 0.45,
            "evidence_file_path": "demo.py",
            "start_line": 20,
        },
        {
            "path": "demo.py",
            "kind": "function",
            "name": "good_caller",
            "qualified_name": "demo.good_caller",
            "start_line": 18,
            "end_line": 20,
        },
        other_work,
    )
    assert good_res["verdict"] == "CORRECT"

    # 3) Unverifiable dynamic receiver: untyped param `obj.work()` -> UNVERIFIED
    dyn_res = auditor.verify_edge_against_source(
        blobs,
        {
            "relation_type": "CALLS",
            "target_name": "obj.work",
            "resolution_status": "CANDIDATE",
            "resolution_method": "UNIQUE_GLOBAL_HEURISTIC",
            "heuristic_weight": 0.45,
            "evidence_file_path": "demo.py",
            "start_line": 23,
        },
        {
            "path": "demo.py",
            "kind": "function",
            "name": "dynamic_caller",
            "qualified_name": "demo.dynamic_caller",
            "start_line": 22,
            "end_line": 23,
        },
        other_work,
    )
    assert dyn_res["verdict"] == "UNVERIFIED"

    # 4) Negative inheritance case: Real does NOT inherit from Other -> INCORRECT
    bad_inh = auditor.verify_edge_against_source(
        blobs,
        {
            "relation_type": "CALLS",
            "target_name": "super().work",
            "resolution_status": "CANDIDATE",
            "resolution_method": "INHERITED_CANDIDATE",
            "heuristic_weight": 0.75,
            "evidence_file_path": "demo.py",
            "start_line": 13,
        },
        {
            "path": "demo.py",
            "kind": "method",
            "name": "bad_super",
            "qualified_name": "demo.Real.bad_super",
            "start_line": 12,
            "end_line": 13,
        },
        other_work,
    )
    assert bad_inh["verdict"] == "INCORRECT"


def test_nested_closure_resolves_nearest_enclosing_binding():
    real = _make_parsed_file("real.py", "def target():\n    return 'real'\n")
    app = _make_parsed_file(
        "app.py",
        """
def outer_def_middle_imp():
    def target():
        return 'outer'
    def middle():
        from real import target
        def inner():
            return target()
        return inner()
    return middle()

def outer_imp_middle_def():
    from real import target
    def middle():
        def target():
            return 'middle'
        def inner():
            return target()
        return inner()
    return middle()

def outer_cls_middle_alias():
    class helper:
        def target(self):
            return 'outer_cls'
    def middle():
        import real as helper
        def inner():
            return helper.target()
        return inner()
    return middle()
""".lstrip(),
    )
    _, edges = extract_repository_relations([real, app])
    sym_map = {s.qualified_name: s.id for pf in (real, app) for s in pf.symbols}
    calls = [e for e in edges if e.relation_type == "CALLS"]

    c1 = [
        e
        for e in calls
        if e.source_symbol_id == sym_map["app.outer_def_middle_imp.middle.inner"]
        and e.target_name == "target"
    ]
    assert len(c1) == 1
    assert c1[0].target_symbol_id == sym_map["real.target"]
    assert c1[0].resolution_status == "RESOLVED"
    assert c1[0].resolution_method == "EXPLICIT_IMPORT"
    assert c1[0].heuristic_weight == 0.90

    c2 = [
        e
        for e in calls
        if e.source_symbol_id == sym_map["app.outer_imp_middle_def.middle.inner"]
        and e.target_name == "target"
    ]
    assert len(c2) == 1
    assert c2[0].target_symbol_id == sym_map["app.outer_imp_middle_def.middle.target"]
    assert c2[0].resolution_status == "RESOLVED"
    assert c2[0].resolution_method == "LOCAL_LEXICAL"
    assert c2[0].heuristic_weight == 0.95

    c3 = [
        e
        for e in calls
        if e.source_symbol_id == sym_map["app.outer_cls_middle_alias.middle.inner"]
        and e.target_name == "helper.target"
    ]
    assert len(c3) == 1
    assert c3[0].target_symbol_id == sym_map["real.target"]
    assert c3[0].resolution_status == "RESOLVED"
    assert c3[0].resolution_method == "EXPLICIT_IMPORT"


def test_multiple_inheritance_follows_python_mro_and_auditor_rejects_wrong_branch():
    import importlib.util

    code = """
class ABase:
    def work(self):
        return 'abase'

class A(ABase):
    pass

class B:
    def work(self):
        return 'b'

class C(A, B):
    def run(self):
        return self.work()

class Root:
    def ping(self):
        return 'root'

class Left(Root):
    pass

class Right(Root):
    def ping(self):
        return 'right'

class Diamond(Left, Right):
    def go(self):
        return self.ping()

class Uncertain(ExternalBase, B):
    def run(self):
        return self.work()
""".lstrip()
    pf = _make_parsed_file("mro_demo.py", code)
    _, edges = extract_repository_relations([pf])
    sym_map = {s.qualified_name: s.id for s in pf.symbols}
    calls = [e for e in edges if e.relation_type == "CALLS"]

    c_work = [
        e
        for e in calls
        if e.source_symbol_id == sym_map["mro_demo.C.run"] and e.target_name == "self.work"
    ]
    assert len(c_work) == 1
    assert c_work[0].target_symbol_id == sym_map["mro_demo.ABase.work"]
    assert c_work[0].resolution_status == "CANDIDATE"
    assert c_work[0].resolution_method == "INHERITED_CANDIDATE"

    d_ping = [
        e
        for e in calls
        if e.source_symbol_id == sym_map["mro_demo.Diamond.go"] and e.target_name == "self.ping"
    ]
    assert len(d_ping) == 1
    assert d_ping[0].target_symbol_id == sym_map["mro_demo.Right.ping"]
    assert d_ping[0].resolution_method == "INHERITED_CANDIDATE"

    u_work = [
        e
        for e in calls
        if e.source_symbol_id == sym_map["mro_demo.Uncertain.run"] and e.target_name == "self.work"
    ]
    assert len(u_work) == 1
    assert u_work[0].target_symbol_id is None
    assert u_work[0].resolution_status == "UNRESOLVED"
    assert u_work[0].resolution_method == "SHADOWED_OR_DYNAMIC"

    # Auditor must follow C3 MRO: reject B.work, accept ABase.work, mark Uncertain UNVERIFIED.
    script_path = Path(__file__).resolve().parents[3] / "infra" / "verify_phase3_runtime.py"
    spec = importlib.util.spec_from_file_location("phase3_auditor_mro_test", script_path)
    assert spec is not None and spec.loader is not None
    auditor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(auditor)

    blobs = auditor.LockedRepoBlobs(Path("."), "0" * 40, in_memory={"mro_demo.py": code})
    c_run_detail = {
        "path": "mro_demo.py",
        "kind": "method",
        "name": "run",
        "qualified_name": "mro_demo.C.run",
        "start_line": 13,
        "end_line": 14,
    }
    b_work_detail = {
        "path": "mro_demo.py",
        "kind": "method",
        "name": "work",
        "qualified_name": "mro_demo.B.work",
        "start_line": 9,
        "end_line": 10,
    }
    abase_work_detail = {
        "path": "mro_demo.py",
        "kind": "method",
        "name": "work",
        "qualified_name": "mro_demo.ABase.work",
        "start_line": 2,
        "end_line": 3,
    }
    c_edge = {
        "relation_type": "CALLS",
        "target_name": "self.work",
        "resolution_status": "CANDIDATE",
        "resolution_method": "INHERITED_CANDIDATE",
        "heuristic_weight": 0.75,
        "evidence_file_path": "mro_demo.py",
        "start_line": 14,
    }
    wrong_branch = auditor.verify_edge_against_source(blobs, c_edge, c_run_detail, b_work_detail)
    assert wrong_branch["verdict"] == "INCORRECT"

    right_branch = auditor.verify_edge_against_source(
        blobs, c_edge, c_run_detail, abase_work_detail
    )
    assert right_branch["verdict"] == "CORRECT"

    uncertain_res = auditor.verify_edge_against_source(
        blobs,
        {
            **c_edge,
            "start_line": 33,
        },
        {
            "path": "mro_demo.py",
            "kind": "method",
            "name": "run",
            "qualified_name": "mro_demo.Uncertain.run",
            "start_line": 32,
            "end_line": 33,
        },
        b_work_detail,
    )
    assert uncertain_res["verdict"] == "UNVERIFIED"


def test_context_builder_rolls_back_neighbor_merge_when_pack_budget_tight(tmp_path: Path):
    # Create 9 core chunks that together fit under the default 8,000-token budget (~7,650 tokens),
    # plus an adjacent graph neighbor whose merged block is <= 1,200 tokens on its own yet pushes
    # the overall pack past 8,000 tokens.
    core_candidates: list[RawEvidenceCandidate] = []
    for i in range(8):
        p = tmp_path / f"core_{i}.py"
        body = "".join(f"val_{i}_{j} = 'payload_segment_{i}_{j}_alpha_beta'\n" for j in range(44))
        p.write_text(body, encoding="utf-8")
        core_candidates.append(
            RawEvidenceCandidate(
                path=f"core_{i}.py",
                qualified_name=f"core_{i}.block",
                chunk_type="function",
                source_spans=[[1, 44]],
                content=body,
                source="hybrid_rerank",
            )
        )

    target_file = tmp_path / "target.py"
    core9_lines = [f"core9_{j} = 'target_core_segment_{j}_gamma_delta'\n" for j in range(1, 31)]
    neighbor_lines = [
        f"neighbor_{j} = 'graph_neighbor_extra_segment_{j}_epsilon_zeta'\n" for j in range(31, 61)
    ]
    target_file.write_text("".join([*core9_lines, *neighbor_lines]), encoding="utf-8")

    core9 = RawEvidenceCandidate(
        path="target.py",
        qualified_name="target.core9",
        chunk_type="function",
        source_spans=[[1, 30]],
        content="".join(core9_lines),
        source="hybrid_rerank",
    )
    adjacent_neighbor = RawEvidenceCandidate(
        path="target.py",
        qualified_name="target.neighbor",
        chunk_type="function",
        source_spans=[[31, 60]],
        content="".join(neighbor_lines),
        source="graph_expansion",
        resolution_method="LOCAL_LEXICAL",
        heuristic_weight=0.95,
    )

    baseline = build_context_pack(
        uuid4(),
        "a" * 40,
        [*core_candidates, core9],
        snapshot_root=tmp_path,
        token_budget=8000,
        max_chunks=12,
    )
    assert len(baseline.items) == 9
    assert baseline.token_count <= 8000
    # Confirm the combined block qualifies for single-chunk merge (<= 1,200) yet exceeds 8,000 pack.
    assert count_tokens("".join([*core9_lines, *neighbor_lines])) <= 1200
    assert baseline.token_count + count_tokens("".join(neighbor_lines)) > 8000

    with_neighbor = build_context_pack(
        uuid4(),
        "a" * 40,
        [*core_candidates, core9, adjacent_neighbor],
        snapshot_root=tmp_path,
        token_budget=8000,
        max_chunks=12,
    )
    assert len(with_neighbor.items) == 9
    assert with_neighbor.token_count <= 8000
    assert len(with_neighbor.items) <= with_neighbor.max_chunks
    assert [it.qualified_name for it in with_neighbor.items] == [
        it.qualified_name for it in baseline.items
    ]
    # Core #9 must retain its exact unmerged source_spans [[1, 30]] (no eviction, no span drift).
    kept_core9 = with_neighbor.items[-1]
    assert kept_core9.qualified_name == "target.core9"
    assert kept_core9.source_spans == [[1, 30]]
    assert "neighbor_31" not in kept_core9.rendered_text


def test_rebound_module_exports_are_not_resolved_from_other_files():
    impl = _make_parsed_file(
        "pkg/impl.py",
        "def legacy(): pass\ndef replacement(): pass\nlegacy = replacement\ndef original(): pass\n",
    )
    package = _make_parsed_file(
        "pkg/__init__.py",
        "from .impl import legacy\nfrom .impl import original as rebound\n"
        "from .impl import original\nrebound = None\n",
    )
    caller = _make_parsed_file(
        "main.py",
        """
from pkg.impl import legacy as direct
from pkg import legacy as reexported, rebound, original
import pkg
import pkg.impl as impl

class Unrelated:
    def legacy(self): pass
    def rebound(self): pass

def run():
    direct()
    reexported()
    rebound()
    impl.legacy()
    pkg.legacy()
    pkg.rebound()
    original()
    pkg.original()
""",
    )
    imports, edges = extract_repository_relations([caller, package, impl])
    calls = {edge.target_name: edge for edge in edges if edge.relation_type == "CALLS"}
    dynamic = {"direct", "reexported", "rebound", "impl.legacy", "pkg.legacy", "pkg.rebound"}
    assert set(calls) == dynamic | {"original", "pkg.original"}
    for name in dynamic:
        edge = calls[name]
        assert edge.target_symbol_id is None
        assert (edge.resolution_status, edge.resolution_method) == (
            "UNRESOLVED",
            "SHADOWED_OR_DYNAMIC",
        )
    for name in {"original", "pkg.original"}:
        assert calls[name].target_symbol_id == next(
            s.id for s in impl.symbols if s.name == "original"
        )
        assert calls[name].resolution_method == "INIT_REEXPORT"
    caller_imports = [item for item in imports if item.source_file_id == caller.file_id]
    assert {item.target_file_id for item in caller_imports} == {impl.file_id, package.file_id}


def test_self_and_cls_require_an_unrebound_method_receiver():
    file = _make_parsed_file(
        "main.py",
        """
class Other:
    def work(self): pass

class App:
    def work(self): pass

    def regular(self: "App"):
        self.work()

    def closure(self):
        def inner():
            self.work()

    def rebound(self):
        self = Other()
        self.work()

    def imported(self):
        from elsewhere import other as self
        self.work()

    def nested_rebound(self):
        def inner(self):
            self.work()

    @classmethod
    def class_receiver(cls):
        cls.work()

    @classmethod
    def rebound_cls(cls):
        cls = Other
        cls.work()

    @staticmethod
    def static(self):
        self.work()
""",
    )
    _, edges = extract_repository_relations([file])
    symbols = {sym.id: sym.qualified_name for sym in file.symbols}
    calls = {
        symbols[edge.source_symbol_id]: edge
        for edge in edges
        if edge.relation_type == "CALLS" and edge.target_name in {"self.work", "cls.work"}
    }
    resolved = {"regular", "closure.inner", "class_receiver"}
    dynamic = {"rebound", "imported", "nested_rebound.inner", "rebound_cls", "static"}
    assert set(calls) == {f"main.App.{name}" for name in resolved | dynamic}
    for name in resolved:
        edge = calls[f"main.App.{name}"]
        assert edge.target_symbol_id is not None
        assert symbols[edge.target_symbol_id] == "main.App.work"
        assert edge.resolution_method == "SELF_METHOD"
    for name in dynamic:
        edge = calls[f"main.App.{name}"]
        assert edge.target_symbol_id is None
        assert (edge.resolution_status, edge.resolution_method) == (
            "UNRESOLVED",
            "SHADOWED_OR_DYNAMIC",
        )


def test_context_preserves_distinct_fixed_windows_by_utf8_byte_range(tmp_path: Path):
    path = "fixed.py"
    source = ("first = '" + "中文 · " * 30 + "'\r\nsecond = '" + "世界 " * 30 + "'\n").encode()
    (tmp_path / path).write_bytes(source)
    windows = fixed_chunks(source, maximum=15, overlap=0)
    first_line = [chunk for chunk in windows if chunk.source_spans == [[1, 1]]]
    assert len(first_line) >= 2
    across_lines = next(chunk for chunk in windows if chunk.source_spans == [[1, 2]])
    chunks = [*first_line[:2], across_lines, windows[-1]]

    candidates = [
        RawEvidenceCandidate(
            path=path,
            chunk_type=chunk.chunk_type,
            source_spans=chunk.source_spans,
            content=chunk.content,
            metadata=chunk.metadata,
        )
        for chunk in chunks
    ]
    pack = build_context_pack(
        uuid4(), "a" * 40, [candidates[0], *candidates], snapshot_root=tmp_path, max_chunks=12
    )
    assert len(pack.items) == len(chunks)
    for item, chunk in zip(pack.items, chunks, strict=True):
        left, right = chunk.metadata["start_byte"], chunk.metadata["end_byte"]
        assert item.byte_range == [left, right]
        assert item.source_spans == chunk.source_spans
        assert item.content == source[left:right].decode()
        assert f"File bytes [{left}, {right})" in item.rendered_text
        assert f"L{chunk.source_spans[0][0]}: " in item.rendered_text
    assert pack.token_count <= pack.token_budget


def test_module_imports_and_definitions_follow_binding_order():
    package = _make_parsed_file(
        "pkg/__init__.py",
        """
def publish(): pass
from .impl import publish

from .impl import restored
def restored(): pass

def conditional(): pass
if enabled:
    from .impl import conditional

from .impl import hidden
import elsewhere as hidden

def internal():
    publish()
    restored()
""",
    )
    impl = _make_parsed_file(
        "pkg/impl.py",
        "def publish(): pass\ndef restored(): pass\ndef conditional(): pass\ndef hidden(): pass\n",
    )
    client = _make_parsed_file(
        "client.py",
        """
import pkg
from pkg import publish, restored, conditional, hidden

def run():
    publish()
    pkg.publish()
    restored()
    pkg.restored()
    conditional()
    pkg.conditional()
    hidden()
    pkg.hidden()
""",
    )
    _, edges = extract_repository_relations([package, client, impl])
    names = {sym.id: sym.qualified_name for f in (package, impl, client) for sym in f.symbols}
    calls = {
        (names[edge.source_symbol_id], edge.target_name): edge
        for edge in edges
        if edge.relation_type == "CALLS"
    }
    expected = {
        ("client.run", "publish"): ("pkg.impl.publish", "INIT_REEXPORT"),
        ("client.run", "pkg.publish"): ("pkg.impl.publish", "INIT_REEXPORT"),
        ("client.run", "restored"): ("pkg.restored", "EXPLICIT_IMPORT"),
        ("client.run", "pkg.restored"): ("pkg.restored", "EXPLICIT_IMPORT"),
        ("pkg.internal", "publish"): ("pkg.impl.publish", "EXPLICIT_IMPORT"),
        ("pkg.internal", "restored"): ("pkg.restored", "LOCAL_LEXICAL"),
    }
    for key, (target, method) in expected.items():
        edge = calls[key]
        assert edge.target_symbol_id is not None
        assert names[edge.target_symbol_id] == target
        assert edge.resolution_status == "RESOLVED" and edge.resolution_method == method
    for name in ("conditional", "pkg.conditional", "hidden", "pkg.hidden"):
        edge = calls["client.run", name]
        assert edge.target_symbol_id is None and edge.resolution_status == "UNRESOLVED"


def test_match_captures_and_nonlocal_writes_invalidate_the_right_receiver():
    demo = _make_parsed_file(
        "demo.py",
        """
class Other:
    def work(self): pass
class App:
    def work(self): pass

    def replaced(self):
        def set_receiver():
            nonlocal self
            self = Other()
        set_receiver()
        self.work()

    def import_replacement(self):
        def set_receiver():
            nonlocal self
            from elsewhere import replacement as self
        set_receiver()
        self.work()

    def capture(self, value):
        match value:
            case Other(x=[*self]):
                self.work()

    def mapping_capture(self, value):
        match value:
            case {Keys.SELF: tag, **self}:
                self.work()

    def read_nonlocal(self):
        def reader():
            nonlocal self
            self.work()
        reader()
        self.work()

    def distinct_local(self):
        def helper(self):
            def set_receiver():
                nonlocal self
                self = Other()
            set_receiver()
            self.work()
        self.work()

    def value_pattern(self, value):
        match value:
            case Keys.self:
                pass
            case Other(self=other):
                pass
        self.work()
""",
    )
    _, edges = extract_repository_relations([demo])
    names = {sym.id: sym.qualified_name for sym in demo.symbols}
    dynamic = {
        "replaced",
        "import_replacement",
        "capture",
        "mapping_capture",
        "distinct_local.helper",
    }
    static = {"read_nonlocal", "read_nonlocal.reader", "distinct_local", "value_pattern"}
    calls = {
        names[edge.source_symbol_id].removeprefix("demo.App."): edge
        for edge in edges
        if edge.relation_type == "CALLS" and edge.target_name == "self.work"
    }
    assert set(calls) == dynamic | static
    for name in dynamic:
        assert calls[name].target_symbol_id is None
        assert calls[name].resolution_status == "UNRESOLVED"
    for name in static:
        target = calls[name].target_symbol_id
        assert target is not None and names[target] == "demo.App.work"
        assert calls[name].resolution_method == "SELF_METHOD"


def test_super_requires_builtin_receiver_and_uses_explicit_c3_anchor():
    demo = _make_parsed_file(
        "demo.py",
        """
class Left:
    def work(self): pass
class Right:
    def work(self): pass
class Other:
    def work(self): pass
class App(Left, Right):
    def explicit(self):
        super(Left, self).work()

    def implicit(self):
        super().work()

    def shadowed(self, super):
        super().work()

    def unknown(self, receiver):
        super(Left, receiver).work()

    def unrelated(self):
        super(Other, self).work()

    @staticmethod
    def no_receiver(self):
        super().work()
""",
    )
    _, edges = extract_repository_relations([demo])
    names = {sym.id: sym.qualified_name for sym in demo.symbols}
    calls = {
        names[edge.source_symbol_id].removeprefix("demo.App."): edge
        for edge in edges
        if edge.relation_type == "CALLS" and edge.target_name.startswith("super(")
    }
    for name, method_owner in {"explicit": "Right", "implicit": "Left"}.items():
        edge = calls[name]
        assert edge.target_symbol_id is not None
        assert names[edge.target_symbol_id] == f"demo.{method_owner}.work"
        assert edge.resolution_method == "INHERITED_CANDIDATE"
    for name in ("shadowed", "unknown", "unrelated", "no_receiver"):
        assert (
            calls[name].target_symbol_id is None and calls[name].resolution_status == "UNRESOLVED"
        )


def test_auditor_checks_rebound_receivers_and_builtin_super():
    from runpy import run_path

    audit = run_path(
        str(Path(__file__).resolve().parents[3] / "infra" / "verify_phase3_runtime.py")
    )
    source = """class Left:
    def work(self): pass
class Right:
    def work(self): pass
class App(Left, Right):
    def work(self): pass
    def rebound(self):
        def set_receiver():
            nonlocal self
            self = Right()
        set_receiver()
        self.work()
    def capture(self, value):
        match value:
            case self:
                self.work()
    def closure(self):
        def reader():
            self.work()
        reader()
    def shadowed(self, super):
        super().work()
    def explicit(self):
        super(Left, self).work()
    def implicit(self):
        super().work()
    def same_line(self):
        return Left().work(), self.work()
"""
    blobs = audit["LockedRepoBlobs"](Path("."), "0" * 40, in_memory={"demo.py": source})
    demo = _make_parsed_file("demo.py", source)
    by_name = {sym.qualified_name.removeprefix("demo."): sym for sym in demo.symbols}
    _, edges = extract_repository_relations([demo])
    by_source = {
        edge.source_symbol_id: edge
        for edge in edges
        if edge.relation_type == "CALLS"
        and (edge.target_name.startswith("super(") or edge.target_name == "self.work")
    }

    def detail(name: str) -> dict:
        sym = by_name[name]
        return {
            "path": "demo.py",
            "kind": sym.kind,
            "name": sym.name,
            "qualified_name": sym.qualified_name,
            "start_line": sym.start_line,
            "end_line": sym.end_line,
        }

    cases = [
        ("App.rebound", "App.work", "SELF_METHOD", "UNVERIFIED"),
        ("App.capture", "App.work", "SELF_METHOD", "UNVERIFIED"),
        ("App.closure.reader", "App.work", "SELF_METHOD", "CORRECT"),
        ("App.same_line", "App.work", "SELF_METHOD", "CORRECT"),
        ("App.shadowed", "Left.work", "INHERITED_CANDIDATE", "UNVERIFIED"),
        ("App.explicit", "Left.work", "INHERITED_CANDIDATE", "INCORRECT"),
        ("App.explicit", "Right.work", "INHERITED_CANDIDATE", "CORRECT"),
        ("App.implicit", "Left.work", "INHERITED_CANDIDATE", "CORRECT"),
    ]
    for src, dst, method, verdict in cases:
        call = by_source[by_name[src].id]
        result = audit["verify_edge_against_source"](
            blobs,
            {
                "relation_type": "CALLS",
                "target_name": call.target_name,
                "resolution_status": "RESOLVED" if method == "SELF_METHOD" else "CANDIDATE",
                "resolution_method": method,
                "heuristic_weight": 0.85 if method == "SELF_METHOD" else 0.75,
                "evidence_file_path": "demo.py",
                "start_line": call.start_line,
            },
            detail(src),
            detail(dst),
        )
        assert result["verdict"] == verdict, (src, dst, result)
