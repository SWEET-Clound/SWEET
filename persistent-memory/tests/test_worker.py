import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from prometheus_client import REGISTRY, start_http_server
from structlog.testing import capture_logs

from memory_system.consolidation import Consolidator, HeuristicExtractor
from memory_system.dev import check_worker_database, check_worker_event_loop
from memory_system.embedding import EmbeddingClient
from memory_system.event_cipher import EventCipher
from memory_system.llm import OpenAICompatibleExtractor
from memory_system.models import EventJob, EventSource, InteractionEvent, MemoryLayer
from memory_system.policy import MemoryPolicy
from memory_system.postgres import ReadOnlyDatabase
from memory_system.system import ConsolidationUnavailable
from memory_system.tracing import current_traceparent, request_trace
from memory_system.worker import (
    maintenance_loop,
    process_background_consolidation,
    process_extraction_iteration,
    process_one_deletion,
    process_one_extraction,
    run_worker,
    sample_deletion_queue,
    sample_extraction_queue,
    worker_loop,
)


def test_key_retirement_rejects_standby_before_counting_events(monkeypatch):
    database = MagicMock()
    connection = database.__enter__.return_value
    connection.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setattr("memory_system.dev.psycopg.connect", lambda *args, **kwargs: database)

    with pytest.raises(ReadOnlyDatabase, match="requires the primary"):
        check_worker_database("postgresql+psycopg://worker@db/memory", retirement_cipher=Mock(spec=EventCipher))

    assert connection.read_only is True
    connection.execute.assert_called_once_with("SELECT pg_catalog.pg_is_in_recovery()")


@pytest.mark.asyncio
async def test_background_consolidation_continues_after_one_batch_fails():
    attempts = []
    completed = []

    class Repository:
        @asynccontextmanager
        async def background_consolidation_lock(self):
            yield True

        async def discover_background_consolidation_batches(self):
            return [("scope", ["broken", "second-source"]), ("scope", ["healthy", "second-source"])]

        async def background_consolidation_completed(self, scope, ids):
            return False

        async def complete_background_consolidation(self, scope, ids, *, drafts=(), retry=False,
                                                    retry_after_seconds=0):
            completed.append((ids[0], retry))
            return True

    class System:
        repository = Repository()

        async def propose_consolidation(self, scope, ids, *, kind="episode", background):
            attempts.append((ids[0], kind))
            if ids[0] == "broken":
                raise ConsolidationUnavailable()
            return []

    metric = "memory_worker_consolidation_discovery_duration_seconds_count"
    labels = {"vector_matching": "disabled"}
    before = REGISTRY.get_sample_value(metric, labels) or 0
    await process_background_consolidation(System())
    assert REGISTRY.get_sample_value(metric, labels) == before + 1
    assert attempts == [("broken", "episode"), ("healthy", "episode"), ("healthy", "procedure")]
    assert completed == [("broken", True), ("healthy", False)]


class StubJobRepository:
    def __init__(self, event: InteractionEvent) -> None:
        self.job = EventJob(
            job_id=17,
            event_id="00000000-0000-0000-0000-000000000001",
            event=event,
            attempts=1,
        )
        self.saved = []
        self.completed: list[int] = []
        self.failed: list[int] = []
        self.write_statuses: list[str] = []
        self.decisions = []

    async def claim_next_extraction(self):
        job, self.job = self.job, None
        return job

    async def store_candidates(
        self,
        event_id,
        event,
        candidates,
        policy_version,
        status="active",
        decisions=None,
        *,
        job=None,
    ):
        self.saved.extend(candidates)
        self.write_statuses.append(status)
        self.decisions.extend(decisions or [])
        return ["00000000-0000-0000-0000-000000000010"]

    async def complete_extraction(self, job_id, attempts):
        self.completed.append(job_id)

    async def fail_extraction(self, job_id, attempts, error_code, *, terminal=False, retry_after_seconds=0):
        self.failed.append(job_id)


@pytest.mark.asyncio
async def test_worker_persists_policy_approved_candidates_and_completes_job() -> None:
    source = InteractionEvent(
        tenant_id="tenant-a",
        user_id="user-a",
        agent_id="agent-a",
        thread_id="thread-a",
        idempotency_key="event-a",
        source=EventSource.USER,
        content="请记住：我喜欢简洁回答",
        occurred_at=datetime.now(UTC),
    )
    repository = StubJobRepository(source)
    consolidator = Consolidator(HeuristicExtractor(), MemoryPolicy())

    worked = await process_one_extraction(repository, consolidator)

    assert worked is True
    assert [candidate.proposed_layer for candidate in repository.saved] == [
        MemoryLayer.SEMANTIC
    ]
    assert repository.completed == [17]
    assert repository.failed == []
    assert repository.write_statuses == ["active"]
    assert [decision.outcome for decision in repository.decisions] == ["stored"]


