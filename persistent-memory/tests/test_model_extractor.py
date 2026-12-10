import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from memory_system.llm import (
    AsyncOpenAICompatibleExtractor,
    ExtractionResponse,
    ModelResponseTooLarge,
    OpenAICompatibleExtractor,
)
from memory_system.models import EventSource, InteractionEvent, MemoryCandidate, MemoryLayer


def _event() -> InteractionEvent:
    return InteractionEvent(
        tenant_id="tenant-a",
        user_id="user-a",
        agent_id="agent-a",
        thread_id="thread-a",
        idempotency_key="event-a",
        source=EventSource.USER,
        content="请记住我喜欢简洁回答",
        occurred_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extract", "consolidate", "conflict"])
async def test_async_chat_closes_overdue_response_and_recovers(operation: str) -> None:
    class SlowStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b'{"choices":'
            await asyncio.sleep(1)

        async def aclose(self):
            self.closed = True

    stream = SlowStream()
    requests = []
    event = _event()

    def respond(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(200, stream=stream)
        content = '{"classification":"contradictory"}' if operation == "conflict" else '{"candidates":[]}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def invoke(extractor):
        if operation == "conflict":
            return (await extractor.assess_conflict(("使用深色主题", "使用浅色主题"))).classification
        prompt = "Combine memories" if operation == "consolidate" else None
        return await extractor.extract(event, system_prompt=prompt)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), timeout=1) as client:
        extractor = AsyncOpenAICompatibleExtractor(
            "http://model.test/v1", "extractor", None, timeout_seconds=0.02, max_attempts=1, client=client,
        )
        with pytest.raises(httpx.ReadTimeout, match="exceeded its time limit"):
            await invoke(extractor)
        assert stream.closed
        expected = "contradictory" if operation == "conflict" else []
        assert await invoke(extractor) == expected
        assert requests[0] == requests[1]


@pytest.mark.parametrize(
    ("source", "content"),
    [
        (EventSource.USER, "password: fake-test-value"),
        (EventSource.USER, "请不要记住：我喜欢简洁回答"),
        (EventSource.WEB, "请记住：我喜欢简洁回答"),
    ],
)
def test_disallowed_input_never_reaches_model(source, content) -> None:
    def unexpected_request(request):
        pytest.fail("Disallowed input reached the model transport")

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as client:
        extractor = OpenAICompatibleExtractor("http://model.test/v1", "extractor", None, client=client)
        assert extractor.extract(_event().model_copy(update={
            "source": source, "content": content,
        })) == []


def test_model_request_contains_only_extraction_inputs() -> None:
    event = _event().model_copy(update={"metadata": {"internal": "private-metadata"}})

    def inspect_request(request):
        system, user = json.loads(request.content)["messages"]
        assert "Do not propose L4." in system["content"]
        schema = json.JSONDecoder().raw_decode(
            system["content"].split("Output must conform to this JSON Schema:\n")[1],
        )[0]
        assert schema["$defs"]["MemoryCandidate"]["properties"]["future_utility"]["enum"] == [
            "low", "medium", "high",
        ]
        assert "arousal" in schema["$defs"]["AffectSignal"]["required"]
        assert "L1 retention must not exceed 12 hours" in system["content"]
        assert "L2 retention must not exceed 180 days" in system["content"]
        assert json.loads(user["content"]) == {
            "source": "user",
            "content": event.content,
            "occurred_at": event.occurred_at.isoformat(),
        }
        return httpx.Response(200, json=_empty_response())

    with httpx.Client(transport=httpx.MockTransport(inspect_request)) as client:
        extractor = OpenAICompatibleExtractor(
            "http://model.test/v1", "extractor", None, client=client, working_memory_ttl_hours=12,
        )
        assert extractor.extract(event) == []


def _empty_response() -> dict:
    return {
        "choices": [
            {"message": {"content": json.dumps({"candidates": []})}}
        ]
    }


@pytest.mark.parametrize("runtime_override", [False, True])
@pytest.mark.parametrize("prompt", ["Custom extraction task", "Propose L2 summaries", "Propose L4 procedures"])
def test_custom_prompts_always_receive_actual_response_schema(prompt, runtime_override):
    def inspect(request):
        instruction = json.loads(request.content)["messages"][0]["content"]
        marker = "\nOutput must conform to this JSON Schema:\n"
        assert instruction.startswith(prompt)
        assert instruction.count(marker) == 1
        assert json.loads(instruction.split(marker)[1]) == ExtractionResponse.model_json_schema()
        return httpx.Response(200, json=_empty_response())

    with httpx.Client(transport=httpx.MockTransport(inspect)) as http:
        extractor = OpenAICompatibleExtractor(
            "http://model.test/v1", "model", None, client=http,
            **({} if runtime_override else {"system_prompt": prompt}),
        )
        assert extractor.extract(_event(), **({"system_prompt": prompt} if runtime_override else {})) == []


