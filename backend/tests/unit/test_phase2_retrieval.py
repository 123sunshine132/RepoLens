import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastembed.common.utils import remove_non_alphanumeric
from fastembed.sparse.bm25 import Bm25
from pydantic import BaseModel, ValidationError
from qdrant_client import AsyncQdrantClient, models
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.exceptions import AppError
from app.indexing.chunker import fixed_chunks
from app.providers import remote
from app.providers.remote import (
    ChatModelProvider,
    EmbeddingProvider,
    RerankerProvider,
    request_model,
)
from app.providers.sparse import LEGACY_TOKENIZER, TOKENIZER, corpus_config, encoder_for, preprocess
from app.retrieval.hybrid import retrieve


def test_sparse_uses_preprocessed_corpus_length_and_query_weights():
    config = corpus_config(["fetchData", "fetch_data fetch_data", "x" * 41])
    assert preprocess("fetchData") == "fetchData fetch Data"
    assert config["avg_len"] == 3.0
    encoder = encoder_for(config)
    doc = encoder.encode_documents(["fetchData fetchData"])[0]
    query = encoder.encode_query("fetchData fetchData")
    assert set(query.indices) == set(doc.indices)
    assert all(weight == 1.0 for weight in query.values)
    assert doc.values != query.values
    assert encoder.encode_query("???").indices == []


def test_fixed_windows_keep_utf8_and_source_spans():
    source = "alpha\n😺😃\nbeta\ngamma\n".encode()
    pieces = fixed_chunks(source, 5, 3)
    assert pieces and all(piece.symbol_index is None for piece in pieces)
    for piece in pieces:
        left, right = (piece.metadata[key] for key in ("start_byte", "end_byte"))
        assert piece.content == source[left:right].decode()
        assert piece.source_spans == [
            [source[:left].count(b"\n") + 1, source[: right - 1].count(b"\n") + 1]
        ]
    assert {
        line for piece in pieces for a, b in piece.source_spans for line in range(a, b + 1)
    } == {1, 2, 3, 4}


