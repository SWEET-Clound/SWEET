import asyncio
import signal
from collections.abc import Awaitable, Callable
from functools import partial
from time import perf_counter, time

import structlog
from prometheus_client import Counter, Gauge, Histogram, start_http_server

from memory_system.consolidation import (
    Consolidator,
    HeuristicExtractor,
    HybridExtractor,
    close_extractor,
)
from memory_system.dev import WORKER_HEARTBEAT_METRIC, check_worker_database
from memory_system.embedding import QueryEmbeddingClient, build_backfill_embedding_client
from memory_system.llm import (
    ModelResponseTooLarge,
    build_async_model_extractor,
    build_model_extractor,
    model_retry_after,
)
from memory_system.policy import MemoryPolicy
from memory_system.postgres import EventPayloadUnreadable, NotFoundError, PostgresRepository
from memory_system.runtime import configure_event_loop
from memory_system.settings import Settings
from memory_system.system import ConsolidationUnavailable, MemoryPolicyRejected, MemorySystem
from memory_system.tracing import (
    build_trace_provider,
    current_traceparent,
    request_trace,
    use_span_tracer,
)

_WORKER_JOBS = Counter(
    "memory_worker_jobs_total",
    "Background memory jobs processed",
    ("kind", "result"),
)
_EVENT_LOOP_HEARTBEAT = Gauge(WORKER_HEARTBEAT_METRIC, "Last Worker event-loop heartbeat time")
_DELETION_DURATION = Histogram(
    "memory_worker_deletion_duration_seconds",
    "Elapsed time of a worker deletion attempt, including the database claim",
    ("result",),
)
_OLDEST_PENDING_DELETION = Gauge(
    "memory_worker_oldest_pending_deletion_timestamp_seconds",
    "Creation time of the oldest unfinished deletion job, or zero if the queue is empty",
)
_LATEST_TERMINAL_DELETION_FAILURE = Gauge(
    "memory_worker_latest_terminal_deletion_failure_timestamp_seconds",
    "Time of the most recent terminal deletion failure persisted in the queue, or zero if none",
)
_DELETION_QUEUE_LAST_SUCCESS = Gauge(
    "memory_worker_deletion_queue_last_success_timestamp_seconds",
    "Time of the last successful deletion queue observation, or zero before the first observation",
)
_OLDEST_PENDING_EXTRACTION = Gauge(
    "memory_worker_oldest_pending_extraction_timestamp_seconds",
    "Creation time of the oldest unfinished extraction job, or zero if the queue is empty",
)
_LATEST_TERMINAL_EXTRACTION_FAILURE = Gauge(
    "memory_worker_latest_terminal_extraction_failure_timestamp_seconds",
    "Most recent terminal extraction failure other than source withdrawal, or zero if none",
)
_EXTRACTION_QUEUE_LAST_SUCCESS = Gauge(
    "memory_worker_extraction_queue_last_success_timestamp_seconds",
    "Time of the last successful extraction queue observation, or zero before the first observation",
)
_CONSOLIDATION_DISCOVERY_DURATION = Histogram(
    "memory_worker_consolidation_discovery_duration_seconds",
    "Elapsed time of background consolidation candidate discovery",
    ("vector_matching",),
)
_EXTRACTION_LEASE_RENEW_SECONDS = 60


async def _renew_extraction_lease(repository: PostgresRepository, job_id: int, attempts: int) -> None:
    while True:
        await asyncio.sleep(_EXTRACTION_LEASE_RENEW_SECONDS)
        try:
            async with asyncio.timeout(10):
                if not await repository.renew_extraction_lease(job_id, attempts):
                    return
        except Exception as exc:  # noqa: BLE001 - a transient database outage can recover before expiry
            structlog.get_logger().warning(
                "memory_extraction_lease_renewal_failed",
                job_id=job_id, attempt=attempts, error_code=type(exc).__name__,
            )