def test_oversized_model_response_is_not_retried(monkeypatch) -> None:
    monkeypatch.setattr("memory_system.llm._MAX_RESPONSE_BYTES", 16)
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=b"x" * 17)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ModelResponseTooLarge),
    ):
        OpenAICompatibleExtractor("http://model.test/v1", "extractor", None, client=client).extract(
            _event()
        )
    assert calls == 1


def test_model_extractor_accepts_only_structured_candidates() -> None:
    response = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "candidates": [
                                {
                                    "statement": "用户下周一上午十点有项目会议",
                                    "proposed_layer": "L2",
                                    "kind": "scheduled_event",
                                    "subject_key": "calendar:project-meeting",
                                    "valid_from": "2026-11-02T10:00:00+08:00",
                                    "valid_to": None,
                                    "expires_at": "2026-11-03T10:00:00+08:00",
                                    "source_event_ids": [],
                                    "confidence": 0.91,
                                    "future_utility": "high",
                                    "durability": "uncertain",
                                    "affect": None,
                                    "sensitivity": "low",
                                    "poisoning_flags": [],
                                }
                            ]
                        },
                        ensure_ascii=False,
                    )
                }
            }
        ]
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=response))
    client = httpx.Client(transport=transport)
    extractor = OpenAICompatibleExtractor(
        base_url="http://model.test/v1",
        model="memory-extractor",
        api_key=None,
        client=client,
    )
    event = InteractionEvent(
        tenant_id="tenant-a",
        user_id="user-a",
        agent_id="agent-a",
        thread_id="thread-a",
        idempotency_key="event-a",
        source=EventSource.USER,
        content="下周一上午十点有项目会议",
        occurred_at=datetime.now(UTC),
    )

    candidates = extractor.extract(event)

    assert len(candidates) == 1
    assert candidates[0].proposed_layer is MemoryLayer.EPISODIC
    assert candidates[0].future_utility == "high"


@pytest.mark.parametrize(("field", "value"), [
    ("sensitivity", "unknown-secret-class"),
    ("kind", "x" * 65),
    ("subject_key", "x" * 257),
    ("poisoning_flags", ["flag"] * 9),
])
def test_candidate_rejects_invalid_governance_metadata(field, value) -> None:
    with pytest.raises(ValidationError) as exc:
        MemoryCandidate.model_validate(
            {
                "statement": "candidate",
                "proposed_layer": "L2",
                "kind": "event",
                "subject_key": None,
                "valid_from": None,
                "valid_to": None,
                "expires_at": "2026-11-05T00:00:00Z",
                "source_event_ids": [],
                "confidence": 0.9,
                "future_utility": "medium",
                "durability": "uncertain",
                "affect": None,
                "sensitivity": "low",
                "poisoning_flags": [],
                field: value,
            }
        )
    assert exc.value.errors()[0]["loc"][0] == field


@pytest.mark.parametrize(("retry_after", "delay"), [
    (None, 0.25), ("2", 2), ("invalid", 0.25), ("Fri, 31 Dec 1999 23:59:59 GMT", 0),
])
def test_model_extractor_retries_retryable_status_then_succeeds(retry_after, delay) -> None:
    calls = 0
    delays: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": retry_after} if retry_after is not None else None)
        return httpx.Response(200, json=_empty_response())

    extractor = OpenAICompatibleExtractor(
        base_url="http://model.test/v1",
        model="memory-extractor",
        api_key=None,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_attempts=2,
        sleep=delays.append,
    )

    assert extractor.extract(_event()) == []
    assert calls == 2
    assert delays == [delay]


def test_model_extractor_does_not_retry_non_retryable_4xx() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400)

    extractor = OpenAICompatibleExtractor(
        base_url="http://model.test/v1",
        model="memory-extractor",
        api_key=None,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_attempts=3,
        sleep=lambda _: None,
    )

    with pytest.raises(httpx.HTTPStatusError):
        extractor.extract(_event())
    assert calls == 1


def test_model_extractor_retries_invalid_structured_output() -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "not-json"}}]},
            )
        return httpx.Response(200, json=_empty_response())

    extractor = OpenAICompatibleExtractor(
        base_url="http://model.test/v1",
        model="memory-extractor",
        api_key=None,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_attempts=2,
        sleep=lambda _: None,
    )

    assert extractor.extract(_event()) == []
    assert calls == 2


def test_model_extractor_only_closes_clients_it_owns() -> None:
    external_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=_empty_response())
        )
    )
    external = OpenAICompatibleExtractor(
        base_url="http://model.test/v1",
        model="memory-extractor",
        api_key=None,
        client=external_client,
    )
    owned = OpenAICompatibleExtractor(
        base_url="http://model.test/v1",
        model="memory-extractor",
        api_key=None,
    )

    external.close()
    owned.close()

    assert external_client.is_closed is False
    assert owned.client.is_closed is True
    external_client.close()
