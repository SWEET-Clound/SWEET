from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

import structlog
from cryptography.exceptions import InvalidTag
from prometheus_client import Counter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from memory_system.embedding import MIN_RECALL_COSINE
from memory_system.event_cipher import EventCipher
from memory_system.models import (
    AffectObservation,
    AuditEntry,
    BackgroundConsolidationDraftBatch,
    BackgroundConsolidationDraftPage,
    CancelEpisodeCommand,
    CandidateDecision,
    CandidateDecisionAudit,
    CommandReceipt,
    CorrectCommand,
    CorrectProcedureCommand,
    DeletionStatus,
    DoNotRememberCommand,
    EventJob,
    EventProcessingStatus,
    EventSource,
    ForgetCommand,
    InteractionEvent,
    MemoryCandidate,
    MemoryCommand,
    MemoryContextItem,
    MemoryLayer,
    MemoryListQuery,
    MemoryReviewReceipt,
    MemoryScope,
    MemorySummary,
    RecallDiagnostic,
    RecordReceipt,
    RememberCommand,
    RememberProcedureCommand,
)
from memory_system.policy import explicitly_opts_out, is_memory_opt_out
from memory_system.settings import DEFAULT_RAW_EVENT_RETENTION_DAYS
from memory_system.tracing import current_traceparent, current_tracestate, request_trace

DATABASE_WRITABLE_PROBE_SQL = "SELECT pg_catalog.current_setting('transaction_read_only') = 'off'"
PGVECTOR_PROBE_SQL = "SELECT cosine_distance(CAST(ARRAY[1.0::real] AS vector), CAST(ARRAY[1.0::real] AS vector))"
SCOPED_MEMORY_TABLES = (
    "memory_event", "memory_item", "memory_outbox", "memory_evidence",
    "command_dedup", "deletion_job", "memory_relation", "memory_audit",
    "memory_candidate_decision", "memory_recall_diagnostic", "memory_write_rate_limit",
    "memory_embedding", "memory_dependency", "memory_affect_observation",
    "memory_consolidation_opt_in", "memory_consolidation_run",
)
_NONFINITE_REAL_VALUES = "ARRAY['NaN'::real, 'Infinity'::real, '-Infinity'::real]"
_RECALL_STATUS_ELIGIBLE_SQL = """
    (m.status='active' OR (:include_historical AND (
        m.status IN ('superseded','archived') OR (m.layer='L1' AND m.status='expired')
    )))
"""
_RECALL_EVIDENCE_ELIGIBLE_SQL = """
    (
        NOT EXISTS (SELECT 1 FROM memory_evidence WHERE memory_id={memory}.id)
        OR EXISTS (
            SELECT 1 FROM memory_evidence e JOIN memory_event event ON event.id=e.event_id
            WHERE e.memory_id={memory}.id
              AND (event.tenant_id, event.user_id, event.agent_id)
                  = ({memory}.tenant_id, {memory}.user_id, {memory}.agent_id)
              AND event.occurred_at <= {cutoff} AND event.recorded_at <= {cutoff}
              AND (e.linked_at IS NULL OR e.linked_at <= {cutoff})
              AND NOT event.prohibited_from_memory
        )
    )
"""
_HAN_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]+")
_WRITE_QUOTA_PRESSURE = Counter(
    "memory_write_quota_pressure_total",
    "Committed write windows reaching 80 percent of quota",
    ("operation",),
)
for _operation in ("event", "command"):
    _WRITE_QUOTA_PRESSURE.labels(operation=_operation)
_RELATIVE_PERIODS = {
    "day": re.compile(
        r"今天|今晚|明天|后天|昨天|昨日|明日|\b(?:today|tonight|tomorrow|yesterday)\b",
        re.IGNORECASE,
    ),
    "week": re.compile(r"上周|本周|这周|下周|\b(?:last|this|next)\s+week\b", re.IGNORECASE),
    "month": re.compile(r"上个月|这个月|下个月|上月|本月|下月|\b(?:last|this|next)\s+month\b", re.IGNORECASE),
}


def _han_trigrams(query: str) -> list[str]:
    return list(dict.fromkeys(
        run[index:index + 3]
        for run in _HAN_RUN.findall(query)
        for index in range(len(run) - 2)
    ))[:64]


def _candidate_fingerprint(candidate: MemoryCandidate) -> str:
    statement = " ".join(candidate.statement.lower().split())
    return hashlib.sha256(f"{candidate.kind}\0{statement}".encode()).hexdigest()


def _relative_period(statement: str) -> str | None:
    periods = [period for period, pattern in _RELATIVE_PERIODS.items() if pattern.search(statement)]
    if not periods:
        return None
    return periods[0] if len(periods) == 1 else "day"


def _period_start(day: date, period: str) -> date:
    if period == "week":
        return day - timedelta(days=day.weekday())
    if period == "month":
        return day.replace(day=1)
    return day

_BACKGROUND_CONSOLIDATION_FROM = """
    FROM memory_event e
    JOIN memory_consolidation_opt_in consent USING (tenant_id, user_id, agent_id)
"""
_BACKGROUND_CONSOLIDATION_FILTER = """
    WHERE e.source='user' AND NOT e.prohibited_from_memory AND e.redacted_at IS NULL
      AND e.occurred_at <= now() AND e.background_eligible_at >= consent.enabled_at
"""
_BACKGROUND_CONSOLIDATION_EVENTS = _BACKGROUND_CONSOLIDATION_FROM + _BACKGROUND_CONSOLIDATION_FILTER


class IdempotencyConflictError(Exception):
    pass


class NotFoundError(Exception):
    pass


class MemoryDeletionInProgress(Exception):
    pass


class MemorySourcesChanged(Exception):
    pass


class DeletionCanaryFailed(RuntimeError):
    pass


class EventPayloadUnreadable(RuntimeError):
    pass


class InvalidMemoryExpiry(ValueError):
    pass


class UnsafeAPIDatabaseRole(RuntimeError):
    pass


class ReadOnlyDatabase(RuntimeError):
    """The service database connection cannot start a writable transaction."""


class RateLimitExceeded(Exception):
    def __init__(self, operation: str, retry_after_seconds: int = 60) -> None:
        self.operation = operation
        self.retry_after_seconds = retry_after_seconds
        super().__init__(operation)


