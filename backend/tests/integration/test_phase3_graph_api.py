"""Integration tests for Phase 3 code graph persistence, pagination, RepoMap, and G3."""

from pathlib import Path
from uuid import uuid4

import httpx
import pytest_asyncio
from sqlalchemy import delete, select

from app.api.v1.repositories import ImportRequest, import_repository, versions
from app.code_graph.graph_search import expand_from_seeds
from app.core.config import get_settings
from app.db.models import CodeChunk, FileImport, Repository, Symbol, SymbolEdge
from app.db.session import close_engine, get_session_factory
from app.indexing.chunker import count_tokens
from app.indexing.pipeline import run
from app.main import create_app
from app.providers.remote import EmbeddingProvider, RerankerProvider
from app.retrieval.hybrid import RankedHit
from worker.maintenance import delete_collection


@pytest_asyncio.fixture
async def graph_repo(tmp_path: Path, monkeypatch):
    async def remote(*args):
        return "b" * 40, "main", "main"

    async def no_dispatch(*args):
        return False

    monkeypatch.setattr("app.api.v1.repositories.resolve_ref", remote)
    monkeypatch.setattr("app.api.v1.repositories.dispatch", no_dispatch)
    monkeypatch.setattr(get_settings(), "repo_storage_dir", tmp_path)

    repo_name = f"graph-test-{uuid4().hex}"
    req = ImportRequest(git_url=f"https://github.com/phase3-test/{repo_name}", parse_only=False)
    imported = await import_repository(req)
    snapshot = tmp_path / str(imported["repository_id"]) / imported["commit_sha"]
    (snapshot / "src" / "shop").mkdir(parents=True)
    (snapshot / "tests").mkdir(parents=True)

    (snapshot / "src" / "shop" / "inventory.py").write_text(
        "class BaseInventory:\n"
        "    def audit(self):\n"
        "        return 'ok'\n\n"
        "@decorate\n"
        "class InventoryService(\n"
        "    BaseInventory,\n"
        "):\n"
        "    def check_stock(self, sku: str) -> bool:\n"
        "        self.audit()\n"
        "        return bool(sku)\n",
        encoding="utf-8",
    )
    (snapshot / "src" / "shop" / "__init__.py").write_text(
        "from .inventory import InventoryService\n__all__ = ['InventoryService']\n",
        encoding="utf-8",
    )
    # Create 25 callers to exercise RELATION_PAGE_LIMIT=20 pagination.
    caller_defs = "\n".join(
        f"def caller_{i:02d}(svc):\n    return InventoryService().check_stock('sku')\n"
        for i in range(25)
    )
    (snapshot / "src" / "shop" / "orders.py").write_text(
        "from shop import InventoryService\n\n"
        "def create_order():\n"
        "    svc = InventoryService()\n"
        "    return svc.check_stock('item')\n\n"
        "def shadowed_order(InventoryService):\n"
        "    return InventoryService()\n\n" + caller_defs + "\n",
        encoding="utf-8",
    )
    (snapshot / "tests" / "test_orders.py").write_text(
        "from shop import InventoryService\n"
        "from shop.orders import create_order\n\n"
        "def test_create_order():\n"
        "    InventoryService()\n"
        "    return create_order()\n\n"
        "def test_order_roundtrip():\n"
        "    test_create_order()\n",
        encoding="utf-8",
    )

    async def checked_out(*args, **kwargs):
        return snapshot

    async def embed(self, texts):
        return [[1.0, 0.0] if "create_order" in t else [0.5, 0.5] for t in texts]

    async def rerank(self, query, documents, top_n):
        return [(i, 1.0 - i * 0.01) for i in range(min(top_n, len(documents)))]

    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_dim", 2)
    monkeypatch.setattr(settings, "embedding_base_url", "https://embedding.test/v1")
    monkeypatch.setattr(settings, "reranker_enabled", True)
    monkeypatch.setattr(settings, "reranker_base_url", "https://reranker.test/v1/reranks")
    monkeypatch.setattr(settings, "qdrant_collection_prefix", "repolens_phase3_test_")
    monkeypatch.setattr("app.indexing.pipeline.checkout", checked_out)
    monkeypatch.setattr(EmbeddingProvider, "embed_documents", embed)
    monkeypatch.setattr(RerankerProvider, "rerank", rerank)

    await run(imported["job_id"], "phase3-worker")
    try:
        yield imported
    finally:
        for version in await versions(imported["repository_id"]):
            for build in version["builds"]:
                await delete_collection(build["qdrant_collection"])
        async with get_session_factory()() as db, db.begin():
            await db.execute(delete(Repository).where(Repository.id == imported["repository_id"]))
        await close_engine()


