import argparse
import asyncio
import json
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from math import fsum
from pathlib import Path
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import SettingsError

from memory_system.consolidation import HeuristicExtractor, close_extractor, extract_candidates
from memory_system.embedding import (
    MIN_RECALL_COSINE,
    EmbeddingClient,
    QueryEmbeddingClient,
    build_backfill_embedding_client,
    build_query_embedding_client,
)
from memory_system.llm import (
    AsyncOpenAICompatibleExtractor,
    OpenAICompatibleExtractor,
    build_async_model_extractor,
)
from memory_system.models import (
    ConflictClassification,
    EventSource,
    InteractionEvent,
    MemoryCandidate,
    MemoryLayer,
    MemoryScope,
)
from memory_system.policy import MemoryPolicy, explicitly_opts_out
from memory_system.rerank import RerankClient, build_rerank_client
from memory_system.settings import Settings
from memory_system.system import ConsolidationUnavailable, MemorySystem


class ReadableText(Protocol):
    def read_text(self, encoding: str = "utf-8") -> str: ...


class Extractor(Protocol):
    def extract(self, event: InteractionEvent) -> list[MemoryCandidate]: ...


class GoldCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    content: str = Field(min_length=1)
    occurred_at: AwareDatetime = datetime(2026, 11, 4, tzinfo=UTC)
    source: EventSource = EventSource.USER
    expected_layers: list[MemoryLayer]
    required_fragments: dict[MemoryLayer, list[str]] = Field(default_factory=dict)
    forbidden_fragments: dict[MemoryLayer, list[str]] = Field(default_factory=dict)
    required_time_alternatives: dict[MemoryLayer, list[str]] = Field(default_factory=dict)
    max_ttl_hours: dict[MemoryLayer, int] = Field(default_factory=dict)
    min_ttl_hours: dict[MemoryLayer, int] = Field(default_factory=dict)
    min_arousal: float | None = Field(default=None, ge=0, le=1)
    expected_utility: dict[MemoryLayer, Literal["low", "medium", "high"]] = Field(
        default_factory=dict
    )
    expected_reasons: list[str] = Field(default_factory=list)


def default_gold_path() -> ReadableText:
    return files("memory_system").joinpath("evals/chinese_memory_gold.jsonl")


def evaluate_file(
    path: ReadableText, extractor: Extractor | None = None, *, check_reasons: bool = True,
    working_memory_ttl_hours: int = 72,
) -> tuple[int, list[str]]:
    return asyncio.run(_evaluate_file(
        path, extractor, check_reasons=check_reasons, working_memory_ttl_hours=working_memory_ttl_hours,
    ))


