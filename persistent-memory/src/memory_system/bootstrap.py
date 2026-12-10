import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from memory_system.api import JwtAuthenticator, create_app
from memory_system.embedding import build_query_embedding_client
from memory_system.llm import build_async_model_extractor
from memory_system.policy import MemoryPolicy
from memory_system.postgres import PostgresRepository
from memory_system.rerank import build_rerank_client
from memory_system.retrieval import build_token_counter
from memory_system.settings import Settings
from memory_system.system import MemorySystem
from memory_system.tracing import build_trace_provider


def create_application() -> FastAPI:
    settings = Settings()  # type: ignore[call-arg]
    count_context_tokens = build_token_counter(settings.context_token_encoding)
    repository = PostgresRepository.from_url(
        settings.database_url.get_secret_value(),
        event_write_limit_per_minute=settings.event_write_limit_per_minute,
        command_write_limit_per_minute=settings.command_write_limit_per_minute,
        event_cipher=settings.build_event_cipher(),
        queue_tracestate=settings.queue_tracestate,
        embedding_use_pgvector=settings.embedding_use_pgvector,
        require_api_rls=settings.environment == "production",
        raw_event_retention_days=settings.raw_event_retention_days,
    )
    authenticate = JwtAuthenticator(
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        jwks_url=settings.jwks_url,
        dev_secret=(
            settings.dev_jwt_secret.get_secret_value()
            if settings.dev_jwt_secret is not None
            else None
        ),
        environment=settings.environment,
    )
    embedding_client = build_query_embedding_client(settings)
    rerank_client = build_rerank_client(settings)
    consolidation_extractor = build_async_model_extractor(settings, settings.consolidation_model)
    system = MemorySystem(
        repository, MemoryPolicy(), settings.max_context_tokens, embedding_client, rerank_client,
        consolidation_extractor, settings.consolidation_limit_per_minute,
        count_context_tokens=count_context_tokens,
    )
    endpoint = str(settings.otlp_trace_endpoint) if settings.otlp_trace_endpoint else None
    trace_provider = build_trace_provider(endpoint, "persistent-memory-api")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            if settings.environment == "production":
                async with asyncio.timeout(10):
                    await repository.ping()
            yield
        finally:
            try:
                if embedding_client is not None:
                    await embedding_client.http.aclose()
                if rerank_client is not None:
                    await rerank_client.http.aclose()
                if consolidation_extractor is not None:
                    await consolidation_extractor.aclose()
                await repository.close()
            finally:
                if trace_provider is not None:
                    await asyncio.to_thread(trace_provider.shutdown)

    return create_app(
        system, authenticate, lifespan, forward_tracestate=settings.forward_tracestate,
        span_tracer=trace_provider.get_tracer("memory_system") if trace_provider else None,
    )

