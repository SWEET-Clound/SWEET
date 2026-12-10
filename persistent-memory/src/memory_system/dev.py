import argparse
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
import psycopg
from alembic import command
from alembic.config import Config
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.engine import make_url

from memory_system.client import MemoryClient
from memory_system.event_cipher import EventCipher
from memory_system.models import EventRequest, EventSource, ForgetRequest, RecallRequestBody
from memory_system.postgres import (
    DATABASE_WRITABLE_PROBE_SQL,
    PGVECTOR_PROBE_SQL,
    SCOPED_MEMORY_TABLES,
    ReadOnlyDatabase,
)
from memory_system.settings import Settings

WORKER_HEARTBEAT_METRIC = "memory_worker_event_loop_heartbeat_timestamp_seconds"


def migrate_main() -> None:
    package_migrations = Path(__file__).with_name("migrations")
    source_migrations = Path(__file__).resolve().parents[2] / "migrations"
    migrations = package_migrations if package_migrations.is_dir() else source_migrations
    if not migrations.is_dir():
        raise RuntimeError("packaged Alembic migrations are missing")
    config = Config()
    config.set_main_option("script_location", str(migrations))
    command.upgrade(config, "head")


def issue_dev_token(
    settings: Settings,
    tenant_id: str,
    user_id: str,
    agent_id: str,
    lifetime_minutes: int = 60,
) -> str:
    if settings.environment != "development" or settings.dev_jwt_secret is None:
        raise RuntimeError("development token issuing is disabled")
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": now,
            "exp": now + timedelta(minutes=lifetime_minutes),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "agent_id": agent_id,
            "memory_purposes": [
                "conversation",
                "task",
                "history",
                "support",
                "review",
                "audit",
            ],
            "memory_write": True,
        },
        settings.dev_jwt_secret.get_secret_value(),
        algorithm="HS256",
    )


def token_main() -> None:
    parser = argparse.ArgumentParser(description="Issue a development-only memory token")
    parser.add_argument("--tenant", default="demo-tenant")
    parser.add_argument("--user", default="demo-user")
    parser.add_argument("--agent", default="demo-agent")
    parser.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args()
    settings = Settings()  # type: ignore[call-arg]
    print(
        issue_dev_token(
            settings,
            tenant_id=args.tenant,
            user_id=args.user,
            agent_id=args.agent,
            lifetime_minutes=args.minutes,
        )
    )


def worker_health_main() -> None:
    parser = argparse.ArgumentParser(description="Check the memory Worker database connection")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument(
        "--check-event-key-retirement", action="store_true",
        help="Count events that still need rotation, backfill or investigation before retiring the old key",
    )
    checks.add_argument("--check-event-loop", action="store_true", help="Require a recent Worker heartbeat")
    args = parser.parse_args()
    settings = Settings()  # type: ignore[call-arg]
    if settings.worker_database_url is None:
        raise RuntimeError("MEMORY_WORKER_DATABASE_URL is required")
    cipher = settings.build_event_cipher()
    if args.check_event_key_retirement and cipher is None:
        parser.error("an event encryption key is required for the retirement check")
    if args.check_event_loop:
        if settings.worker_metrics_port is None:
            parser.error("MEMORY_WORKER_METRICS_PORT is required for the event-loop check")
        check_worker_event_loop(settings.worker_metrics_host, settings.worker_metrics_port)
    counts = check_worker_database(
        settings.worker_database_url.get_secret_value(), embedding_use_pgvector=settings.embedding_use_pgvector,
        require_dedicated_role=settings.environment == "production",
        embedding_enabled=bool(settings.embedding_model) and not args.check_event_key_retirement,
        consolidation_enabled=bool(settings.consolidation_model) and not args.check_event_key_retirement,
        retirement_cipher=cipher if args.check_event_key_retirement else None,
    )
    if counts is not None:
        pending = any(count for state, count in counts.items() if state != "primary")
        print(json.dumps({"ready_to_retire": not pending, "events": counts}))
        if pending:
            raise SystemExit(1)


def check_worker_event_loop(host: str, port: int) -> None:
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    url = httpx.URL(scheme="http", host=host, port=port, path="/metrics")
    try:
        with httpx.Client(timeout=2, trust_env=False) as http:
            metrics = http.get(url).raise_for_status().text
        for family in text_string_to_metric_families(metrics):
            for sample in family.samples:
                if sample.name == WORKER_HEARTBEAT_METRIC and 0 <= time.time() - sample.value <= 20:
                    return
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("memory worker heartbeat is unavailable") from None
    raise RuntimeError("memory worker heartbeat is missing or stale")


