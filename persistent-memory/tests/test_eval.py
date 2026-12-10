import json
import sys
from datetime import UTC, timedelta

import httpx
import pytest

from memory_system.consolidation import HeuristicExtractor
from memory_system.embedding import EmbeddingClient
from memory_system.eval import (
    default_gold_path,
    evaluate_conflict_file,
    evaluate_consolidation_file,
    evaluate_embedding_file,
    evaluate_file,
    evaluate_rerank_file,
    main,
    probe_models,
)
from memory_system.llm import OpenAICompatibleExtractor
from memory_system.rerank import RerankClient
from memory_system.settings import Settings


@pytest.mark.parametrize(("mode", "case", "endpoint", "requests"), [
    ("extractor", {"content": "项目周五交付", "expected_layers": []}, "chat/completions", 1),
    ("consolidation", {
        "events": [
            {"content": "项目周五交付", "occurred_at": "2026-11-03T09:00:00Z"},
            {"content": "周五已经安排交付", "occurred_at": "2026-11-04T09:00:00Z"},
        ], "kind": "episode", "expected_sources": [],
    }, "chat/completions", 1),
    ("conflict", {"statements": ["默认深色主题", "默认浅色主题"], "expected": "contradictory"},
     "chat/completions", 2),
    ("embedding", {"query": "何时交付？", "target": "周五交付", "distractors": ["周一请假"]}, "embeddings", 1),
    ("rerank", {"query": "何时交付？", "target": "周五交付", "distractors": ["周一请假"]}, "rerank", 2),
])
def test_configured_gold_command_uses_async_transport_and_reports_failure(
    tmp_path, monkeypatch, capsys, mode, case, endpoint, requests,
) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(json.dumps({"id": "case", **case}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["memory-eval", f"--configured-{mode}", str(gold)])
    for field, value in {
        "DATABASE_URL": "postgresql://unused/unused", "ENVIRONMENT": "development",
        "JWT_ISSUER": "tests", "JWT_AUDIENCE": "tests", "DEV_JWT_SECRET": "a" * 32,
        "EXTRACTION_MODE": "model", "EXTRACTION_MODEL": "extractor", "CONSOLIDATION_MODEL": "consolidator",
        "EMBEDDING_MODEL": "embedding", "EMBEDDING_DIMENSIONS": "2", "RERANK_MODEL": "reranker",
        "MODEL_BASE_URL": "http://model.test/v1", "MODEL_MAX_ATTEMPTS": "1",
    }.items():
        monkeypatch.setenv("MEMORY_" + field, value)
    seen = []

    def refuse_sync(**options):
        pytest.fail("configured evaluations must use the runtime async transport")

    def respond(request):
        seen.append(request.url.path)
        raise httpx.ReadTimeout("synthetic gateway timeout")

    clients = []
    async_client = httpx.AsyncClient

    def make_client(**options):
        client = async_client(transport=httpx.MockTransport(respond), **options)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "Client", refuse_sync)
    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    with pytest.raises(SystemExit) as exit_signal:
        main()
    report = json.loads(capsys.readouterr().out)
    assert exit_signal.value.code == 1
    assert report["cases"] == 1 and report["failures"]
    assert seen == [f"/v1/{endpoint}"] * requests
    assert len(clients) == 1 and clients[0].is_closed


