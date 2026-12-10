import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Literal

from prometheus_client import Counter

from memory_system.llm import AsyncOpenAICompatibleExtractor
from memory_system.models import (
    AffectSignal,
    CandidateDecision,
    EventJob,
    EventSource,
    InteractionEvent,
    MemoryCandidate,
    MemoryLayer,
)
from memory_system.policy import EPISODIC_TTL, REMEMBER_PREFIX, MemoryPolicy, explicitly_opts_out

_NEGATIVE_HIGH_AROUSAL = (
    "特别难过",
    "非常难过",
    "压力特别大",
    "压力非常大",
    "非常焦虑",
    "特别焦虑",
    "崩溃",
    "terrified",
    "overwhelmed",
    "extremely anxious",
)
_HIGH_AROUSAL_MENTION = re.compile(
    r"(?P<negation>(?:并没有|并不是|不再|并不|没有|不算|不至于|不|没|\bnot)\s*)?"
    + "(?:" + "|".join(map(re.escape, _NEGATIVE_HIGH_AROUSAL)) + ")",
    re.IGNORECASE,
)
_CLAUSES = re.compile(r"[^，,。！？!?；;\n]*[，,。！？!?；;\n]+|[^，,。！？!?；;\n]+")
_CLAUSE_OPENING = r"\s*(?:(?:可是|但是|不过|而|但)\s*)?"
_THIRD_PARTY = r"(?:他们|她们|他|她|同事|朋友|室友|家人|队友|别人|对方|有人)"
_REPORTED_QUOTE = re.compile(
    r"(?:^|(?<=[，,。！？!?；;\n]))" + _CLAUSE_OPENING + r"(?:我的?)?" + _THIRD_PARTY
    + r"(?:告诉我|对我说|跟我说|问我|表示|提到|说|问)\s*[：:]?\s*"
    + r'(?:“[^”\n]*”|「[^」\n]*」|『[^』\n]*』|"[^"\n]*")'
)
_REPORTED_AFFECT_PREFIX = re.compile(
    _CLAUSE_OPENING + r"(?:听说|据说)?(?:我的?)?" + _THIRD_PARTY
    + r"(?:说|表示|觉得|感觉|提到|告诉我|他们|她们|他|她|自己|也|依然|仍然|今天|现在|目前|很|正)*\s*"
)
_SELF_AFFECT_CLAUSE = re.compile(_CLAUSE_OPENING + r"我")
_PAST_AFFECT_PREFIX = re.compile(
    _CLAUSE_OPENING + r"我?"
    r"(?:昨天|前天|上周|上个月|昨晚|昨夜|之前|那时候|那时|当时|那天|曾经|原先|原本|今天早些时候)"
    r"我?(?:一度|曾经|感觉|觉得|确实|也|很)*\s*"
)
_CURRENT_AFFECT_CLAUSE = re.compile(
    _CLAUSE_OPENING + r"我?(?:现在|目前|今天|此刻|到现在|仍然|依然|依旧|还在|还是)"
)
_BOUNDED_EVENT_MARKERS = ("会议", "预约", "截止", "提醒我", "计划", "复诊", "面试")
_TIME_MARKERS = ("明天", "后天", "下周", "下个月", "上午", "下午", "今晚")
_EXPLICIT_EVENT_PRIORITY = re.compile(
    r"(?<!不)(?<!不用)(?<!不必)(?<!无需)(?<!不要)(?<!别)提醒我"
    r"|(?:届时|到时)截止|截止(?:时间|日期)?\s*(?:是|为|在|到|于)"
)
_CANCELLED_COMMITMENT = re.compile(
    r"(?<!没有)(?<!并未)(?<!并非)(?<!不是)"
    r"(?:已(?:经)?取消|取消了|不再举行|不(?:再|打算|会)?(?:参加|出席))"
)
_ORIGINAL_COMMITMENT_TIME = re.compile(r"\s*(?:原定|原计划)")
_UNSCHEDULED_COMMITMENT = re.compile(
    r"(?:时间|日期)\s*(?:待定|未定|尚未确定|还没确定|还未确定)"
)
_UNQUALIFIED_TIME = re.compile(_CLAUSE_OPENING + r"(?:具体|确切)?\s*")
_ILLUSTRATIVE_SENTENCE = re.compile(
    r"(?:^|(?<=[。！？!?；;\n]))[ \t]*(?:我?只是[ \t]*)?"
    r"(?:举例|举个例子|例如|比如|假设|假如)[^。！？!?；;\n]*[。！？!?；;]?"
)
_LOG = logging.getLogger(__name__)
_SENSITIVITY_ORDER = ("low", "medium", "high", "secret")
_HYBRID_EXTRACTIONS = Counter(
    "memory_hybrid_extractions_total", "Hybrid extraction results before candidate policy", ("outcome",),
)
for _outcome in ("complete", "degraded", "failed"):
    _HYBRID_EXTRACTIONS.labels(outcome=_outcome)

