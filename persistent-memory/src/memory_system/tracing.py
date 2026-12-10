"""Request-scoped trace correlation without recording memory content."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import Span, Tracer

_PARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_STATE_KEY = re.compile(r"[a-z][a-z0-9_*/-]{0,255}|[a-z0-9][a-z0-9_*/-]{0,240}@[a-z][a-z0-9_*/-]{0,13}")
_STATE_VALUE = re.compile(r"[\x20-\x2b\x2d-\x3c\x3e-\x7e]{1,256}")


@dataclass(frozen=True)
class Trace:
    trace_id: str
    span_id: str
    flags: str
    tracestate: str | None = field(default=None, repr=False)
    span: Span | None = field(default=None, repr=False)

    @property
    def header(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{self.flags}"

    def mark_error(self) -> None:
        if self.span is not None:
            from opentelemetry.trace import StatusCode

            self.span.set_status(StatusCode.ERROR)


_CURRENT: ContextVar[Trace | None] = ContextVar("memory_trace", default=None)
_SPAN_TRACER: ContextVar[Tracer | None] = ContextVar("memory_span_tracer", default=None)


def build_trace_provider(endpoint: str | None, service: str) -> TracerProvider | None:
    if endpoint is None:
        return None
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        raise RuntimeError("Install persistent-memory[otel] to enable OTLP trace export") from exc

    provider = TracerProvider(resource=Resource({"service.name": service}), shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(
        OTLPSpanExporter(endpoint=endpoint, timeout=2), max_queue_size=512,
    ))
    return provider


@contextmanager
def use_span_tracer(tracer: Tracer | None):
    token = _SPAN_TRACER.set(tracer)
    try:
        yield
    finally:
        _SPAN_TRACER.reset(token)


def _normalize_tracestate(value: str | None) -> str | None:
    if not value or len(value) > 512:
        return None
    members = value.split(",")
    if len(members) > 32:
        return None
    entries: dict[str, str] = {}
    for member in members:
        member = member.strip(" \t")
        if not member:
            continue
        key, _, entry = member.partition("=")
        if key in entries or not _STATE_KEY.fullmatch(key) or not _STATE_VALUE.fullmatch(entry):
            return None
        entries[key] = entry
    return ",".join(f"{key}={entry}" for key, entry in entries.items()) or None


@contextmanager
def request_trace(
    parent: str | None, tracestate: str | None = None, *, operation: str = "memory.operation",
    client: bool = False,
):
    match = _PARENT.fullmatch(parent or "")
    valid = match is not None and int(match[1], 16) and int(match[2], 16)
    state = _normalize_tracestate(tracestate) if valid else None
    tracer = _SPAN_TRACER.get()
    if tracer is not None:
        from opentelemetry.context import Context
        from opentelemetry.trace import SpanKind
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        context = TraceContextTextMapPropagator().extract({"traceparent": parent}, context=Context()) if valid else Context()
        span = tracer.start_span(operation, context=context, kind=SpanKind.CLIENT if client else SpanKind.INTERNAL)
        exported = span.get_span_context()
        trace = Trace(f"{exported.trace_id:032x}", f"{exported.span_id:016x}",
                      f"{int(exported.trace_flags) & 1:02x}", state, span)
    elif valid:
        trace = Trace(match[1], uuid4().hex[:16], f"{int(match[3], 16) & 1:02x}", state)
    else:
        trace = Trace(uuid4().hex, uuid4().hex[:16], "00")
    token = _CURRENT.set(trace)
    try:
        yield trace
    except BaseException:
        trace.mark_error()
        raise
    finally:
        _CURRENT.reset(token)
        if trace.span is not None:
            trace.span.end()


def outbound_trace_headers() -> dict[str, str]:
    trace = _CURRENT.get()
    if trace is None:
        return {}
    headers = {"traceparent": Trace(trace.trace_id, uuid4().hex[:16], trace.flags).header}
    if trace.tracestate is not None:
        headers["tracestate"] = trace.tracestate
    return headers


@contextmanager
def model_http_trace(operation: str):
    parent = _CURRENT.get()
    if parent is None or _SPAN_TRACER.get() is None:
        yield outbound_trace_headers()
        return

    with request_trace(parent.header, parent.tracestate, operation=operation, client=True) as trace:
        headers = {"traceparent": trace.header}
        if trace.tracestate is not None:
            headers["tracestate"] = trace.tracestate
        yield headers


def current_traceparent() -> str | None:
    trace = _CURRENT.get()
    return trace.header if trace is not None else None


def current_tracestate() -> str | None:
    trace = _CURRENT.get()
    return trace.tracestate if trace is not None else None