async def process_one_extraction(
    repository: PostgresRepository, consolidator: Consolidator
) -> bool:
    job = await repository.claim_next_extraction()
    if job is None:
        return False
    started = perf_counter()
    outcome = "interrupted"
    with request_trace(job.traceparent, job.tracestate, operation="memory.extract") as trace:
        renewal = asyncio.create_task(_renew_extraction_lease(repository, job.job_id, job.attempts))
        try:
            try:
                await consolidator.process(repository, job)
            except Exception as exc:  # noqa: BLE001 - persist failure and keep worker alive
                trace.mark_error()
                await repository.fail_extraction(
                    job.job_id, job.attempts, type(exc).__name__,
                    terminal=isinstance(exc, ModelResponseTooLarge),
                    retry_after_seconds=model_retry_after(exc) or 0,
                )
                outcome = "failed"
                _WORKER_JOBS.labels(kind="extraction", result=outcome).inc()
                return True
            await repository.complete_extraction(job.job_id, job.attempts)
            outcome = "completed"
            _WORKER_JOBS.labels(kind="extraction", result=outcome).inc()
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            structlog.get_logger().info(
                "memory_extraction_attempt", job_id=job.job_id, event_id=job.event_id,
                attempt=job.attempts, outcome=outcome, duration_seconds=perf_counter() - started,
                trace_id=trace.trace_id, span_id=trace.span_id,
            )
    return True


async def process_one_deletion(repository: PostgresRepository) -> bool:
    started = perf_counter()
    try:
        worked = await repository.process_one_deletion()
        if worked:
            _WORKER_JOBS.labels(kind="deletion", result="completed").inc()
            _DELETION_DURATION.labels(result="completed").observe(perf_counter() - started)
        return worked
    except Exception as exc:  # noqa: BLE001 - one deletion must not stop all background work
        _WORKER_JOBS.labels(kind="deletion", result="failed").inc()
        _DELETION_DURATION.labels(result="failed").observe(perf_counter() - started)
        structlog.get_logger().error(
            "memory_deletion_failed", error_code=type(exc).__name__
        )
        return False


async def process_extraction_iteration(
    repository: PostgresRepository, consolidator: Consolidator
) -> bool:
    try:
        return await process_one_extraction(repository, consolidator)
    except Exception as exc:  # noqa: BLE001 - a database outage must not kill the worker
        structlog.get_logger().error(
            "memory_extraction_iteration_failed", error_code=type(exc).__name__
        )
        return False


async def sample_deletion_queue(repository: PostgresRepository) -> bool:
    return await _sample_queue(
        repository.deletion_queue_timestamps,
        _OLDEST_PENDING_DELETION, _LATEST_TERMINAL_DELETION_FAILURE, _DELETION_QUEUE_LAST_SUCCESS,
        "memory_deletion_queue_sample_failed",
    )


async def sample_extraction_queue(repository: PostgresRepository) -> bool:
    return await _sample_queue(
        repository.extraction_queue_timestamps,
        _OLDEST_PENDING_EXTRACTION, _LATEST_TERMINAL_EXTRACTION_FAILURE, _EXTRACTION_QUEUE_LAST_SUCCESS,
        "memory_extraction_queue_sample_failed",
    )


async def _sample_queue(
    read_timestamps: Callable[[], Awaitable[tuple[float, float]]],
    oldest_metric: Gauge,
    failure_metric: Gauge,
    last_success: Gauge,
    failure_log: str,
) -> bool:
    try:
        async with asyncio.timeout(10):
            oldest, latest_failure = await read_timestamps()
    except Exception as exc:  # noqa: BLE001 - metrics must not stop background work
        structlog.get_logger().warning(failure_log, error_code=type(exc).__name__)
    else:
        oldest_metric.set(oldest)
        failure_metric.set(latest_failure)
        last_success.set(time())
    return False


def build_extractor(settings: Settings, *, asynchronous: bool = False):
    heuristic = HeuristicExtractor(settings.working_memory_ttl_hours)
    if settings.extraction_mode == "heuristic":
        return heuristic
    build_model = build_async_model_extractor if asynchronous else build_model_extractor
    model = build_model(settings, settings.extraction_model)
    if model is None:
        raise ValueError("configured extraction requires a gateway and model")
    if settings.extraction_mode in {"shadow", "model"}:
        return model
    return HybridExtractor(heuristic, model)


async def worker_loop(
    process_one: Callable[[], Awaitable[bool]],
    poll_seconds: float,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        worked = await process_one()
        if not worked:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_seconds)
            except TimeoutError:
                pass


