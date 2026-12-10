from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
)


def _bounded_metadata(value: dict[str, Any]) -> dict[str, Any]:
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) > 32_768:
        raise ValueError("metadata exceeds 32 KiB")
    return value


BoundedMetadata = Annotated[dict[str, Any], AfterValidator(_bounded_metadata)]


def _uuid_text(value: str) -> str:
    UUID(value)
    return value


UUIDText = Annotated[str, AfterValidator(_uuid_text)]
ExplicitSubjectKey = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.:-]{0,127}$")]


class EventSource(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    WEB = "web"
    ADMIN = "admin"


class MemoryLayer(StrEnum):
    WORKING = "L1"
    EPISODIC = "L2"
    SEMANTIC = "L3"
    PROCEDURAL = "L4"


class Identity(BaseModel):
    tenant_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    allowed_purposes: set[str] = Field(default_factory=set)
    memory_write: bool = False

    def scope(self) -> MemoryScope:
        return MemoryScope(
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            agent_id=self.agent_id,
        )


class MemoryScope(BaseModel):
    tenant_id: str
    user_id: str
    agent_id: str


class ConsolidationRequest(BaseModel, extra="forbid"):
    event_ids: list[UUID] = Field(min_length=2, max_length=8)
    kind: Literal["episode", "procedure"] = "episode"


class ThreadConsolidationRequest(BaseModel, extra="forbid"):
    thread_id: str = Field(min_length=1, max_length=128)
    kind: Literal["episode", "procedure"] = "episode"


class BackgroundConsolidationConsent(BaseModel, extra="forbid"):
    enabled: Annotated[bool, Field(strict=True)]


class InteractionEvent(BaseModel):
    tenant_id: str
    user_id: str
    agent_id: str
    thread_id: str
    idempotency_key: str
    source: EventSource
    content: str = Field(min_length=1, max_length=100_000)
    occurred_at: AwareDatetime
    metadata: BoundedMetadata = Field(default_factory=dict)
    allow_memory_extraction: bool = False
    prohibit_memory: StrictBool = False


class RecallRequest(BaseModel):
    tenant_id: str
    user_id: str
    agent_id: str
    thread_id: str
    query: str = Field(min_length=1, max_length=10_000)
    subject_key: ExplicitSubjectKey | None = None
    purpose: Literal["conversation", "task", "history", "support"]
    token_budget: int = Field(ge=0, le=4096)
    now: AwareDatetime


class MemoryContextItem(BaseModel):
    memory_id: str
    statement: str
    layer: MemoryLayer
    valid_from: datetime | None
    valid_to: datetime | None
    confidence: float
    source_event_ids: list[str]
    source_occurred_at: AwareDatetime | None = None
    conflict_memory_ids: list[str] = Field(default_factory=list)
    query_matched: bool = Field(default=False, exclude=True)
    subject_matches_query: bool | None = Field(default=None, exclude=True)
    subject_key: str | None = Field(default=None, exclude=True)
    lexical_subject_match: bool = Field(default=False, exclude=True)
    rerank_eligible: bool = Field(default=False, exclude=True)
    expires_at: datetime | None = None
    affect: AffectSignal | None = None


class MemoryContext(BaseModel):
    items: list[MemoryContextItem]
    rendered_text: str
    truncated: bool
    diagnostics_id: str


class ProfileProjection(BaseModel):
    items: list[MemoryContextItem]
    rendered_text: str
    truncated: bool
    diagnostics_id: str
    as_of: datetime


class RecallDiagnostic(BaseModel):
    diagnostics_id: str
    purpose: Literal["conversation", "task", "history", "support"]
    token_budget: int
    candidate_count: int
    selected_memory_ids: list[str]
    truncated: bool
    created_at: datetime


class RecordReceipt(BaseModel):
    event_id: str
    recorded: bool
    duplicate: bool
    extraction_status: str | None = None


class EventProcessingStatus(BaseModel):
    event_id: str
    extraction_status: str
    attempts: int
    error_code: str | None
    updated_at: datetime


class CommandReceipt(BaseModel):
    command_id: str
    status: Literal["completed", "deletion_pending"]
    affected_memory_ids: list[str]
    deletion_job_id: str | None = None


class MemoryListQuery(BaseModel):
    scope: MemoryScope
    layers: list[MemoryLayer] = Field(default_factory=list)
    statuses: list[str] = Field(default_factory=lambda: ["active"])
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=101)


