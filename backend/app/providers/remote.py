"""OpenAI-compatible model clients and the compatible rerank protocol."""

import asyncio
from collections.abc import AsyncIterator
from math import isfinite
from random import uniform
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, SecretStr

from app.core.config import Settings
from app.core.exceptions import AppError

logger = structlog.get_logger(__name__)
MAX_ATTEMPTS = 3


class ChatModelProvider:
    def __init__(self, settings: Settings) -> None:
        if not settings.llm_model or not settings.llm_base_url:
            raise AppError("CHAT_NOT_CONFIGURED", "Configure a chat model and API base URL.", 503)
        self.model = ChatOpenAI(
            model=settings.llm_model,
            base_url=settings.llm_base_url,
            api_key=SecretStr(settings.llm_api_key or "unused"),
            timeout=settings.llm_timeout,
            max_retries=2,
            temperature=0.0,
        )

    def get_langchain_model(self) -> ChatOpenAI:
        return self.model

    async def generate(
        self,
        messages: list[dict[str, Any]],
        response_schema: type[BaseModel] | None = None,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
    ) -> Any:
        model = self.model.model_copy(update={"temperature": temperature})
        if response_schema is not None:
            if tools:
                raise ValueError("Choose either a response schema or explicit tools.")
            return await model.with_structured_output(response_schema).ainvoke(messages)
        return await (model.bind_tools(tools) if tools else model).ainvoke(messages)

    async def stream(
        self, messages: list[dict[str, Any]], temperature: float = 0.0
    ) -> AsyncIterator[str]:
        model = self.model.model_copy(update={"temperature": temperature})
        async for chunk in model.astream(messages):
            if chunk.text:
                yield chunk.text


def endpoint(base: str, paths: tuple[str, ...]) -> str:
    url = base.rstrip("/")
    return url if urlsplit(url).path.endswith(paths) else url + paths[0]


async def request_model(
    client: httpx.AsyncClient, url: str, api_key: str, payload: dict[str, Any], name: str
) -> Any:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    status: int | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = await client.post(url, headers=headers, json=payload)
        except httpx.RequestError:
            status = None
        else:
            status = response.status_code
            if response.is_success:
                try:
                    return response.json()
                except ValueError:
                    logger.warning(
                        "model_invalid_response", service=name, status=status, attempt=attempt
                    )
                    raise invalid_response(name) from None
        retryable = status is None or status == 429 or 500 <= status < 600
        retry = retryable and attempt < MAX_ATTEMPTS
        logger.warning(
            "model_request_retry" if retry else "model_request_failed",
            service=name,
            status=status,
            attempt=attempt,
        )
        if not retry:
            break
        await asyncio.sleep(0.5 * 2 ** (attempt - 1) * uniform(0.5, 1.5))
    raise AppError(f"{name}_UPSTREAM_ERROR", "Model request failed.", 502, {"status": status})


def invalid_response(name: str) -> AppError:
    return AppError(f"{name}_INVALID_RESPONSE", "Model returned an invalid response.", 502)


def finite_number(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


class EmbeddingProvider:
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        if not settings.embedding_base_url:
            raise AppError("EMBEDDING_NOT_CONFIGURED", "Configure the embedding API URL.", 503)
        self.url = endpoint(settings.embedding_base_url, ("/embeddings",))
        self.settings = settings
        self.client = client

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            raise ValueError("Provide at least one text to embed.")
        batch_size = self.settings.embedding_batch_size
        vectors = []
        for offset in range(0, len(texts), batch_size):
            vectors.extend(await self._embed_batch(texts[offset : offset + batch_size]))
        return vectors

    async def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        body = await request_model(
            self.client,
            self.url,
            self.settings.embedding_api_key,
            {"model": self.settings.embedding_model, "input": texts},
            "EMBEDDING",
        )
        try:
            data = body["data"]
            if len(data) != len(texts) or any(type(item["index"]) is not int for item in data):
                raise ValueError
            indexed = {item["index"]: item["embedding"] for item in data}
            if indexed.keys() != set(range(len(texts))):
                raise ValueError
            vectors = [indexed[index] for index in range(len(texts))]
            if any(
                not isinstance(vector, list)
                or len(vector) != self.settings.embedding_dim
                or not all(finite_number(value) for value in vector)
                for vector in vectors
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise invalid_response("EMBEDDING") from None
        return vectors

    async def embed_query(self, query: str) -> list[float]:
        return (await self.embed_documents([query]))[0]


class RerankerProvider:
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        if not settings.reranker_base_url:
            raise AppError("RERANKER_NOT_CONFIGURED", "Configure the reranker API URL.", 503)
        self.url = endpoint(settings.reranker_base_url, ("/rerank", "/reranks"))
        self.settings = settings
        self.client = client

    async def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        if top_n <= 0:
            raise ValueError("Reranker top_n must be positive.")
        if not documents:
            return []
        expected = min(top_n, len(documents))
        body = await request_model(
            self.client,
            self.url,
            self.settings.reranker_api_key,
            {
                "model": self.settings.reranker_model,
                "query": query,
                "documents": documents,
                "top_n": expected,
            },
            "RERANKER",
        )
        try:
            results = [(item["index"], item["relevance_score"]) for item in body["results"]]
            if (
                len(results) != expected
                or len({i for i, _ in results}) != len(results)
                or any(
                    type(i) is not int or not 0 <= i < len(documents) or not finite_number(score)
                    for i, score in results
                )
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise invalid_response("RERANKER") from None
        return sorted(results, key=lambda result: result[1], reverse=True)