_CANDIDATE_DECISIONS = Counter(
    "memory_candidate_decisions_total",
    "Policy decisions for extracted memory candidates",
    ("decision", "reason", "layer"),
)


def _current_affect_text(text: str) -> str:
    clauses = []
    excluded: Literal["reported", "past"] | None = None
    for match in _CLAUSES.finditer(text):
        clause = match.group()
        affect = _HIGH_AROUSAL_MENTION.search(clause)
        prefix = clause[:affect.start()] if affect else ""
        if _REPORTED_AFFECT_PREFIX.fullmatch(prefix):
            excluded = "reported"
        elif _PAST_AFFECT_PREFIX.fullmatch(prefix):
            excluded = "past"
        elif (
            (excluded == "reported" and _SELF_AFFECT_CLAUSE.match(clause))
            or (excluded == "past" and _CURRENT_AFFECT_CLAUSE.match(clause))
        ):
            excluded = None
        if excluded is None:
            clauses.append(clause)
        if clause[-1] not in "，,":
            excluded = None
    return "".join(clauses)


def _active_commitment_text(text: str) -> str:
    clauses = []
    cancelled = False
    for match in _CLAUSES.finditer(text):
        clause = match.group()
        unscheduled = _UNSCHEDULED_COMMITMENT.search(clause)
        if unscheduled:
            if (
                clauses and clauses[-1][-1] in "，,"
                and (
                    _UNQUALIFIED_TIME.fullmatch(clause[:unscheduled.start()])
                    or not any(marker in clauses[-1] for marker in _TIME_MARKERS)
                )
            ):
                clauses.pop()
            cancelled = False
            continue
        omitted = _CANCELLED_COMMITMENT.search(clause) or (
            cancelled and _ORIGINAL_COMMITMENT_TIME.match(clause)
        )
        if not omitted:
            clauses.append(clause)
        cancelled = bool(omitted) and clause[-1] in "，,"
    return "".join(clauses)


class HeuristicExtractor:
    """Offline-safe baseline; optional model extraction can replace it later."""

    def __init__(self, working_memory_ttl_hours: int = 72) -> None:
        self.working_memory_ttl_hours = working_memory_ttl_hours

    def extract(self, event: InteractionEvent) -> list[MemoryCandidate]:
        if event.source is not EventSource.USER:
            return []
        if explicitly_opts_out(event):
            return []

        explicit = REMEMBER_PREFIX.match(event.content)
        if explicit:
            return [
                self._candidate(
                    event,
                    statement=explicit.group("fact").strip(),
                    layer=MemoryLayer.SEMANTIC,
                    kind="explicit_preference",
                    utility="high",
                    durability="stable",
                    confidence=1.0,
                )
            ]

        current = _ILLUSTRATIVE_SENTENCE.sub("", _REPORTED_QUOTE.sub(" ", event.content))
        affect_text = _current_affect_text(current)
        commitment_text = _active_commitment_text(current)
        statement = commitment_text.strip()
        affect_statement = affect_text.strip()
        if (
            (affect_text != event.content or commitment_text != event.content)
            and not MemoryPolicy().evaluate_explicit_memory(event.content).allowed
        ):
            # Preserve policy rejection when the omitted text contains unsafe content.
            statement = affect_statement = event.content.strip()

        candidates: list[MemoryCandidate] = []
        if any(match["negation"] is None for match in _HIGH_AROUSAL_MENTION.finditer(affect_text)):
            affect = AffectSignal(
                valence=-0.8,
                arousal=0.85,
                labels=["distress"],
                confidence=0.75,
                observed_at=event.occurred_at,
                derived_from="text",
            )
            candidates.append(
                self._candidate(
                    event,
                    statement=affect_statement,
                    layer=MemoryLayer.WORKING,
                    kind="current_affect",
                    utility="medium",
                    durability="transient",
                    confidence=affect.confidence,
                    affect=affect,
                    expires_at=event.occurred_at
                    + timedelta(hours=self.working_memory_ttl_hours),
                )
            )
        if any(marker in commitment_text for marker in _BOUNDED_EVENT_MARKERS) and any(
            marker in commitment_text for marker in _TIME_MARKERS
        ):
            candidates.append(
                self._candidate(
                    event,
                    statement=statement,
                    layer=MemoryLayer.EPISODIC,
                    kind="bounded_commitment",
                    utility="high" if _EXPLICIT_EVENT_PRIORITY.search(commitment_text) else "medium",
                    durability="uncertain",
                    confidence=0.85,
                    expires_at=event.occurred_at + EPISODIC_TTL,
                )
            )
        return candidates

    @staticmethod
    def _candidate(
        event: InteractionEvent,
        *,
        statement: str,
        layer: MemoryLayer,
        kind: str,
        utility: Literal["low", "medium", "high"],
        durability: Literal["transient", "uncertain", "stable"],
        confidence: float,
        affect: AffectSignal | None = None,
        expires_at: datetime | None = None,
    ) -> MemoryCandidate:
        return MemoryCandidate(
            statement=statement,
            proposed_layer=layer,
            kind=kind,
            subject_key=None,
            valid_from=event.occurred_at,
            valid_to=None,
            expires_at=expires_at,
            source_event_ids=[],
            confidence=confidence,
            future_utility=utility,
            durability=durability,
            affect=affect,
            sensitivity="low",
            poisoning_flags=[],
        )