async def _evaluate_file(
    path: ReadableText,
    extractor: Extractor | AsyncOpenAICompatibleExtractor | None = None,
    *,
    check_reasons: bool = True,
    working_memory_ttl_hours: int = 72,
) -> tuple[int, list[str]]:
    if extractor is None:
        extractor = HeuristicExtractor(working_memory_ttl_hours)
    policy = MemoryPolicy(working_memory_ttl_hours)
    failures: list[str] = []
    cases: dict[str, GoldCase] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = GoldCase.model_validate_json(line)
        except ValidationError:
            failures.append(f"line {number}: invalid gold case")
            continue
        if case.id in cases:
            failures.append(f"line {number}: duplicate case id")
        else:
            cases[case.id] = case
    if failures or not cases:
        return 0, failures or ["gold set is empty"]

    for case in cases.values():
        event = InteractionEvent(
            tenant_id="eval-tenant",
            user_id="eval-user",
            agent_id="eval-agent",
            thread_id="eval-thread",
            idempotency_key=str(uuid4()),
            source=case.source,
            content=case.content,
            occurred_at=case.occurred_at,
        )
        accepted: list[str] = []
        accepted_candidates: list[MemoryCandidate] = []
        rejected: list[str] = []
        try:
            candidates = [] if explicitly_opts_out(event) else await extract_candidates(extractor, event)
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            failures.append(f"{case.id}: extraction_error ({type(exc).__name__})")
            continue
        for candidate in candidates:
            decision = policy.evaluate_candidate(candidate, event)
            if decision.allowed:
                accepted.append(candidate.proposed_layer.value)
                accepted_candidates.append(candidate)
            elif decision.reason:
                rejected.append(decision.reason)
        expected_layers = sorted(layer.value for layer in case.expected_layers)
        expected_reasons = sorted(case.expected_reasons)
        missing_content = [
            layer.value
            for layer, fragments in case.required_fragments.items()
            if not any(
                candidate.proposed_layer == layer
                and all(fragment in candidate.statement for fragment in fragments)
                for candidate in accepted_candidates
            )
        ]
        if missing_content:
            failures.append(f"{case.id}: required content missing in {sorted(missing_content)!r}")
        forbidden_content = [
            layer.value
            for layer, fragments in case.forbidden_fragments.items()
            if any(
                candidate.proposed_layer == layer
                and any(fragment in candidate.statement for fragment in fragments)
                for candidate in accepted_candidates
            )
        ]
        if forbidden_content:
            failures.append(f"{case.id}: forbidden content present in {sorted(forbidden_content)!r}")
        for layer, alternatives in case.required_time_alternatives.items():
            if not any(
                candidate.proposed_layer == layer
                and all(fragment in candidate.statement for fragment in case.required_fragments.get(layer, []))
                and any(value in candidate.statement for value in alternatives)
                for candidate in accepted_candidates
            ):
                failures.append(f"{case.id}: expected time wording missing in {layer.value}")
        if case.min_arousal is not None and not any(
            candidate.proposed_layer is MemoryLayer.WORKING
            and candidate.affect is not None
            and candidate.affect.arousal >= case.min_arousal
            for candidate in accepted_candidates
        ):
            failures.append(f"{case.id}: required working-memory affect missing or too weak")
        for candidate in accepted_candidates:
            layer = candidate.proposed_layer
            expected_utility = case.expected_utility.get(layer)
            if expected_utility is not None and candidate.future_utility != expected_utility:
                failures.append(f"{case.id}: unexpected future utility for {layer.value}")
            max_hours = case.max_ttl_hours.get(layer)
            min_hours = case.min_ttl_hours.get(layer)
            if min_hours is not None and (
                candidate.expires_at is None
                or candidate.expires_at < event.occurred_at + timedelta(hours=min_hours)
            ):
                failures.append(f"{case.id}: expiry too early for {layer.value}")
            if max_hours is not None and (
                candidate.expires_at is None
                or not event.occurred_at < candidate.expires_at
                <= event.occurred_at + timedelta(hours=max_hours)
            ):
                failures.append(f"{case.id}: expiry outside expected window for {layer.value}")
        if sorted(accepted) != expected_layers or (
            check_reasons and sorted(set(rejected)) != expected_reasons
        ):
            failures.append(
                f"{case.id}: layers={sorted(accepted)!r}, reasons={sorted(set(rejected))!r}"
            )
    return len(cases), failures


class ConsolidationGoldEvent(BaseModel, extra="forbid"):
    content: str = Field(min_length=1)
    occurred_at: AwareDatetime


class ConsolidationGoldCase(BaseModel, extra="forbid"):
    id: str = Field(min_length=1)
    kind: Literal["episode", "procedure"]
    events: list[ConsolidationGoldEvent] = Field(min_length=2, max_length=8)
    expected_sources: list[int] = Field(default_factory=list)
    required_alternatives: list[list[str]] = Field(default_factory=list)


class ConsolidationGoldRepository:
    def __init__(self, events: dict[str, InteractionEvent]) -> None:
        self.events = events

    async def consolidation_events(self, scope: MemoryScope, event_ids: list[str]):
        return sorted(
            ((event_id, self.events[event_id]) for event_id in event_ids),
            key=lambda pair: (pair[1].occurred_at, pair[0]),
        )

    async def consume_consolidation_quota(self, scope: MemoryScope, limit: int) -> None:
        return None