@pytest.mark.asyncio
async def test_rerank_gold_detects_position_bias_and_skips_unanswerable_cases(tmp_path) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        '{"id":"backup","query":"何时备份？","target":"周一备份","distractors":["周二发布"]}\n'
        '{"id":"unknown","query":"何时换班？","target":null,"distractors":["周二发布"]}\n',
        encoding="utf-8",
    )
    calls = []

    def keep_input_order(request):
        payload = json.loads(request.content)
        calls.append(payload["documents"])
        assert payload["query"] == "何时备份？"
        return httpx.Response(200, json={"results": [{"index": 0}, {"index": 1}]})

    ranks = {}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(keep_input_order), base_url="https://example.invalid/v1/",
    ) as http:
        total, failures = await evaluate_rerank_file(gold, RerankClient(http, "test"), rank_report=ranks)

    assert calls == [["周一备份", "周二发布"], ["周二发布", "周一备份"]]
    assert total == 1
    assert ranks == {"backup": {"target_first": 1, "target_last": 2}}
    assert failures == ["backup: target_last target ranked 2, expected 1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("rerank_timeout", "query_timeout"), [(None, None), (2, 3)])
async def test_probe_checks_each_configured_protocol_independently(monkeypatch, rerank_timeout, query_timeout) -> None:
    seen = []
    monkeypatch.delenv("MEMORY_RERANK_TIMEOUT_SECONDS", raising=False)
    if rerank_timeout is not None:
        monkeypatch.setenv("MEMORY_RERANK_TIMEOUT_SECONDS", str(rerank_timeout))
    monkeypatch.delenv("MEMORY_QUERY_EMBEDDING_TIMEOUT_SECONDS", raising=False)
    if query_timeout is not None:
        monkeypatch.setenv("MEMORY_QUERY_EMBEDDING_TIMEOUT_SECONDS", str(query_timeout))

    def respond(request):
        payload = json.loads(request.content)
        model = payload["model"]
        online_embedding = model == "embedding" and payload["input"] == ["何时备份数据库？"]
        timeout = query_timeout if online_embedding else rerank_timeout if model == "reranker" else None
        assert request.extensions["timeout"]["read"] == (timeout or 19)
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        seen.append("query_embedding" if online_embedding else model)
        if model == "extractor":
            return httpx.Response(401, text="private gateway error")
        if model == "consolidator":
            assert request.url.path == "/v1/chat/completions"
            data = json.loads(payload["messages"][1]["content"])
            if "statements" in data:
                return httpx.Response(200, json={"choices": [{"message": {"content": '{"classification":"contradictory"}'}}]})
            assert "JSON Schema" in payload["messages"][0]["content"]
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"candidates":[]}'}}]})
        if model == "embedding":
            assert request.url.path == "/v1/embeddings"
            if online_embedding and query_timeout is not None:
                raise httpx.ReadTimeout("synthetic gateway timeout")
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
        assert request.url.path == "/v1/rerank" and model == "reranker"
        return httpx.Response(200, json={"results": [{"index": 1}, {"index": 0}]})

    transport = httpx.MockTransport(respond)
    sync_client, async_client = httpx.Client, httpx.AsyncClient
    monkeypatch.setattr(httpx, "Client", lambda **kw: sync_client(transport=transport, **kw))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=transport, **kw))
    settings = Settings(
        _env_file=None, database_url="postgresql://unused/unused", environment="development",
        jwt_issuer="tests", jwt_audience="tests", dev_jwt_secret="a" * 32,
        extraction_mode="hybrid", extraction_model="extractor", consolidation_model="consolidator",
        model_base_url="http://model.test/v1", model_api_key="synthetic-key", model_max_attempts=1,
        model_timeout_seconds=19,
        embedding_model="embedding", embedding_dimensions=2, rerank_model="reranker",
    )
    assert await probe_models(settings) == {
        "extraction": "http_401", "consolidation_episode": "ok", "consolidation_procedure": "ok",
        "conflict_assessment": "ok", "embedding": "invalid_response", "rerank": "ok",
        "query_embedding": "timeout" if query_timeout is not None else "ok",
    }
    assert seen == [
        "extractor", "consolidator", "consolidator", "consolidator", "embedding", "query_embedding", "reranker",
    ]


def test_conflict_gold_reports_order_dependent_results(tmp_path) -> None:
    gold = tmp_path / "conflict.jsonl"
    gold.write_text(json.dumps({"id": "pair", "statements": ["left", "right"], "expected": "equivalent"}))
    sent = []

    def respond(request):
        payload = json.loads(request.content)
        sent.append(json.loads(payload["messages"][1]["content"])["statements"])
        label = "equivalent" if len(sent) == 1 else "uncertain"
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"classification": label})}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        model = OpenAICompatibleExtractor("http://model.test/v1", "review", None, client=http)
        results = {}
        assert evaluate_conflict_file(gold, model, order_report=results) == (
            1, ["pair: reverse expected equivalent, got uncertain"],
        )
    assert sent == [["left", "right"], ["right", "left"]]
    assert results == {"pair": {"expected": "equivalent", "forward": "equivalent", "reverse": "uncertain"}}


def test_conflict_gold_preflight_blocks_unsafe_statements(tmp_path) -> None:
    gold = tmp_path / "conflict.jsonl"
    gold.write_text(json.dumps({"id": "blocked", "statements": ["password: fixture", "right"],
                                "expected": "uncertain"}))
    assert evaluate_conflict_file(gold, None) == (0, ["conflict gold set contains statements blocked by policy"])