ConflictClassification = Literal["contradictory", "equivalent", "compatible", "uncertain"]


class MemoryConflictAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    classification: ConflictClassification


class MemorySummary(BaseModel):
    memory_id: str
    statement: str
    layer: MemoryLayer
    status: str
    valid_from: datetime | None
    valid_to: datetime | None
    expires_at: datetime | None
    source_event_ids: list[str]
    kind: str | None = None
    confidence: float | None = None
    future_utility: str | None = None
    affect: AffectSignal | None = None
    policy_version: str | None = None
    subject_key: str | None = None
    sensitivity: Literal["low", "medium", "high", "secret"] = "low"
    poisoning_flags: list[str] = Field(default_factory=list)
    conflict_memory_ids: list[str] = Field(default_factory=list)


class AffectSignal(BaseModel):
    valence: float = Field(ge=-1, le=1)
    arousal: float = Field(ge=0, le=1)
    labels: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(max_length=8)
    confidence: float = Field(ge=0, le=1)
    observed_at: AwareDatetime
    derived_from: Literal["text", "voice", "multimodal"]


class AffectObservation(BaseModel):
    memory_id: str
    event_id: str
    affect: AffectSignal
    observed_at: datetime
    expires_at: datetime | None
    recorded_at: datetime


class MemoryCandidate(BaseModel):
    statement: str = Field(min_length=1, max_length=10_000)
    proposed_layer: MemoryLayer
    kind: str = Field(min_length=1, max_length=64)
    subject_key: Annotated[str, Field(min_length=1, max_length=256)] | None
    valid_from: AwareDatetime | None
    valid_to: AwareDatetime | None
    expires_at: AwareDatetime | None = None
    source_event_ids: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(max_length=16)
    confidence: float = Field(ge=0, le=1)
    future_utility: Literal["low", "medium", "high"]
    durability: Literal["transient", "uncertain", "stable"]
    affect: AffectSignal | None
    sensitivity: Literal["low", "medium", "high", "secret"]
    poisoning_flags: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(max_length=8)


class BackgroundConsolidationDraftBatch(BaseModel):
    source_digest: str
    drafts: list[MemoryCandidate]


class BackgroundConsolidationDraftPage(BaseModel):
    batches: list[BackgroundConsolidationDraftBatch]
    next_cursor: str | None


class BackgroundConsolidationConfirmation(BaseModel, extra="forbid"):
    ordinal: int = Field(ge=0, le=2)
    draft: MemoryCandidate
    source_event_id: UUIDText


class BackgroundConsolidationDraftEdit(BaseModel, extra="forbid"):
    ordinal: int = Field(ge=0, le=2)
    draft: MemoryCandidate
    statement: str = Field(min_length=1, max_length=10_000)


class CandidateDecision(BaseModel):
    candidate: MemoryCandidate
    outcome: Literal["stored", "quarantined", "rejected"]
    reason: str


class CandidateDecisionAudit(BaseModel):
    decision_id: str
    event_id: str
    candidate_ordinal: int
    kind: str
    proposed_layer: MemoryLayer
    subject_key: str | None
    sensitivity: Literal["low", "medium", "high", "secret"]
    poisoning_flags: list[str]
    outcome: Literal["stored", "quarantined", "rejected"]
    reason: str
    policy_version: str
    stored_memory_id: str | None
    created_at: datetime


class RememberCommand(BaseModel):
    action: Literal["remember"]
    scope: MemoryScope
    statement: str = Field(min_length=1, max_length=10_000)
    source_event_id: str
    supporting_event_ids: list[str] = Field(default_factory=list, max_length=8)
    expires_at: AwareDatetime | None = None
    subject_key: ExplicitSubjectKey | None = None


class RememberProcedureCommand(BaseModel):
    action: Literal["remember_procedure"]
    scope: MemoryScope
    statement: str = Field(min_length=1, max_length=10_000)
    source_event_id: str
    supporting_event_ids: list[str] = Field(default_factory=list, max_length=8)


class CorrectCommand(BaseModel):
    action: Literal["correct"]
    scope: MemoryScope
    memory_id: str
    replacement: str = Field(min_length=1, max_length=10_000)
    source_event_id: str
    expires_at: AwareDatetime | None = None


class CorrectProcedureCommand(BaseModel):
    action: Literal["correct_procedure"]
    scope: MemoryScope
    memory_id: str
    replacement: str = Field(min_length=1, max_length=10_000)
    source_event_id: str