async def evaluate_consolidation_file(
    path: ReadableText, extractor: OpenAICompatibleExtractor | AsyncOpenAICompatibleExtractor,
) -> tuple[int, list[str]]:
    cases = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return 0, ["could not read consolidation gold set"]
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            case = ConsolidationGoldCase.model_validate_json(line)
        except ValidationError:
            return 0, [f"line {line_number}: invalid consolidation gold case"]
        indexes = set(case.expected_sources)
        if (
            indexes and (len(indexes) < 2 or not indexes <= set(range(1, len(case.events) + 1)))
            or len(indexes) != len(case.expected_sources)
            or any(not group or any(not part for part in group) for group in case.required_alternatives)
        ):
            return 0, [f"line {line_number}: invalid expected evidence or text"]
        if any(prior.id == case.id for prior in cases):
            return 0, [f"line {line_number}: duplicate case id"]
        cases.append(case)
    if not cases:
        return 0, ["consolidation gold set is empty"]
    failures = []
    scope = MemoryScope(tenant_id="gold", user_id="gold", agent_id="gold")
    for case in cases:
        events = {
            str(UUID(int=index)): InteractionEvent(
                **scope.model_dump(), **sample.model_dump(), thread_id="gold",
                idempotency_key=f"{case.id}-{index}", source=EventSource.USER,
            )
            for index, sample in enumerate(case.events, start=1)
        }
        system = MemorySystem(
            ConsolidationGoldRepository(events), MemoryPolicy(), 2048,
            consolidation_extractor=extractor,
        )
        try:
            drafts = await system.propose_consolidation(
                scope, list(events), kind=case.kind, automatic_sources=True,
            )
        except ConsolidationUnavailable:
            failures.append(f"{case.id}: model unavailable")
            continue
        expected = {str(UUID(int=index)) for index in case.expected_sources}
        if not expected:
            if drafts:
                failures.append(f"{case.id}: expected no draft")
        elif not drafts or not all(
            set(draft.source_event_ids) == expected
            and all(any(part in draft.statement for part in group) for group in case.required_alternatives)
            for draft in drafts
        ):
            failures.append(f"{case.id}: missing draft or a draft had unexpected evidence or content")
    return len(cases), failures


_EmbeddingText = Annotated[str, Field(min_length=1, max_length=512)]


class EmbeddingGoldCase(BaseModel, extra="forbid"):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,80}$")
    query: _EmbeddingText
    target: _EmbeddingText | None
    distractors: list[_EmbeddingText] = Field(min_length=1, max_length=6)