async def test_phase3_graph_persistence_pagination_repomap_and_g3_search(graph_repo):
    rid, bid = graph_repo["repository_id"], graph_repo["build_id"]

    async with get_session_factory()() as db:
        imports = list(await db.scalars(select(FileImport).where(FileImport.build_id == bid)))
        edges = list(await db.scalars(select(SymbolEdge).where(SymbolEdge.build_id == bid)))
        symbols = list(await db.scalars(select(Symbol).where(Symbol.build_id == bid)))

    assert imports and edges
    by_qname = {s.qualified_name: s for s in symbols}
    inv_cls = by_qname["shop.inventory.InventoryService"]
    create_order = by_qname["shop.orders.create_order"]
    shadowed = by_qname["shop.orders.shadowed_order"]

    # Confirm shadowed_order did NOT bind to InventoryService.
    shadowed_edges = [e for e in edges if e.source_symbol_id == shadowed.id]
    assert shadowed_edges and all(
        e.target_symbol_id is None and e.resolution_method == "SHADOWED_OR_DYNAMIC"
        for e in shadowed_edges
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test/api/v1/"
    ) as client:
        # 1) PageRank RepoMap under hard token budget (default, over-limit clamp, tightened)
        rm = await client.get(f"repositories/{rid}/repo-map", params={"build_id": str(bid)})
        assert rm.status_code == 200, rm.text
        rm_data = rm.json()
        assert rm_data["kind"] == "pagerank"
        assert rm_data["token_budget"] == 1500
        assert rm_data["token_count"] <= rm_data["token_budget"]
        assert count_tokens(rm_data["rendered_map"]) == rm_data["token_count"]
        assert rm_data["rendered_map"] and rm_data["symbols"]
        assert all("pagerank_score" in s for s in rm_data["symbols"])

        rm_over = await client.get(
            f"repositories/{rid}/repo-map",
            params={"build_id": str(bid), "token_budget": 10000},
        )
        assert rm_over.status_code == 200, rm_over.text
        rm_over_data = rm_over.json()
        assert rm_over_data["token_budget"] == 1500
        assert rm_over_data["token_count"] <= 1500
        assert count_tokens(rm_over_data["rendered_map"]) == rm_over_data["token_count"]

        rm_tight = await client.get(
            f"repositories/{rid}/repo-map",
            params={"build_id": str(bid), "token_budget": 250},
        )
        assert rm_tight.status_code == 200, rm_tight.text
        rm_tight_data = rm_tight.json()
        assert rm_tight_data["token_budget"] == 250
        assert rm_tight_data["token_count"] <= 250
        assert count_tokens(rm_tight_data["rendered_map"]) == rm_tight_data["token_count"]

        # Personalized PageRank focus
        rm_focus = await client.get(
            f"repositories/{rid}/repo-map",
            params={"build_id": str(bid), "focus_symbols": ["create_order"]},
        )
        assert rm_focus.status_code == 200

        # 2) Symbol search & detail
        sym_list = await client.get(
            f"repositories/{rid}/symbols",
            params={"build_id": str(bid), "q": "InventoryService"},
        )
        assert sym_list.status_code == 200
        assert sym_list.json()["items"][0]["qualified_name"] == "shop.inventory.InventoryService"

        detail = await client.get(
            f"repositories/{rid}/symbols/{inv_cls.id}", params={"build_id": str(bid)}
        )
        assert detail.status_code == 200
        assert detail.json()["callers_count"] >= 26
        assert detail.json()["tests_count"] >= 1

        # 3) Paginated callers respect RELATION_PAGE_LIMIT=20 and weight DESC ordering
        page1 = await client.get(
            f"repositories/{rid}/symbols/{inv_cls.id}/callers",
            params={"build_id": str(bid), "page": 1, "page_size": 50},
        )
        assert page1.status_code == 200
        p1 = page1.json()
        assert p1["page_size"] == 20 and len(p1["items"]) == 20 and p1["truncated"] is True
        weights = [item["heuristic_weight"] for item in p1["items"]]
        assert weights == sorted(weights, reverse=True)

        page2 = await client.get(
            f"repositories/{rid}/symbols/{inv_cls.id}/callers",
            params={"build_id": str(bid), "page": 2},
        )
        assert page2.status_code == 200
        p2 = page2.json()
        assert len(p2["items"]) == p1["total_count"] - 20 and p2["truncated"] is False

        # Callees & references
        callees = await client.get(
            f"repositories/{rid}/symbols/{create_order.id}/callees",
            params={"build_id": str(bid)},
        )
        assert callees.status_code == 200
        assert any(
            item["peer_qualified_name"] == "shop.inventory.InventoryService"
            and item["resolution_method"] == "INIT_REEXPORT"
            for item in callees.json()["items"]
        )

        refs = await client.get(
            f"repositories/{rid}/symbols/{inv_cls.id}/references",
            params={"build_id": str(bid)},
        )
        assert refs.status_code == 200 and refs.json()["total_count"] >= 25

        # 4) ContextPack chunk caps: default (12), over-limit clamp (20 -> 12), tightened (10)
        g2_default = await client.post(
            "search",
            json={
                "build_id": str(bid),
                "query": "caller",
                "mode": "hybrid",
                "top_k": 15,
                "build_context": True,
                "expand_graph": False,
                "intent": "CALL_FLOW",
            },
        )
        assert g2_default.status_code == 200, g2_default.text
        g2_def_pack = g2_default.json()["context_pack"]
        assert g2_def_pack is not None
        assert g2_def_pack["max_chunks"] == 12
        assert len(g2_def_pack["items"]) == 12

        g2_over = await client.post(
            "search",
            json={
                "build_id": str(bid),
                "query": "caller",
                "mode": "hybrid",
                "top_k": 15,
                "build_context": True,
                "expand_graph": False,
                "max_context_chunks": 20,
                "intent": "CALL_FLOW",
            },
        )
        assert g2_over.status_code == 200, g2_over.text
        g2_over_pack = g2_over.json()["context_pack"]
        assert g2_over_pack is not None
        assert g2_over_pack["max_chunks"] == 12
        assert len(g2_over_pack["items"]) == 12

        g2 = await client.post(
            "search",
            json={
                "build_id": str(bid),
                "query": "caller",
                "mode": "hybrid",
                "top_k": 15,
                "build_context": True,
                "expand_graph": False,
                "max_context_chunks": 10,
                "intent": "CALL_FLOW",
            },
        )
        assert g2.status_code == 200, g2.text
        g2_data = g2.json()
        assert g2_data["graph_expanded"] == []
        assert g2_data["baseline_context_pack"] is None
        assert g2_data["context_pack"] is not None
        assert g2_data["context_pack"]["max_chunks"] == 10
        assert len(g2_data["context_pack"]["items"]) == 10
        assert all(item["source"] != "graph_expansion" for item in g2_data["context_pack"]["items"])

        g3 = await client.post(
            "search",
            json={
                "build_id": str(bid),
                "query": "create_order",
                "mode": "hybrid",
                "expand_graph": True,
                "max_context_chunks": 10,
                "intent": "CALL_FLOW",
            },
        )
        assert g3.status_code == 200, g3.text
        g3_data = g3.json()
        assert g3_data["baseline_context_pack"] is not None
        assert g3_data["context_pack"] is not None
        base_pack = g3_data["baseline_context_pack"]
        pack = g3_data["context_pack"]
        assert base_pack["token_count"] <= base_pack["token_budget"]
        assert pack["token_count"] <= pack["token_budget"]
        assert len(base_pack["items"]) <= 10 and len(pack["items"]) <= 10
        assert pack["items"] and pack["items"][0]["evidence_id"] == "E1"
        assert all(item["source"] != "graph_expansion" for item in base_pack["items"])

    # Direct bounded expansion check
    expanded = await expand_from_seeds(bid, [create_order.id], intent="CALL_FLOW")
    assert expanded and len(expanded) <= 10
    assert any(item.qualified_name == "shop.inventory.InventoryService" for item in expanded)