async def sample_event_loop() -> bool:
    _EVENT_LOOP_HEARTBEAT.set_to_current_time()
    return False


async def backfill_embeddings(repository: PostgresRepository, client: QueryEmbeddingClient) -> None:
    async with repository.embedding_backfill_lock(client.model, client.dimensions) as acquired:
        if not acquired:
            return
        items = await repository.pending_embeddings(client.model, client.dimensions)
        if not items:
            return
        vectors = await client.embed_batch([statement for _, statement in items])
        for (memory_id, statement), vector in zip(items, vectors, strict=True):
            await repository.store_embedding(memory_id, statement, client.model, vector)


async def process_background_consolidation(
    system: MemorySystem, embedding_client: QueryEmbeddingClient | None = None,
) -> None:
    repository = system.repository
    async with repository.background_consolidation_lock() as acquired:
        if not acquired:
            return
        failures = 0
        embedding_options = {
            "embedding_model": embedding_client.model,
            "embedding_dimensions": embedding_client.dimensions,
        } if embedding_client is not None else {}
        with _CONSOLIDATION_DISCOVERY_DURATION.labels(
            vector_matching="enabled" if embedding_client is not None else "disabled"
        ).time():
            batches = await repository.discover_background_consolidation_batches(**embedding_options)
        for scope, ids in batches:
            if len(ids) < 2 or await repository.background_consolidation_completed(scope, ids):
                continue
            try:
                episodes = await system.propose_consolidation(scope, ids, background=True)
                procedures = await system.propose_consolidation(
                    scope, ids, kind="procedure", background=True
                )
                drafts = episodes[:2] + procedures[:1]
            except NotFoundError:
                continue
            except (ConsolidationUnavailable, EventPayloadUnreadable) as exc:
                _WORKER_JOBS.labels(kind="consolidation", result="failed").inc()
                structlog.get_logger().warning(
                    "memory_background_consolidation_batch_failed", error_code=type(exc).__name__,
                    traceparent=current_traceparent(),
                )
                retry_after = exc.retry_after_seconds if isinstance(exc, ConsolidationUnavailable) else None
                await repository.complete_background_consolidation(
                    scope, ids, retry=True, retry_after_seconds=retry_after or 0,
                )
                failures += 1
                if failures >= 2:
                    return
                continue
            except MemoryPolicyRejected:
                drafts = []
            if await repository.complete_background_consolidation(scope, ids, drafts=drafts):
                _WORKER_JOBS.labels(kind="consolidation", result="completed").inc()
            return


async def maintenance_loop(
    repository: PostgresRepository,
    raw_event_retention_days: int,
    stop_event: asyncio.Event,
    embedding_client: QueryEmbeddingClient | None = None,
    background_system: MemorySystem | None = None,
) -> None:
    log = structlog.get_logger()
    while not stop_event.is_set():
        started = perf_counter()
        with request_trace(None, operation="memory.maintenance") as trace:
            fields = {"trace_id": trace.trace_id, "span_id": trace.span_id}
            try:
                try:
                    await repository.run_maintenance(raw_event_retention_days)
                except Exception as exc:  # noqa: BLE001 - maintenance must not stop processing
                    trace.mark_error()
                    log.error("memory_maintenance_failed", error_code=type(exc).__name__, **fields)
                if embedding_client is not None and not stop_event.is_set():
                    try:
                        await backfill_embeddings(repository, embedding_client)
                    except Exception as exc:  # noqa: BLE001 - lexical recall remains available
                        trace.mark_error()
                        log.error("memory_embedding_backfill_failed", error_code=type(exc).__name__, **fields)
                if background_system is not None and not stop_event.is_set():
                    try:
                        await process_background_consolidation(background_system, embedding_client)
                    except Exception as exc:  # noqa: BLE001 - retry next maintenance tick
                        trace.mark_error()
                        _WORKER_JOBS.labels(kind="consolidation", result="failed").inc()
                        log.error("memory_background_consolidation_failed", error_code=type(exc).__name__, **fields)
            finally:
                log.info("memory_maintenance_tick", duration_seconds=perf_counter() - started, **fields)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60)
        except TimeoutError:
            pass