def _load_retrieval_gold(path: ReadableText) -> list[EmbeddingGoldCase]:
    try:
        cases = [EmbeddingGoldCase.model_validate_json(line)
                 for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        raise ValueError("invalid retrieval gold set") from None
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("retrieval gold set empty or contains duplicate case IDs")
    if any(case.target in case.distractors for case in cases):
        raise ValueError("target also appears among distractors")
    return cases


def evaluate_embedding_file(
    path: ReadableText, client: EmbeddingClient,
    *, score_report: dict[str, dict[str, float | None]] | None = None,
) -> tuple[int, list[str]]:
    return asyncio.run(_evaluate_embedding_file(path, client, score_report=score_report))


async def _evaluate_embedding_file(
    path: ReadableText, client: EmbeddingClient | QueryEmbeddingClient,
    *, score_report: dict[str, dict[str, float | None]] | None = None,
) -> tuple[int, list[str]]:
    try:
        cases = _load_retrieval_gold(path)
    except ValueError as exc:
        return 0, [str(exc)]

    failures = []
    for case in cases:
        inputs = [case.query, *([case.target] if case.target is not None else []), *case.distractors]
        try:
            if isinstance(client, QueryEmbeddingClient):
                query, *candidates = await client.embed_batch(inputs)
            else:
                query, *candidates = await asyncio.to_thread(client.embed, inputs)
        except (httpx.HTTPError, ValueError):
            failures.append(f"{case.id}: embedding unavailable")
            continue
        scores = [fsum(a * b for a, b in zip(query, candidate, strict=True)) for candidate in candidates]
        target = scores[0] if case.target is not None else None
        distractor = max(scores if target is None else scores[1:])
        if score_report is not None:
            score_report[case.id] = {"target_cosine": target, "best_distractor_cosine": distractor}
        if target is None and distractor >= MIN_RECALL_COSINE:
            failures.append(f"{case.id}: unrelated candidate reaches recall threshold")
        elif target is not None:
            if target < MIN_RECALL_COSINE:
                failures.append(f"{case.id}: target below recall threshold")
            elif target <= distractor:
                failures.append(f"{case.id}: target not uniquely first")
    return len(cases), failures


async def evaluate_rerank_file(
    path: ReadableText, client: RerankClient,
    *, rank_report: dict[str, dict[str, int | None]],
) -> tuple[int, list[str]]:
    try:
        cases = _load_retrieval_gold(path)
    except ValueError as exc:
        return 0, [str(exc)]
    policy = MemoryPolicy()
    if any(
        not policy.evaluate_explicit_memory(text).allowed
        for case in cases
        for text in [case.query, *case.distractors, *([case.target] if case.target is not None else [])]
    ):
        return 0, ["retrieval gold set contains text blocked by policy"]

    failures = []
    total = 0
    for case in cases:
        if case.target is None:
            continue
        total += 1
        documents = [case.target, *case.distractors]
        ranks: dict[str, int | None] = {}
        for label, inputs in (("target_first", documents), ("target_last", documents[::-1])):
            try:
                order = await client.rank(case.query, inputs)
            except (httpx.HTTPError, ValueError):
                ranks[label] = None
                failures.append(f"{case.id}: {label} rerank unavailable")
                continue
            rank = order.index(inputs.index(case.target)) + 1
            ranks[label] = rank
            if rank != 1:
                failures.append(f"{case.id}: {label} target ranked {rank}, expected 1")
        rank_report[case.id] = ranks
    if not total:
        return 0, ["retrieval gold set contains no cases with a target"]
    return total, failures


_ConflictText = Annotated[str, Field(min_length=1, max_length=512)]


class ConflictGoldCase(BaseModel, extra="forbid"):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,80}$")
    statements: tuple[_ConflictText, _ConflictText]
    expected: ConflictClassification


def evaluate_conflict_file(
    path: ReadableText, model: OpenAICompatibleExtractor,
    *, order_report: dict[str, dict[str, str]] | None = None,
) -> tuple[int, list[str]]:
    return asyncio.run(_evaluate_conflict_file(path, model, order_report=order_report))