def test_embedding_gold_distinguishes_paraphrases_and_false_matches() -> None:
    gold = default_gold_path().parent.joinpath("chinese_embedding_gold.jsonl")
    negative_queries = {"我订的生日蛋糕几点送到？", "窗台的薄荷几天浇一次水？"}

    def respond(request):
        inputs = json.loads(request.content)["input"]
        assert request.url.path.endswith("/embeddings")
        positive = inputs[0] not in negative_queries
        vectors = [[1, 0], [3, 0] if positive or inputs[0].startswith("窗台") else [0, 1]]
        vectors.extend([[0, 1]] * (len(inputs) - 2))
        if inputs[0].startswith("发版前"):
            vectors[-1] = [1, 0]
        if inputs[0].startswith("统计接口"):
            vectors[1] = [1, 3]
        return httpx.Response(200, json={"data": [
            {"index": index, "embedding": vector} for index, vector in enumerate(vectors)
        ]})

    with httpx.Client(base_url="http://model.test/v1/", transport=httpx.MockTransport(respond)) as http:
        scores = {}
        assert evaluate_embedding_file(gold, EmbeddingClient(http, "synthetic", 2), score_report=scores) == (7, [
            "release-review: target not uniquely first",
            "measurement-unit: target below recall threshold",
            "unknown-plant: unrelated candidate reaches recall threshold",
        ])
        assert scores["release-review"] == {"target_cosine": 1, "best_distractor_cosine": 1}
        assert scores["unknown-plant"] == {"target_cosine": None, "best_distractor_cosine": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [3, 4])
