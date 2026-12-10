from __future__ import annotations

import asyncio

import httpx
from pydantic import BaseModel, Field

from memory_system.settings import Settings
from memory_system.tracing import model_http_trace


def build_rerank_client(settings: Settings) -> RerankClient | None:
    if not settings.rerank_model or not settings.model_base_url:
        return None
    key = settings.model_api_key
    return RerankClient(
        httpx.AsyncClient(
            base_url=settings.model_base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {key.get_secret_value()}"} if key else None,
            timeout=settings.rerank_timeout_seconds or settings.model_timeout_seconds,
        ),
        settings.rerank_model,
    )


class _RankedDocument(BaseModel):
    index: int = Field(strict=True, ge=0)


class _RerankResponse(BaseModel):
    results: list[_RankedDocument] = Field(max_length=16)


class RerankClient:
    def __init__(self, http: httpx.AsyncClient, model: str) -> None:
        self.http = http
        self.model = model

    async def rank(self, query: str, documents: list[str]) -> list[int]:
        try:
            # HTTPX read timeouts apply between chunks, not to the whole response.
            with model_http_trace("memory.model.rerank") as headers:
                async with (
                    asyncio.timeout(self.http.timeout.read),
                    self.http.stream(
                        "POST", "rerank",
                        json={"model": self.model, "query": query, "documents": documents},
                        headers=headers,
                    ) as response,
                ):
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        if len(body) + len(chunk) > 64 * 1024:
                            raise ValueError("rerank response exceeded the byte limit")
                        body.extend(chunk)
        except TimeoutError as exc:
            raise httpx.ReadTimeout("rerank request exceeded its time limit") from exc
        result = _RerankResponse.model_validate_json(body)
        indexes = [document.index for document in result.results]
        if sorted(indexes) != list(range(len(documents))):
            raise ValueError("rerank response must contain each document index exactly once")
        return indexes