class PostgresRepository:
    def __init__(
        self,
        engine: AsyncEngine,
        event_write_limit_per_minute: int = 120,
        command_write_limit_per_minute: int = 30,
        event_cipher: EventCipher | None = None,
        rotate_event_ciphertext: bool = False,
        queue_tracestate: bool = False,
        embedding_use_pgvector: bool = False,
        require_api_rls: bool = False,
        raw_event_retention_days: int = DEFAULT_RAW_EVENT_RETENTION_DAYS,
    ) -> None:
        self.engine = engine
        self.event_write_limit_per_minute = event_write_limit_per_minute
        self.command_write_limit_per_minute = command_write_limit_per_minute
        self.event_cipher = event_cipher
        self.rotate_event_ciphertext = rotate_event_ciphertext
        self.queue_tracestate = queue_tracestate
        self.embedding_use_pgvector = embedding_use_pgvector
        self.require_api_rls = require_api_rls
        self.raw_event_retention_days = raw_event_retention_days

    @classmethod
    def from_url(
        cls,
        database_url: str,
        event_write_limit_per_minute: int = 120,
        command_write_limit_per_minute: int = 30,
        event_cipher: EventCipher | None = None,
        rotate_event_ciphertext: bool = False,
        queue_tracestate: bool = False,
        embedding_use_pgvector: bool = False,
        require_api_rls: bool = False,
        raw_event_retention_days: int = DEFAULT_RAW_EVENT_RETENTION_DAYS,
    ) -> PostgresRepository:
        return cls(
            create_async_engine(database_url, pool_pre_ping=True, hide_parameters=True),
            event_write_limit_per_minute,
            command_write_limit_per_minute,
            event_cipher,
            rotate_event_ciphertext,
            queue_tracestate,
            embedding_use_pgvector,
            require_api_rls,
            raw_event_retention_days,
        )

    async def close(self) -> None:
        await self.engine.dispose()

    async def ping(self) -> None:
        async with self.engine.connect() as connection:
            if not (await connection.execute(text(DATABASE_WRITABLE_PROBE_SQL))).scalar_one():
                raise ReadOnlyDatabase("memory database connection is read-only")
            if self.require_api_rls:
                guarded = await connection.execute(
                    text("""
                        SELECT current_setting('row_security')='on'
                            AND NOT EXISTS (
                                SELECT 1 FROM pg_catalog.pg_roles r
                                WHERE (r.rolsuper OR r.rolbypassrls)
                                  AND pg_catalog.pg_has_role(r.oid, 'MEMBER')
                            )
                            AND NOT EXISTS (
                                SELECT 1 FROM unnest(CAST(:tables AS text[])) AS required(name)
                                LEFT JOIN pg_catalog.pg_class c ON c.oid=pg_catalog.to_regclass(required.name)
                                WHERE c.oid IS NULL OR NOT pg_catalog.row_security_active(c.oid)
                                   OR pg_catalog.pg_has_role(c.relowner, 'MEMBER')
                            )
                        """),
                    {"tables": list(SCOPED_MEMORY_TABLES)},
                )
                if not guarded.scalar_one():
                    raise UnsafeAPIDatabaseRole("production memory API requires a dedicated RLS database role")
            if self.embedding_use_pgvector:
                await connection.execute(text(PGVECTOR_PROBE_SQL))
            await connection.execute(
                text(
                    f"""
                    SELECT memory_event.ciphertext, memory_event.ciphertext_key_id,
                           memory_event.ciphertext_retry_at, memory_event.background_eligible_at,
                           memory_consolidation_opt_in.enabled_at,
                           memory_consolidation_run.drafts, memory_consolidation_run.source_ids,
                           memory_item.last_reinforced_at, memory_relation.resolved_at,
                           memory_evidence.linked_at, memory_evidence.working_expires_at,
                           memory_outbox.traceparent, memory_outbox.tracestate, deletion_job.traceparent
                    FROM {', '.join(SCOPED_MEMORY_TABLES)}
                    LIMIT 0
                    """
                )
            )

    @asynccontextmanager
    async def _try_worker_lock(self, key: str) -> AsyncIterator[bool]:
        async with self.engine.begin() as connection:
            lock = await connection.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": key},
            )
            yield lock.scalar_one()

    def embedding_backfill_lock(self, model: str, dimensions: int):
        return self._try_worker_lock(f"persistent-memory-embedding:{dimensions}:{model}")

    def background_consolidation_lock(self):
        return self._try_worker_lock("persistent-memory-background-consolidation")

    async def pending_embeddings(self, model: str, dimensions: int) -> list[tuple[str, str]]:
        async with self.engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                    SELECT m.id, m.statement FROM memory_item m
                    WHERE m.status='active' AND m.layer IN ('L2','L3')
                      AND m.sensitivity IN ('low','medium')
                      AND cardinality(m.poisoning_flags)=0
                      AND (m.expires_at IS NULL OR m.expires_at>now())
                      AND NOT EXISTS (
                        SELECT 1 FROM memory_embedding e WHERE e.memory_id=m.id
                          AND e.model=:model AND e.dimensions=:dimensions
                      )
                    ORDER BY m.created_at, m.id LIMIT 16
                    """
                ),
                {"model": model, "dimensions": dimensions},
            )
            return [(str(row.id), row.statement) for row in result]

    async def store_embedding(
        self, memory_id: str, statement: str, model: str, vector: list[float]
    ) -> bool:
        async with self.engine.begin() as connection:
            stored = await connection.execute(
                text(
                    """
                    WITH eligible AS (
                        SELECT id FROM memory_item
                        WHERE id=:id AND statement=:statement AND status='active'
                          AND layer IN ('L2','L3')
                          AND sensitivity IN ('low','medium')
                          AND cardinality(poisoning_flags)=0
                          AND (expires_at IS NULL OR expires_at>now())
                        FOR UPDATE
                    )
                    INSERT INTO memory_embedding (memory_id, model, dimensions, embedding)
                    SELECT id, :model, :dimensions, CAST(:embedding AS real[])
                    FROM eligible
                    ON CONFLICT (memory_id, model, dimensions) DO UPDATE
                    SET embedding=EXCLUDED.embedding
                    RETURNING memory_id
                    """
                ),
                {
                    "id": memory_id,
                    "statement": statement,
                    "model": model,
                    "dimensions": len(vector),
                    "embedding": vector,
                },
            )
            return stored.first() is not None

    async def consume_consolidation_quota(self, scope: MemoryScope, limit: int) -> None:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            await self._consume_write_quota(connection, scope, "consolidation", limit)

    async def set_background_consolidation(self, scope: MemoryScope, enabled: bool) -> None:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            if enabled:
                statement = """
                    INSERT INTO memory_consolidation_opt_in (tenant_id, user_id, agent_id)
                    VALUES (:tenant_id, :user_id, :agent_id)
                    ON CONFLICT DO NOTHING
                """
            else:
                statement = """
                    DELETE FROM memory_consolidation_opt_in
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                """
            changed = await connection.execute(
                text(statement + " RETURNING agent_id"), scope.model_dump()
            )
            if changed.scalar_one_or_none() is not None:
                action = "consolidation_enabled" if enabled else "consolidation_disabled"
                await self._audit(connection, scope, action, scope.agent_id)

    async def discover_consolidation_threads(self, scope: MemoryScope) -> list[str]:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    """
                    SELECT thread_id FROM memory_event e
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND source='user' AND NOT prohibited_from_memory AND redacted_at IS NULL
                      AND occurred_at <= now()
                    GROUP BY thread_id
                    HAVING count(*) >= 2
                    ORDER BY max(occurred_at) DESC, thread_id
                    LIMIT 20
                    """
                ),
                scope.model_dump(),
            )
            return list(rows.scalars())

    async def discover_background_consolidation_batches(
        self, *, embedding_model: str | None = None, embedding_dimensions: int | None = None,
    ) -> list[tuple[MemoryScope, list[str]]]:
        if self.embedding_use_pgvector and embedding_model is not None:
            bounded_vectors = f"""
                SELECT recent.*, CAST(recent.embedding AS vector) AS native_embedding
                FROM recent_vectors recent
                WHERE position<=32 AND NOT (recent.embedding && {_NONFINITE_REAL_VALUES})
            """
            score = "1 - cosine_distance(a.native_embedding, b.native_embedding)"
        else:
            bounded_vectors = """
                SELECT recent.*, norms.squared_norm
                FROM recent_vectors recent
                CROSS JOIN LATERAL (
                    SELECT sum(value::double precision * value) AS squared_norm
                    FROM unnest(recent.embedding) AS components(value)
                ) norms
                WHERE position<=32 AND norms.squared_norm>0
            """
            score = """(
                SELECT sum(x::double precision * y) / sqrt(a.squared_norm * b.squared_norm)
                FROM unnest(a.embedding, b.embedding) AS pairs(x,y)
            )"""
        async with self.engine.connect() as connection:
            rows = await connection.execute(text(f"""
                WITH eligible_evidence AS (
                    SELECT DISTINCT e.tenant_id, e.user_id, e.agent_id, e.thread_id,
                           e.id, e.occurred_at, m.subject_key, m.id AS memory_id,
                           m.updated_at AS memory_updated_at
                    {_BACKGROUND_CONSOLIDATION_FROM}
                    JOIN memory_evidence ev ON ev.event_id=e.id
                    JOIN memory_item m ON m.id=ev.memory_id
                      AND (m.tenant_id, m.user_id, m.agent_id)=(e.tenant_id, e.user_id, e.agent_id)
                    {_BACKGROUND_CONSOLIDATION_FILTER}
                      AND m.status='active'
                      AND m.sensitivity IN ('low','medium') AND cardinality(m.poisoning_flags)=0
                      AND (m.valid_from IS NULL OR m.valid_from<=now())
                      AND (m.valid_to IS NULL OR m.valid_to>now())
                      AND (m.expires_at IS NULL OR m.expires_at>now())
                ), grouped_events AS (
                    SELECT e.tenant_id, e.user_id, e.agent_id, e.thread_id,
                           e.id, e.occurred_at, e.thread_id AS group_key, false AS cross_thread
                    {_BACKGROUND_CONSOLIDATION_EVENTS}
                    UNION ALL
                    SELECT DISTINCT tenant_id, user_id, agent_id, thread_id,
                           id, occurred_at, subject_key, true
                    FROM eligible_evidence WHERE subject_key IS NOT NULL
                ), event_vectors AS (
                    SELECT DISTINCT ON (evidence.id) evidence.*, v.embedding
                    FROM eligible_evidence evidence
                    JOIN memory_embedding v ON v.memory_id=evidence.memory_id
                    WHERE v.model=:embedding_model AND v.dimensions=:embedding_dimensions
                    ORDER BY evidence.id, evidence.memory_updated_at DESC, evidence.memory_id
                ), recent_vectors AS (
                    SELECT *, row_number() OVER (
                        PARTITION BY tenant_id, user_id, agent_id
                        ORDER BY occurred_at DESC, id DESC
                    ) AS position
                    FROM event_vectors
                ), bounded_vectors AS MATERIALIZED (
                    {bounded_vectors}
                ), ranked AS (
                    SELECT *, row_number() OVER (
                        PARTITION BY tenant_id, user_id, agent_id, cross_thread, group_key
                        ORDER BY occurred_at DESC, id DESC
                    ) AS position FROM grouped_events
                ), batches AS (
                    SELECT tenant_id, user_id, agent_id,
                           array_agg(id ORDER BY id) AS source_ids, max(occurred_at) AS latest
                    FROM ranked WHERE position<=8
                    GROUP BY tenant_id, user_id, agent_id, cross_thread, group_key
                    HAVING count(*)>=2 AND (NOT cross_thread OR count(DISTINCT thread_id)>=2)
                    UNION ALL
                    SELECT a.tenant_id, a.user_id, a.agent_id,
                           ARRAY[a.id,b.id], greatest(a.occurred_at,b.occurred_at)
                    FROM bounded_vectors a JOIN bounded_vectors b
                      USING (tenant_id, user_id, agent_id)
                    CROSS JOIN LATERAL (
                        -- Event IDs are globally unique, so the pair identifies the source batch.
                        SELECT CASE WHEN ARRAY[a.id,b.id] NOT IN (
                            SELECT r.source_ids FROM memory_consolidation_run r
                            WHERE cardinality(r.source_ids)=2 AND (r.retry_at IS NULL OR r.retry_at>now())
                        ) THEN {score} END AS score
                    ) similarity
                    WHERE a.id<b.id
                      AND a.thread_id<>b.thread_id AND a.memory_id<>b.memory_id
                      AND (a.subject_key IS NULL OR a.subject_key IS DISTINCT FROM b.subject_key)
                      AND similarity.score BETWEEN 0.9 AND 1.000001
                )
                SELECT b.tenant_id, b.user_id, b.agent_id, b.source_ids
                FROM batches b
                WHERE NOT EXISTS (
                    SELECT 1 FROM memory_consolidation_run r
                    WHERE (r.tenant_id, r.user_id, r.agent_id)=(b.tenant_id, b.user_id, b.agent_id)
                      AND r.source_ids=b.source_ids AND (r.retry_at IS NULL OR r.retry_at>now())
                )
                GROUP BY b.tenant_id, b.user_id, b.agent_id, b.source_ids
                ORDER BY min(b.latest), b.tenant_id, b.user_id, b.agent_id, b.source_ids
                LIMIT 20
            """), {"embedding_model": embedding_model, "embedding_dimensions": embedding_dimensions})
            return [
                (MemoryScope.model_validate(row), [str(value) for value in row["source_ids"]])
                for row in rows.mappings()
            ]

    async def discover_consolidation_sources(self, scope: MemoryScope, thread_id: str) -> list[str]:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    """
                    SELECT id FROM memory_event
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND thread_id=:thread_id AND source='user'
                      AND NOT prohibited_from_memory AND redacted_at IS NULL
                      AND occurred_at <= now()
                    ORDER BY occurred_at DESC, id DESC LIMIT 8
                    """
                ),
                {**scope.model_dump(), "thread_id": thread_id},
            )
            return [str(event_id) for event_id in rows.scalars()]

    @staticmethod
    def background_source_digest(event_ids: Sequence[str]) -> str:
        canonical_ids = sorted({str(UUID(event_id)) for event_id in event_ids})
        if not 2 <= len(canonical_ids) <= 8:
            raise ValueError("consolidation requires two to eight distinct events")
        return hashlib.sha256(",".join(canonical_ids).encode()).hexdigest()

    async def list_background_consolidation_drafts(
        self, scope: MemoryScope, *, cursor: str = "", limit: int = 20,
    ) -> BackgroundConsolidationDraftPage:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            result = await connection.execute(
                text("""
                    SELECT source_digest, drafts FROM memory_consolidation_run
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND drafts <> '[]'::jsonb
                      AND EXISTS (
                          SELECT 1 FROM jsonb_array_elements(drafts) AS candidate
                          WHERE candidate->>'expires_at' IS NULL
                             OR (candidate->>'expires_at')::timestamptz>now()
                      )
                      AND source_digest > :cursor
                    ORDER BY source_digest LIMIT :limit
                """),
                {**scope.model_dump(), "cursor": cursor, "limit": limit + 1},
            )
            rows = result.mappings().all()
            return BackgroundConsolidationDraftPage(
                batches=[BackgroundConsolidationDraftBatch.model_validate(row) for row in rows[:limit]],
                next_cursor=rows[limit - 1]["source_digest"] if len(rows) > limit else None,
            )

    async def edit_background_consolidation_draft(
        self, scope: MemoryScope, source_digest: str, ordinal: int,
        original: MemoryCandidate, statement: str,
    ) -> MemoryCandidate:
        revised = original.model_copy(update={"statement": statement})
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            result = await connection.execute(
                text("""
                    UPDATE memory_consolidation_run
                    SET drafts=jsonb_set(drafts, ARRAY[CAST(:ordinal AS text)], CAST(:revised AS jsonb))
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND source_digest=:digest
                      AND drafts->CAST(:ordinal AS integer)=CAST(:original AS jsonb)
                    RETURNING source_digest
                """),
                {
                    **scope.model_dump(), "digest": source_digest, "ordinal": ordinal,
                    "original": original.model_dump_json(), "revised": revised.model_dump_json(),
                },
            )
            if result.scalar_one_or_none() is None:
                raise MemorySourcesChanged()
            if statement != original.statement:
                await self._audit(connection, scope, "consolidation_draft_edited", source_digest)
        return revised

    async def dismiss_background_consolidation_drafts(
        self, scope: MemoryScope, source_digest: str,
    ) -> None:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            dismissed = await connection.execute(
                text("""
                    UPDATE memory_consolidation_run SET drafts='[]'::jsonb
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND source_digest=:digest AND drafts <> '[]'::jsonb
                    RETURNING source_digest
                """),
                {**scope.model_dump(), "digest": source_digest},
            )
            if dismissed.scalar_one_or_none() is not None:
                await self._audit(connection, scope, "consolidation_dismissed", source_digest)

    async def background_consolidation_completed(
        self, scope: MemoryScope, event_ids: Sequence[str]
    ) -> bool:
        async with self.engine.connect() as connection:
            result = await connection.execute(
                text("""
                    SELECT EXISTS (
                        SELECT 1 FROM memory_consolidation_run
                        WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                          AND source_digest=:digest AND retry_at IS NULL
                    )
                """),
                {**scope.model_dump(), "digest": self.background_source_digest(event_ids)},
            )
            return result.scalar_one()

    async def complete_background_consolidation(
        self, scope: MemoryScope, event_ids: Sequence[str],
        *, drafts: Sequence[MemoryCandidate] = (), retry: bool = False,
        retry_after_seconds: int = 0,
    ) -> bool:
        digest = self.background_source_digest(event_ids)
        ids = sorted({UUID(event_id) for event_id in event_ids})
        if len(drafts) > 3 or any(
            not 2 <= len(set(draft.source_event_ids)) <= len(ids)
            or not set(draft.source_event_ids).issubset(str(event_id) for event_id in ids)
            or draft.proposed_layer not in (MemoryLayer.EPISODIC, MemoryLayer.PROCEDURAL)
            for draft in drafts
        ):
            raise ValueError("invalid background consolidation drafts")
        async with self.engine.begin() as connection:
            result = await connection.execute(
                text(f"""
                    INSERT INTO memory_consolidation_run
                        (tenant_id, user_id, agent_id, source_digest, drafts, source_ids, retry_at)
                    SELECT :tenant_id, :user_id, :agent_id, :digest, CAST(:drafts AS jsonb),
                           CAST(:ids AS uuid[]),
                           CASE WHEN :retry THEN now() + make_interval(
                               secs => GREATEST(600, :retry_after_seconds)
                           ) END
                    WHERE :source_count = (
                        SELECT count(*) FROM (
                            SELECT e.id
                            {_BACKGROUND_CONSOLIDATION_EVENTS}
                              AND e.tenant_id=:tenant_id AND e.user_id=:user_id
                              AND e.agent_id=:agent_id AND e.id=ANY(CAST(:ids AS uuid[]))
                            ORDER BY e.id FOR UPDATE OF e FOR KEY SHARE OF consent
                        ) eligible
                    )
                    ON CONFLICT (tenant_id, user_id, agent_id, source_digest) DO UPDATE
                    SET drafts=EXCLUDED.drafts, retry_at=EXCLUDED.retry_at
                    WHERE memory_consolidation_run.retry_at IS NOT NULL
                    RETURNING source_digest
                """),
                {
                    **scope.model_dump(), "digest": digest, "ids": ids, "source_count": len(ids),
                    "drafts": json.dumps([draft.model_dump(mode="json") for draft in drafts]),
                    "retry": retry, "retry_after_seconds": retry_after_seconds,
                },
            )
            return result.scalar_one_or_none() is not None

    async def consolidation_events(
        self, scope: MemoryScope, event_ids: list[str], *, background: bool = False
    ) -> list[tuple[str, InteractionEvent]]:
        ids = sorted(set(event_ids))
        if not 2 <= len(ids) <= 8:
            raise ValueError("consolidation requires two to eight distinct events")
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    """
                    SELECT id, tenant_id, user_id, agent_id, thread_id, idempotency_key,
                           source, content, occurred_at, occurred_utc_offset_seconds, metadata, ciphertext
                    FROM memory_event
                    WHERE id=ANY(CAST(:ids AS uuid[]))
                      AND tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND source='user' AND prohibited_from_memory=false AND redacted_at IS NULL
                      AND occurred_at <= now()
                      AND (NOT :background OR EXISTS (
                          SELECT 1 FROM memory_consolidation_opt_in consent
                          WHERE consent.tenant_id=memory_event.tenant_id
                            AND consent.user_id=memory_event.user_id
                            AND consent.agent_id=memory_event.agent_id
                            AND consent.enabled_at <= memory_event.background_eligible_at
                      ))
                    ORDER BY occurred_at, id
                    """
                ),
                {"ids": ids, "background": background, **scope.model_dump()},
            )
            events = [
                (str(row["id"]), InteractionEvent.model_validate(
                    self._event_payload(str(row["id"]), row)
                ))
                for row in rows.mappings()
            ]
        if len(events) != len(ids):
            raise NotFoundError("consolidation sources")
        return events

    async def record_event(self, event: InteractionEvent) -> RecordReceipt:
        canonical_payload = json.dumps(
            {
                "thread_id": event.thread_id,
                "source": event.source.value,
                "content": event.content,
                "occurred_at": event.occurred_at.isoformat(),
                "metadata": event.metadata,
                **({"prohibit_memory": True} if event.prohibit_memory else {}),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        payload_hash = hashlib.sha256(canonical_payload.encode()).hexdigest()
        event_id = str(uuid4())
        opted_out = explicitly_opts_out(event)
        extraction_allowed = (
            event.source is EventSource.USER and event.allow_memory_extraction and not opted_out
        )
        params = {
            **event.model_dump(mode="json"),
            "id": event_id,
            "payload_hash": payload_hash,
            "opted_out": opted_out,
            "extraction_allowed": extraction_allowed,
            "utc_offset": int(event.occurred_at.utcoffset().total_seconds()),
            "metadata": json.dumps(event.metadata, ensure_ascii=False),
            "ciphertext": None,
            "ciphertext_key_id": None,
        }
        if self.event_cipher is not None:
            params.update(
                content="",
                metadata="{}",
                ciphertext=self.event_cipher.encrypt(event_id, event.content, event.metadata),
                ciphertext_key_id=self.event_cipher.key_id,
            )
        async with self.engine.begin() as connection:
            await self._set_scope(connection, event_scope(event))
            inserted = await connection.execute(
                text(
                    """
                    INSERT INTO memory_event (
                        id, tenant_id, user_id, agent_id, thread_id, idempotency_key,
                        payload_hash, source, content, occurred_at, occurred_utc_offset_seconds, metadata,
                        ciphertext, ciphertext_key_id, prohibited_from_memory, background_eligible_at
                    ) VALUES (
                        :id, :tenant_id, :user_id, :agent_id, :thread_id, :idempotency_key,
                        :payload_hash, :source, :content, :occurred_at, :utc_offset, CAST(:metadata AS jsonb),
                        :ciphertext, :ciphertext_key_id, :opted_out,
                        CASE WHEN :extraction_allowed THEN clock_timestamp() END
                    )
                    ON CONFLICT (tenant_id, user_id, agent_id, idempotency_key) DO NOTHING
                    RETURNING id
                    """
                ),
                params,
            )
            row = inserted.mappings().first()
            if row:
                quota_at_threshold = await self._consume_write_quota(
                    connection,
                    event_scope(event),
                    "event",
                    self.event_write_limit_per_minute,
                )
                extraction_status = "not_applicable"
                if extraction_allowed:
                    await connection.execute(
                        text(
                            """
                            INSERT INTO memory_outbox (
                                event_id, tenant_id, user_id, agent_id, kind, status, traceparent, tracestate
                            ) VALUES (
                                :event_id, :tenant_id, :user_id, :agent_id, 'extract', 'pending', :traceparent, :tracestate
                            )
                            """
                        ),
                        {"event_id": row["id"], **event_scope(event).model_dump(),
                         "traceparent": current_traceparent(),
                         "tracestate": current_tracestate() if self.queue_tracestate else None},
                    )
                    extraction_status = "pending"
                elif event.source is EventSource.USER:
                    extraction_status = "disabled"
                receipt = RecordReceipt(
                    event_id=str(row["id"]),
                    recorded=True,
                    duplicate=False,
                    extraction_status=extraction_status,
                )

            else:
                existing = await connection.execute(
                    text(
                        """
                        SELECT id, payload_hash FROM memory_event
                        WHERE tenant_id=:tenant_id AND user_id=:user_id
                          AND agent_id=:agent_id AND idempotency_key=:idempotency_key
                        """
                    ),
                    params,
                )
                prior = existing.mappings().one()
                if prior["payload_hash"] != payload_hash:
                    raise IdempotencyConflictError(event.idempotency_key)
                job = await connection.execute(
                    text(
                        """
                        SELECT status FROM memory_outbox
                        WHERE event_id=:event_id ORDER BY id DESC LIMIT 1
                        """
                    ),
                    {"event_id": prior["id"]},
                )
                return RecordReceipt(
                    event_id=str(prior["id"]),
                    recorded=False,
                    duplicate=True,
                    extraction_status=job.scalar_one_or_none() or "disabled_or_not_applicable",
                )
        if quota_at_threshold:
            _WRITE_QUOTA_PRESSURE.labels(operation="event").inc()
        return receipt

    async def event_processing_status(
        self, scope: MemoryScope, event_id: str
    ) -> EventProcessingStatus:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            result = await connection.execute(
                text(
                    """
                    SELECT e.id,
                           COALESCE(o.status, 'disabled_or_not_applicable') AS status,
                           COALESCE(o.attempts, 0) AS attempts,
                           o.error_code,
                           COALESCE(o.completed_at, o.locked_at, o.created_at, e.recorded_at)
                             AS updated_at
                    FROM memory_event e
                    LEFT JOIN LATERAL (
                        SELECT status, attempts, error_code, completed_at, locked_at, created_at
                        FROM memory_outbox WHERE event_id=e.id ORDER BY id DESC LIMIT 1
                    ) o ON true
                    WHERE e.id=:event_id AND e.tenant_id=:tenant_id
                      AND e.user_id=:user_id AND e.agent_id=:agent_id
                    """
                ),
                {"event_id": event_id, **scope.model_dump()},
            )
            row = result.mappings().first()
            if not row:
                raise NotFoundError(event_id)
            return EventProcessingStatus(
                event_id=str(row["id"]),
                extraction_status=row["status"],
                attempts=row["attempts"],
                error_code=row["error_code"],
                updated_at=row["updated_at"],
            )

    async def claim_next_extraction(self) -> EventJob | None:
        async with self.engine.begin() as connection:
            claimed = await connection.execute(
                text(
                    """
                    WITH picked AS (
                        SELECT id FROM memory_outbox
                        WHERE kind='extract' AND attempts < 5
                          AND (
                            (status IN ('pending','retry') AND available_at <= now())
                            OR (status='processing' AND locked_at < now() - interval '5 minutes')
                          )
                        ORDER BY id
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE memory_outbox o
                    SET status='processing', locked_at=now(), attempts=o.attempts + 1
                    FROM picked
                    WHERE o.id=picked.id
                    RETURNING o.id, o.event_id, o.attempts, o.traceparent,
                              CASE WHEN :queue_tracestate AND o.created_at > now() - interval '24 hours'
                                   THEN o.tracestate END AS tracestate
                    """
                ),
                {"queue_tracestate": self.queue_tracestate},
            )
            job = claimed.mappings().first()
            if not job:
                return None
            result = await connection.execute(
                text(
                    """
                    SELECT tenant_id, user_id, agent_id, thread_id, idempotency_key,
                           source, content, occurred_at, occurred_utc_offset_seconds, metadata, ciphertext,
                           prohibited_from_memory, redacted_at
                    FROM memory_event WHERE id=:event_id
                    """
                ),
                {"event_id": job["event_id"]},
            )
            event = result.mappings().one()
        if event["prohibited_from_memory"] or event["redacted_at"] is not None:
            await self.fail_extraction(
                job["id"], job["attempts"], "source_unavailable", terminal=True
            )
            return None
        event_id = str(job["event_id"])
        try:
            payload = InteractionEvent.model_validate(self._event_payload(event_id, event))
        except (EventPayloadUnreadable, ValueError):
            await self.fail_extraction(job["id"], job["attempts"], "EventPayloadUnreadable")
            raise EventPayloadUnreadable("could not decode extraction event") from None
        return EventJob(
            job_id=job["id"], event_id=event_id, attempts=job["attempts"], event=payload,
            traceparent=job["traceparent"],
            tracestate=job["tracestate"],
        )

    def _event_payload(self, event_id: str, row: Any) -> dict[str, Any]:
        payload = dict(row)
        utc_offset = payload.pop("occurred_utc_offset_seconds", None)
        if utc_offset is not None:
            payload["occurred_at"] = payload["occurred_at"].astimezone(
                timezone(timedelta(seconds=utc_offset))
            )
        ciphertext = payload.pop("ciphertext")
        if ciphertext is not None:
            if self.event_cipher is None:
                raise EventPayloadUnreadable("event encryption key is unavailable")
            try:
                payload.update(self.event_cipher.decrypt(event_id, ciphertext))
            except (InvalidTag, ValueError):
                raise EventPayloadUnreadable("could not decode event payload") from None
        return payload

    async def store_candidates(
        self,
        event_id: str,
        event: InteractionEvent,
        candidates: list[MemoryCandidate],
        policy_version: str,
        status: str = "active",
        decisions: list[CandidateDecision] | None = None,
        *,
        job: EventJob | None = None,
    ) -> list[str]:
        scope = event_scope(event)
        stored: list[str] = []
        stored_by_fingerprint: dict[tuple[MemoryLayer, str], str] = {}
        rejected_fingerprints: set[tuple[MemoryLayer, str]] = set()
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            source = await connection.execute(
                text(
                    """
                    SELECT prohibited_from_memory, redacted_at, occurred_at,
                           occurred_utc_offset_seconds FROM memory_event
                    WHERE id=:event_id AND tenant_id=:tenant_id AND user_id=:user_id
                      AND agent_id=:agent_id
                    FOR UPDATE
                    """
                ),
                {"event_id": event_id, **scope.model_dump()},
            )
            source_row = source.mappings().first()
            if (
                source_row is None or source_row["prohibited_from_memory"]
                or source_row["redacted_at"] is not None
            ):
                return []
            if job is not None:
                lease = await connection.execute(
                    text(
                        "SELECT id FROM memory_outbox WHERE id=:id AND event_id=:event_id "
                        "AND status='processing' AND attempts=:attempts FOR UPDATE"
                    ),
                    {"id": job.job_id, "event_id": event_id, "attempts": job.attempts},
                )
                if lease.first() is None:
                    return []
            conflict_subjects = {
                candidate.subject_key
                for candidate in candidates
                if candidate.subject_key
            } if status == "active" and event.source is EventSource.USER else set()
            # Model output order varies across workers; acquire subject locks before writing rows.
            for subject_key in sorted(conflict_subjects):
                await self._lock_subject(connection, scope, subject_key)
            for candidate in candidates:
                conflict_eligible = candidate.subject_key in conflict_subjects
                fingerprint = _candidate_fingerprint(candidate)
                key = (candidate.proposed_layer, fingerprint)
                if candidate.proposed_layer is MemoryLayer.EPISODIC:
                    period = _relative_period(candidate.statement)
                    if period is not None:
                        fingerprint = await self._relative_episode_fingerprint(
                            connection, scope, fingerprint, event_id, source_row["occurred_at"],
                            source_row["occurred_utc_offset_seconds"],
                            period=period,
                        )
                memory_id = str(uuid4())
                observation = candidate.affect
                if (
                    candidate.proposed_layer is not MemoryLayer.WORKING
                    or (observation and observation.observed_at != source_row["occurred_at"])
                ):
                    observation = None
                affect = observation.model_dump_json() if observation is not None else None
                row = await connection.execute(
                    text(
                        """
                        INSERT INTO memory_item (
                            id, tenant_id, user_id, agent_id, statement, layer, kind,
                            status, confidence, policy_version, valid_from, valid_to,
                            expires_at, fingerprint, future_utility, durability, affect,
                            subject_key, sensitivity, poisoning_flags
                        ) VALUES (
                            :id, :tenant_id, :user_id, :agent_id, :statement, :layer, :kind,
                            :status, :confidence, :policy_version, :valid_from, :valid_to,
                            :expires_at, :fingerprint, :future_utility, :durability,
                            CAST(:affect AS jsonb), :subject_key, :sensitivity,
                            CAST(:poisoning_flags AS text[])
                        )
                        ON CONFLICT (tenant_id, user_id, agent_id, layer, fingerprint)
                        WHERE fingerprint IS NOT NULL
                        DO UPDATE SET
                            confidence=GREATEST(memory_item.confidence, EXCLUDED.confidence),
                            expires_at=GREATEST(memory_item.expires_at, EXCLUDED.expires_at),
                            status=CASE
                                WHEN memory_item.status='quarantined'
                                  AND EXCLUDED.status='active' THEN 'active'
                                WHEN memory_item.layer='L1' AND memory_item.status='expired'
                                  AND EXCLUDED.status='active'
                                  AND EXCLUDED.expires_at > now() THEN 'active'
                                ELSE memory_item.status
                            END,
                            subject_key=COALESCE(memory_item.subject_key, EXCLUDED.subject_key),
                            affect=COALESCE(memory_item.affect, EXCLUDED.affect),
                            sensitivity=CASE
                                WHEN array_position(ARRAY['low','medium','high','secret'], EXCLUDED.sensitivity)
                                   > array_position(ARRAY['low','medium','high','secret'], memory_item.sensitivity)
                                THEN EXCLUDED.sensitivity ELSE memory_item.sensitivity
                            END,
                            poisoning_flags=EXCLUDED.poisoning_flags,
                            updated_at=now()
                        WHERE memory_item.status NOT IN ('deleting','rejected')
                        RETURNING id, status, affect IS NOT NULL AS has_affect
                        """
                    ),
                    {
                        "id": memory_id,
                        "statement": candidate.statement,
                        "layer": candidate.proposed_layer.value,
                        "kind": candidate.kind,
                        "confidence": candidate.confidence,
                        "policy_version": policy_version,
                        "status": status,
                        "valid_from": candidate.valid_from,
                        "valid_to": candidate.valid_to,
                        "expires_at": candidate.expires_at,
                        "fingerprint": fingerprint,
                        "future_utility": candidate.future_utility,
                        "durability": candidate.durability,
                        "affect": affect,
                        "subject_key": candidate.subject_key,
                        "sensitivity": candidate.sensitivity,
                        "poisoning_flags": candidate.poisoning_flags,
                        **scope.model_dump(),
                    },
                )
                item = row.mappings().one_or_none()
                if item is None:
                    existing = await connection.execute(
                        text(
                            """
                            SELECT status FROM memory_item
                            WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                              AND layer=:layer AND fingerprint=:fingerprint
                            """
                        ),
                        {**scope.model_dump(), "layer": candidate.proposed_layer.value,
                         "fingerprint": fingerprint},
                    )
                    if existing.scalar_one_or_none() == "rejected":
                        rejected_fingerprints.add(key)
                        continue
                    raise MemoryDeletionInProgress()
                stored_id = str(item["id"])
                stored_by_fingerprint[key] = stored_id
                await connection.execute(
                    text(
                        """
                        INSERT INTO memory_evidence (memory_id, event_id, working_expires_at)
                        VALUES (:memory_id, :event_id, :working_expires_at)
                        ON CONFLICT DO NOTHING
                        """
                    ),
                    {"memory_id": stored_id, "event_id": event_id,
                     "working_expires_at": candidate.expires_at if candidate.proposed_layer is MemoryLayer.WORKING else None},
                )
                await self._audit(connection, scope, "automatic_memory", stored_id)
                if observation is not None:
                    await connection.execute(
                        text(
                            """
                            INSERT INTO memory_affect_observation (
                                memory_id, event_id, affect, observed_at, expires_at
                            ) VALUES (:memory_id, :event_id, CAST(:affect AS jsonb),
                                      :observed_at, :expires_at)
                            ON CONFLICT DO NOTHING
                            """
                        ),
                        {
                            "memory_id": stored_id, "event_id": event_id,
                            "affect": affect,
                            "observed_at": observation.observed_at,
                            "expires_at": candidate.expires_at,
                        },
                    )
                if item["has_affect"]:
                    await self._sync_working_affect(connection, scope, [stored_id])
                if conflict_eligible and item["status"] == "active" and await self._link_unresolved_conflicts(
                    connection,
                    scope,
                    stored_id,
                    candidate.subject_key or "",
                    candidate.statement,
                    candidate.confidence,
                ):
                    await self._audit(connection, scope, "conflict_detected", stored_id)
                stored.append(stored_id)
            for ordinal, candidate_decision in enumerate(decisions or []):
                candidate = candidate_decision.candidate
                key = (candidate.proposed_layer, _candidate_fingerprint(candidate))
                outcome = candidate_decision.outcome
                reason = candidate_decision.reason
                if key in rejected_fingerprints and outcome != "rejected":
                    outcome, reason = "rejected", "previously_rejected"
                await connection.execute(
                    text(
                        """
                        INSERT INTO memory_candidate_decision (
                            id, tenant_id, user_id, agent_id, event_id,
                            candidate_ordinal, kind, proposed_layer, subject_key,
                            sensitivity, poisoning_flags, outcome, reason,
                            policy_version, stored_memory_id
                        ) VALUES (
                            :id, :tenant_id, :user_id, :agent_id, :event_id,
                            :candidate_ordinal, :kind, :proposed_layer, :subject_key,
                            :sensitivity, CAST(:poisoning_flags AS text[]), :outcome,
                            :reason, :policy_version, CAST(:stored_memory_id AS uuid)
                        )
                        ON CONFLICT (event_id, candidate_ordinal) DO NOTHING
                        """
                    ),
                    {
                        "id": str(uuid4()),
                        "event_id": event_id,
                        "candidate_ordinal": ordinal,
                        "kind": "redacted" if outcome == "rejected" else candidate.kind,
                        "proposed_layer": candidate.proposed_layer.value,
                        "subject_key": (
                            None if outcome == "rejected" else candidate.subject_key
                        ),
                        "sensitivity": candidate.sensitivity,
                        "poisoning_flags": (
                            [] if outcome == "rejected" else candidate.poisoning_flags
                        ),
                        "outcome": outcome,
                        "reason": reason,
                        "policy_version": policy_version,
                        "stored_memory_id": (
                            None if outcome == "rejected" else stored_by_fingerprint.get(key)
                        ),
                        **scope.model_dump(),
                    },
                )
        return stored

    @staticmethod
    async def _relative_episode_fingerprint(
        connection: AsyncConnection, scope: MemoryScope, original: str,
        event_id: str, occurred_at: datetime, offset_seconds: int | None, *, period: str,
    ) -> str:
        local_day = (
            occurred_at.astimezone(timezone(timedelta(seconds=offset_seconds))).date()
            if offset_seconds is not None else None
        )
        local_period = _period_start(local_day, period) if local_day is not None else None
        # Keep legacy IDs for replays and when every old source proves the same local period.
        legacy = await connection.scalar(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM memory_item m
                    WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id AND m.agent_id=:agent_id
                      AND m.layer='L2' AND m.fingerprint=:original
                      AND EXISTS (
                        SELECT 1 FROM memory_evidence e
                        JOIN memory_event source ON source.id=e.event_id
                        WHERE e.memory_id=m.id
                        HAVING bool_or(e.event_id=:event_id)
                            OR (CAST(:local_period AS date) IS NOT NULL AND bool_and(
                                source.occurred_utc_offset_seconds
                                    IS NOT DISTINCT FROM CAST(:offset_seconds AS integer)
                                AND date_trunc(:period, source.occurred_at AT TIME ZONE 'UTC'
                                    + make_interval(secs => source.occurred_utc_offset_seconds)
                                )::date IS NOT DISTINCT FROM CAST(:local_period AS date)
                            ))
                      )
                )
                """
            ),
            {**scope.model_dump(), "original": original, "event_id": event_id,
             "local_period": local_period, "offset_seconds": offset_seconds, "period": period},
        )
        if legacy:
            return original
        source_key = str(event_id) if local_period is None else f"{local_period}\0{offset_seconds}"
        return hashlib.sha256(f"relative-episode\0{original}\0{source_key}".encode()).hexdigest()

    async def renew_extraction_lease(self, job_id: int, attempts: int) -> bool:
        async with self.engine.begin() as connection:
            result = await connection.execute(
                text("""
                    UPDATE memory_outbox SET locked_at=clock_timestamp()
                    WHERE id=:id AND status='processing' AND attempts=:attempts
                      AND locked_at >= clock_timestamp() - interval '5 minutes'
                    RETURNING id
                """),
                {"id": job_id, "attempts": attempts},
            )
            return result.scalar_one_or_none() is not None

    async def complete_extraction(self, job_id: int, attempts: int) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    UPDATE memory_outbox
                    SET status='completed', completed_at=now(), locked_at=NULL, error_code=NULL, tracestate=NULL
                    WHERE id=:id AND status='processing' AND attempts=:attempts
                    """
                ),
                {"id": job_id, "attempts": attempts},
            )

    async def fail_extraction(
        self, job_id: int, attempts: int, error_code: str, *, terminal: bool = False,
        retry_after_seconds: int = 0,
    ) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    UPDATE memory_outbox
                    SET status=CASE WHEN :terminal OR attempts >= 5 THEN 'failed' ELSE 'retry' END,
                        tracestate=CASE WHEN :terminal OR attempts >= 5 THEN NULL ELSE tracestate END,
                        available_at=now() + make_interval(secs => GREATEST(
                            LEAST(300, attempts * attempts), :retry_after_seconds
                        )),
                        locked_at=NULL,
                        completed_at=CASE WHEN :terminal OR attempts >= 5 THEN now() ELSE NULL END,
                        error_code=:error_code
                    WHERE id=:id AND status='processing' AND attempts=:attempts
                    """
                ),
                {"id": job_id, "attempts": attempts,
                 "error_code": error_code[:120], "terminal": terminal,
                 "retry_after_seconds": retry_after_seconds},
            )

    async def execute_command_idempotent(
        self,
        command: MemoryCommand,
        key: str,
        payload_hash: str,
        policy_version: str,
        *,
        background_draft: tuple[str, int, MemoryCandidate] | None = None,
    ) -> CommandReceipt:
        scope = command.scope
        quota_at_threshold = False
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            inserted = await connection.execute(
                text(
                    """
                    INSERT INTO command_dedup (
                        tenant_id, user_id, agent_id, idempotency_key, payload_hash, status
                    ) VALUES (
                        :tenant_id, :user_id, :agent_id, :key, :payload_hash, 'processing'
                    )
                    ON CONFLICT (tenant_id, user_id, agent_id, idempotency_key) DO NOTHING
                    RETURNING idempotency_key
                    """
                ),
                {**scope.model_dump(), "key": key, "payload_hash": payload_hash},
            )
            if not inserted.first():
                prior = await connection.execute(
                    text(
                        """
                        SELECT payload_hash, receipt FROM command_dedup
                        WHERE tenant_id=:tenant_id AND user_id=:user_id
                          AND agent_id=:agent_id AND idempotency_key=:key
                        """
                    ),
                    {**scope.model_dump(), "key": key},
                )
                row = prior.mappings().one()
                if row["payload_hash"] != payload_hash:
                    raise IdempotencyConflictError(key)
                return CommandReceipt.model_validate(row["receipt"])

            # Keep privacy controls available after the memory creation quota is exhausted.
            if not isinstance(command, ForgetCommand | DoNotRememberCommand):
                quota_at_threshold = await self._consume_write_quota(
                    connection,
                    scope,
                    "command",
                    self.command_write_limit_per_minute,
                )
            command_id = str(uuid4())
            if isinstance(command, RememberCommand | RememberProcedureCommand):
                supporting_ids = sorted({str(UUID(value)) for value in command.supporting_event_ids})
                if supporting_ids:
                    confirmation_id = str(UUID(command.source_event_id))
                    if confirmation_id in supporting_ids:
                        raise NotFoundError(command.source_event_id)
                    all_ids = sorted([*supporting_ids, confirmation_id])
                    evidence = await connection.execute(
                        text(
                            """
                            SELECT id, source, content, ciphertext FROM memory_event
                            WHERE id=ANY(CAST(:ids AS uuid[]))
                              AND tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                              AND source='user' AND prohibited_from_memory=false
                              AND redacted_at IS NULL
                              AND occurred_at <= now()
                            ORDER BY id FOR UPDATE
                            """
                        ),
                        {"ids": all_ids, **scope.model_dump()},
                    )
                    rows = list(evidence.mappings())
                    if len(rows) != len(all_ids) or any(
                        is_memory_opt_out(
                            row["source"], self._event_payload(str(row["id"]), row)["content"]
                        )
                        for row in rows
                    ):
                        raise NotFoundError(command.source_event_id)
                if background_draft is not None:
                    digest, ordinal, draft = background_draft
                    layer_matches = (
                        isinstance(command, RememberProcedureCommand)
                        and draft.proposed_layer is MemoryLayer.PROCEDURAL
                        and draft.expires_at is None
                    ) or (
                        isinstance(command, RememberCommand)
                        and draft.proposed_layer is MemoryLayer.EPISODIC
                        and draft.expires_at is not None
                        and command.expires_at == draft.expires_at
                    )
                    if (
                        not layer_matches or command.statement != draft.statement
                        or set(supporting_ids) != {str(UUID(value)) for value in draft.source_event_ids}
                    ):
                        raise ValueError("confirmation command does not match background draft")
                    dismissed = await connection.execute(
                        text("""
                            UPDATE memory_consolidation_run SET drafts='[]'::jsonb
                            WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                              AND source_digest=:digest
                              AND drafts -> CAST(:ordinal AS integer) = CAST(:draft AS jsonb)
                            RETURNING source_digest
                        """),
                        {
                            **scope.model_dump(), "digest": digest, "ordinal": ordinal,
                            "draft": draft.model_dump_json(),
                        },
                    )
                    if dismissed.scalar_one_or_none() is None:
                        raise NotFoundError(digest)
                if isinstance(command, RememberProcedureCommand):
                    memory_id = await self._remember_explicit(
                        connection, scope, command.statement, command.source_event_id, policy_version,
                        layer="L4", kind="user_confirmed_procedure", audit_action="remember_procedure",
                        require_user_source=True,
                    )
                elif command.expires_at is None:
                    memory_id = await self._remember(
                        connection, scope, command.statement, command.source_event_id, policy_version,
                        subject_key=command.subject_key,
                    )
                else:
                    await self._require_episode_expiry(connection, command.expires_at)
                    memory_id = await self._remember_explicit(
                        connection, scope, command.statement, command.source_event_id, policy_version,
                        layer="L2", kind="explicit_episode", audit_action="remember",
                        require_user_source=True, expires_at=command.expires_at,
                    )
                for event_id in supporting_ids:
                    await self._add_evidence(connection, memory_id, event_id)
                if supporting_ids:
                    await connection.execute(
                        text(
                            "INSERT INTO memory_dependency (memory_id, event_id) "
                            "VALUES (:memory_id, :event_id) ON CONFLICT DO NOTHING"
                        ),
                        [{"memory_id": memory_id, "event_id": event_id} for event_id in all_ids],
                    )
                receipt = CommandReceipt(
                    command_id=command_id,
                    status="completed",
                    affected_memory_ids=[memory_id],
                )
            elif isinstance(command, CorrectCommand):
                memory_id = await self._correct(
                    connection,
                    scope,
                    command.memory_id,
                    command.replacement,
                    command.source_event_id,
                    policy_version,
                    procedural=False,
                    expires_at=command.expires_at,
                )
                receipt = CommandReceipt(
                    command_id=command_id,
                    status="completed",
                    affected_memory_ids=[command.memory_id, memory_id],
                )
            elif isinstance(command, CorrectProcedureCommand):
                memory_id = await self._correct(
                    connection,
                    scope,
                    command.memory_id,
                    command.replacement,
                    command.source_event_id,
                    policy_version,
                    procedural=True,
                )
                receipt = CommandReceipt(
                    command_id=command_id,
                    status="completed",
                    affected_memory_ids=[command.memory_id, memory_id],
                )
            elif isinstance(command, CancelEpisodeCommand):
                cancelled = await connection.execute(
                    text("""
                        UPDATE memory_item
                        SET status='archived', valid_to=LEAST(valid_to, GREATEST(valid_from, now())), updated_at=now()
                        WHERE id=:memory_id AND tenant_id=:tenant_id AND user_id=:user_id
                          AND agent_id=:agent_id AND layer='L2' AND status='active'
                        RETURNING id
                        """),
                    {**scope.model_dump(), "memory_id": command.memory_id},
                )
                memory_id = cancelled.scalar_one_or_none()
                if memory_id is None:
                    raise NotFoundError(command.memory_id)
                await self._audit(connection, scope, "cancel_episode", str(memory_id))
                receipt = CommandReceipt(
                    command_id=command_id, status="completed", affected_memory_ids=[str(memory_id)],
                )
            elif isinstance(command, ForgetCommand):
                affected, job_id = await self._isolate_memories(
                    connection, scope, command.memory_ids
                )
                receipt = CommandReceipt(
                    command_id=command_id,
                    status="deletion_pending" if job_id else "completed",
                    affected_memory_ids=affected,
                    deletion_job_id=job_id,
                )
            elif isinstance(command, DoNotRememberCommand):
                affected, job_id = await self._prohibit_events(
                    connection, scope, command.event_ids
                )
                receipt = CommandReceipt(
                    command_id=command_id,
                    status="deletion_pending" if job_id else "completed",
                    affected_memory_ids=affected,
                    deletion_job_id=job_id,
                )
            else:
                raise TypeError(f"Unsupported command: {type(command).__name__}")

            await connection.execute(
                text(
                    """
                    UPDATE command_dedup
                    SET status='completed', receipt=CAST(:receipt AS jsonb), completed_at=now()
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND idempotency_key=:key
                    """
                ),
                {
                    **scope.model_dump(),
                    "key": key,
                    "receipt": receipt.model_dump_json(),
                },
            )
        if quota_at_threshold:
            _WRITE_QUOTA_PRESSURE.labels(operation="command").inc()
        return receipt

    async def remember(
        self,
        scope: MemoryScope,
        statement: str,
        source_event_id: str,
        policy_version: str,
    ) -> str:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            return await self._remember(
                connection, scope, statement, source_event_id, policy_version
            )

    async def _remember(
        self,
        connection: AsyncConnection,
        scope: MemoryScope,
        statement: str,
        source_event_id: str,
        policy_version: str,
        *,
        subject_key: str | None = None,
    ) -> str:
        return await self._remember_explicit(
            connection,
            scope,
            statement,
            source_event_id,
            policy_version,
            layer="L3",
            kind="explicit",
            audit_action="remember",
            require_user_source=subject_key is not None,
            subject_key=subject_key,
        )

    async def _remember_explicit(
        self,
        connection: AsyncConnection,
        scope: MemoryScope,
        statement: str,
        source_event_id: str,
        policy_version: str,
        *,
        layer: str,
        kind: str,
        audit_action: str,
        require_user_source: bool,
        expires_at: datetime | None = None,
        subject_key: str | None = None,
    ) -> str:
        memory_id = str(uuid4())
        identity = f"{kind}\0{' '.join(statement.lower().split())}"
        if expires_at is not None:
            identity += f"\0{expires_at.astimezone(UTC).isoformat()}"
        if subject_key is not None:
            identity += f"\0{subject_key}"
        fingerprint = hashlib.sha256(identity.encode()).hexdigest()
        event = await connection.execute(
            text(
                """
                SELECT source, content, ciphertext FROM memory_event
                WHERE id=:event_id AND tenant_id=:tenant_id AND user_id=:user_id
                  AND agent_id=:agent_id AND prohibited_from_memory=false
                  AND redacted_at IS NULL
                  AND (:require_user_source=false OR source='user')
                FOR UPDATE
                """
            ),
            {
                "event_id": source_event_id,
                "require_user_source": require_user_source,
                **scope.model_dump(),
            },
        )
        row = event.mappings().first()
        evidence = self._event_payload(source_event_id, row) if row is not None else None
        if evidence is None or is_memory_opt_out(evidence["source"], evidence["content"]):
            raise NotFoundError(source_event_id)
        if subject_key is not None:
            await self._lock_subject(connection, scope, subject_key)
        result = await connection.execute(
            text(
                """
                INSERT INTO memory_item (
                    id, tenant_id, user_id, agent_id, statement, layer, kind,
                    status, confidence, policy_version, valid_from, fingerprint,
                    future_utility, durability, expires_at, subject_key
                ) VALUES (
                    :id, :tenant_id, :user_id, :agent_id, :statement, :layer,
                    :kind, 'active', 1.0, :policy_version, now(), :fingerprint,
                    'high', CASE WHEN :layer='L2' THEN 'uncertain' ELSE 'stable' END, :expires_at,
                    :subject_key
                )
                ON CONFLICT (tenant_id, user_id, agent_id, layer, fingerprint)
                WHERE fingerprint IS NOT NULL
                DO UPDATE SET
                    status=CASE
                        WHEN memory_item.status IN ('quarantined','rejected') THEN 'active'
                        ELSE memory_item.status
                    END,
                    confidence=CASE
                        WHEN memory_item.status IN ('quarantined','rejected') THEN 1.0
                        ELSE memory_item.confidence
                    END,
                    updated_at=now()
                WHERE memory_item.status <> 'deleting'
                RETURNING id, status
                """
            ),
            {
                "id": memory_id,
                "statement": statement,
                "layer": layer,
                "kind": kind,
                "policy_version": policy_version,
                "fingerprint": fingerprint,
                "expires_at": expires_at,
                "subject_key": subject_key,
                **scope.model_dump(),
            },
        )
        stored = result.mappings().one_or_none()
        if stored is None:
            raise MemoryDeletionInProgress()
        stored_id = str(stored["id"])
        await self._add_evidence(connection, stored_id, source_event_id)
        await self._audit(connection, scope, audit_action, stored_id)
        if subject_key is not None and stored["status"] == "active" and await self._link_unresolved_conflicts(
            connection, scope, stored_id, subject_key, statement, 1.0,
        ):
            await self._audit(connection, scope, "conflict_detected", stored_id)
        return stored_id

    async def correct(
        self,
        scope: MemoryScope,
        memory_id: str,
        replacement: str,
        source_event_id: str,
        policy_version: str,
    ) -> str:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            return await self._correct(
                connection,
                scope,
                memory_id,
                replacement,
                source_event_id,
                policy_version,
                procedural=False,
            )

    @staticmethod
    async def _require_episode_expiry(connection: AsyncConnection, expiry: datetime) -> None:
        valid = await connection.execute(
            text(
                "SELECT CAST(:expiry AS timestamptz) > now() "
                "AND CAST(:expiry AS timestamptz) <= now() + interval '180 days'"
            ),
            {"expiry": expiry},
        )
        if not valid.scalar_one():
            raise InvalidMemoryExpiry()

    async def _correct(
        self,
        connection: AsyncConnection,
        scope: MemoryScope,
        memory_id: str,
        replacement: str,
        source_event_id: str,
        policy_version: str,
        *,
        procedural: bool,
        expires_at: datetime | None = None,
    ) -> str:
        replacement_id = str(uuid4())
        params = {
            "memory_id": memory_id,
            "event_id": source_event_id,
            "procedural": procedural,
            "changes_expiry": expires_at is not None,
            **scope.model_dump(),
        }
        event = await connection.execute(
            text(
                """
                SELECT id, source, content, ciphertext, prohibited_from_memory, redacted_at,
                       occurred_at<=now() AS occurred,
                       id=:event_id AS is_correction
                FROM memory_event
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                  AND (id=:event_id OR id IN (
                    SELECT event_id FROM memory_dependency WHERE memory_id=:memory_id
                  ))
                ORDER BY id
                FOR UPDATE
                """
            ),
            params,
        )
        rows = list(event.mappings())
        row = next((candidate for candidate in rows if candidate["is_correction"]), None)
        if (
            row is None
            or row["redacted_at"] is not None
            or (procedural and row["source"] != "user")
            or (expires_at is not None and (row["source"] != "user" or not row["occurred"]))
            or any(candidate["prohibited_from_memory"] for candidate in rows)
        ):
            raise NotFoundError(memory_id)
        evidence = self._event_payload(source_event_id, row)
        if is_memory_opt_out(evidence["source"], evidence["content"]):
            raise NotFoundError(memory_id)
        subject_key = await self._lock_memory_subject(connection, scope, memory_id)
        owned = await connection.execute(
            text(
                """
                SELECT id, subject_key, layer, expires_at FROM memory_item
                WHERE id=:memory_id AND tenant_id=:tenant_id AND user_id=:user_id
                  AND agent_id=:agent_id AND status='active'
                  AND ((:procedural=true AND layer='L4')
                    OR (:procedural=false AND layer<>'L4'))
                  AND (:changes_expiry=false OR layer='L2')
                FOR UPDATE
                """
            ),
            params,
        )
        owned_row = owned.mappings().first()
        if owned_row is None:
            raise NotFoundError(memory_id)
        if owned_row["subject_key"] != subject_key:
            raise MemorySourcesChanged()
        if expires_at is not None:
            await self._require_episode_expiry(connection, expires_at)
        dependencies = await connection.execute(
            text("SELECT event_id FROM memory_dependency WHERE memory_id=:memory_id"),
            params,
        )
        source_ids = set(dependencies.scalars())
        # A concurrent confirmation can add sources before we acquire the memory lock.
        # Retry with a fresh snapshot rather than publishing with unlocked sources.
        if not source_ids.issubset(candidate["id"] for candidate in rows):
            raise MemorySourcesChanged()
        is_summary = bool(source_ids)
        layer = owned_row["layer"]
        correction_kind = (
            "user_confirmed_procedure_correction"
            if procedural
            else "explicit_correction"
        )
        audit_action = "correct_procedure" if procedural else "correct"
        await connection.execute(
            text(
                "UPDATE memory_item SET status='superseded', valid_to=LEAST(valid_to, now()) "
                "WHERE id=:memory_id"
            ),
            params,
        )
        if subject_key and not is_summary and expires_at is None:
            matching = await connection.execute(
                text(
                    """
                    SELECT id FROM memory_item
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND id<>CAST(:memory_id AS uuid) AND status='active'
                      AND layer=:layer
                      AND subject_key=:subject_key
                      AND lower(regexp_replace(trim(statement), '\\s+', ' ', 'g'))=:replacement
                    ORDER BY updated_at DESC LIMIT 1
                    FOR UPDATE
                    """
                ),
                {
                    **params,
                    "subject_key": subject_key,
                    "layer": layer,
                    "replacement": " ".join(replacement.lower().split()),
                },
            )
            matching_id = matching.scalar_one_or_none()
            if matching_id is not None:
                resolved_id = str(matching_id)
                await connection.execute(
                    text(
                        """
                        UPDATE memory_item
                        SET kind=:kind, confidence=1.0,
                            policy_version=:policy_version,
                            future_utility='high', durability='stable', updated_at=now()
                        WHERE id=:resolved_id
                        """
                    ),
                    {
                        "resolved_id": resolved_id,
                        "kind": correction_kind,
                        "policy_version": policy_version,
                    },
                )
                await self._add_evidence(connection, resolved_id, source_event_id)
                await self._audit(connection, scope, audit_action, resolved_id)
                return resolved_id
        await connection.execute(
            text(
                """
                INSERT INTO memory_item (
                    id, tenant_id, user_id, agent_id, statement, layer, kind,
                    status, confidence, policy_version, valid_from, supersedes_id,
                    subject_key, future_utility, durability, expires_at
                ) VALUES (
                    :id, :tenant_id, :user_id, :agent_id, :statement, :layer,
                    :kind, 'active', 1.0, :policy_version, now(),
                    :memory_id, :subject_key, 'high',
                    CASE WHEN :layer IN ('L1','L2') THEN 'uncertain' ELSE 'stable' END, :expires_at
                )
                """
            ),
            {
                **params,
                "id": replacement_id,
                "statement": replacement,
                "layer": layer,
                "kind": correction_kind,
                "policy_version": policy_version,
                "subject_key": subject_key,
                "expires_at": expires_at if expires_at is not None else owned_row["expires_at"],
            },
        )
        await self._add_evidence(connection, replacement_id, source_event_id)
        if is_summary:
            for source in rows:
                if not source["is_correction"]:
                    await self._add_evidence(connection, replacement_id, str(source["id"]))
            await connection.execute(
                text("INSERT INTO memory_dependency (memory_id, event_id) VALUES (:memory_id, :id)"),
                [{"memory_id": replacement_id, "id": source["id"]} for source in rows],
            )
        if subject_key and await self._link_unresolved_conflicts(
            connection,
            scope,
            replacement_id,
            subject_key,
            replacement,
            1.0,
        ):
            await self._audit(connection, scope, "conflict_detected", replacement_id)
        await self._audit(connection, scope, audit_action, replacement_id)
        return replacement_id

    async def isolate_memories(
        self, scope: MemoryScope, memory_ids: list[str]
    ) -> tuple[list[str], str | None]:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            return await self._isolate_memories(connection, scope, memory_ids)

    async def _isolate_memories(
        self,
        connection: AsyncConnection,
        scope: MemoryScope,
        memory_ids: list[str],
    ) -> tuple[list[str], str | None]:
        normalized = sorted({str(UUID(value)) for value in memory_ids})
        await self._lock_deletion_target(connection, scope, "memory", normalized)
        existing = await self._find_or_retry_deletion_job(
            connection, scope, "memory_ids", normalized
        )
        if existing is not None:
            return [str(value) for value in existing["memory_ids"]], str(existing["id"])
        owned = await connection.execute(
            text(
                """
                SELECT id FROM memory_item
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                  AND id = ANY(CAST(:ids AS uuid[])) AND status <> 'deleting'
                ORDER BY id FOR UPDATE
                """
            ),
            {**scope.model_dump(), "ids": normalized},
        )
        if {str(row[0]) for row in owned} != set(normalized):
            raise NotFoundError("memory scope invalid or forbidden")
        rows = await connection.execute(
            text(
                """
                UPDATE memory_item SET status='deleting', deleted_at=now()
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                  AND id = ANY(CAST(:ids AS uuid[])) AND status <> 'deleting'
                RETURNING id
                """
            ),
            {**scope.model_dump(), "ids": normalized},
        )
        affected = [str(row[0]) for row in rows]
        if not affected:
            return [], None
        job_id = await self._create_deletion_job(connection, scope, affected, [])
        await self._audit(connection, scope, "forget", job_id)
        return affected, job_id

    async def prohibit_events(
        self, scope: MemoryScope, event_ids: list[str]
    ) -> tuple[list[str], str | None]:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            return await self._prohibit_events(connection, scope, event_ids)

    async def _prohibit_events(
        self,
        connection: AsyncConnection,
        scope: MemoryScope,
        event_ids: list[str],
    ) -> tuple[list[str], str | None]:
        normalized = sorted({str(UUID(value)) for value in event_ids})
        await self._lock_deletion_target(connection, scope, "event", normalized)
        existing = await self._find_or_retry_deletion_job(
            connection, scope, "event_ids", normalized
        )
        if existing is not None:
            return [str(value) for value in existing["memory_ids"]], str(existing["id"])
        params = {**scope.model_dump(), "ids": normalized}
        owned = await connection.execute(
            text(
                """
                SELECT id FROM memory_event
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                  AND id=ANY(CAST(:ids AS uuid[]))
                ORDER BY id FOR UPDATE
                """
            ),
            params,
        )
        if {str(row[0]) for row in owned} != set(normalized):
            raise NotFoundError("event scope invalid or forbidden")
        events = await connection.execute(
            text(
                """
                UPDATE memory_event SET prohibited_from_memory=true
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                  AND id = ANY(CAST(:ids AS uuid[]))
                  AND (NOT prohibited_from_memory OR redacted_at IS NULL)
                RETURNING id
                """
            ),
            params,
        )
        owned_event_ids = [str(row[0]) for row in events]
        if not owned_event_ids:
            return [], None
        params["ids"] = owned_event_ids
        await self._cancel_withdrawn_extractions(connection, owned_event_ids)
        evidence = await connection.execute(
            text(
                """
                WITH detached AS (
                    DELETE FROM memory_evidence
                    WHERE event_id = ANY(CAST(:ids AS uuid[]))
                    RETURNING memory_id
                )
                SELECT memory_id FROM detached
                UNION
                SELECT memory_id FROM memory_dependency
                WHERE event_id = ANY(CAST(:ids AS uuid[]))
                """
            ),
            params,
        )
        touched = sorted({str(row[0]) for row in evidence})
        affected: list[str] = []
        if touched:
            await connection.execute(
                text("""
                    SELECT id FROM memory_item
                    WHERE id=ANY(CAST(:memory_ids AS uuid[]))
                      AND tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                    ORDER BY id FOR UPDATE
                """),
                {**scope.model_dump(), "memory_ids": touched},
            )
            await self._sync_working_affect(connection, scope, touched, clear_missing=True)
            memories = await connection.execute(
                text(
                    """
                    UPDATE memory_item m SET status='deleting', deleted_at=now()
                    WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id
                      AND m.agent_id=:agent_id
                      AND m.id = ANY(CAST(:memory_ids AS uuid[]))
                      AND (NOT EXISTS (
                          SELECT 1 FROM memory_evidence e WHERE e.memory_id=m.id
                      ) OR EXISTS (
                          SELECT 1 FROM memory_dependency dependency
                          WHERE dependency.memory_id=m.id
                            AND dependency.event_id=ANY(CAST(:ids AS uuid[]))
                      ))
                    RETURNING m.id
                    """
                ),
                {**params, "memory_ids": touched},
            )
            affected = [str(row[0]) for row in memories]
        job_id = await self._create_deletion_job(
            connection, scope, affected, owned_event_ids
        )
        await self._audit(connection, scope, "do_not_remember", job_id)
        return affected, job_id

    @staticmethod
    async def _sync_working_affect(
        connection: AsyncConnection, scope: MemoryScope, memory_ids: Sequence[str], *, clear_missing: bool = False,
    ) -> None:
        await connection.execute(
            text("""
                WITH projection AS (
                    SELECT m.id, latest.affect, COALESCE(latest.expires_at, surviving.expires_at) AS expires_at
                    FROM memory_item m
                    LEFT JOIN LATERAL (
                        SELECT o.affect, o.expires_at
                        FROM memory_affect_observation o JOIN memory_event e ON e.id=o.event_id
                        WHERE o.memory_id=m.id AND e.prohibited_from_memory=false
                          AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
                        ORDER BY o.observed_at DESC, o.recorded_at DESC, o.event_id LIMIT 1
                    ) latest ON true
                    LEFT JOIN LATERAL (
                        SELECT max(link.working_expires_at) AS expires_at
                        FROM memory_evidence link JOIN memory_event e ON e.id=link.event_id
                        WHERE link.memory_id=m.id AND NOT e.prohibited_from_memory
                          AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
                    ) surviving ON :clear_missing AND latest.affect IS NULL
                    WHERE m.id=ANY(CAST(:memory_ids AS uuid[])) AND m.layer='L1'
                      AND (m.affect IS NOT NULL OR surviving.expires_at IS NOT NULL)
                      AND (m.tenant_id,m.user_id,m.agent_id)=(:tenant_id,:user_id,:agent_id)
                )
                UPDATE memory_item m
                SET affect=p.affect,
                    expires_at=COALESCE(p.expires_at, m.expires_at),
                    status=CASE WHEN p.expires_at IS NOT NULL AND m.status IN ('active','expired') THEN
                        CASE WHEN p.expires_at <= now() THEN 'expired' ELSE 'active' END
                        ELSE m.status END
                FROM projection p WHERE m.id=p.id AND (p.affect IS NOT NULL OR :clear_missing)
            """),
            {**scope.model_dump(), "memory_ids": memory_ids, "clear_missing": clear_missing},
        )

    @staticmethod
    async def _cancel_withdrawn_extractions(connection: AsyncConnection, event_ids: Sequence[str]) -> None:
        if not event_ids:
            return
        await connection.execute(
            text("""
                UPDATE memory_outbox
                SET status=CASE WHEN status IN ('pending','processing','retry') THEN 'failed' ELSE status END,
                    completed_at=CASE WHEN status IN ('pending','processing','retry') THEN now()
                                      ELSE completed_at END,
                    error_code=CASE WHEN status IN ('pending','processing','retry') THEN 'prohibited_from_memory'
                                    ELSE error_code END,
                    locked_at=NULL, tracestate=NULL
                WHERE event_id=ANY(CAST(:ids AS uuid[]))
                  AND (status IN ('pending','processing','retry') OR tracestate IS NOT NULL OR locked_at IS NOT NULL)
            """),
            {"ids": event_ids},
        )

    async def search(
        self,
        scope: MemoryScope,
        query: str,
        purpose: str,
        now: datetime,
        limit: int = 100,
        *,
        subject_key: str | None = None,
        embedding_model: str | None = None,
        query_embedding: list[float] | None = None,
        layer: MemoryLayer | None = None,
    ) -> list[MemoryContextItem]:
        han_trigrams = _han_trigrams(query)
        vector = "CAST(:query_embedding AS real[])"
        if self.embedding_use_pgvector and query_embedding:
            invalid = _NONFINITE_REAL_VALUES
            query_vector = f"CASE WHEN NOT ({vector} && {invalid}) THEN CAST({vector} AS vector) END"
            score = f"""
                CASE WHEN NOT (e.embedding && {invalid})
                     THEN 1 - cosine_distance(CAST(e.embedding AS vector), q.embedding) END
            """
        else:
            query_vector = f"(SELECT sum(v::double precision * v) FROM unnest({vector}) AS v)"
            score = f"""(
                SELECT sum(a::double precision * b) / NULLIF(sqrt(sum(a::double precision * a) * q.embedding), 0)
                FROM unnest(e.embedding, {vector}) AS pairs(a,b)
            )"""
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    f"""
                    WITH recall_evidence AS MATERIALIZED (
                        SELECT e.memory_id,
                               count(source_event.id)>0 AS visible,
                               max(e.working_expires_at) FILTER (WHERE source_event.id IS NOT NULL) AS working_expiry
                        FROM memory_item scoped_memory
                        JOIN memory_evidence e ON e.memory_id=scoped_memory.id
                        LEFT JOIN memory_event source_event ON source_event.id=e.event_id
                          AND source_event.tenant_id=:tenant_id AND source_event.user_id=:user_id
                          AND source_event.agent_id=:agent_id
                          AND (e.linked_at IS NULL OR e.linked_at<=:now)
                          AND source_event.occurred_at<=:now AND source_event.recorded_at<=:now
                          AND NOT source_event.prohibited_from_memory
                        WHERE scoped_memory.tenant_id=:tenant_id AND scoped_memory.user_id=:user_id
                          AND scoped_memory.agent_id=:agent_id
                        GROUP BY e.memory_id
                    ), eligible AS (
                        SELECT m.*, observation.affect AS observed_affect, fallback.legacy_affect,
                               observation.observed_at,
                               fallback.recall_expiry
                        FROM memory_item m
                        LEFT JOIN recall_evidence source_state ON source_state.memory_id=m.id
                        LEFT JOIN LATERAL (
                            SELECT o.affect, o.observed_at, o.expires_at
                            FROM memory_affect_observation o
                            JOIN memory_event e ON e.id=o.event_id
                            WHERE o.memory_id=m.id AND m.layer='L1'
                              AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
                              AND o.observed_at<=:now AND o.recorded_at<=:now
                              AND e.occurred_at<=:now AND e.recorded_at<=:now
                              AND e.prohibited_from_memory=false
                            ORDER BY o.observed_at DESC, o.recorded_at DESC, o.event_id LIMIT 1
                        ) observation ON true
                        CROSS JOIN LATERAL (
                            SELECT CASE WHEN m.layer='L1' AND observation.affect IS NULL
                                         AND m.updated_at<=:now AND (m.affect->>'observed_at')::timestamptz<=:now
                                         AND NOT EXISTS (SELECT 1 FROM memory_affect_observation o WHERE o.memory_id=m.id)
                                        THEN m.affect END AS legacy_affect,
                                   COALESCE(observation.expires_at, source_state.working_expiry,
                                       CASE WHEN m.layer<>'L1' OR m.updated_at<=:now
                                            THEN m.expires_at END) AS recall_expiry
                        ) fallback
                        WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id
                          AND m.agent_id=:agent_id
                          AND (CAST(:layer AS text) IS NULL OR m.layer=:layer)
                          AND m.created_at <= :now
                          AND cardinality(m.poisoning_flags)=0
                          AND m.sensitivity NOT IN ('high','secret')
                          AND COALESCE(source_state.visible, true)
                          AND {_RECALL_STATUS_ELIGIBLE_SQL}
                          AND (
                            :purpose='history'
                            OR (
                              (m.valid_from IS NULL OR m.valid_from <= :now)
                              AND (m.valid_to IS NULL OR m.valid_to > :now)
                            )
                          )
                          AND (
                            :purpose='history'
                            OR (fallback.recall_expiry IS NULL AND m.expires_at IS NULL)
                            OR fallback.recall_expiry > :now
                          )
                    ),
                    -- Reuse scores for filtering and ranking instead of counting Han hits twice.
                    lexical_scored AS MATERIALIZED (
                        SELECT id, updated_at,
                               (char_length(:query) >= 3 AND strpos(statement, :query) > 0) AS exact,
                               search_vector @@ websearch_to_tsquery('simple', :query) AS fts_match,
                               ts_rank_cd(search_vector, websearch_to_tsquery('simple', :query)) AS fts_rank,
                               similarity(statement, :query) AS trigram_rank,
                               CASE WHEN :han_pattern <> '' AND statement ~ :han_pattern THEN (
                                   SELECT count(*) FROM unnest(CAST(:han_trigrams AS text[])) AS grams(gram)
                                   WHERE strpos(statement, gram) > 0
                               ) ELSE 0 END AS han_hits
                        FROM eligible
                    ),
                    lexical AS (
                        SELECT id, exact, han_hits, row_number() OVER (
                            ORDER BY exact DESC, fts_rank + trigram_rank DESC,
                                     han_hits DESC, updated_at DESC, id
                        ) AS position
                        FROM lexical_scored
                        WHERE fts_match OR trigram_rank > 0.05 OR exact OR han_hits > 0
                        ORDER BY exact DESC, fts_rank + trigram_rank DESC,
                                 han_hits DESC, updated_at DESC, id
                        LIMIT 40
                    ),
                    exact_subject AS (
                        SELECT id, row_number() OVER (
                            ORDER BY (subject_key=:subject_target) DESC,
                                     similarity(subject_key, :query) DESC, updated_at DESC, id
                        ) AS position
                        FROM eligible
                        WHERE subject_key IS NOT NULL
                          AND (subject_key=:subject_target OR similarity(subject_key, :query) > 0.20)
                        ORDER BY (subject_key=:subject_target) DESC,
                                 similarity(subject_key, :query) DESC, updated_at DESC, id
                        LIMIT 20
                    ),
                    recent_episode AS (
                        SELECT id, row_number() OVER (
                            ORDER BY COALESCE(valid_from, updated_at) DESC, id
                        ) AS position
                        FROM eligible
                        WHERE layer='L2'
                        ORDER BY COALESCE(valid_from, updated_at) DESC, id
                        LIMIT 20
                    ),
                    purpose_context AS (
                        SELECT id, row_number() OVER (
                            ORDER BY affect_priority DESC, updated_at DESC, id
                        ) AS position
                        FROM (
                            SELECT id, updated_at, CASE WHEN :purpose='support' THEN
                                COALESCE(
                                    (observed_affect->>'arousal')::double precision
                                    * (observed_affect->>'confidence')::double precision
                                    * power(0.5, extract(epoch FROM (
                                        CAST(:now AS timestamptz) - observed_at
                                    )) / 21600.0),
                                    0
                                )
                                ELSE 0 END AS affect_priority
                            FROM eligible
                            WHERE (layer='L1' AND :purpose='support')
                               OR (layer='L3' AND :purpose='history')
                        ) ranked_context
                        ORDER BY affect_priority DESC, updated_at DESC, id
                        LIMIT 20
                    ),
                    query_vector AS MATERIALIZED (
                        SELECT {query_vector} AS embedding
                    ),
                    semantic_scores AS MATERIALIZED (
                        SELECT m.id, {score} AS score
                        FROM eligible m
                        JOIN memory_embedding e ON e.memory_id=m.id
                        CROSS JOIN query_vector q
                        WHERE e.model=:embedding_model AND e.dimensions=:embedding_dimensions
                          AND m.status='active' AND m.sensitivity IN ('low','medium')
                          AND cardinality(m.poisoning_flags)=0 AND q.embedding IS NOT NULL
                    ),
                    semantic AS (
                        SELECT id, row_number() OVER (ORDER BY score DESC, id) AS position
                        FROM semantic_scores
                        WHERE score BETWEEN :min_recall_cosine AND 1.000001
                        ORDER BY score DESC, id LIMIT 40
                    ),
                    ranked AS (
                        SELECT id, 1.0 / (60 + position) AS score, true AS query_matched FROM lexical
                        UNION ALL
                        SELECT id, 1.0 / (60 + position), true FROM exact_subject
                        UNION ALL
                        SELECT id, 1.0 / (60 + position), true FROM semantic
                        UNION ALL
                        SELECT id, 1.0 / (60 + position), false FROM recent_episode
                        UNION ALL
                        SELECT id, 1.0 / (60 + position), false FROM purpose_context
                    ),
                    fused AS (
                        SELECT id, SUM(score) AS rrf_score, bool_or(query_matched) AS query_matched
                        FROM ranked GROUP BY id
                    )
                    SELECT m.id, m.statement, m.layer, m.valid_from, m.valid_to,
                           m.confidence, state.recall_expiry AS expires_at,
                           CASE WHEN m.layer='L1' AND :purpose IN ('support','history') THEN
                               COALESCE(state.observed_affect, state.legacy_affect)
                           END AS affect,
                           COALESCE(array_agg(evidence_event.id::text)
                             FILTER (WHERE evidence_event.id IS NOT NULL), '{{}}') AS event_ids,
                           min(evidence_event.occurred_at) AS source_occurred_at,
                           max(evidence_event.occurred_at) AS last_source_occurred_at,
                           CASE WHEN m.layer='L2' AND count(evidence_event.redacted_at)=0
                                     AND count(evidence_event.occurred_utc_offset_seconds)=count(evidence_event.id)
                                     AND min(evidence_event.occurred_utc_offset_seconds)
                                         =max(evidence_event.occurred_utc_offset_seconds)
                                THEN min(evidence_event.occurred_utc_offset_seconds)
                           END AS source_utc_offset_seconds,
                           COALESCE(c.conflict_ids, '{{}}') AS conflict_ids,
                           f.query_matched,
                           NULLIF(m.subject_key, '') AS subject_key,
                           COALESCE(lexical.exact OR (
                               lexical.han_hits >= 3
                               AND lexical.han_hits * 2 >= cardinality(CAST(:han_trigrams AS text[]))
                           ), false) AS lexical_subject_match,
                           CASE WHEN NULLIF(m.subject_key, '') IS NOT NULL
                                THEN m.subject_key=:subject_target END AS subject_matches_query,
                           (m.sensitivity='low' AND cardinality(m.poisoning_flags)=0
                            AND m.layer IN ('L2','L3')
                            AND m.subject_key IS DISTINCT FROM :subject_target
                            AND cardinality(COALESCE(c.conflict_ids, '{{}}'))=0) AS rerank_eligible,
                           f.rrf_score
                           + (CASE m.future_utility
                               WHEN 'high' THEN 0.20
                               WHEN 'medium' THEN 0.08
                               ELSE 0
                             END
                             + CASE WHEN :purpose='support' AND m.layer='L1' THEN
                                 0.08 * COALESCE(
                                   (state.observed_affect->>'arousal')::double precision, 0
                                 ) * COALESCE(
                                   (state.observed_affect->>'confidence')::double precision, 0
                                 )
                               ELSE 0 END)
                             * CASE
                                 WHEN :purpose='history' OR m.layer NOT IN ('L1','L2') THEN 1
                                 ELSE power(
                                   0.5,
                                   GREATEST(0, extract(epoch FROM (
                                     CAST(:now AS timestamptz)
                                     - COALESCE(state.observed_at, (state.legacy_affect->>'observed_at')::timestamptz,
                                                m.valid_from, m.created_at)
                                   ))) / CASE WHEN m.layer='L1' THEN 21600.0 ELSE 2592000.0 END
                                 )
                               END
                           - CASE WHEN cardinality(c.conflict_ids) > 0 THEN 0.12 ELSE 0 END
                           + CASE WHEN :purpose IN ('conversation','task')
                                  AND f.query_matched AND m.sensitivity='low'
                                  AND cardinality(m.poisoning_flags)=0
                                  AND m.last_reinforced_at<=:now
                                  AND COALESCE(cardinality(c.conflict_ids), 0)=0
                             THEN 0.02 * power(
                                 0.5, extract(epoch FROM (
                                     CAST(:now AS timestamptz)-m.last_reinforced_at
                                 )) / 604800.0
                             )
                             ELSE 0 END
                           AS rank
                    FROM memory_item m
                    JOIN fused f ON f.id=m.id
                    JOIN eligible state ON state.id=m.id
                    LEFT JOIN lexical ON lexical.id=m.id
                    LEFT JOIN memory_evidence e ON e.memory_id=m.id
                    LEFT JOIN memory_event evidence_event ON evidence_event.id=e.event_id
                      AND (e.linked_at IS NULL OR e.linked_at<=:now)
                      AND (evidence_event.tenant_id, evidence_event.user_id, evidence_event.agent_id)
                          = (m.tenant_id, m.user_id, m.agent_id)
                      AND evidence_event.occurred_at <= :now
                      AND evidence_event.recorded_at <= :now
                      AND NOT evidence_event.prohibited_from_memory
                    LEFT JOIN LATERAL (
                        SELECT ARRAY(
                            SELECT other.id::text
                            FROM memory_relation r
                            JOIN eligible other ON other.id=CASE
                                WHEN r.from_memory_id=m.id THEN r.to_memory_id
                                ELSE r.from_memory_id
                            END
                            WHERE r.relation='contradicts'
                              AND (r.resolved_at IS NULL OR r.resolved_at > :now)
                              AND (r.from_memory_id=m.id OR r.to_memory_id=m.id)
                              AND (other.status='active' OR (:purpose='history' AND other.status='superseded'))
                              AND r.created_at <= :now
                              AND :now >= COALESCE(GREATEST(m.valid_from, other.valid_from), '-infinity')
                              AND :now < COALESCE(LEAST(m.valid_to, other.valid_to,
                                                        m.expires_at, other.expires_at), 'infinity')
                            GROUP BY other.id
                            ORDER BY min(r.created_at), other.id
                        ) AS conflict_ids
                    ) c ON true
                    GROUP BY m.id, f.rrf_score, f.query_matched, c.conflict_ids,
                             state.observed_affect, state.legacy_affect, state.observed_at, state.recall_expiry,
                             lexical.exact, lexical.han_hits, lexical.position
                    ORDER BY (m.subject_key IS NOT DISTINCT FROM :subject_target) DESC,
                             f.query_matched DESC,
                             (char_length(:query) >= 3 AND strpos(m.statement, :query) > 0) DESC,
                             CASE WHEN :layer='L2' THEN lexical.position END NULLS LAST,
                             rank DESC, m.updated_at DESC, m.id
                    LIMIT :limit
                    """
                ),
                {
                    **scope.model_dump(),
                    "query": query,
                    "subject_target": subject_key if subject_key is not None else query,
                    "han_trigrams": han_trigrams,
                    # Only literal Han trigrams reach the PostgreSQL regexp prefilter.
                    "han_pattern": "|".join(han_trigrams),
                    "embedding_model": embedding_model,
                    "query_embedding": query_embedding or [],
                    "embedding_dimensions": len(query_embedding or []),
                    "min_recall_cosine": MIN_RECALL_COSINE,
                    "layer": layer.value if layer is not None else None,
                    "purpose": purpose,
                    "include_historical": purpose == "history",
                    "now": now,
                    "limit": limit,
                },
            )
            return [self._context_item(row) for row in rows.mappings()]

    async def profile(
        self,
        scope: MemoryScope,
        now: datetime,
        limit: int = 50,
    ) -> list[MemoryContextItem]:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    f"""
                    SELECT m.id, m.statement, m.layer, m.valid_from, m.valid_to,
                           m.confidence, m.expires_at,
                           NULL::jsonb AS affect,
                           COALESCE(source_state.event_ids, '{{}}') AS event_ids,
                           ARRAY[]::text[] AS conflict_ids
                    FROM memory_item m
                    CROSS JOIN LATERAL (
                        SELECT count(*) AS evidence_count,
                               array_agg(source_event.id::text)
                                 FILTER (WHERE source_event.id IS NOT NULL) AS event_ids,
                               bool_or(source_event.source='user') AS user_source
                        FROM memory_evidence e
                        LEFT JOIN memory_event source_event ON source_event.id=e.event_id
                          AND (e.linked_at IS NULL OR e.linked_at<=:now)
                          AND (source_event.tenant_id, source_event.user_id, source_event.agent_id)
                              = (m.tenant_id, m.user_id, m.agent_id)
                          AND source_event.occurred_at <= :now AND source_event.recorded_at <= :now
                          AND NOT source_event.prohibited_from_memory
                        WHERE e.memory_id=m.id
                    ) source_state
                    WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id
                      AND m.agent_id=:agent_id
                      AND m.status='active' AND m.layer='L3'
                      AND m.created_at <= :now
                      AND m.sensitivity='low'
                      AND cardinality(m.poisoning_flags)=0
                      AND m.confidence >= 0.90
                      AND m.future_utility='high' AND m.durability='stable'
                      AND (m.valid_from IS NULL OR m.valid_from <= :now)
                      AND (m.valid_to IS NULL OR m.valid_to > :now)
                      AND (m.expires_at IS NULL OR m.expires_at > :now)
                      AND (source_state.evidence_count=0 OR source_state.event_ids IS NOT NULL)
                      AND (m.kind IN ('explicit','explicit_correction') OR source_state.user_source)
                      AND NOT EXISTS (
                        SELECT 1
                        FROM memory_relation r
                        JOIN memory_item other ON other.id=CASE
                          WHEN r.from_memory_id=m.id THEN r.to_memory_id
                          ELSE r.from_memory_id
                        END
                        WHERE r.relation='contradicts'
                          AND (r.resolved_at IS NULL OR r.resolved_at > :now)
                          AND (r.from_memory_id=m.id OR r.to_memory_id=m.id)
                          AND other.status='active'
                          AND r.created_at <= :now AND other.created_at <= :now
                          AND (other.valid_from IS NULL OR other.valid_from <= :now)
                          AND (other.valid_to IS NULL OR other.valid_to > :now)
                          AND (other.expires_at IS NULL OR other.expires_at > :now)
                          AND {_RECALL_EVIDENCE_ELIGIBLE_SQL.format(memory="other", cutoff=":now")}
                      )
                    ORDER BY
                      CASE WHEN m.kind IN ('explicit','explicit_correction') THEN 0 ELSE 1 END,
                      m.confidence DESC, m.updated_at DESC, m.id DESC
                    LIMIT :limit
                    """
                ),
                {**scope.model_dump(), "now": now, "limit": limit},
            )
            return [self._context_item(row) for row in rows.mappings()]

    async def list_memories(self, query: MemoryListQuery) -> Sequence[MemorySummary]:
        conditions = [
            "m.tenant_id=:tenant_id",
            "m.user_id=:user_id",
            "m.agent_id=:agent_id",
            "m.status <> 'deleting'",
            "m.status = ANY(CAST(:statuses AS text[]))",
        ]
        params: dict[str, Any] = {
            **query.scope.model_dump(),
            "statuses": query.statuses,
            "limit": query.limit,
        }
        if query.layers:
            conditions.append("m.layer = ANY(CAST(:layers AS text[]))")
            params["layers"] = [layer.value for layer in query.layers]
        if query.cursor:
            conditions.append("m.id < CAST(:cursor AS uuid)")
            params["cursor"] = query.cursor
        sql = f"""
            SELECT m.id, m.statement, m.layer, m.status, m.valid_from, m.valid_to,
                   m.expires_at, m.kind, m.confidence, m.future_utility,
                   CASE WHEN m.layer='L1' THEN m.affect END AS affect,
                   m.policy_version, m.subject_key, m.sensitivity,
                   m.poisoning_flags,
                   COALESCE(c.conflict_ids, '{{}}') AS conflict_ids,
                   COALESCE(array_agg(e.event_id::text)
                     FILTER (WHERE e.event_id IS NOT NULL), '{{}}') AS event_ids
            FROM memory_item m
            LEFT JOIN memory_evidence e ON e.memory_id=m.id
              AND EXISTS (
                SELECT 1 FROM memory_event evidence_event
                WHERE evidence_event.id=e.event_id AND NOT evidence_event.prohibited_from_memory
              )
            LEFT JOIN LATERAL (
                SELECT ARRAY(
                    SELECT other.id::text
                    FROM memory_relation r
                    JOIN memory_item other ON other.id=CASE
                        WHEN r.from_memory_id=m.id THEN r.to_memory_id
                        ELSE r.from_memory_id
                    END
                    WHERE r.relation='contradicts'
                      AND r.resolved_at IS NULL
                      AND (r.from_memory_id=m.id OR r.to_memory_id=m.id)
                      AND other.status='active'
                    GROUP BY other.id
                    ORDER BY min(r.created_at), other.id
                ) AS conflict_ids
            ) c ON true
            WHERE {' AND '.join(conditions)}
            GROUP BY m.id, c.conflict_ids
            ORDER BY m.id DESC
            LIMIT :limit
        """
        async with self.engine.connect() as connection:
            await self._set_scope(connection, query.scope)
            rows = await connection.execute(text(sql), params)
            return [
                MemorySummary(
                    memory_id=str(row["id"]),
                    statement=row["statement"],
                    layer=MemoryLayer(row["layer"]),
                    status=row["status"],
                    valid_from=row["valid_from"],
                    valid_to=row["valid_to"],
                    expires_at=row["expires_at"],
                    source_event_ids=list(row["event_ids"]),
                    kind=row["kind"],
                    confidence=row["confidence"],
                    future_utility=row["future_utility"],
                    affect=row["affect"],
                    policy_version=row["policy_version"],
                    subject_key=row["subject_key"],
                    sensitivity=row["sensitivity"],
                    poisoning_flags=list(row["poisoning_flags"]),
                    conflict_memory_ids=list(row["conflict_ids"]),
                )
                for row in rows.mappings()
            ]

    async def deletion_status(self, scope: MemoryScope, job_id: str) -> DeletionStatus:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            row = await connection.execute(
                text(
                    """
                    SELECT id, status, attempts, error_code, created_at, completed_at
                    FROM deletion_job
                    WHERE id=:id AND tenant_id=:tenant_id AND user_id=:user_id
                      AND agent_id=:agent_id
                    """
                ),
                {"id": job_id, **scope.model_dump()},
            )
            result = row.mappings().first()
            if not result:
                raise NotFoundError(job_id)
            return DeletionStatus(
                job_id=str(result["id"]),
                status=result["status"],
                attempts=result["attempts"],
                error_code=result["error_code"],
                created_at=result["created_at"],
                completed_at=result["completed_at"],
            )

    async def affect_history(
        self, scope: MemoryScope, memory_id: str, limit: int, as_of: datetime | None = None
    ) -> list[AffectObservation]:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    """
                    SELECT o.memory_id::text AS memory_id, o.event_id::text AS event_id,
                           o.affect, o.observed_at,
                           o.expires_at, o.recorded_at
                    FROM memory_affect_observation o
                    JOIN memory_item m ON m.id=o.memory_id
                    JOIN memory_event e ON e.id=o.event_id
                    WHERE m.id=:id AND m.tenant_id=:tenant_id AND m.user_id=:user_id
                      AND m.agent_id=:agent_id
                      AND m.status IN ('active','expired','archived','superseded')
                      AND m.layer='L1'
                      AND (e.tenant_id,e.user_id,e.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
                      AND e.prohibited_from_memory=false
                      AND GREATEST(o.observed_at, o.recorded_at, e.occurred_at, e.recorded_at)
                          <= COALESCE(CAST(:as_of AS timestamptz), 'infinity'::timestamptz)
                    ORDER BY o.observed_at DESC, o.recorded_at DESC, o.event_id
                    LIMIT :limit
                    """
                ),
                {"id": memory_id, "limit": limit, "as_of": as_of, **scope.model_dump()},
            )
            return [AffectObservation.model_validate(row) for row in rows.mappings()]

    async def list_audit(self, scope: MemoryScope, limit: int) -> list[AuditEntry]:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    """
                    SELECT id, action, target_id, created_at
                    FROM memory_audit
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                    ORDER BY created_at DESC, id DESC
                    LIMIT :limit
                    """
                ),
                {**scope.model_dump(), "limit": limit},
            )
            return [
                AuditEntry(
                    audit_id=str(row["id"]),
                    action=row["action"],
                    target_id=row["target_id"],
                    created_at=row["created_at"],
                )
                for row in rows.mappings()
            ]

    async def list_candidate_decisions(
        self, scope: MemoryScope, limit: int
    ) -> list[CandidateDecisionAudit]:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(
                text(
                    """
                    SELECT id, event_id, candidate_ordinal, proposed_layer, sensitivity,
                           CASE WHEN outcome='rejected' THEN 'redacted' ELSE kind END AS kind,
                           CASE WHEN outcome<>'rejected' THEN subject_key END AS subject_key,
                           CASE WHEN outcome='rejected' THEN ARRAY[]::text[]
                                ELSE poisoning_flags END AS poisoning_flags,
                           outcome, reason,
                           policy_version, stored_memory_id, created_at
                    FROM memory_candidate_decision d
                    WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND EXISTS (
                        SELECT 1 FROM memory_event e
                        WHERE e.id=d.event_id AND NOT e.prohibited_from_memory
                      )
                      AND (
                        d.stored_memory_id IS NULL OR EXISTS (
                          SELECT 1 FROM memory_item m
                          WHERE m.id=d.stored_memory_id AND m.status<>'deleting'
                        )
                      )
                    ORDER BY created_at DESC, id DESC
                    LIMIT :limit
                    """
                ),
                {**scope.model_dump(), "limit": limit},
            )
            return [
                CandidateDecisionAudit(
                    decision_id=str(row["id"]),
                    event_id=str(row["event_id"]),
                    candidate_ordinal=row["candidate_ordinal"],
                    kind=row["kind"],
                    proposed_layer=MemoryLayer(row["proposed_layer"]),
                    subject_key=row["subject_key"],
                    sensitivity=row["sensitivity"],
                    poisoning_flags=list(row["poisoning_flags"]),
                    outcome=row["outcome"],
                    reason=row["reason"],
                    policy_version=row["policy_version"],
                    stored_memory_id=(
                        str(row["stored_memory_id"])
                        if row["stored_memory_id"] is not None
                        else None
                    ),
                    created_at=row["created_at"],
                )
                for row in rows.mappings()
            ]

    async def record_recall_diagnostic(
        self,
        scope: MemoryScope,
        diagnostics_id: str,
        purpose: str,
        token_budget: int,
        candidate_count: int,
        selected_memory_ids: list[str],
        truncated: bool,
        *,
        reinforced_memory_ids: Sequence[str] = (),
        recalled_at: datetime | None = None,
        selected_source_event_ids: dict[str, list[str]] | None = None,
        profile_only: bool = False,
        profile_memory_ids: Sequence[str] = (),
        unmarked_semantic_ids: Sequence[str] = (),
    ) -> list[str]:
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            reinforce = sorted(set(selected_memory_ids).intersection(reinforced_memory_ids))
            if reinforce and recalled_at is not None and purpose in {"conversation", "task"}:
                params = {**scope.model_dump(), "ids": reinforce, "recalled_at": recalled_at}
                subjects = await connection.execute(text("""
                    SELECT DISTINCT subject_key FROM memory_item
                    WHERE id=ANY(CAST(:ids AS uuid[])) AND layer='L3'
                      AND tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                      AND subject_key IS NOT NULL AND subject_key<>''
                """), params)
                keys = sorted(subjects.scalars())
                # Use the same lock order as candidate writes, then read a fresh snapshot.
                for key in keys:
                    await self._lock_subject(connection, scope, key)
                await connection.execute(
                    text("""
                        WITH eligible AS (
                            SELECT m.id FROM memory_item m
                            WHERE id=ANY(CAST(:ids AS uuid[]))
                              AND tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                              AND status='active' AND layer IN ('L2','L3') AND sensitivity='low'
                              AND (layer<>'L3' OR NULLIF(subject_key, '') IS NULL
                                   OR subject_key=ANY(CAST(:locked_subjects AS text[])))
                              AND cardinality(poisoning_flags)=0
                              AND (valid_from IS NULL OR valid_from<=now())
                              AND (valid_to IS NULL OR valid_to>now())
                              AND (expires_at IS NULL OR expires_at>now())
                              AND CAST(:recalled_at AS timestamptz) BETWEEN now()-interval '5 minutes' AND now()
                              AND (last_reinforced_at IS NULL OR last_reinforced_at<now()-interval '1 hour')
                              AND NOT EXISTS (
                                SELECT 1 FROM memory_relation r
                                JOIN memory_item other ON other.id=CASE
                                  WHEN r.from_memory_id=m.id THEN r.to_memory_id
                                  ELSE r.from_memory_id END
                                WHERE r.relation='contradicts' AND r.resolved_at IS NULL
                                  AND (r.from_memory_id=m.id OR r.to_memory_id=m.id)
                                  AND other.status='active' AND cardinality(other.poisoning_flags)=0
                                  AND other.sensitivity NOT IN ('high','secret')
                                  AND (other.valid_from IS NULL OR other.valid_from<=now())
                                  AND (other.valid_to IS NULL OR other.valid_to>now())
                                  AND (other.expires_at IS NULL OR other.expires_at>now())
                              )
                            ORDER BY id FOR NO KEY UPDATE
                        )
                        UPDATE memory_item m SET last_reinforced_at=now()
                        FROM eligible WHERE m.id=eligible.id
                    """),
                    {**params, "locked_subjects": keys},
                )
            if selected_memory_ids:
                existing = await connection.execute(
                    text(
                        f"""
                        SELECT m.id FROM memory_item m
                        WHERE m.id=ANY(CAST(:ids AS uuid[])) AND {_RECALL_STATUS_ELIGIBLE_SQL}
                          AND m.tenant_id=:tenant_id AND m.user_id=:user_id AND m.agent_id=:agent_id
                          AND cardinality(m.poisoning_flags)=0 AND m.sensitivity NOT IN ('high','secret')
                          AND (m.sensitivity='low' OR (
                              NOT :profile_only AND m.id<>ALL(CAST(:profile_ids AS uuid[]))
                          ))
                        ORDER BY m.id FOR KEY SHARE
                        """
                    ),
                    {
                        "ids": selected_memory_ids,
                        "include_historical": purpose == "history" and not profile_only,
                        "profile_only": profile_only,
                        "profile_ids": list(profile_memory_ids),
                        **scope.model_dump(),
                    },
                )
                visible = {str(value) for value in existing.scalars()}
                sources = {
                    memory_id: event_ids for memory_id, event_ids in (selected_source_event_ids or {}).items()
                    if memory_id in visible and event_ids
                }
                check_conflicts = sorted(visible.intersection(unmarked_semantic_ids)) if purpose != "history" or profile_only else []
                if sources or check_conflicts:
                    # Evidence and relations can change without an update to the selected memory row.
                    invalidated = await connection.execute(text(f"""
                        WITH cutoff AS (
                            SELECT GREATEST(CAST(:recalled_at AS timestamptz), statement_timestamp()) AS at
                        )
                        SELECT selected.memory_id
                        FROM jsonb_each(CAST(:sources AS jsonb)) AS selected(memory_id, events)
                        WHERE EXISTS (
                            SELECT 1 FROM jsonb_array_elements_text(selected.events) AS cited(event_id)
                            WHERE NOT EXISTS (
                                SELECT 1 FROM memory_evidence evidence
                                JOIN memory_event event ON event.id=evidence.event_id
                                WHERE evidence.memory_id=CAST(selected.memory_id AS uuid)
                                  AND evidence.event_id=CAST(cited.event_id AS uuid)
                                  AND (event.tenant_id, event.user_id, event.agent_id)
                                      = (:tenant_id, :user_id, :agent_id)
                                  AND NOT event.prohibited_from_memory
                            )
                        )
                        UNION
                        SELECT m.id::text FROM memory_item m CROSS JOIN cutoff
                        WHERE m.id=ANY(CAST(:check_conflicts AS uuid[]))
                          AND EXISTS (
                            SELECT 1 FROM memory_relation r
                            JOIN memory_item other ON other.id=CASE
                                WHEN r.from_memory_id=m.id THEN r.to_memory_id ELSE r.from_memory_id END
                            WHERE r.relation='contradicts'
                              AND (r.from_memory_id=m.id OR r.to_memory_id=m.id)
                              AND (other.tenant_id, other.user_id, other.agent_id)
                                  = (:tenant_id, :user_id, :agent_id)
                              AND r.created_at <= cutoff.at AND other.created_at <= cutoff.at
                              AND (r.resolved_at IS NULL OR r.resolved_at > cutoff.at)
                              AND other.status='active' AND cardinality(other.poisoning_flags)=0
                              AND other.sensitivity NOT IN ('high','secret')
                              AND cutoff.at >= COALESCE(GREATEST(m.valid_from, other.valid_from), '-infinity')
                              AND cutoff.at < COALESCE(LEAST(m.valid_to, other.valid_to,
                                                            m.expires_at, other.expires_at), 'infinity')
                              AND {_RECALL_EVIDENCE_ELIGIBLE_SQL.format(memory="other", cutoff="cutoff.at")}
                          )
                    """), {"sources": json.dumps(sources), "check_conflicts": check_conflicts,
                           "recalled_at": recalled_at, **scope.model_dump()})
                    visible.difference_update(invalidated.scalars())
                selected_memory_ids = [value for value in selected_memory_ids if value in visible]
            await connection.execute(
                text(
                    """
                    INSERT INTO memory_recall_diagnostic (
                        id, tenant_id, user_id, agent_id, purpose,
                        token_budget, candidate_count, selected_memory_ids, truncated
                    ) VALUES (
                        :id, :tenant_id, :user_id, :agent_id, :purpose,
                        :token_budget, :candidate_count,
                        CAST(:selected_memory_ids AS uuid[]), :truncated
                    )
                    """
                ),
                {
                    "id": diagnostics_id,
                    "purpose": purpose,
                    "token_budget": token_budget,
                    "candidate_count": candidate_count,
                    "selected_memory_ids": selected_memory_ids,
                    "truncated": truncated,
                    **scope.model_dump(),
                },
            )
            return selected_memory_ids

    async def get_recall_diagnostic(
        self, scope: MemoryScope, diagnostics_id: str
    ) -> RecallDiagnostic:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            result = await connection.execute(
                text(
                    """
                    SELECT id, purpose, token_budget, candidate_count,
                           ARRAY(
                               SELECT selected.id
                               FROM unnest(selected_memory_ids) WITH ORDINALITY AS selected(id, rank)
                               JOIN memory_item m ON m.id=selected.id
                               WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id
                                 AND m.agent_id=:agent_id AND m.status<>'deleting'
                               ORDER BY selected.rank
                           ) AS selected_memory_ids, truncated, created_at
                    FROM memory_recall_diagnostic
                    WHERE id=:id AND tenant_id=:tenant_id AND user_id=:user_id
                      AND agent_id=:agent_id
                      AND created_at >= now() - make_interval(days => :retention_days)
                    """
                ),
                {"id": diagnostics_id, "retention_days": self.raw_event_retention_days, **scope.model_dump()},
            )
            row = result.mappings().first()
            if row is None:
                raise NotFoundError(diagnostics_id)
            return RecallDiagnostic(
                diagnostics_id=str(row["id"]),
                purpose=row["purpose"],
                token_budget=row["token_budget"],
                candidate_count=row["candidate_count"],
                selected_memory_ids=[str(value) for value in row["selected_memory_ids"]],
                truncated=row["truncated"],
                created_at=row["created_at"],
            )

    async def conflict_assessment_statements(
        self, scope: MemoryScope, memory_id: str, other_id: str,
    ) -> tuple[str, str]:
        async with self.engine.connect() as connection:
            await self._set_scope(connection, scope)
            rows = await connection.execute(text("""
                SELECT m.statement FROM memory_item m
                WHERE (m.tenant_id,m.user_id,m.agent_id)=(:tenant_id,:user_id,:agent_id)
                  AND m.id IN (:id,:other_id) AND m.status='active' AND m.layer='L3'
                  AND m.sensitivity='low' AND cardinality(m.poisoning_flags)=0
                  AND (m.valid_from IS NULL OR m.valid_from<=now())
                  AND (m.valid_to IS NULL OR m.valid_to>now())
                  AND (m.expires_at IS NULL OR m.expires_at>now())
                  AND EXISTS (
                      SELECT 1 FROM memory_relation r
                      WHERE (r.tenant_id,r.user_id,r.agent_id)=(m.tenant_id,m.user_id,m.agent_id)
                        AND r.relation='contradicts' AND r.resolved_at IS NULL
                        AND ((r.from_memory_id=:id AND r.to_memory_id=:other_id)
                          OR (r.from_memory_id=:other_id AND r.to_memory_id=:id))
                  ) ORDER BY m.id
            """), {**scope.model_dump(), "id": memory_id, "other_id": other_id})
            statements = rows.scalars().all()
        if len(statements) != 2:
            raise NotFoundError(memory_id)
        return statements[0], statements[1]

    async def resolve_memory_conflict_as_coexisting(
        self, scope: MemoryScope, memory_id: str, other_id: str,
    ) -> None:
        params = {**scope.model_dump(), "id": memory_id, "other_id": other_id}
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            await self._lock_memory_subject(connection, scope, memory_id)
            result = await connection.execute(
                text("""
                    WITH active_pair AS MATERIALIZED (
                        SELECT id FROM memory_item
                        WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                          AND id IN (:id, :other_id) AND status='active'
                        ORDER BY id FOR SHARE
                    ), matching AS (
                        SELECT from_memory_id, to_memory_id FROM memory_relation
                        WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                          AND relation='contradicts'
                          AND (SELECT count(*) FROM active_pair)=2
                          AND ((from_memory_id=:id AND to_memory_id=:other_id)
                               OR (from_memory_id=:other_id AND to_memory_id=:id))
                    ), changed AS (
                        UPDATE memory_relation r SET resolved_at=now()
                        FROM matching m
                        WHERE r.from_memory_id=m.from_memory_id AND r.to_memory_id=m.to_memory_id
                          AND r.relation='contradicts' AND r.resolved_at IS NULL
                        RETURNING 1
                    )
                    SELECT EXISTS (SELECT 1 FROM matching), EXISTS (SELECT 1 FROM changed)
                """),
                params,
            )
            found, changed = result.one()
            if not found:
                raise NotFoundError(memory_id)
            if changed:
                pair = ",".join(sorted((str(UUID(memory_id)), str(UUID(other_id)))))
                await self._audit(connection, scope, "conflict_coexistence", pair)

    async def review_memory(
        self, scope: MemoryScope, memory_id: str, decision: str
    ) -> MemoryReviewReceipt:
        new_status = "active" if decision == "approve" else "rejected"
        audit_action = f"review_{decision}"
        params = {"id": memory_id, "status": new_status, **scope.model_dump()}
        async with self.engine.begin() as connection:
            await self._set_scope(connection, scope)
            subject_key = (
                await self._lock_memory_subject(connection, scope, memory_id)
                if new_status == "active" else None
            )
            row = await connection.execute(
                text(
                    """
                    UPDATE memory_item
                    SET status=:status, updated_at=now()
                    WHERE id=:id AND tenant_id=:tenant_id AND user_id=:user_id
                      AND agent_id=:agent_id AND status='quarantined'
                      AND (
                        :status='rejected'
                        OR (cardinality(poisoning_flags)=0 AND sensitivity NOT IN ('high','secret'))
                      )
                    RETURNING id, subject_key, statement, confidence
                    """
                ),
                params,
            )
            reviewed = row.mappings().first()
            if reviewed is None:
                replay = await connection.execute(
                    text(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM memory_item m
                            WHERE m.id=:id AND m.tenant_id=:tenant_id AND m.user_id=:user_id
                              AND m.agent_id=:agent_id AND m.status=:status
                              AND (:status='rejected' OR (
                                  cardinality(m.poisoning_flags)=0
                                  AND m.sensitivity NOT IN ('high','secret')
                              ))
                              AND :action = (
                                  SELECT a.action FROM memory_audit a
                                  WHERE a.tenant_id=m.tenant_id AND a.user_id=m.user_id
                                    AND a.agent_id=m.agent_id AND a.target_id=m.id::text
                                    AND a.action IN ('review_approve','review_reject')
                                  ORDER BY a.created_at DESC, a.id DESC LIMIT 1
                              )
                        )
                        """
                    ),
                    {**params, "action": audit_action},
                )
                if replay.scalar_one():
                    return MemoryReviewReceipt(memory_id=memory_id, status=new_status)
                raise NotFoundError(memory_id)
            if new_status == "active" and reviewed["subject_key"]:
                if reviewed["subject_key"] != subject_key:
                    raise MemorySourcesChanged()
                if await self._link_unresolved_conflicts(
                    connection,
                    scope,
                    memory_id,
                    reviewed["subject_key"],
                    reviewed["statement"],
                    reviewed["confidence"],
                ):
                    await self._audit(connection, scope, "conflict_detected", memory_id)
            await self._audit(connection, scope, audit_action, memory_id)
        return MemoryReviewReceipt(memory_id=memory_id, status=new_status)

    async def deletion_queue_timestamps(self) -> tuple[float, float]:
        async with self.engine.connect() as connection:
            result = await connection.execute(text("""
                SELECT COALESCE((
                    SELECT extract(epoch FROM created_at)::double precision
                    FROM deletion_job
                    WHERE status IN ('pending','retry','processing')
                    ORDER BY created_at LIMIT 1
                ), 0.0), COALESCE((
                    SELECT extract(epoch FROM completed_at)::double precision
                    FROM deletion_job
                    WHERE status='failed' AND completed_at IS NOT NULL
                    ORDER BY completed_at DESC LIMIT 1
                ), 0.0)
                """))
            oldest, latest_failure = result.one()
            return oldest, latest_failure

    async def extraction_queue_timestamps(self) -> tuple[float, float]:
        async with self.engine.connect() as connection:
            result = await connection.execute(text("""
                SELECT COALESCE((
                    SELECT extract(epoch FROM created_at)::double precision
                    FROM memory_outbox
                    WHERE kind='extract' AND status IN ('pending','retry','processing')
                    ORDER BY created_at LIMIT 1
                ), 0.0), COALESCE((
                    SELECT extract(epoch FROM completed_at)::double precision
                    FROM memory_outbox
                    WHERE kind='extract' AND status='failed' AND completed_at IS NOT NULL
                      AND (error_code IS NULL OR error_code NOT IN ('prohibited_from_memory','source_unavailable'))
                    ORDER BY completed_at DESC LIMIT 1
                ), 0.0)
                """))
            oldest, latest_failure = result.one()
            return oldest, latest_failure

    async def process_one_deletion(self) -> bool:
        async with self.engine.begin() as connection:
            claimed = await connection.execute(
                text(
                    """
                    WITH picked AS (
                        SELECT id FROM deletion_job
                        WHERE attempts < 5 AND (
                            (status IN ('pending','retry') AND available_at <= now())
                            OR (status='processing' AND locked_at < now() - interval '5 minutes')
                        )
                        ORDER BY created_at
                        FOR UPDATE SKIP LOCKED LIMIT 1
                    )
                    UPDATE deletion_job d
                    SET status='processing', locked_at=now(), attempts=d.attempts + 1
                    FROM picked WHERE d.id=picked.id
                    RETURNING d.id, d.memory_ids, d.event_ids, d.attempts, d.traceparent
                    """
                )
            )
            row = claimed.mappings().first()
        if not row:
            return False
        started = perf_counter()
        outcome = "interrupted"
        with request_trace(row["traceparent"], operation="memory.delete") as trace:
            try:
                worked = await self._apply_deletion(row)
                outcome = "completed" if worked else "stale"
                return worked
            except Exception as exc:
                await self._fail_deletion(str(row["id"]), row["attempts"], type(exc).__name__)
                outcome = "failed"
                raise
            finally:
                structlog.get_logger().info(
                    "memory_deletion_attempt", job_id=str(row["id"]), attempt=row["attempts"],
                    outcome=outcome, duration_seconds=perf_counter() - started,
                    trace_id=trace.trace_id, span_id=trace.span_id,
                )

    async def _apply_deletion(self, row: Any) -> bool:
        async with self.engine.begin() as connection:
            lease = await connection.execute(
                text(
                    "SELECT id FROM deletion_job WHERE id=:id "
                    "AND status='processing' AND attempts=:attempts FOR UPDATE"
                ),
                {"id": row["id"], "attempts": row["attempts"]},
            )
            if lease.first() is None:
                return False
            await connection.execute(
                text(
                    "DELETE FROM memory_affect_observation "
                    "WHERE event_id=ANY(CAST(:event_ids AS uuid[]))"
                ),
                {"event_ids": row["event_ids"]},
            )
            await connection.execute(
                text(
                    """
                    DELETE FROM memory_candidate_decision
                    WHERE event_id = ANY(CAST(:event_ids AS uuid[]))
                       OR stored_memory_id = ANY(CAST(:memory_ids AS uuid[]))
                    """
                ),
                {"event_ids": row["event_ids"], "memory_ids": row["memory_ids"]},
            )
            await connection.execute(
                text("DELETE FROM memory_item WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": row["memory_ids"]},
            )
            await connection.execute(
                text("DELETE FROM memory_recall_diagnostic "
                     "WHERE selected_memory_ids && CAST(:ids AS uuid[])"),
                {"ids": row["memory_ids"]},
            )
            await connection.execute(
                text(
                    """
                    UPDATE memory_event
                    SET content='[deleted-by-user]', metadata='{}'::jsonb,
                        ciphertext=NULL, ciphertext_key_id=NULL, ciphertext_retry_at=NULL,
                        occurred_utc_offset_seconds=NULL, background_eligible_at=NULL,
                        prohibited_from_memory=true, redacted_at=now()
                    WHERE id = ANY(CAST(:ids AS uuid[]))
                    """
                ),
                {"ids": row["event_ids"]},
            )
            await self._cancel_withdrawn_extractions(connection, row["event_ids"])
            await connection.execute(
                text("DELETE FROM memory_consolidation_run WHERE source_ids && CAST(:ids AS uuid[])"),
                {"ids": row["event_ids"]},
            )
            canary = await connection.execute(
                text(
                    """
                    SELECT
                      EXISTS (
                        SELECT 1 FROM memory_item
                        WHERE id = ANY(CAST(:memory_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_embedding
                        WHERE memory_id = ANY(CAST(:memory_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_evidence
                        WHERE memory_id = ANY(CAST(:memory_ids AS uuid[]))
                           OR event_id = ANY(CAST(:event_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_dependency
                        WHERE memory_id = ANY(CAST(:memory_ids AS uuid[]))
                           OR event_id = ANY(CAST(:event_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_relation
                        WHERE from_memory_id = ANY(CAST(:memory_ids AS uuid[]))
                           OR to_memory_id = ANY(CAST(:memory_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_affect_observation
                        WHERE memory_id=ANY(CAST(:memory_ids AS uuid[]))
                           OR event_id=ANY(CAST(:event_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_recall_diagnostic
                        WHERE selected_memory_ids && CAST(:memory_ids AS uuid[])
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_candidate_decision
                        WHERE event_id = ANY(CAST(:event_ids AS uuid[]))
                           OR stored_memory_id = ANY(CAST(:memory_ids AS uuid[]))
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_consolidation_run
                        WHERE source_ids && CAST(:event_ids AS uuid[])
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_outbox
                        WHERE event_id=ANY(CAST(:event_ids AS uuid[]))
                          AND (status IN ('pending','processing','retry')
                               OR tracestate IS NOT NULL OR locked_at IS NOT NULL)
                      )
                      OR EXISTS (
                        SELECT 1 FROM memory_event
                        WHERE id = ANY(CAST(:event_ids AS uuid[]))
                          AND (
                            content <> '[deleted-by-user]'
                            OR metadata <> '{}'::jsonb
                            OR ciphertext IS NOT NULL
                            OR ciphertext_key_id IS NOT NULL
                            OR ciphertext_retry_at IS NOT NULL
                            OR prohibited_from_memory=false
                            OR redacted_at IS NULL
                            OR occurred_utc_offset_seconds IS NOT NULL
                            OR background_eligible_at IS NOT NULL
                          )
                      ) AS failed
                    """
                ),
                {
                    "memory_ids": row["memory_ids"],
                    "event_ids": row["event_ids"],
                },
            )
            if canary.scalar_one():
                raise DeletionCanaryFailed("deletion_canary_failed")
            await connection.execute(
                text(
                    """
                    UPDATE deletion_job
                    SET status='completed', completed_at=now(), locked_at=NULL, error_code=NULL
                    WHERE id=:id AND status='processing' AND attempts=:attempts
                    """
                ),
                {"id": row["id"], "attempts": row["attempts"]},
            )
            return True

    async def _fail_deletion(self, job_id: str, attempts: int, error_code: str) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    UPDATE deletion_job
                    SET status=CASE WHEN attempts >= 5 THEN 'failed' ELSE 'retry' END,
                        available_at=now() + make_interval(secs => LEAST(300, attempts * attempts)),
                        locked_at=NULL, error_code=:error_code,
                        completed_at=CASE WHEN attempts >= 5 THEN now() ELSE NULL END
                    WHERE id=:id AND status='processing' AND attempts=:attempts
                    """
                ),
                {"id": job_id, "attempts": attempts, "error_code": error_code[:120]},
            )

    async def run_maintenance(self, raw_event_retention_days: int) -> None:
        async with self.engine.begin() as connection:
            leader = await connection.execute(
                text(
                    "SELECT pg_try_advisory_xact_lock("
                    "hashtextextended('persistent-memory-maintenance', 0))"
                )
            )
            if not leader.scalar_one():
                return
            for table in ("memory_outbox", "deletion_job"):
                await connection.execute(
                    text(
                        f"""
                        UPDATE {table}
                        SET status='failed', locked_at=NULL, completed_at=now(),
                            error_code='lease_exhausted'
                        WHERE status='processing' AND attempts >= 5
                          AND locked_at < now() - interval '5 minutes'
                        """
                    )
                )
            await connection.execute(
                text(
                    """
                    UPDATE memory_item
                    SET status=CASE WHEN layer='L2' THEN 'archived' ELSE 'expired' END,
                        updated_at=now()
                    WHERE status='active' AND expires_at IS NOT NULL AND expires_at <= now()
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    UPDATE memory_event e
                    SET content='[retention-expired]', metadata='{}'::jsonb,
                        ciphertext=NULL, ciphertext_key_id=NULL, ciphertext_retry_at=NULL,
                        occurred_utc_offset_seconds=NULL, background_eligible_at=NULL, redacted_at=now()
                    WHERE e.redacted_at IS NULL
                      AND e.recorded_at < now() - make_interval(days => :retention_days)
                      AND NOT EXISTS (
                        SELECT 1 FROM memory_outbox o
                        WHERE o.event_id=e.id AND o.status IN ('pending','processing','retry')
                      )
                    """
                ),
                {"retention_days": raw_event_retention_days},
            )
            await connection.execute(
                text(
                    """
                    WITH expired AS (
                        SELECT id FROM memory_recall_diagnostic
                        WHERE created_at < now() - make_interval(days => :retention_days)
                        ORDER BY created_at, id
                        LIMIT 20000
                        FOR UPDATE SKIP LOCKED
                    )
                    DELETE FROM memory_recall_diagnostic AS diagnostic
                    USING expired WHERE diagnostic.id=expired.id
                    """
                ),
                {"retention_days": raw_event_retention_days},
            )
            await connection.execute(
                text(
                    """
                    DELETE FROM memory_write_rate_limit
                    WHERE window_started_at < now() - interval '1 day'
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    UPDATE memory_outbox SET tracestate=NULL
                    WHERE tracestate IS NOT NULL
                      AND (status IN ('completed','failed') OR created_at <= now() - interval '24 hours')
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    DELETE FROM memory_outbox
                    WHERE status IN ('completed','failed')
                      AND COALESCE(completed_at, created_at) < now() - interval '7 days'
                    """
                )
            )
            if self.event_cipher is not None:
                await self._backfill_event_ciphertext(connection, self.event_cipher)

            await connection.execute(
                text(
                    """
                    UPDATE deletion_job SET traceparent=NULL
                    WHERE traceparent IS NOT NULL AND status IN ('completed','failed')
                      AND COALESCE(completed_at, created_at) < now() - interval '7 days'
                    """
                )
            )

    async def _backfill_event_ciphertext(
        self, connection: AsyncConnection, cipher: EventCipher
    ) -> None:
        eligibility = (
            "ciphertext_key_id IS DISTINCT FROM :key_id"
            if self.rotate_event_ciphertext else "ciphertext IS NULL"
        )
        events = await connection.execute(
            text(
                f"""
                SELECT id, content, metadata, ciphertext FROM memory_event
                WHERE {eligibility} AND redacted_at IS NULL
                  AND (ciphertext_retry_at IS NULL OR ciphertext_retry_at <= now())
                ORDER BY recorded_at, id
                FOR UPDATE SKIP LOCKED LIMIT 32
                """
            ),
            {"key_id": cipher.key_id},
        )
        encrypted = []
        failed_ids = []
        for event in events.mappings():
            try:
                payload = self._event_payload(str(event["id"]), event)
            except EventPayloadUnreadable:
                failed_ids.append(event["id"])
                continue
            encrypted.append({
                "id": event["id"],
                "ciphertext": cipher.encrypt(str(event["id"]), payload["content"], payload["metadata"]),
                "key_id": cipher.key_id,
            })
        if encrypted:
            await connection.execute(
                text(
                    "UPDATE memory_event SET content='', metadata='{}'::jsonb, "
                    "ciphertext=:ciphertext, ciphertext_key_id=:key_id, "
                    "ciphertext_retry_at=NULL WHERE id=:id"
                ),
                encrypted,
            )
        if failed_ids:
            await connection.execute(
                text(
                    "UPDATE memory_event SET ciphertext_retry_at=now() + interval '1 hour' "
                    "WHERE id=ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": failed_ids},
            )
            structlog.get_logger().warning("memory_event_rotation_deferred", count=len(failed_ids))

    @staticmethod
    async def _consume_write_quota(
        connection: Any,
        scope: MemoryScope,
        operation: str,
        limit: int,
    ) -> bool:
        consumed = await connection.execute(
            text(
                """
                INSERT INTO memory_write_rate_limit (
                    tenant_id, user_id, agent_id, operation,
                    window_started_at, request_count
                ) VALUES (
                    :tenant_id, :user_id, :agent_id, :operation,
                    date_trunc('minute', statement_timestamp()), 1
                )
                ON CONFLICT (
                    tenant_id, user_id, agent_id, operation, window_started_at
                ) DO UPDATE
                SET request_count=memory_write_rate_limit.request_count + 1
                WHERE memory_write_rate_limit.request_count < :limit
                RETURNING request_count
                """
            ),
            {**scope.model_dump(), "operation": operation, "limit": limit},
        )
        count = consumed.scalar_one_or_none()
        if count is None:
            raise RateLimitExceeded(operation)
        return count == (4 * limit + 4) // 5

    @staticmethod
    async def _add_evidence(connection: Any, memory_id: str, event_id: str) -> None:
        await connection.execute(
            text(
                """
                INSERT INTO memory_evidence (memory_id, event_id)
                VALUES (:memory_id, :event_id)
                ON CONFLICT DO NOTHING
                """
            ),
            {"memory_id": memory_id, "event_id": event_id},
        )

    @staticmethod
    async def _set_scope(connection: Any, scope: MemoryScope) -> None:
        await connection.execute(
            text(
                """
                SELECT set_config('app.tenant_id', :tenant_id, true),
                       set_config('app.user_id', :user_id, true),
                       set_config('app.agent_id', :agent_id, true)
                """
            ),
            scope.model_dump(),
        )

    @staticmethod
    async def _audit(
        connection: Any, scope: MemoryScope, action: str, target_id: str
    ) -> None:
        await connection.execute(
            text(
                """
                INSERT INTO memory_audit (
                    id, tenant_id, user_id, agent_id, action, target_id
                ) VALUES (:id, :tenant_id, :user_id, :agent_id, :action, :target_id)
                """
            ),
            {"id": str(uuid4()), "action": action, "target_id": target_id, **scope.model_dump()},
        )

    async def _find_or_retry_deletion_job(
        self,
        connection: AsyncConnection,
        scope: MemoryScope,
        target_column: str,
        target_ids: list[str],
    ) -> Any | None:
        if target_column not in {"memory_ids", "event_ids"}:
            raise ValueError("invalid deletion target column")
        result = await connection.execute(
            text(
                f"""
                SELECT id, memory_ids, event_ids, status FROM deletion_job
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                  AND {target_column} @> CAST(:ids AS uuid[])
                  AND {target_column} <@ CAST(:ids AS uuid[])
                  AND (:by_event OR cardinality(event_ids)=0)
                ORDER BY created_at DESC, id DESC LIMIT 1
                """
            ),
            {**scope.model_dump(), "ids": target_ids, "by_event": target_column == "event_ids"},
        )
        row = result.mappings().first()
        if row is None or row["status"] == "completed":
            return None
        if row["status"] != "failed":
            return row
        memory_ids = [str(value) for value in row["memory_ids"]]
        event_ids = [str(value) for value in row["event_ids"]]
        job_id = await self._create_deletion_job(connection, scope, memory_ids, event_ids)
        await self._audit(connection, scope, "retry_deletion", job_id)
        return {"id": job_id, "memory_ids": memory_ids}

    @staticmethod
    async def _lock_deletion_target(
        connection: AsyncConnection,
        scope: MemoryScope,
        target_kind: str,
        target_ids: list[str],
    ) -> None:
        lock_key = json.dumps(
            [scope.tenant_id, scope.user_id, scope.agent_id, target_kind, *target_ids],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": lock_key},
        )

    @staticmethod
    async def _create_deletion_job(
        connection: Any,
        scope: MemoryScope,
        memory_ids: list[str],
        event_ids: list[str],
    ) -> str:
        job_id = str(uuid4())
        await connection.execute(
            text(
                """
                INSERT INTO deletion_job (
                    id, tenant_id, user_id, agent_id, memory_ids, event_ids, status, traceparent
                ) VALUES (
                    :id, :tenant_id, :user_id, :agent_id,
                    CAST(:memory_ids AS uuid[]), CAST(:event_ids AS uuid[]), 'pending', :traceparent
                )
                """
            ),
            {
                "id": job_id,
                "memory_ids": memory_ids,
                "event_ids": event_ids,
                "traceparent": current_traceparent(),
                **scope.model_dump(),
            },
        )
        return job_id

    @staticmethod
    def _context_item(row: Any) -> MemoryContextItem:
        occurred_at = row.get("source_occurred_at")
        offset_seconds = row.get("source_utc_offset_seconds")
        source_event_ids = list(row["event_ids"])
        if occurred_at is not None and offset_seconds is not None:
            source_zone = timezone(timedelta(seconds=offset_seconds))
            occurred_at = occurred_at.astimezone(source_zone)
            if len(source_event_ids) > 1:
                period = _relative_period(row["statement"])
                last = row["last_source_occurred_at"].astimezone(source_zone)
                if period is None or _period_start(occurred_at.date(), period) != _period_start(last.date(), period):
                    occurred_at = None
        else:
            occurred_at = None
        return MemoryContextItem(
            memory_id=str(row["id"]),
            statement=row["statement"],
            layer=MemoryLayer(row["layer"]),
            valid_from=row["valid_from"],
            valid_to=row["valid_to"],
            confidence=row["confidence"],
            source_event_ids=source_event_ids,
            source_occurred_at=occurred_at,
            conflict_memory_ids=list(row["conflict_ids"]),
            query_matched=row.get("query_matched", False),
            subject_matches_query=row.get("subject_matches_query"),
            subject_key=row.get("subject_key"),
            lexical_subject_match=bool(row.get("lexical_subject_match")),
            rerank_eligible=row.get("rerank_eligible", False),
            expires_at=row.get("expires_at"),
            affect=row.get("affect"),
        )

    @staticmethod
    async def _lock_memory_subject(
        connection: AsyncConnection, scope: MemoryScope, memory_id: str
    ) -> str | None:
        row = await connection.execute(
            text(
                """
                SELECT subject_key FROM memory_item
                WHERE id=:id AND tenant_id=:tenant_id AND user_id=:user_id AND agent_id=:agent_id
                """
            ),
            {"id": memory_id, **scope.model_dump()},
        )
        subject_key = row.scalar_one_or_none()
        if subject_key:
            await PostgresRepository._lock_subject(connection, scope, subject_key)
        return subject_key

    @staticmethod
    async def _lock_subject(
        connection: AsyncConnection, scope: MemoryScope, subject_key: str
    ) -> None:
        lock_key = json.dumps(
            [scope.tenant_id, scope.user_id, scope.agent_id, subject_key],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": lock_key},
        )

    @staticmethod
    async def _link_unresolved_conflicts(
        connection: AsyncConnection,
        scope: MemoryScope,
        memory_id: str,
        subject_key: str,
        statement: str,
        confidence: float,
    ) -> bool:
        inserted = await connection.execute(
            text(
                """
                INSERT INTO memory_relation (
                    tenant_id, user_id, agent_id, from_memory_id, to_memory_id,
                    relation, confidence
                )
                SELECT :tenant_id, :user_id, :agent_id, :memory_id, m.id,
                       'contradicts', LEAST(:confidence, m.confidence)
                FROM memory_item m
                JOIN memory_item incoming ON incoming.id=CAST(:memory_id AS uuid)
                WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id
                  AND m.agent_id=:agent_id AND m.id<>CAST(:memory_id AS uuid)
                  AND m.status='active' AND m.subject_key=:subject_key
                  AND incoming.subject_key=:subject_key
                  AND incoming.layer='L3' AND m.layer='L3'
                  AND GREATEST(
                        COALESCE(m.valid_from, '-infinity'::timestamptz),
                        COALESCE(incoming.valid_from, '-infinity'::timestamptz)
                      ) < LEAST(
                        COALESCE(m.valid_to, 'infinity'::timestamptz),
                        COALESCE(m.expires_at, 'infinity'::timestamptz),
                        COALESCE(incoming.valid_to, 'infinity'::timestamptz),
                        COALESCE(incoming.expires_at, 'infinity'::timestamptz)
                      )
                  AND rtrim(lower(regexp_replace(trim(m.statement), '\\s+', ' ', 'g')), '。！!. ')
                      <> rtrim(lower(regexp_replace(trim(:statement), '\\s+', ' ', 'g')), '。！!. ')
                  AND NOT EXISTS (
                      SELECT 1 FROM memory_relation r
                      WHERE r.relation='contradicts'
                        AND ((r.from_memory_id=incoming.id AND r.to_memory_id=m.id)
                             OR (r.from_memory_id=m.id AND r.to_memory_id=incoming.id))
                  )
                ON CONFLICT DO NOTHING
                RETURNING to_memory_id
                """
            ),
            {
                **scope.model_dump(),
                "memory_id": memory_id,
                "subject_key": subject_key,
                "statement": statement,
                "confidence": confidence,
            },
        )
        return inserted.first() is not None


def event_scope(event: InteractionEvent) -> MemoryScope:
    return MemoryScope(
        tenant_id=event.tenant_id,
        user_id=event.user_id,
        agent_id=event.agent_id,
    )