@pytest.mark.asyncio
async def test_shadow_candidates_are_quarantined() -> None:
    source = InteractionEvent(
        tenant_id="tenant-a",
        user_id="user-a",
        agent_id="agent-a",
        thread_id="thread-a",
        idempotency_key="event-shadow",
        source=EventSource.USER,
        content="请记住：我喜欢简洁回答",
        occurred_at=datetime.now(UTC),
    )
    repository = StubJobRepository(source)
    consolidator = Consolidator(
        HeuristicExtractor(), MemoryPolicy(), write_status="quarantined"
    )

    await process_one_extraction(repository, consolidator)

    assert repository.write_statuses == ["quarantined"]
    assert [decision.outcome for decision in repository.decisions] == ["quarantined"]


@pytest.mark.asyncio
async def test_deletion_failure_does_not_escape_worker_iteration() -> None:
    class FailingDeletionRepository:
        async def process_one_deletion(self):
            raise RuntimeError("broken deletion")

    sample = "memory_worker_deletion_duration_seconds_count"
    labels = {"result": "failed"}
    before = REGISTRY.get_sample_value(sample, labels) or 0
    worked = await process_one_deletion(FailingDeletionRepository())

    assert worked is False
    assert REGISTRY.get_sample_value(sample, labels) == before + 1


@pytest.mark.asyncio
async def test_database_failure_does_not_escape_worker_iteration() -> None:
    class TemporarilyUnavailableRepository:
        async def claim_next_extraction(self):
            raise ConnectionError("database unavailable")

    worked = await process_extraction_iteration(
        TemporarilyUnavailableRepository(),
        Consolidator(HeuristicExtractor(), MemoryPolicy()),
    )

    assert worked is False


@pytest.mark.asyncio
async def test_worker_refuses_to_fall_back_to_api_database_role(monkeypatch) -> None:
    monkeypatch.setenv("MEMORY_DATABASE_URL", "postgresql+psycopg://api-role/memory")
    monkeypatch.delenv("MEMORY_WORKER_DATABASE_URL", raising=False)
    monkeypatch.setenv("MEMORY_JWT_ISSUER", "issuer")
    monkeypatch.setenv("MEMORY_JWT_AUDIENCE", "audience")
    monkeypatch.setenv(
        "MEMORY_DEV_JWT_SECRET", "development-only-secret-at-least-32-characters"
    )

    with pytest.raises(ValueError, match="MEMORY_WORKER_DATABASE_URL"):
        await run_worker()


@pytest.mark.asyncio
async def test_worker_finishes_current_iteration_before_stopping() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    stop_event = asyncio.Event()
    calls = 0

    async def iteration():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return True

    task = asyncio.create_task(worker_loop(iteration, 60, stop_event))
    await started.wait()

    stop_event.set()
    await asyncio.sleep(0)
    assert task.done() is False

    release.set()
    await asyncio.wait_for(task, timeout=1)
    assert calls == 1


