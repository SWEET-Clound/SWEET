"""Validate vectors at the boundary of an OpenAI-compatible embedding gateway."""

from __future__ import annotations

import asyncio
import math

import httpx
from pydantic import BaseModel, Field

from memory_system.settings import Settings
from memory_system.tracing import model_http_trace

MIN_RECALL_COSINE = 0.5
_MAX_EMBEDDING_BYTES = 4 * 1024 * 1024


def build_embedding_client(settings: Settings) -> EmbeddingClient | None:
    if not settings.embedding_model or settings.embedding_dimensions is None:
        return None
    key = settings.model_api_key
    http = httpx.Client(
        base_url=(settings.model_base_url or "").rstrip("/") + "/",
        headers={"Authorization": f"Bearer {key.get_secret_value()}"} if key else None,
        timeout=settings.model_timeout_seconds,
    )
    return EmbeddingClient(http, settings.embedding_model, settings.embedding_dimensions)


def build_query_embedding_client(settings: Settings) -> QueryEmbeddingClient | None:
    return _build_async_embedding_client(
        settings, settings.query_embedding_timeout_seconds or settings.model_timeout_seconds,
    )


def build_backfill_embedding_client(settings: Settings) -> QueryEmbeddingClient | None:
    return _build_async_embedding_client(settings, settings.model_timeout_seconds)


def _build_async_embedding_client(settings: Settings, timeout: float) -> QueryEmbeddingClient | None:
    if not settings.embedding_model or not settings.model_base_url or settings.embedding_dimensions is None:
        return None
    key = settings.model_api_key
    return QueryEmbeddingClient(
        httpx.AsyncClient(
            base_url=settings.model_base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {key.get_secret_value()}"} if key else None,
            timeout=timeout,
        ),
        settings.embedding_model,
        settings.embedding_dimensions,
    )


class _EmbeddingRow(BaseModel):
    index: int = Field(strict=True, ge=0)
    embedding: list[float]


class _EmbeddingResponse(BaseModel):
    data: list[_EmbeddingRow]


def _normalized_vectors(body: bytearray, count: int, dimensions: int) -> list[list[float]]:
    rows = sorted(_EmbeddingResponse.model_validate_json(body).data, key=lambda row: row.index)
    if [row.index for row in rows] != list(range(count)):
        raise ValueError("embedding response indexes do not match the inputs")
    vectors = [row.embedding for row in rows]
    if any(
        len(vector) != dimensions or not all(math.isfinite(value) for value in vector) or not any(vector)
        for vector in vectors
    ):
        raise ValueError("embedding response contains an invalid vector")
    normalized = []
    for vector in vectors:
        scale = max(abs(value) for value in vector)
        scaled = [value / scale for value in vector]
        norm = math.hypot(*scaled)
        normalized.append([value / norm for value in scaled])
    return normalized


class EmbeddingClient:
    def __init__(self, http: httpx.Client, model: str, dimensions: int) -> None:
        if dimensions < 1:
            raise ValueError("embedding dimensions must be positive")
        self.http = http
        self.model = model
        self.dimensions = dimensions

    def embed(self, inputs: list[str]) -> list[list[float]]:
        if not inputs:
            return []
        with model_http_trace("memory.model.embedding") as headers, self.http.stream(
            "POST", "embeddings", json={"model": self.model, "input": inputs},
            headers=headers,
        ) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if len(body) + len(chunk) > _MAX_EMBEDDING_BYTES:
                    raise ValueError("embedding response exceeded the byte limit")
                body.extend(chunk)
        return _normalized_vectors(body, len(inputs), self.dimensions)


class QueryEmbeddingClient:
    def __init__(self, http: httpx.AsyncClient, model: str, dimensions: int) -> None:
        self.http = http
        self.model = model
        self.dimensions = dimensions

    async def embed(self, query: str) -> list[float]:
        vector, = await self.embed_batch([query])
        return vector

    async def embed_batch(self, inputs: list[str]) -> list[list[float]]:
        if not inputs:
            return []
        try:
            with model_http_trace("memory.model.embedding") as headers:
                async with (
                    asyncio.timeout(self.http.timeout.read),
                    self.http.stream(
                        "POST", "embeddings", json={"model": self.model, "input": inputs}, headers=headers,
                    ) as response,
                ):
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(body) + len(chunk) > _MAX_EMBEDDING_BYTES:
                            raise ValueError("embedding response exceeded the byte limit")
                        body.extend(chunk)
        except TimeoutError as exc:
            raise httpx.ReadTimeout("embedding request exceeded its time limit") from exc
        return _normalized_vectors(body, len(inputs), self.dimensions)