async def test_embedding_response_reorders_vectors_and_checks_dimension():
    settings = Settings(embedding_dim=2, embedding_base_url="https://model.test/v1")

    def handle(request):
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(
            200,
            json={"data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = EmbeddingProvider(settings, http)
        assert await provider.embed_documents(["first", "second"]) == [[1, 0], [0, 1]]
        settings.embedding_dim = 3
        with pytest.raises(AppError, match="invalid response"):
            await provider.embed_documents(["first", "second"])


@pytest.mark.parametrize(
    ("base", "suffix"), [("/api/v1", "rerank"), ("/api/v1/reranks", "reranks")]
)
async def test_reranker_url_and_invalid_candidate_index(base, suffix):
    settings = Settings(reranker_base_url=f"https://model.test{base}")

    def handle(request):
        assert request.url.path == f"/api/v1/{suffix}"
        return httpx.Response(200, json={"results": [{"index": 9, "relevance_score": 0.8}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(AppError, match="invalid response"):
            await RerankerProvider(settings, http).rerank("query", ["text"], 1)


class ChatResponse(BaseModel):
    answer: str


async def test_chat_provider_temperature_schema_tools_and_stream(monkeypatch):
    provider = ChatModelProvider(Settings(llm_model="chat", llm_base_url="https://model.test/v1"))
    model = provider.get_langchain_model()
    assert model.temperature == 0.0
    messages = [{"role": "user", "content": "Question"}]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    calls = []

    class ChatCall:
        def __init__(self, temperature):
            calls.append(("temperature", temperature))

        def with_structured_output(self, schema):
            calls.append(("schema", schema))
            return self

        def bind_tools(self, selected):
            calls.append(("tools", selected))
            return self

        async def ainvoke(self, inputs):
            assert inputs == messages
            return ChatResponse(answer="answer")

        async def astream(self, inputs):
            assert inputs == messages
            for text in ("", "part", " two"):
                yield SimpleNamespace(text=text)

    def copy_chat(self, *, update):
        return ChatCall(update["temperature"])

    monkeypatch.setattr(type(model), "model_copy", copy_chat)
    result = await provider.generate(messages)
    assert result == ChatResponse(answer="answer")
    result = await provider.generate(messages, response_schema=ChatResponse, temperature=0.3)
    assert result == ChatResponse(answer="answer")
    await provider.generate(messages, tools=tools)
    assert calls == [
        ("temperature", 0.0),
        ("temperature", 0.3),
        ("schema", ChatResponse),
        ("temperature", 0.0),
        ("tools", tools),
    ]
    with pytest.raises(ValueError, match="either"):
        await provider.generate(messages, response_schema=ChatResponse, tools=tools)
    assert [part async for part in provider.stream(messages, temperature=0.7)] == ["part", " two"]
    assert [part async for part in provider.stream(messages)] == ["part", " two"]
    assert calls[-2:] == [("temperature", 0.7), ("temperature", 0.0)]


async def test_unconfigured_providers_report_503():
    settings = Settings(llm_model="", llm_base_url="", embedding_base_url="", reranker_base_url="")
    async with httpx.AsyncClient() as http:
        for name, create in (
            ("CHAT", lambda: ChatModelProvider(settings)),
            ("EMBEDDING", lambda: EmbeddingProvider(settings, http)),
            ("RERANKER", lambda: RerankerProvider(settings, http)),
        ):
            with pytest.raises(AppError) as exc:
                create()
            assert exc.value.code == f"{name}_NOT_CONFIGURED"
            assert exc.value.status_code == 503


@pytest.mark.parametrize("status", [429, 500, 503, None])
@pytest.mark.parametrize("eventually_succeeds", [True, False])
async def test_remote_retries_with_jitter_and_sanitized_logs(
    monkeypatch, status, eventually_succeeds
):
    sleep = AsyncMock()
    jitter = iter([0.6, 1.4])
    monkeypatch.setattr(remote, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(remote, "uniform", lambda low, high: next(jitter))
    attempts = 0

    def handle(request):
        nonlocal attempts
        attempts += 1
        assert request.headers["Authorization"] == "Bearer user-secret"
        if attempts == 3 and eventually_succeeds:
            return httpx.Response(200, json={"ok": True})
        if status is None:
            raise httpx.ReadTimeout("upstream-user-secret", request=request)
        return httpx.Response(status, json={"error": "upstream-user-secret"})

    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            args = (
                http,
                "https://model.test",
                "user-secret",
                {"input": "private prompt"},
                "EMBEDDING",
            )
            if eventually_succeeds:
                assert await request_model(*args) == {"ok": True}
            else:
                with pytest.raises(AppError) as exc:
                    await request_model(*args)
                assert exc.value.code == "EMBEDDING_UPSTREAM_ERROR"
                assert exc.value.details == {"status": status}

    assert attempts == 3
    assert [call.args[0] for call in sleep.await_args_list] == [0.3, 1.4]
    assert [(log["event"], log["service"], log["status"], log["attempt"]) for log in logs] == [
        ("model_request_retry", "EMBEDDING", status, 1),
        ("model_request_retry", "EMBEDDING", status, 2),
        *([] if eventually_succeeds else [("model_request_failed", "EMBEDDING", status, 3)]),
    ]
    assert "user-secret" not in str(logs)
    assert "private prompt" not in str(logs)


@pytest.mark.parametrize("status", [400, 401])
async def test_remote_does_not_retry_client_errors(monkeypatch, status):
    sleep = AsyncMock()
    monkeypatch.setattr(remote, "asyncio", SimpleNamespace(sleep=sleep))
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status)

    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            with pytest.raises(AppError) as exc:
                await request_model(http, "https://model.test", "", {}, "RERANKER")
    assert exc.value.details == {"status": status}
    assert len(calls) == 1
    sleep.assert_not_awaited()
    assert [(log["event"], log["status"], log["attempt"]) for log in logs] == [
        ("model_request_failed", status, 1)
    ]


async def test_embedding_batches_preserve_input_order_and_reject_empty():
    settings = Settings(
        embedding_dim=1, embedding_batch_size=2, embedding_base_url="https://model.test"
    )
    batches = []

    def handle(request):
        texts = json.loads(request.content)["input"]
        batches.append(texts)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": [int(text)]}
                    for i, text in reversed(list(enumerate(texts)))
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = EmbeddingProvider(settings, http)
        assert await provider.embed_documents(["1", "2", "3", "4", "5"]) == [
            [1],
            [2],
            [3],
            [4],
            [5],
        ]
        with pytest.raises(ValueError, match="at least one"):
            await provider.embed_documents([])
    assert batches == [["1", "2"], ["3", "4"], ["5"]]


@pytest.mark.parametrize(
    "item",
    [
        '{"index":false,"embedding":[1]}',
        '{"index":0,"embedding":[true]}',
        '{"index":0,"embedding":[NaN]}',
    ],
)
async def test_embedding_rejects_invalid_index_or_values(item):
    settings = Settings(embedding_dim=1, embedding_base_url="https://model.test")

    def handle(request):
        return httpx.Response(200, content=f'{{"data":[{item}]}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(AppError) as exc:
            await EmbeddingProvider(settings, http).embed_documents(["text"])
    assert exc.value.code == "EMBEDDING_INVALID_RESPONSE"


async def test_reranker_clamps_top_n_sorts_and_skips_empty_documents():
    settings = Settings(reranker_base_url="https://model.test")
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.2},
                    {"index": 1, "relevance_score": 0.9},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider = RerankerProvider(settings, http)
        assert await provider.rerank("q", ["first", "second"], 10) == [(1, 0.9), (0, 0.2)]
        assert await provider.rerank("q", [], 2) == []
        with pytest.raises(ValueError, match="positive"):
            await provider.rerank("q", ["first"], 0)
    assert len(calls) == 1 and calls[0]["top_n"] == 2


@pytest.mark.parametrize(
    "results",
    [
        '[{"index":0,"relevance_score":0.1},{"index":0,"relevance_score":0.2}]',
        '[{"index":0,"relevance_score":Infinity},{"index":1,"relevance_score":0.2}]',
        '[{"index":0,"relevance_score":true},{"index":1,"relevance_score":0.2}]',
        '[{"index":false,"relevance_score":0.1},{"index":1,"relevance_score":0.2}]',
        '[{"index":0,"relevance_score":0.1}]',
    ],
)
async def test_reranker_rejects_invalid_candidates(results):
    settings = Settings(reranker_base_url="https://model.test")

    def handle(request):
        return httpx.Response(200, content=f'{{"results":{results}}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(AppError) as exc:
            await RerankerProvider(settings, http).rerank("q", ["first", "second"], 2)
    assert exc.value.code == "RERANKER_INVALID_RESPONSE"


def test_sparse_private_cjk_and_fastembed_document_length():
    text = "_client __init__ __call__ Typer的get_command _ " + "x" * 41
    assert preprocess(text).split() == [
        "_client",
        "client",
        "__init__",
        "init",
        "__call__",
        "call",
        "Typer",
        "的",
        "get_command",
        "get",
        "command",
        "_",
        "x" * 41,
    ]
    assert preprocess("_client __init__", LEGACY_TOKENIZER) == "_client __init__"
    config = corpus_config([text, "_"])
    assert config["tokenizer_version"] == TOKENIZER
    encoder = encoder_for(config)
    fastembed = encoder.model.model
    assert isinstance(fastembed, Bm25)
    tokens = fastembed.tokenizer.tokenize(remove_non_alphanumeric(preprocess(text)))
    doc_len = len(fastembed._stem(tokens))
    assert doc_len == 11
    assert config["avg_len"] == doc_len / 2
    legacy = encoder_for({**config, "tokenizer_version": LEGACY_TOKENIZER})
    assert legacy.encode_query("_client").indices != encoder.encode_query("_client").indices


@pytest.mark.parametrize("setting", ["dense_top_k", "bm25_top_k", "fusion_top_k", "reranker_top_n"])
def test_retrieval_top_k_loaded_from_dotenv_and_must_be_positive(tmp_path, monkeypatch, setting):
    monkeypatch.delenv(setting.upper(), raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"{setting.upper()}=7\n")
    assert getattr(Settings.model_validate({}), setting) > 0
    monkeypatch.chdir(tmp_path)
    assert getattr(Settings(), setting) == 7
    dotenv.write_text(f"{setting.upper()}=0\n")
    with pytest.raises(ValidationError, match=setting):
        Settings()


async def test_retrieve_hybrid_uses_independent_limits_and_optional_debug():
    chunk_id = uuid4()
    response = SimpleNamespace(points=[models.ScoredPoint(id=str(chunk_id), version=0, score=0.9)])
    qdrant = SimpleNamespace(
        query_points=AsyncMock(return_value=response),
        query_batch_points=AsyncMock(return_value=[response, response, response]),
    )
    settings = Settings(dense_top_k=11, bm25_top_k=7, fusion_top_k=5)
    args = (
        cast(AsyncQdrantClient, qdrant),
        "build",
        [1.0],
        models.SparseVector(indices=[1], values=[1.0]),
        settings,
    )
    dense, lexical, fused = await retrieve(*args)
    assert dense == lexical == fused and fused[0].chunk_id == chunk_id
    requests = qdrant.query_batch_points.await_args.args[1]
    assert [request.limit for request in requests] == [11, 7, 5]
    assert [route.limit for route in requests[2].prefetch] == [11, 7]

    assert await retrieve(*args, include_debug=False) == ([], [], fused)
    qdrant.query_batch_points.assert_awaited_once()
    qdrant.query_points.assert_awaited_once()
    assert qdrant.query_points.await_args.kwargs["limit"] == 5
    assert [route.limit for route in qdrant.query_points.await_args.kwargs["prefetch"]] == [11, 7]