async def run_worker(stop_event: asyncio.Event | None = None) -> None:
    settings = Settings()  # type: ignore[call-arg]
    if settings.worker_database_url is None:
        raise ValueError("MEMORY_WORKER_DATABASE_URL is required for memory-worker")
    event_cipher = settings.build_event_cipher()
    database_url = settings.worker_database_url.get_secret_value()
    await asyncio.to_thread(
        check_worker_database, database_url, embedding_use_pgvector=settings.embedding_use_pgvector,
        require_dedicated_role=settings.environment == "production",
        embedding_enabled=bool(settings.embedding_model),
        consolidation_enabled=bool(settings.consolidation_model),
    )
    repository = PostgresRepository.from_url(
        database_url,
        event_cipher=event_cipher,
        rotate_event_ciphertext=settings.event_encryption_rotate,
        queue_tracestate=settings.queue_tracestate,
        embedding_use_pgvector=settings.embedding_use_pgvector,
    )
    consolidator = Consolidator(
        build_extractor(settings, asynchronous=True),
        MemoryPolicy(settings.working_memory_ttl_hours),
        write_status="quarantined" if settings.extraction_mode == "shadow" else "active",
    )
    log = structlog.get_logger()
    stop_event = stop_event or asyncio.Event()
    embedding_client = None
    background_model = None
    metrics_server = None
    trace_provider = None
    try:
        endpoint = str(settings.otlp_trace_endpoint) if settings.otlp_trace_endpoint else None
        trace_provider = build_trace_provider(endpoint, "persistent-memory-worker")
        embedding_client = build_backfill_embedding_client(settings)
        background_system = None
        background_model = build_async_model_extractor(settings, settings.consolidation_model)
        if background_model is not None:
            background_system = MemorySystem(
                repository, MemoryPolicy(settings.working_memory_ttl_hours),
                settings.max_context_tokens, consolidation_extractor=background_model,
            )
        if settings.worker_metrics_port is not None:
            _EVENT_LOOP_HEARTBEAT.set(0)
            metrics_server, _ = start_http_server(
                settings.worker_metrics_port, addr=settings.worker_metrics_host
            )
        metrics_jobs = [
            worker_loop(sample_event_loop, 5, stop_event),
            worker_loop(partial(sample_deletion_queue, repository), 60, stop_event),
            worker_loop(partial(sample_extraction_queue, repository), 60, stop_event),
        ] if metrics_server else []
        with use_span_tracer(trace_provider.get_tracer("memory_system") if trace_provider else None):
            await asyncio.gather(
                maintenance_loop(
                    repository, settings.raw_event_retention_days, stop_event, embedding_client,
                    background_system,
                ),
                worker_loop(
                    partial(process_one_deletion, repository),
                    settings.worker_poll_seconds,
                    stop_event,
                ),
                *[
                    worker_loop(
                        partial(process_extraction_iteration, repository, consolidator),
                        settings.worker_poll_seconds,
                        stop_event,
                    )
                    for _ in range(settings.worker_concurrency)
                ],
                *metrics_jobs,
            )
    except asyncio.CancelledError:
        log.info("worker_stopped")
        raise
    finally:
        try:
            if metrics_server is not None:
                await asyncio.to_thread(metrics_server.shutdown)
                metrics_server.server_close()
            await close_extractor(consolidator.extractor)
        finally:
            try:
                if background_model is not None:
                    await background_model.aclose()
                if embedding_client is not None:
                    await embedding_client.http.aclose()
                await repository.close()
            finally:
                if trace_provider is not None:
                    await asyncio.to_thread(trace_provider.shutdown)


async def _run_worker_with_signals() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    previous_handlers = {
        signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    loop_handlers: set[signal.Signals] = set()

    for signum in previous_handlers:
        try:
            loop.add_signal_handler(signum, stop_event.set)
            loop_handlers.add(signum)
        except (NotImplementedError, RuntimeError):
            signal.signal(
                signum,
                lambda *_: loop.call_soon_threadsafe(stop_event.set),
            )

    try:
        await run_worker(stop_event)
    finally:
        for signum, previous in previous_handlers.items():
            if signum in loop_handlers:
                loop.remove_signal_handler(signum)
            signal.signal(signum, previous)


def main() -> None:
    configure_event_loop()
    asyncio.run(_run_worker_with_signals())