@pytest.mark.asyncio
async def test_maintenance_ticks_have_independent_traces_across_model_threads(monkeypatch):
    stop = asyncio.Event()
    sent = []
    backgrounds = 0

    class Repository:
        ticks = 0

        async def run_maintenance(self, days):
            self.ticks += 1
            if self.ticks == 1:
                raise RuntimeError("private failure text")

    def gateway(request):
        sent.append(request.headers["traceparent"])
        if request.url.path.endswith("embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"candidates":[]}'}}]})

    async def skip_wait(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    repository = Repository()
    with httpx.Client(base_url="http://model/v1/", transport=httpx.MockTransport(gateway)) as http:
        embedder = EmbeddingClient(http, "embedding", 2)
        model = OpenAICompatibleExtractor("http://model/v1", "model", None, client=http)
        event = InteractionEvent(
            tenant_id="tenant", user_id="user", agent_id="agent", thread_id="thread",
            idempotency_key="trace", source=EventSource.USER, content="请记住：我喜欢简洁回答",
            occurred_at=datetime.now(UTC),
        )

        async def backfill(repo, client):
            await asyncio.to_thread(client.embed, ["private memory"])

        async def background(system, client):
            nonlocal backgrounds
            backgrounds += 1
            await asyncio.to_thread(model.extract, event)
            if backgrounds == 2:
                stop.set()

        monkeypatch.setattr("memory_system.worker.backfill_embeddings", backfill)
        monkeypatch.setattr("memory_system.worker.process_background_consolidation", background)
        monkeypatch.setattr("memory_system.worker.asyncio.wait_for", skip_wait)
        with request_trace(None) as outer, capture_logs() as logs:
            await maintenance_loop(repository, 30, stop, embedder, object())
            assert current_traceparent() == outer.header
    ticks = [entry for entry in logs if entry["event"] == "memory_maintenance_tick"]
    assert repository.ticks == backgrounds == len(ticks) == 2
    assert len({entry["trace_id"] for entry in ticks}) == 2
    assert all(entry["trace_id"] != outer.trace_id for entry in ticks)
    for index, tick in enumerate(ticks):
        children = sent[index * 2:index * 2 + 2]
        assert len(set(children)) == 2
        assert all(header.split("-")[1] == tick["trace_id"] for header in children)
    error = next(entry for entry in logs if entry["event"] == "memory_maintenance_failed")
    assert error["trace_id"] == ticks[0]["trace_id"]
    assert "private" not in str(logs)
    assert current_traceparent() is None


@pytest.mark.asyncio
async def test_stop_event_interrupts_maintenance_wait() -> None:
    class Repository:
        def __init__(self):
            self.ran = asyncio.Event()

        async def run_maintenance(self, retention_days):
            assert retention_days == 30
            self.ran.set()

    repository = Repository()
    stop_event = asyncio.Event()
    task = asyncio.create_task(maintenance_loop(repository, 30, stop_event))
    await repository.ran.wait()

    stop_event.set()
    await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("queue,sample", [("deletion", sample_deletion_queue), ("extraction", sample_extraction_queue)])
async def test_queue_sample_retains_last_success_on_read_failure(monkeypatch, queue, sample) -> None:
    class Repository:
        async def deletion_queue_timestamps(self):
            if failing:
                raise RuntimeError("synthetic-private-detail")
            return 123.0, 200.0

        extraction_queue_timestamps = deletion_queue_timestamps

    timestamp_metric = f"memory_worker_{queue}_queue_last_success_timestamp_seconds"
    failing = False
    monkeypatch.setattr("memory_system.worker.time", lambda: 500.0)
    repository = Repository()
    assert not await sample(repository)
    assert REGISTRY.get_sample_value(timestamp_metric) == 500.0
    failing = True
    monkeypatch.setattr("memory_system.worker.time", lambda: 600.0)
    with capture_logs() as logs:
        assert not await sample(repository)
    assert REGISTRY.get_sample_value(timestamp_metric) == 500.0
    assert logs[0]["event"] == f"memory_{queue}_queue_sample_failed"
    assert "synthetic-private-detail" not in str(logs)


@pytest.mark.asyncio
async def test_run_worker_processes_deletions_while_extraction_is_waiting(monkeypatch) -> None:
    extracting = asyncio.Event()
    release = asyncio.Event()
    deleted = asyncio.Event()
    observed = asyncio.Event()
    observed_extraction = asyncio.Event()
    stop = asyncio.Event()
    metrics_server = None

    def start_test_metrics_server(port, *, addr):
        nonlocal metrics_server
        assert port == 9091
        server, thread = start_http_server(0, addr=addr)
        metrics_server = server
        return server, thread

    class Repository:
        async def claim_next_extraction(self):
            extracting.set()
            await release.wait()

        async def process_one_deletion(self):
            await extracting.wait()
            if deleted.is_set():
                return False
            deleted.set()
            return True

        async def run_maintenance(self, retention_days):
            pass

        async def deletion_queue_timestamps(self):
            observed.set()
            return 123.0, 200.0

        async def extraction_queue_timestamps(self):
            observed_extraction.set()
            return 150.0, 210.0

        async def close(self):
            pass

    for key, value in {
        "DATABASE_URL": "postgresql+psycopg://worker/memory",
        "WORKER_DATABASE_URL": "postgresql+psycopg://worker/memory",
        "JWT_ISSUER": "issuer",
        "JWT_AUDIENCE": "audience",
        "DEV_JWT_SECRET": "development-only-secret-at-least-32-characters",
        "WORKER_CONCURRENCY": "1",
        "WORKER_METRICS_HOST": "127.0.0.1",
        "WORKER_METRICS_PORT": "9091",
    }.items():
        monkeypatch.setenv(f"MEMORY_{key}", value)
    monkeypatch.setattr("memory_system.worker.check_worker_database", lambda _, **_options: None)
    monkeypatch.setattr("memory_system.worker.start_http_server", start_test_metrics_server)
    monkeypatch.setattr(
        "memory_system.worker.PostgresRepository.from_url", lambda _, **kwargs: Repository()
    )
    task = asyncio.create_task(run_worker(stop))
    try:
        await asyncio.wait_for(deleted.wait(), timeout=2)
        await asyncio.wait_for(observed.wait(), timeout=2)
        await asyncio.wait_for(observed_extraction.wait(), timeout=2)
        assert not release.is_set()
        assert metrics_server is not None
        url = f"http://127.0.0.1:{metrics_server.server_port}/metrics"
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            response = await client.get(url)
        assert response.status_code == 200
        assert 'memory_worker_deletion_duration_seconds_count{result="completed"}' in response.text
        assert "memory_worker_oldest_pending_deletion_timestamp_seconds 123.0" in response.text
        assert "memory_worker_latest_terminal_deletion_failure_timestamp_seconds 200.0" in response.text
        assert "memory_worker_oldest_pending_extraction_timestamp_seconds 150.0" in response.text
        assert "memory_worker_latest_terminal_extraction_failure_timestamp_seconds 210.0" in response.text
        await asyncio.to_thread(check_worker_event_loop, "0.0.0.0", metrics_server.server_port)
        with monkeypatch.context() as clock:
            clock.setattr("memory_system.dev.time", Mock(time=lambda: float("inf")))
            with pytest.raises(RuntimeError, match="heartbeat is missing or stale"):
                await asyncio.to_thread(check_worker_event_loop, "0.0.0.0", metrics_server.server_port)
    finally:
        stop.set()
        release.set()
        await asyncio.wait_for(task, timeout=2)
    assert metrics_server.socket.fileno() == -1