def check_worker_database(
    database_url: str, *, embedding_use_pgvector: bool = False, require_dedicated_role: bool = False,
    embedding_enabled: bool = False, consolidation_enabled: bool = False,
    retirement_cipher: EventCipher | None = None,
) -> dict[str, int] | None:
    args, options = PGDialect_psycopg().create_connect_args(make_url(database_url))
    options.setdefault("connect_timeout", 3)
    with psycopg.connect(*args, **options) as connection:
        if retirement_cipher is not None:
            connection.read_only = True
            if connection.execute("SELECT pg_catalog.pg_is_in_recovery()").fetchone() != (False,):
                raise ReadOnlyDatabase("event key retirement requires the primary database")
        elif connection.execute(DATABASE_WRITABLE_PROBE_SQL).fetchone() != (True,):
            raise ReadOnlyDatabase("memory database connection is read-only")
        role = connection.execute(
            "SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        if role is None or not role[0]:
            raise RuntimeError("memory worker requires a database role with BYPASSRLS")
        if require_dedicated_role:
            permitted = connection.execute("""
                SELECT NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles r
                    WHERE (
                        r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
                        OR r.rolname IN ('pg_read_all_data', 'pg_write_all_data')
                    ) AND pg_catalog.pg_has_role(session_user, r.oid, 'MEMBER')
                ) AND NOT EXISTS (
                    SELECT 1 FROM unnest(%s::text[]) AS required(name)
                    JOIN pg_catalog.pg_class c ON c.oid=pg_catalog.to_regclass(required.name)
                    WHERE pg_catalog.pg_has_role(session_user, c.relowner, 'MEMBER')
                )
                """, (list(SCOPED_MEMORY_TABLES),)).fetchone()
            if not permitted or not permitted[0]:
                raise RuntimeError("production memory worker requires a dedicated database role")
        if embedding_use_pgvector:
            connection.execute(PGVECTOR_PROBE_SQL)
        connection.execute(
            """
            SELECT memory_event.ciphertext, memory_event.ciphertext_key_id,
                   memory_event.ciphertext_retry_at, memory_event.background_eligible_at,
                   memory_consolidation_opt_in.enabled_at,
                   memory_consolidation_run.drafts, memory_consolidation_run.source_ids,
                   memory_consolidation_run.retry_at, memory_relation.resolved_at,
                   memory_evidence.linked_at, memory_evidence.working_expires_at,
                   memory_outbox.traceparent, memory_outbox.tracestate, deletion_job.traceparent
            FROM memory_outbox, deletion_job, memory_event, memory_item,
                          memory_candidate_decision, memory_recall_diagnostic,
                          memory_write_rate_limit, memory_embedding, memory_dependency,
                          memory_affect_observation, memory_evidence, memory_consolidation_opt_in,
                          memory_consolidation_run, memory_relation
            LIMIT 0
            """
        )
        if require_dedicated_role:
            missing = connection.execute("""
                WITH required_columns (table_name, operation, columns) AS (VALUES
                    ('memory_outbox', 'UPDATE', ARRAY[
                        'status', 'attempts', 'locked_at', 'available_at', 'completed_at', 'error_code', 'tracestate'
                    ]),
                    ('deletion_job', 'UPDATE', ARRAY[
                        'status', 'attempts', 'locked_at', 'available_at', 'completed_at', 'error_code', 'traceparent'
                    ]),
                    ('memory_event', 'UPDATE', ARRAY[
                        'content', 'metadata', 'ciphertext', 'ciphertext_key_id', 'ciphertext_retry_at',
                        'occurred_utc_offset_seconds', 'background_eligible_at', 'prohibited_from_memory', 'redacted_at'
                    ]),
                    ('memory_item', 'UPDATE', ARRAY[
                        'confidence', 'expires_at', 'status', 'subject_key', 'affect',
                        'sensitivity', 'poisoning_flags', 'updated_at'
                    ]),
                    ('memory_item', 'INSERT', ARRAY[
                        'id', 'tenant_id', 'user_id', 'agent_id', 'statement', 'layer', 'kind', 'status',
                        'confidence', 'policy_version', 'valid_from', 'valid_to', 'expires_at', 'fingerprint',
                        'future_utility', 'durability', 'affect', 'subject_key', 'sensitivity', 'poisoning_flags'
                    ]),
                    ('memory_evidence', 'INSERT', ARRAY['memory_id', 'event_id', 'working_expires_at']),
                    ('memory_affect_observation', 'INSERT', ARRAY[
                        'memory_id', 'event_id', 'affect', 'observed_at', 'expires_at'
                    ]),
                    ('memory_candidate_decision', 'INSERT', ARRAY[
                        'id', 'tenant_id', 'user_id', 'agent_id', 'event_id', 'candidate_ordinal', 'kind',
                        'proposed_layer', 'subject_key', 'sensitivity', 'poisoning_flags', 'outcome', 'reason',
                        'policy_version', 'stored_memory_id'
                    ]),
                    ('memory_relation', 'INSERT', ARRAY[
                        'tenant_id', 'user_id', 'agent_id', 'from_memory_id', 'to_memory_id', 'relation', 'confidence'
                    ]),
                    ('memory_audit', 'INSERT', ARRAY['id', 'tenant_id', 'user_id', 'agent_id', 'action', 'target_id'])
                ), optional_columns (table_name, operation, columns, enabled) AS (VALUES
                    ('memory_embedding', 'INSERT', ARRAY['memory_id', 'model', 'dimensions', 'embedding'], %s),
                    ('memory_embedding', 'UPDATE', ARRAY['embedding'], %s),
                    ('memory_consolidation_run', 'INSERT', ARRAY[
                        'tenant_id', 'user_id', 'agent_id', 'source_digest', 'drafts', 'source_ids', 'retry_at'
                    ], %s),
                    ('memory_consolidation_run', 'UPDATE', ARRAY['drafts', 'retry_at'], %s)
                ), checked_columns AS (
                    SELECT * FROM required_columns
                    UNION ALL
                    SELECT table_name, operation, columns FROM optional_columns WHERE enabled
                ), required_deletes (table_name) AS (VALUES
                    ('memory_outbox'), ('memory_item'), ('memory_affect_observation'), ('memory_candidate_decision'),
                    ('memory_recall_diagnostic'), ('memory_consolidation_run')
                )
                SELECT table_name || '.' || column_name || ' ' || operation AS permission
                FROM checked_columns
                CROSS JOIN LATERAL unnest(columns) AS required(column_name)
                WHERE pg_catalog.has_column_privilege(
                    pg_catalog.to_regclass(table_name), column_name, operation
                ) IS NOT TRUE
                UNION ALL
                SELECT table_name || ' DELETE'
                FROM required_deletes
                WHERE pg_catalog.has_table_privilege(
                    pg_catalog.to_regclass(table_name), 'DELETE'
                ) IS NOT TRUE
                UNION ALL
                SELECT 'memory_consolidation_opt_in UPDATE (row lock)'
                WHERE %s AND pg_catalog.has_any_column_privilege(
                    pg_catalog.to_regclass('memory_consolidation_opt_in'), 'UPDATE'
                ) IS NOT TRUE
                ORDER BY permission
                LIMIT 1
                """, (embedding_enabled, embedding_enabled, consolidation_enabled,
                      consolidation_enabled, consolidation_enabled)).fetchone()
            if missing is not None:
                raise RuntimeError(f"production memory worker lacks {missing[0]}")
        if retirement_cipher is None:
            return None
        counts = dict.fromkeys(("primary", "fallback", "unknown", "untagged", "plaintext"), 0)
        for state, count in connection.execute("""
            SELECT CASE
                WHEN ciphertext IS NULL THEN 'plaintext'
                WHEN ciphertext_key_id IS NULL THEN 'untagged'
                WHEN ciphertext_key_id=%s THEN 'primary'
                WHEN ciphertext_key_id=%s THEN 'fallback'
                ELSE 'unknown'
            END AS state, count(*)
            FROM memory_event
            WHERE redacted_at IS NULL
            GROUP BY state
            """, (retirement_cipher.key_id, retirement_cipher.fallback_key_id)):
            counts[state] = count
        return counts


def smoke_main() -> None:
    parser = argparse.ArgumentParser(description="Run the local memory end-to-end smoke flow")
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--timeout", type=float, default=20)
    args = parser.parse_args()
    settings = Settings()  # type: ignore[call-arg]
    token = issue_dev_token(settings, "smoke-tenant", "smoke-user", "smoke-agent")
    headers = {"Authorization": f"Bearer {token}"}
    event_key = f"smoke-event-{uuid4()}"
    command_key = f"smoke-command-{uuid4()}"

    with httpx.Client(base_url=args.base_url, headers=headers, timeout=5) as client:
        memory = MemoryClient(client)
        memory.record_event(
            EventRequest(
                thread_id="smoke-thread",
                source=EventSource.USER,
                content="请记住：我喜欢简洁回答",
                occurred_at=datetime.now(UTC),
            ),
            event_key,
        )

        deadline = time.monotonic() + args.timeout
        memories = []
        while time.monotonic() < deadline:
            response = client.get("/v1/memory/items")
            response.raise_for_status()
            memories = [item for item in response.json() if item["statement"] == "我喜欢简洁回答"]
            if memories:
                break
            time.sleep(0.25)
        if not memories:
            raise RuntimeError("worker did not create the automatic memory before timeout")

        recall = RecallRequestBody(
            thread_id="smoke-recall-thread",
            query="我的回答偏好是什么？",
            purpose="conversation",
            token_budget=512,
            request_time=datetime.now(UTC),
        )
        memory_id = memories[0]["memory_id"]
        context = memory.build_context(recall)
        if not any(item.memory_id == memory_id for item in context.items):
            raise RuntimeError("stored memory was not recalled")

        forget = memory.execute_command(
            ForgetRequest(action="forget", memory_ids=[memory_id]), command_key
        )
        deletion_job_id = forget.deletion_job_id
        if not deletion_job_id:
            raise RuntimeError("forget command did not schedule deletion")
        while time.monotonic() < deadline:
            if memory.deletion_status(deletion_job_id).status == "completed":
                after = memory.build_context(recall.model_copy(update={"request_time": datetime.now(UTC)}))
                if any(item.memory_id == memory_id for item in after.items):
                    raise RuntimeError("deleted memory was recalled")
                print("smoke ok: event -> automatic memory -> recall -> deletion -> no recall")
                return
            time.sleep(0.25)
    raise RuntimeError("deletion did not complete before timeout")