class Consolidator:
    def __init__(
        self,
        extractor: HeuristicExtractor,
        policy: MemoryPolicy,
        write_status: Literal["active", "quarantined"] = "active",
    ) -> None:
        self.extractor = extractor
        self.policy = policy
        self.write_status = write_status

    async def process(self, repository, job: EventJob) -> list[str]:
        if explicitly_opts_out(job.event):
            return []
        extracted = await extract_candidates(self.extractor, job.event)
        candidates: list[MemoryCandidate] = []
        decisions: list[CandidateDecision] = []
        for candidate in extracted:
            decision = self.policy.evaluate_candidate(candidate, job.event)
            _CANDIDATE_DECISIONS.labels(
                decision="allowed" if decision.allowed else "rejected",
                reason=decision.reason or "allowed",
                layer=candidate.proposed_layer.value,
            ).inc()
            if decision.allowed:
                if (
                    candidate.proposed_layer is MemoryLayer.EPISODIC
                    and candidate.valid_from is not None
                    and candidate.valid_from > job.event.occurred_at
                ):
                    candidate = candidate.model_copy(update={"valid_from": job.event.occurred_at})
                candidates.append(candidate)
                outcome = "quarantined" if self.write_status == "quarantined" else "stored"
                reason = "policy_allowed"
            else:
                outcome = "rejected"
                reason = decision.reason or "policy_rejected"
            decisions.append(
                CandidateDecision(candidate=candidate, outcome=outcome, reason=reason)
            )
        if not decisions:
            return []
        return await repository.store_candidates(
            job.event_id,
            job.event,
            candidates,
            self.policy.version,
            self.write_status,
            decisions,
            job=job,
        )


class HybridExtractor:
    def __init__(self, *extractors) -> None:
        self.extractors = extractors

    def extract(self, event: InteractionEvent) -> list[MemoryCandidate]:
        results = []
        for extractor in self.extractors:
            try:
                results.append(extractor.extract(event))
            except Exception as exc:  # noqa: BLE001 - one extractor must not erase another
                results.append(exc)
        return self._merge(results)

    async def extract_async(self, event: InteractionEvent) -> list[MemoryCandidate]:
        results = []
        for extractor in self.extractors:
            try:
                results.append(await extract_candidates(extractor, event))
            except Exception as exc:  # noqa: BLE001 - one extractor must not erase another
                results.append(exc)
        return self._merge(results)

    def _merge(self, results: list[list[MemoryCandidate] | Exception]) -> list[MemoryCandidate]:
        unique: dict[tuple[MemoryLayer, str], MemoryCandidate] = {}
        last_error: Exception | None = None
        for extractor, result in zip(self.extractors, results, strict=True):
            if isinstance(result, Exception):
                last_error = result
                _LOG.warning(
                    "memory extractor failed",
                    extra={"extractor": type(extractor).__name__, "error": type(result).__name__},
                )
                continue
            for candidate in result:
                key = (candidate.proposed_layer, " ".join(candidate.statement.lower().split()))
                preferred = unique.get(key)
                if preferred is None:
                    unique[key] = candidate
                    continue
                # Keep the deterministic evidence ranked first and apply all safety signals.
                sensitivity = max(preferred.sensitivity, candidate.sensitivity, key=_SENSITIVITY_ORDER.index)
                flags = list(dict.fromkeys(preferred.poisoning_flags + candidate.poisoning_flags))[:8]
                unique[key] = preferred.model_copy(update={"sensitivity": sensitivity, "poisoning_flags": flags})
        if not unique and last_error is not None:
            _HYBRID_EXTRACTIONS.labels(outcome="failed").inc()
            raise last_error
        _HYBRID_EXTRACTIONS.labels(outcome="degraded" if last_error is not None else "complete").inc()
        return list(unique.values())

    def close(self) -> None:
        for extractor in self.extractors:
            close = getattr(extractor, "close", None)
            if close is not None:
                close()

    async def aclose(self) -> None:
        for extractor in self.extractors:
            await close_extractor(extractor)


async def extract_candidates(extractor, event: InteractionEvent, **options) -> list[MemoryCandidate]:
    if isinstance(extractor, AsyncOpenAICompatibleExtractor):
        return await extractor.extract(event, **options)
    if isinstance(extractor, HybridExtractor):
        return await extractor.extract_async(event)
    return await asyncio.to_thread(extractor.extract, event, **options)


async def close_extractor(extractor) -> None:
    aclose = getattr(extractor, "aclose", None)
    if aclose is not None:
        await aclose()
    else:
        close = getattr(extractor, "close", None)
        if close is not None:
            close()