async def test_search_graph_filters_and_decorated_method_context(graph_repo, monkeypatch):
    bid = graph_repo["build_id"]
    async with get_session_factory()() as db:
        rows = await db.execute(
            select(Symbol.qualified_name, CodeChunk.id, Symbol.id)
            .join(CodeChunk, CodeChunk.symbol_id == Symbol.id)
            .where(Symbol.build_id == bid, CodeChunk.chunk_type.in_(["function", "method"]))
        )
        seeds = {
            qualified_name: (chunk_id, symbol_id) for qualified_name, chunk_id, symbol_id in rows
        }

    async def embed_query(self, query):
        return [1.0, 0.0]

    async def retrieve(*args, **kwargs):
        return [RankedHit(chunk_id=seeds[seed_name][0], rank=1, score=1.0)], [], []

    monkeypatch.setattr(EmbeddingProvider, "embed_query", embed_query)
    monkeypatch.setattr("app.retrieval.hybrid.retrieve", retrieve)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test/api/v1/"
    ) as client:
        request = {
            "build_id": str(bid),
            "query": "order",
            "mode": "dense",
            "top_k": 1,
            "expand_graph": True,
            "intent": "TEST_DISCOVERY",
        }
        seed_name = "shop.orders.create_order"
        prod = await client.post("search", json={**request, "include_tests": False})
        assert prod.status_code == 200, prod.text
        prod_data = prod.json()
        assert prod_data["graph_expanded"]
        assert all(item["path"].startswith("src/") for item in prod_data["graph_expanded"])
        assert all(item["path"].startswith("src/") for item in prod_data["context_pack"]["items"])

        seed_name = "tests.test_orders.test_create_order"
        tests = await client.post(
            "search", json={**request, "only_tests": True, "include_tests": False}
        )
        assert tests.status_code == 200, tests.text
        tests_data = tests.json()
        assert [item["qualified_name"] for item in tests_data["graph_expanded"]] == [
            "tests.test_orders.test_order_roundtrip"
        ]
        assert all(
            item["path"].startswith("tests/") for item in tests_data["context_pack"]["items"]
        )

        seed_name = "shop.inventory.InventoryService.check_stock"
        decorated = await client.post(
            "search", json={**request, "expand_graph": False, "build_context": True}
        )
        assert decorated.status_code == 200, decorated.text
        [method] = decorated.json()["context_pack"]["items"]
        assert method["source_spans"] == [[6, 11]]
        assert "L6: class InventoryService(" in method["rendered_text"]
        assert "L8: ):" in method["rendered_text"]
        assert "L9:     def check_stock" in method["rendered_text"]

    # Filter before applying the neighbor cap, even if the top unfiltered peer is a test.
    expanded = await expand_from_seeds(
        bid,
        [seeds["shop.orders.create_order"][1]],
        intent="TEST_DISCOVERY",
        max_neighbors=1,
        include_tests=False,
    )
    assert len(expanded) == 1 and expanded[0].path.startswith("src/")
