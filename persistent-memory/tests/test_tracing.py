import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
from structlog.testing import capture_logs

from memory_system.api import create_app
from memory_system.embedding import EmbeddingClient
from memory_system.llm import OpenAICompatibleExtractor
from memory_system.models import EventSource, InteractionEvent
from memory_system.rerank import RerankClient
from memory_system.tracing import outbound_trace_headers, request_trace


@pytest.mark.parametrize("parent", [
    None, "bad\nheader", "00-" + "0" * 32 + "-" + "1" * 16 + "-01",
    "00-" + "1" * 32 + "-" + "0" * 16 + "-01", "ff-" + "1" * 32 + "-" + "2" * 16 + "-01",
])
def test_invalid_parent_starts_new_trace_and_nested_context_restores(parent):
    assert outbound_trace_headers() == {}
    with request_trace(parent, "vendor=ignored") as outer:
        assert int(outer.trace_id, 16) and int(outer.span_id, 16)
        assert outer.flags == "00"
        assert "tracestate" not in outbound_trace_headers()
        with request_trace(None) as inner:
            assert inner.trace_id != outer.trace_id
        assert outbound_trace_headers()["traceparent"].split("-")[1] == outer.trace_id
    assert outbound_trace_headers() == {}


@pytest.mark.parametrize("state", [
    "vendor=one,vendor=two", "Vendor=one", "vendor=", "vendor=left=right", "vendor=bad\nvalue",
    ",".join(f"vendor{i}=x" for i in range(33)),
    "vendor=" + "x" * 257, "a=" + "x" * 256 + ",b=" + "x" * 256,
])
def test_invalid_tracestate_is_dropped_without_changing_traceparent(state):
    with request_trace(f"00-{'1' * 32}-{'2' * 16}-01", state) as trace:
        assert trace.trace_id == "1" * 32
        assert "tracestate" not in outbound_trace_headers()


@pytest.mark.asyncio
async def test_unhandled_failure_is_logged_without_request_content():
    @asynccontextmanager
    async def lifespan(app):
        yield

    app = create_app(None, None, lifespan)

    @app.get("/failure/{identifier}")
    async def fail(identifier: str):
        raise RuntimeError("private exception text")

    with capture_logs() as logs:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://api",
        ) as client:
            response = await client.get("/failure/private-user-id?query=private-query")
    assert response.status_code == 500
    completed = [entry for entry in logs if entry["event"] == "memory_http_request"]
    assert len(completed) == 1
    assert completed[0]["path"] == "/failure/{identifier}"
    assert completed[0]["status"] == 500
    assert "private" not in str(completed)
    assert outbound_trace_headers() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("forward_tracestate", [False, True])
@pytest.mark.parametrize("enable_export", [False, True])
async def test_parallel_api_traces_reach_all_model_transports_and_reset(forward_tracestate, enable_export):
    sent = []

    def handle(request):
        sent.append((request.headers["traceparent"], request.headers.get("tracestate")))
        if request.url.path.endswith("chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"candidates":[]}'}}]})
        if request.url.path.endswith("embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
        return httpx.Response(200, json={"results": [{"index": 0}]})

    @asynccontextmanager
    async def lifespan(app):
        yield

    tracer = exporter = None
    if enable_export:
        sdk = pytest.importorskip("opentelemetry.sdk.trace")
        exports = pytest.importorskip("opentelemetry.sdk.trace.export")
        memory_export = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
        provider = sdk.TracerProvider(shutdown_on_exit=False)
        exporter = memory_export.InMemorySpanExporter()
        provider.add_span_processor(exports.SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test")

    app = create_app(None, None, lifespan, forward_tracestate=forward_tracestate, span_tracer=tracer)
    event = InteractionEvent(
        tenant_id="tenant", user_id="user", agent_id="agent", thread_id="thread",
        source=EventSource.USER, content="请记住：我喜欢简洁回答", idempotency_key="trace",
        occurred_at=datetime.now(UTC),
    )
    transport = httpx.MockTransport(handle)
    with httpx.Client(base_url="http://model/v1/", transport=transport) as sync_http:
        extractor = OpenAICompatibleExtractor("http://model/v1", "model", None, client=sync_http)
        async with httpx.AsyncClient(base_url="http://model/v1/", transport=transport) as async_http:
            @app.get("/trace-check")
            async def check():
                await asyncio.to_thread(extractor.extract, event)
                await asyncio.to_thread(EmbeddingClient(sync_http, "model", 2).embed, ["private text"])
                await RerankClient(async_http, "model").rank("private query", ["private text"])
                return {"ok": True}

            with capture_logs() as logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://api",
                ) as client:
                    parents = [f"00-{value * 32}-{'a' * 16}-01" for value in ("1", "2")]
                    responses = await asyncio.gather(*[
                        client.get("/trace-check", headers=[
                            ("traceparent", parent), ("tracestate", f"vendor=opaque-{index}"),
                            ("tracestate", " , 7tenant@system=two words "),
                        ])
                        for index, parent in enumerate(parents)
                    ])
    for index, (parent, response) in enumerate(zip(parents, responses, strict=True)):
        assert response.status_code == 200
        header = response.headers["traceparent"]
        assert header.split("-")[1] == parent.split("-")[1]
        assert header != parent
        assert "tracestate" not in response.headers
        children = [item for item, _ in sent if item.split("-")[1] == header.split("-")[1]]
        assert len(children) == len(set(children)) == 3
        assert header not in children
        expected = f"vendor=opaque-{index},7tenant@system=two words" if forward_tracestate else None
        assert all(value == expected for item, value in sent if item in children)
        if exporter is not None:
            _, trace_id, span_id, _ = header.split("-")
            exported = [
                span for span in exporter.get_finished_spans()
                if span.context.trace_id == int(trace_id, 16) and span.name.startswith("memory.model.")
            ]
            assert {span.name for span in exported} == {
                "memory.model.chat", "memory.model.embedding", "memory.model.rerank",
            }
            assert {span.context.span_id for span in exported} == {int(item.split("-")[2], 16) for item in children}
            assert all(span.parent.span_id == int(span_id, 16) and not span.events for span in exported)
    completed = [entry for entry in logs if entry["event"] == "memory_http_request"]
    assert len(completed) == 2
    assert {entry["trace_id"] for entry in completed} == {"1" * 32, "2" * 32}
    assert all(entry["path"] == "/trace-check" and entry["status"] == 200 for entry in completed)
    assert "private" not in str(completed)
    assert "opaque" not in str(completed)
    assert outbound_trace_headers() == {}