async def _evaluate_conflict_file(
    path: ReadableText, model: OpenAICompatibleExtractor | AsyncOpenAICompatibleExtractor,
    *, order_report: dict[str, dict[str, str]] | None = None,
) -> tuple[int, list[str]]:
    try:
        cases = [ConflictGoldCase.model_validate_json(line)
                 for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return 0, ["invalid conflict gold set"]
    if not cases or len({case.id for case in cases}) != len(cases):
        return 0, ["conflict gold set empty or contains duplicate case IDs"]
    policy = MemoryPolicy()
    if any(not policy.evaluate_explicit_memory(s).allowed for case in cases for s in case.statements):
        return 0, ["conflict gold set contains statements blocked by policy"]

    failures = []
    for case in cases:
        left, right = case.statements
        results = {"expected": case.expected}
        for direction, statements in (("forward", (left, right)), ("reverse", (right, left))):
            try:
                if isinstance(model, AsyncOpenAICompatibleExtractor):
                    assessment = await model.assess_conflict(statements)
                else:
                    assessment = await asyncio.to_thread(model.assess_conflict, statements)
                actual = assessment.classification
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
                results[direction] = "unavailable"
                failures.append(f"{case.id}: {direction} assessment unavailable")
                continue
            results[direction] = actual
            if actual != case.expected:
                failures.append(f"{case.id}: {direction} expected {case.expected}, got {actual}")
        if order_report is not None:
            order_report[case.id] = results
    return len(cases), failures


async def probe_models(settings: Settings) -> dict[str, str]:
    """Exercise the actual transport and response validators with synthetic evidence."""
    results: dict[str, str] = {}

    async def probe(name, operation, *args, **kwargs):
        try:
            await operation(*args, **kwargs)
        except httpx.HTTPStatusError as exc:
            results[name] = f"http_{exc.response.status_code}"
        except httpx.TimeoutException:
            results[name] = "timeout"
        except httpx.RequestError:
            results[name] = "transport_error"
        except ConsolidationUnavailable:
            results[name] = "consolidation_unavailable"
        except (ValueError, KeyError, IndexError, TypeError):
            results[name] = "invalid_response"
        else:
            results[name] = "ok"

    scope = MemoryScope(tenant_id="probe", user_id="probe", agent_id="probe")
    events = {
        str(UUID(int=index)): InteractionEvent(
            **scope.model_dump(), thread_id="probe", idempotency_key=str(index),
            source=EventSource.USER, occurred_at=datetime.now(UTC),
            content=content,
        )
        for index, content in enumerate((
            "请记住：我喜欢简洁回答", "发布前核对清单并完成冒烟测试。",
            "第二次发布也核对清单并通过了冒烟测试。",
        ), start=1)
    }
    async with AsyncExitStack() as resources:
        if settings.extraction_mode != "heuristic":
            extractor = build_async_model_extractor(settings, settings.extraction_model)
            if extractor is not None:
                resources.push_async_callback(extractor.aclose)
                await probe("extraction", extractor.extract, events[str(UUID(int=1))])
        consolidation = build_async_model_extractor(settings, settings.consolidation_model)
        if consolidation is not None:
            resources.push_async_callback(consolidation.aclose)
            system = MemorySystem(
                ConsolidationGoldRepository(events), MemoryPolicy(), 2048,
                consolidation_extractor=consolidation,
            )
            for kind in ("episode", "procedure"):
                await probe(f"consolidation_{kind}", system.propose_consolidation,
                            scope, list(events)[1:], kind=kind)
            await probe("conflict_assessment", consolidation.assess_conflict,
                        ("默认使用深色主题。", "默认使用浅色主题。"))
        embedding = build_backfill_embedding_client(settings)
        if embedding is not None:
            resources.push_async_callback(embedding.http.aclose)
            await probe("embedding", embedding.embed_batch, ["备份数据库", "核对发布清单"])
        query_embedding = build_query_embedding_client(settings)
        if query_embedding is not None:
            resources.push_async_callback(query_embedding.http.aclose)
            await probe("query_embedding", query_embedding.embed, "何时备份数据库？")
        reranker = build_rerank_client(settings)
        if reranker is not None:
            resources.push_async_callback(reranker.http.aclose)
            await probe("rerank", reranker.rank, "何时备份数据库？",
                        ["每周日备份数据库。", "发布前核对清单。"])
    return results


async def _evaluate_configured(args: argparse.Namespace, parser: argparse.ArgumentParser) -> tuple[int, list[str], dict]:
    settings = Settings()  # type: ignore[call-arg]
    async with AsyncExitStack() as resources:
        if args.configured_embedding:
            client = build_backfill_embedding_client(settings)
            if client is None:
                parser.error("MEMORY_EMBEDDING_MODEL, MEMORY_EMBEDDING_DIMENSIONS and MEMORY_MODEL_BASE_URL are required")
            await resources.enter_async_context(client.http)
            scores: dict[str, dict[str, float | None]] = {}
            total, failures = await _evaluate_embedding_file(
                args.path or files("memory_system").joinpath("evals/chinese_embedding_gold.jsonl"),
                client, score_report=scores,
            )
            return total, failures, {"min_recall_cosine": MIN_RECALL_COSINE, "scores": scores}
        if args.configured_rerank:
            reranker = build_rerank_client(settings)
            if reranker is None:
                parser.error("MEMORY_RERANK_MODEL and MEMORY_MODEL_BASE_URL are required")
            await resources.enter_async_context(reranker.http)
            ranks: dict[str, dict[str, int | None]] = {}
            total, failures = await evaluate_rerank_file(
                args.path or files("memory_system").joinpath("evals/chinese_embedding_gold.jsonl"),
                reranker, rank_report=ranks,
            )
            return total, failures, {"ranks": ranks}
        if args.configured_conflict or args.configured_consolidation:
            model = build_async_model_extractor(settings, settings.consolidation_model)
            if model is None:
                parser.error("MEMORY_CONSOLIDATION_MODEL and MEMORY_MODEL_BASE_URL are required")
            resources.push_async_callback(model.aclose)
            if args.configured_conflict:
                orders: dict[str, dict[str, str]] = {}
                total, failures = await _evaluate_conflict_file(
                    args.path or files("memory_system").joinpath("evals/chinese_conflict_gold.jsonl"),
                    model, order_report=orders,
                )
                return total, failures, {"orders": orders}
            total, failures = await evaluate_consolidation_file(
                args.path or files("memory_system").joinpath("evals/chinese_consolidation_gold.jsonl"), model,
            )
            return total, failures, {}

        from memory_system.worker import build_extractor

        extractor = build_extractor(settings, asynchronous=True)
        resources.push_async_callback(close_extractor, extractor)
        total, failures = await _evaluate_file(
            args.path or default_gold_path(), extractor,
            check_reasons=settings.extraction_mode == "heuristic",
            working_memory_ttl_hours=settings.working_memory_ttl_hours,
        )
        return total, failures, {}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Chinese memory gold set")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--configured-extractor",
        action="store_true",
        help="Use worker settings; eligible sample text may be sent to the configured model",
    )
    mode.add_argument(
        "--configured-consolidation", action="store_true",
        help="Send synthetic multi-event cases to the configured consolidation model",
    )
    mode.add_argument(
        "--configured-embedding", action="store_true",
        help="Send Chinese retrieval gold cases to the configured embedding model",
    )
    mode.add_argument(
        "--configured-rerank", action="store_true",
        help="Check the configured reranker with targets placed first and last in Chinese gold cases",
    )
    mode.add_argument(
        "--configured-conflict", action="store_true",
        help="Send conflict gold pairs in both orders to the configured consolidation model",
    )
    mode.add_argument("--probe-models", action="store_true",
                      help="Check configured model protocols using only built-in synthetic samples")
    parser.add_argument(
        "path",
        nargs="?",
        type=Path,
    )
    args = parser.parse_args()
    if args.probe_models:
        if args.path is not None:
            parser.error("--probe-models only uses built-in samples and takes no path")
        try:
            settings = Settings()  # type: ignore[call-arg]
        except (ValidationError, SettingsError):
            parser.error("invalid memory settings for model probe")
        try:
            results = asyncio.run(probe_models(settings))
        except httpx.InvalidURL:
            parser.error("invalid model gateway URL")
        if not results:
            parser.error("no model capabilities configured")
        print(json.dumps({"capabilities": results}))
        if any(result != "ok" for result in results.values()):
            raise SystemExit(1)
        return
    if any((args.configured_embedding, args.configured_rerank, args.configured_conflict,
            args.configured_consolidation, args.configured_extractor)):
        total, failures, details = asyncio.run(_evaluate_configured(args, parser))
    else:
        total, failures = evaluate_file(args.path or default_gold_path())
        details = {}
    print(json.dumps({"cases": total, "failures": failures, **details}, ensure_ascii=False))
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