class CancelEpisodeCommand(BaseModel):
    action: Literal["cancel_episode"]
    scope: MemoryScope
    memory_id: str


class ForgetCommand(BaseModel):
    action: Literal["forget"]
    scope: MemoryScope
    memory_ids: list[str] = Field(min_length=1, max_length=100)


class DoNotRememberCommand(BaseModel):
    action: Literal["do_not_remember"]
    scope: MemoryScope
    event_ids: list[str] = Field(min_length=1, max_length=100)


MemoryCommand = Annotated[
    RememberCommand
    | RememberProcedureCommand
    | CorrectCommand
    | CorrectProcedureCommand
    | CancelEpisodeCommand
    | ForgetCommand
    | DoNotRememberCommand,
    Field(discriminator="action"),
]


class EventRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=128)
    source: EventSource
    content: str = Field(min_length=1, max_length=100_000)
    occurred_at: AwareDatetime
    metadata: BoundedMetadata = Field(default_factory=dict)
    prohibit_memory: StrictBool = False

    def to_domain(self, identity: Identity, idempotency_key: str) -> InteractionEvent:
        return InteractionEvent(
            **identity.scope().model_dump(),
            thread_id=self.thread_id,
            idempotency_key=idempotency_key,
            source=self.source,
            content=self.content,
            occurred_at=self.occurred_at,
            metadata=self.metadata,
            allow_memory_extraction=identity.memory_write,
            prohibit_memory=self.prohibit_memory,
        )


class RecallRequestBody(BaseModel):
    thread_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=10_000)
    subject_key: ExplicitSubjectKey | None = None
    purpose: Literal["conversation", "task", "history", "support"]
    token_budget: int = Field(ge=0, le=4096)
    request_time: AwareDatetime


class EpisodeLookupRequest(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    limit: int = Field(default=5, ge=1, le=10)


class RememberRequest(BaseModel):
    action: Literal["remember"]
    statement: str = Field(min_length=1, max_length=10_000)
    source_event_id: UUIDText
    supporting_event_ids: list[UUIDText] = Field(default_factory=list, max_length=8)
    expires_at: AwareDatetime | None = None
    subject_key: ExplicitSubjectKey | None = None


class RememberProcedureRequest(BaseModel):
    action: Literal["remember_procedure"]
    statement: str = Field(min_length=1, max_length=10_000)
    source_event_id: UUIDText
    supporting_event_ids: list[UUIDText] = Field(default_factory=list, max_length=8)


class CorrectRequest(BaseModel):
    action: Literal["correct"]
    memory_id: UUIDText
    replacement: str = Field(min_length=1, max_length=10_000)
    source_event_id: UUIDText
    expires_at: AwareDatetime | None = None


class CorrectProcedureRequest(BaseModel):
    action: Literal["correct_procedure"]
    memory_id: UUIDText
    replacement: str = Field(min_length=1, max_length=10_000)
    source_event_id: UUIDText


class CancelEpisodeRequest(BaseModel):
    action: Literal["cancel_episode"]
    memory_id: UUIDText


class ForgetRequest(BaseModel):
    action: Literal["forget"]
    memory_ids: list[UUIDText] = Field(min_length=1, max_length=100)


class DoNotRememberRequest(BaseModel):
    action: Literal["do_not_remember"]
    event_ids: list[UUIDText] = Field(min_length=1, max_length=100)


CommandRequest = Annotated[
    RememberRequest
    | RememberProcedureRequest
    | CorrectRequest
    | CorrectProcedureRequest
    | CancelEpisodeRequest
    | ForgetRequest
    | DoNotRememberRequest,
    Field(discriminator="action"),
]


class DeletionStatus(BaseModel):
    job_id: str
    status: str
    attempts: int
    error_code: str | None
    created_at: datetime
    completed_at: datetime | None


class AuditEntry(BaseModel):
    audit_id: str
    action: str
    target_id: str
    created_at: datetime


class MemoryReviewRequest(BaseModel):
    decision: Literal["approve", "reject"]


class MemoryReviewReceipt(BaseModel):
    memory_id: str
    status: Literal["active", "rejected"]


class EventJob(BaseModel):
    job_id: int
    event_id: str
    event: InteractionEvent
    attempts: int
    traceparent: str | None = None
    tracestate: str | None = Field(default=None, repr=False, exclude=True)