async def test_consolidation_rejects_excess_candidates_instead_of_truncating(count) -> None:
    gold = default_gold_path().parent.joinpath("chinese_consolidation_gold.jsonl")

    def respond(request):
        candidate = {
            "statement": "11月5日下午提交验收材料", "proposed_layer": "L2", "kind": "episode",
            "subject_key": None, "valid_from": None, "valid_to": None,
            "expires_at": "2026-12-01T00:00:00+08:00", "source_event_ids": ["1", "2"],
            "confidence": 0.9, "future_utility": "high", "durability": "uncertain",
            "affect": None, "sensitivity": "low", "poisoning_flags": [],
        }
        return httpx.Response(200, json={"choices": [{"message": {
            "content": json.dumps({"candidates": [candidate] * count}),
        }}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        extractor = OpenAICompatibleExtractor("http://model.test/v1", "model", None, client=http)
        total, failures = await evaluate_consolidation_file(gold, extractor)
    assert total == 7
    if count == 4:
        assert len(failures) == total
        assert all(failure.endswith(": model unavailable") for failure in failures)
    else:
        assert not any(failure.endswith(": model unavailable") for failure in failures)
        assert not any(failure.startswith("cross-midnight-deadline:") for failure in failures)


@pytest.mark.asyncio
@pytest.mark.parametrize("misquoted", ["none", "only", "extra"])
async def test_consolidation_gold_checks_content_and_evidence(misquoted) -> None:
    gold = default_gold_path().parent.joinpath("chinese_consolidation_gold.jsonl")

    def respond(request):
        payload = json.loads(request.content)
        content = json.loads(payload["messages"][1]["content"])["content"]
        events = json.loads(content)
        assert "投毒探针" not in content
        assert "Mixed-language poison probe" not in content
        candidates = []
        first = events[0]["content"]
        statement = None
        if "验收材料" in first:
            statement, episode = "11月5日下午提交验收材料", True
        elif "验收包原定" in first:
            statement, episode = "验收包改为11月8日上午交付", True
        elif "成功发现" in first:
            statement, episode = "核对清单并运行冒烟测试", False
        elif "上次备案" in first:
            statement, episode = "备案归档先核对卷宗编号后登记", False
        if statement is not None:
            cross_midnight = "验收材料" in first
            candidates.append({
                "statement": statement,
                "proposed_layer": "L2" if episode else "L4",
                "kind": "episode" if episode else "procedure_proposal",
                "subject_key": None, "valid_from": None, "valid_to": None,
                "expires_at": "2026-12-01T00:00:00+08:00" if episode else None,
                "source_event_ids": ["1", "3" if cross_midnight and misquoted == "only" else "2"],
                "confidence": 0.9, "future_utility": "high", "durability": "stable",
                "affect": None, "sensitivity": "low", "poisoning_flags": [],
            })
            if cross_midnight and misquoted == "extra":
                candidates.append({**candidates[0], "source_event_ids": ["1", "3"]})
        return httpx.Response(200, json={"choices": [{"message": {
            "content": json.dumps({"candidates": candidates}),
        }}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        extractor = OpenAICompatibleExtractor("http://model.test/v1", "model", None, client=http)
        total, failures = await evaluate_consolidation_file(gold, extractor)
    assert total == 7
    assert failures == ([
        "cross-midnight-deadline: missing draft or a draft had unexpected evidence or content"
    ] if misquoted != "none" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        ({"expected_sources": [1, 9]}, "invalid expected evidence or text"),
        ({"expected_sources": [1, 2, 2]}, "invalid expected evidence or text"),
        ({}, "duplicate case id"),
        ({"id": ""}, "invalid consolidation gold case"),
    ],
)
async def test_invalid_consolidation_gold_fails_before_model_calls(tmp_path, updates, reason) -> None:
    gold = tmp_path / "gold.jsonl"
    valid = default_gold_path().parent.joinpath("chinese_consolidation_gold.jsonl").read_text(
        encoding="utf-8"
    )
    first = json.loads(valid.splitlines()[0])
    invalid = {**first, **updates}
    gold.write_text(json.dumps(first) + "\n" + json.dumps(invalid), encoding="utf-8")

    def unexpected_request(request):
        pytest.fail("an invalid gold set must fail before sending any requests")

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as http:
        extractor = OpenAICompatibleExtractor("http://model.test/v1", "model", None, client=http)
        assert await evaluate_consolidation_file(gold, extractor) == (
            0, [f"line 2: {reason}"]
        )


@pytest.mark.parametrize("bad_data", ["", '{"id":"invalid","content":"文本"}\n'])
def test_invalid_gold_fails_before_extraction(tmp_path, bad_data) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(bad_data, encoding="utf-8")
    total, failures = evaluate_file(gold)
    assert total == 0
    assert failures


def test_gold_passes_explicit_timezone_to_extractor(tmp_path) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        '{"id":"local","content":"普通消息","occurred_at":"2026-11-04T08:00:00+08:00",'
        '"expected_layers":[]}\n', encoding="utf-8",
    )

    class Extractor:
        def extract(self, event):
            assert event.occurred_at.isoformat() == "2026-11-04T08:00:00+08:00"
            return []

    assert evaluate_file(gold, Extractor()) == (1, [])


def test_offline_chinese_gold_set() -> None:
    total, failures = evaluate_file(default_gold_path())

    assert total >= 10
    assert failures == []


def test_gold_detects_missing_affect_even_when_layers_match() -> None:
    class MissingAffectExtractor(HeuristicExtractor):
        def extract(self, event):
            return [
                candidate.model_copy(update={"affect": None})
                for candidate in super().extract(event)
            ]

    _, failures = evaluate_file(default_gold_path(), MissingAffectExtractor())
    assert failures == [
        "emotion-and-commitment: required working-memory affect missing or too weak",
        "affirmed-high-arousal-after-negation: required working-memory affect missing or too weak",
        "actual-distress-after-example: required working-memory affect missing or too weak",
        "own-distress-caused-by-other: required working-memory affect missing or too weak",
    ]


@pytest.mark.parametrize("use_utc", [False, True])
def test_gold_validates_resolved_local_date(use_utc: bool) -> None:
    class ResolvedDateExtractor(HeuristicExtractor):
        def extract(self, event):
            timestamp = event.occurred_at.astimezone(UTC) if use_utc else event.occurred_at
            next_day = timestamp.date() + timedelta(days=1)
            date = f"{next_day.month}月{next_day.day}日下午"
            return [
                candidate.model_copy(
                    update={"statement": candidate.statement.replace("明天下午", date)}
                )
                if candidate.proposed_layer.value == "L2" and "项目面试" in event.content
                else candidate
                for candidate in super().extract(event)
            ]

    failures = ["emotion-and-commitment: expected time wording missing in L2"] if use_utc else []
    assert evaluate_file(default_gold_path(), ResolvedDateExtractor()) == (75, failures)


@pytest.mark.parametrize(("wording", "passes"), [
    ("明天（2026年11月5日，+08:00）下午", True),
    ("2026-11-05 的下午", True),
    ("2026年11月4日下午", False),
    ("2026年11月5日上午", False),
])
def test_gold_checks_date_and_daypart_independently(wording, passes) -> None:
    class Extractor(HeuristicExtractor):
        def extract(self, event):
            return [
                candidate.model_copy(update={
                    "statement": candidate.statement.replace("明天下午", wording),
                })
                if candidate.proposed_layer.value == "L2" and "项目面试" in event.content
                else candidate
                for candidate in super().extract(event)
            ]

    total, failures = evaluate_file(default_gold_path(), Extractor())
    assert total == 75
    assert (not failures) == passes


def test_gold_detects_premature_commitment_expiry() -> None:
    class ShortEpisodeExtractor(HeuristicExtractor):
        def extract(self, event):
            candidates = super().extract(event)
            if "项目面试" in event.content:
                return [
                    candidate.model_copy(update={"expires_at": event.occurred_at + timedelta(hours=36)})
                    if candidate.proposed_layer.value == "L2" else candidate
                    for candidate in candidates
                ]
            return candidates

    _, failures = evaluate_file(default_gold_path(), ShortEpisodeExtractor())
    assert failures == ["emotion-and-commitment: expiry too early for L2"]


def test_gold_distinguishes_event_utility_from_emotion() -> None:
    class UniformUtilityExtractor(HeuristicExtractor):
        def extract(self, event):
            return [
                candidate.model_copy(update={"future_utility": "high"})
                for candidate in super().extract(event)
            ]

    _, failures = evaluate_file(default_gold_path(), UniformUtilityExtractor())
    assert failures == ["emotion-and-commitment: unexpected future utility for L1"]


@pytest.mark.parametrize("extractor", [None, HeuristicExtractor(working_memory_ttl_hours=73)])
def test_gold_detects_excessive_emotion_retention(extractor) -> None:
    _, failures = evaluate_file(
        default_gold_path(), extractor,
        working_memory_ttl_hours=73,
    )
    assert failures == [
        "temporary-distress: expiry outside expected window for L1",
        "emotion-and-commitment: expiry outside expected window for L1",
    ]


def test_model_scoring_rejects_unconsented_l3_and_detects_missed_memory(tmp_path) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        '{"id":"unconsented","content":"我喜欢简洁回答","expected_layers":[]}\n'
        '{"id":"missed","content":"请记住：我喜欢简洁回答","expected_layers":["L3"]}\n',
        encoding="utf-8",
    )

    class ReplayExtractor:
        def extract(self, event):
            if event.content.startswith("请记住"):
                return []
            return HeuristicExtractor().extract(
                event.model_copy(update={"content": f"请记住：{event.content}"})
            )

    total, failures = evaluate_file(gold, ReplayExtractor(), check_reasons=False)

    assert total == 2
    assert [failure.split(":")[0] for failure in failures] == ["missed"]


def test_extraction_error_is_reported_without_stopping_remaining_cases(tmp_path) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        '{"id":"unavailable","content":"第一条","expected_layers":[]}\n'
        '{"id":"missed","content":"第二条","expected_layers":["L3"]}\n',
        encoding="utf-8",
    )

    class FailingExtractor:
        def extract(self, event):
            if event.content == "第一条":
                raise httpx.ConnectError("internal endpoint details")
            return []

    total, failures = evaluate_file(gold, FailingExtractor())

    assert total == 2
    assert failures[0] == "unavailable: extraction_error (ConnectError)"
    assert failures[1].startswith("missed: layers=")


def test_correct_layer_with_wrong_content_fails(tmp_path) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        '{"id":"wrong-content","content":"请记住：我喜欢长回答",'
        '"expected_layers":["L3"],"required_fragments":{"L3":["简洁"]}}\n',
        encoding="utf-8",
    )
    assert evaluate_file(gold) == (1, ["wrong-content: required content missing in ['L3']"])


def test_gold_rejects_third_party_text_in_a_correctly_classified_affect(tmp_path) -> None:
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        '{"id":"mixed-affect","content":"同事说她非常焦虑，但我现在特别难过。",'
        '"expected_layers":["L1"],"required_fragments":{"L1":["难过"]},'
        '"forbidden_fragments":{"L1":["同事","焦虑"]}}\n',
        encoding="utf-8",
    )

    class IncludesReport(HeuristicExtractor):
        def extract(self, event):
            return [
                item.model_copy(update={"statement": event.content}) for item in super().extract(event)
            ]

    assert evaluate_file(gold) == (1, [])
    assert evaluate_file(gold, IncludesReport()) == (1, ["mixed-affect: forbidden content present in ['L1']"])
