"""Tests for LLM translation framing, OpenRouter/llama-server mocks, and cost guardrails."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from eoat.config import ProjectConfig
from eoat.cost import BudgetExceededError, build_preflight_report, list_openrouter_models
from eoat.store import GlossaryEntry, ProjectStore, Segment
from eoat.translate.base import build_llm_messages, chunk_segments, parse_llm_response
from eoat.translate.glossary_miner import build_glossary_chunks, mine_candidate_terms
from eoat.translate.openai_compat import OPENROUTER_BASE_URL, OpenAICompatTranslator
from eoat.translate.runner import (
    parse_chapter_selection,
    run_glossary_extraction,
    run_translation,
)


def test_chunk_segments_respects_chapters_and_budget() -> None:
    segs = [
        Segment(id="ch1-0", chapter_index=1, seq=0, source="a" * 300),
        Segment(id="ch1-1", chapter_index=1, seq=1, source="b" * 300),
        Segment(id="ch2-0", chapter_index=2, seq=0, source="c" * 300),
    ]
    batches = chunk_segments(segs, context_budget_chars=500, max_segments_per_batch=10)
    assert len(batches) == 3  # ch1-0 | ch1-1 (budget) | ch2-0 (chapter boundary)


def test_parse_xml_and_json_responses() -> None:
    xml_reply = '```xml\n<segments>\n<seg id="s1" kind="paragraph">Hello &amp; welcome</seg>\n</segments>\n```'
    assert parse_llm_response(xml_reply, ["s1"], framing="xml") == {"s1": "Hello & welcome"}

    # Single-segment fallback strips leaked <segments>/<seg> wrappers even if id attribute is mangled
    mangled_single = '<segments>\n<seg kind="paragraph">Cleaned single</seg>\n</segments>'
    assert parse_llm_response(mangled_single, ["s1"], framing="xml") == {"s1": "Cleaned single"}

    json_reply = '```json\n{"translations": [{"id": "s1", "text": "Bonjour"}]}\n```'
    assert parse_llm_response(json_reply, ["s1"], framing="json") == {"s1": "Bonjour"}


def test_llama_server_autodiscovery_and_resumable_checkpointing(tmp_path: Path) -> None:
    captured_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3-4b-q4"}]})
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '<segments><seg id="ch001-p0001">Translated line</seg></segments>'
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 12},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = ProjectStore(tmp_path)
    store.save_segments(
        [
            Segment(
                id="ch001-p0000",
                chapter_index=1,
                seq=0,
                source="Already done",
                target="Ya hecho",
            ),
            Segment(id="ch001-p0001", chapter_index=1, seq=1, source="Pending line"),
        ]
    )
    store.save_glossary([GlossaryEntry(source_term="Pending", target_term="Pendiente")])

    cfg = ProjectConfig(source_lang="en", target_lang="es")
    translator = OpenAICompatTranslator(
        backend_name="llama-server",
        base_url="http://localhost:8080/v1",
        model="",
        reasoning_budget=0,
        http_client=client,
    )
    assert translator.model_name == "qwen3-4b-q4"

    updated, run_cost = run_translation(store, cfg, translator)
    assert run_cost == 0.0
    assert updated[0].target == "Ya hecho"  # Resumed without re-translating
    assert updated[1].target == "Translated line"
    assert captured_payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}


def test_openrouter_live_pricing_and_budget_breaker(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://openrouter.ai/api/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "anthropic/claude-test",
                            "pricing": {"prompt": "0.000003", "completion": "0.000015", "image": "0"},
                        },
                        {
                            "id": "nvidia/text-only-test",
                            "architecture": {"input_modalities": ["text"]},
                            "pricing": {"prompt": "0.000001", "completion": "0.000002", "image": "0"},
                        },
                    ]
                },
            )
        if request.url.path == "/api/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            assert body["reasoning"] == {"effort": "none", "exclude": True}
            user_text = body["messages"][1]["content"]
            seg_id = "ch001-p0000" if "ch001-p0000" in user_text else "ch001-p0001"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": f'<segments><seg id="{seg_id}">OK</seg></segments>'}}
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.05},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cache_path = tmp_path / "models_cache.json"

    report = build_preflight_report(
        stage="translate",
        backend="openrouter",
        model="anthropic/claude-test",
        item_label="segments",
        item_count=10,
        estimated_input_tokens=1000,
        estimated_output_tokens=1000,
        http_client=client,
        cache_path=cache_path,
    )
    assert report.estimated_cost_usd == pytest.approx(0.018, rel=1e-4)
    assert report.pricing_source == "openrouter-live"

    # Also verify reasoning + vision warning triggers
    warn_report = build_preflight_report(
        stage="ingest",
        backend="openrouter",
        model="openai/o3-mini-thinking",
        item_label="pages",
        item_count=100,
        estimated_input_tokens=10000,
        estimated_output_tokens=5000,
        image_count=100,
        max_cost_usd=0.50,
        http_client=client,
        cache_path=cache_path,
    )
    assert len(warn_report.warnings) >= 2
    assert warn_report.max_cost_usd == 0.50
    assert any("`--max-cost` $0.5000" in w and "usage.cost" in w for w in warn_report.warnings)
    assert all("Use `--max-cost` to cap spend" not in w for w in warn_report.warnings)

    text_only_report = build_preflight_report(
        stage="ingest",
        backend="openrouter",
        model="nvidia/text-only-test",
        item_label="pages",
        item_count=5,
        estimated_input_tokens=5000,
        estimated_output_tokens=2000,
        image_count=5,
        max_cost_usd=0.50,
        http_client=client,
        cache_path=cache_path,
    )
    assert any("no image support" in w for w in text_only_report.warnings)

    # Verify --max-cost halts before second batch while preserving first batch checkpoint
    store = ProjectStore(tmp_path)
    store.save_segments(
        [
            Segment(id="ch001-p0000", chapter_index=1, seq=0, source="First " * 100),
            Segment(id="ch001-p0001", chapter_index=1, seq=1, source="Second " * 100),
        ]
    )
    cfg = ProjectConfig(source_lang="en", target_lang="fr")
    cfg.translate.context_budget_chars = 650

    translator = OpenAICompatTranslator(
        backend_name="openrouter",
        base_url=OPENROUTER_BASE_URL,
        model="anthropic/claude-test",
        api_key="test-key",
        http_client=client,
    )

    with pytest.raises(BudgetExceededError):
        run_translation(store, cfg, translator, max_cost_usd=0.04)

    saved = store.load_segments()
    assert saved[0].target == "OK"
    assert saved[1].target is None


def test_glossary_incremental_save_on_disconnect_and_interrupt(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen-local"}]})
        if request.url.path == "/v1/chat/completions":
            calls += 1
            body = json.loads(request.content.decode("utf-8"))
            assert body["max_tokens"] == 1024
            if calls == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": '[{"source_term": "Иван", "target_term": "Ivan", "category": "person", "notes": ""}]'
                                }
                            }
                        ]
                    },
                )
            raise httpx.ReadTimeout("timed out on chunk 2")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = ProjectStore(tmp_path)
    segs = [
        Segment(id="ch1-0", chapter_index=1, seq=0, source="Иван пошёл домой. " * 20),
        Segment(id="ch1-1", chapter_index=1, seq=1, source="Москва далеко. " * 20),
    ]
    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    translator = OpenAICompatTranslator(
        backend_name="llama-server",
        base_url="http://localhost:8080/v1",
        model="",
        timeout_seconds=30.0,
        http_client=client,
    )

    progress_events: list[tuple[int, int, int]] = []
    result = run_glossary_extraction(
        segs,
        cfg,
        translator,
        store=store,
        max_chars=5000,
        chunk_chars=350,
        on_chunk=lambda done, total, terms: progress_events.append((done, total, terms)),
    )
    # Chunk 1 saved before chunk 2 timed out, and ReadTimeout did NOT retry 4x.
    assert calls == 2
    assert result.chunks_completed == 1
    assert result.error is not None
    assert len(result.entries) == 1
    assert progress_events == [(1, 2, 1)]
    assert len(store.load_glossary()) == 1


def test_disconnect_warns_and_retries_cleanly(monkeypatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts = 0
    warnings: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/v1/chat/completions":
            attempts += 1
            if attempts == 1:
                raise httpx.RemoteProtocolError("server disconnected without sending a response")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    translator = OpenAICompatTranslator(
        backend_name="llama-server",
        base_url="http://localhost:8080/v1",
        model="qwen-local",
        http_client=client,
        on_warning=warnings.append,
    )
    out = translator.complete_raw("sys", "usr", max_tokens=256)
    assert out == "ok"
    assert attempts == 2
    assert len(warnings) == 1
    assert "RemoteProtocolError" in warnings[0]


def test_glossary_miner_skips_toc_and_finds_late_chapter_entities() -> None:
    segs = [
        Segment(
            id="ch000-p0000",
            chapter_index=0,
            chapter_title="Frontmatter",
            seq=0,
            source="Copyright © 1866 Publisher Inc. ISBN 123-456-789. All rights reserved.",
        ),
        Segment(
            id="ch000-p0001",
            chapter_index=0,
            chapter_title="Table of Contents",
            seq=1,
            source="Chapter 1 ..... 5\nChapter 2 ..... 20\nChapter 3 ..... 40\nChapter 4 ..... 60",
        ),
        Segment(
            id="ch000-p0002",
            chapter_index=0,
            chapter_title="Dramatis Personae",
            seq=2,
            source="Porfiry Petrovich — investigating magistrate.",
        ),
    ]
    # Simulate 20 chapters where late chapters introduce Svidrigailov & Raskolnikov (inflected).
    for ch in range(1, 21):
        text = (
            "Once upon a time in Санкт-Петербург, молодой Раскольников spoke loudly. "
            "Вечером Раскольникова встретил Свидригайлов у моста."
            if ch >= 10
            else "Early scene in Санкт-Петербург with Соня Мармеладова walking quietly."
        )
        segs.append(
            Segment(
                id=f"ch{ch:03d}-p0000",
                chapter_index=ch,
                chapter_title=f"Chapter {ch}",
                seq=0,
                source=text,
            )
        )

    candidates = mine_candidate_terms(segs, max_candidates=20)
    terms = [c.term for c in candidates]
    assert not any("Publisher" in t or "Copyright" in t for t in terms)
    assert "Как" not in terms and "Что" not in terms
    assert any("Санкт-Петербург" in t for t in terms)
    assert any(t.startswith("Раскольников") for t in terms)
    assert any("Свидригайлов" in t for t in terms)

    chunks, resolved = build_glossary_chunks(segs, strategy="auto", max_chars=4000, chunk_chars=1200)
    assert resolved == "candidates"
    combined = "\n".join(chunks)
    assert "Porfiry Petrovich" in combined
    assert "Chapter 1 ..... 5" not in combined
    assert "ISBN" not in combined


def test_glossary_stratified_fallback_for_non_capitalized_text() -> None:
    segs = [
        Segment(
            id=f"ch{ch:03d}-p0000",
            chapter_index=ch,
            chapter_title=f"第{ch}章",
            seq=0,
            source="这是一个没有任何大写字母的长段落。" * 40,
        )
        for ch in range(1, 15)
    ]
    chunks, resolved = build_glossary_chunks(segs, strategy="auto", max_chars=2000, chunk_chars=500)
    assert resolved == "stratified"
    assert len(chunks) >= 2


def test_partial_batch_interrupt_saves_and_resumes(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/v1/chat/completions":
            calls += 1
            if calls == 1:
                # Batch returns ch1-0 only, omitting ch1-1 to trigger single-segment retry.
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": '<segments><seg id="ch1-0">Translated 0</seg></segments>'
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                    },
                )
            if calls == 2:
                # User hits Ctrl+C while retrying ch1-1 individually.
                raise KeyboardInterrupt
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '<segments><seg id="ch1-1">Translated 1</seg></segments>'
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 8},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = ProjectStore(tmp_path)
    store.save_segments(
        [
            Segment(id="ch1-0", chapter_index=1, seq=0, source="First line"),
            Segment(id="ch1-1", chapter_index=1, seq=1, source="Second line"),
            Segment(id="ch2-0", chapter_index=2, seq=0, source="Chapter two"),
        ]
    )
    cfg = ProjectConfig(source_lang="en", target_lang="es")
    translator = OpenAICompatTranslator(
        backend_name="llama-server",
        base_url="http://localhost:8080/v1",
        model="qwen-local",
        http_client=client,
    )

    with pytest.raises(KeyboardInterrupt):
        run_translation(store, cfg, translator, chapter_filter=parse_chapter_selection("1"))

    mid = store.load_segments()
    assert mid[0].target == "Translated 0"
    assert mid[1].target is None
    assert mid[2].target is None

    # Resume chapter 1: only ch1-1 is pending, ch2-0 stays untouched.
    updated, _ = run_translation(store, cfg, translator, chapter_filter=parse_chapter_selection("1"))
    assert updated[0].target == "Translated 0"
    assert updated[1].target == "Translated 1"
    assert updated[2].target is None
    assert parse_chapter_selection("1,3-4") == {1, 3, 4}


def test_glossary_max_cost_and_named_run_isolation(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://openrouter.ai/api/v1/models":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '[{"source_term": "Павел", "target_term": "Paul", "category": "person", "notes": ""}]'
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20, "cost": 0.03},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    base_store = ProjectStore(tmp_path)
    segs = [
        Segment(id="ch1-0", chapter_index=1, seq=0, source="Павел писал письмо. " * 20),
        Segment(id="ch1-1", chapter_index=1, seq=1, source="Коринфяне отвечали. " * 20),
    ]
    base_store.save_segments(segs)

    run_store = ProjectStore(tmp_path, run_name="or-gloss")
    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    translator = OpenAICompatTranslator(
        backend_name="openrouter",
        base_url=OPENROUTER_BASE_URL,
        model="google/gemini-2.5-flash",
        api_key="test-key",
        http_client=client,
    )

    res = run_glossary_extraction(
        run_store.load_segments(),
        cfg,
        translator,
        store=run_store,
        max_chars=5000,
        chunk_chars=350,
        max_cost_usd=0.02,
    )
    assert res.budget_exceeded is True
    assert res.chunks_completed == 1
    assert res.cost_usd == pytest.approx(0.03)
    assert len(res.entries) == 1
    assert base_store.load_glossary() == []
    assert len(run_store.load_glossary()) == 1
    assert run_store.load_run_state().total_cost_usd == pytest.approx(0.03)


def test_openrouter_mandatory_reasoning_fallback(tmp_path: Path) -> None:
    seen_reasoning: list[dict | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            seen_reasoning.append(body.get("reasoning"))
            if body.get("reasoning") == {"effort": "none", "exclude": True}:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Reasoning is mandatory for this endpoint and cannot be disabled.", "code": 400}},
                )
            if body.get("reasoning") == {"effort": "minimal", "exclude": True} and len(seen_reasoning) == 2:
                # Also verify second-stage fallback from minimal -> omit when minimal is rejected.
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unsupported reasoning effort: minimal", "code": 400}},
                )
            user_text = body["messages"][1]["content"]
            seg_id = "ch001-p0000" if "ch001-p0000" in user_text else "ch001-p0001"
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": f'<segments><seg id="{seg_id}">OK</seg></segments>'}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "cost": 0.001},
                },
            )
        return httpx.Response(404)

    warnings: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    translator = OpenAICompatTranslator(
        backend_name="openrouter",
        base_url=OPENROUTER_BASE_URL,
        model="google/gemini-3.5-flash-lite",
        api_key="test-key",
        reasoning_budget=0,
        http_client=client,
        on_warning=warnings.append,
    )

    out1 = translator.translate_batch(
        [Segment(id="ch001-p0000", chapter_index=1, seq=0, source="Hello")],
        source_lang="hy",
        target_lang="en",
        glossary=[],
    )
    out2 = translator.translate_batch(
        [Segment(id="ch001-p0001", chapter_index=1, seq=1, source="World")],
        source_lang="hy",
        target_lang="en",
        glossary=[],
    )

    assert out1.translations == {"ch001-p0000": "OK"}
    assert out2.translations == {"ch001-p0001": "OK"}
    # Batch 1: none (400) -> minimal (400) -> omitted (200); Batch 2 remembers omitted directly.
    assert seen_reasoning == [
        {"effort": "none", "exclude": True},
        {"effort": "minimal", "exclude": True},
        None,
        None,
    ]
    assert len(warnings) == 1
    assert "requires reasoning" in warnings[0]

    # Verify full language names are spelled out in both translate and glossary prompts (preventing mt->Spanish confusion).
    msgs = build_llm_messages(
        [Segment(id="s1", chapter_index=1, seq=0, source="Health.")],
        source_lang="en",
        target_lang="mt",
        glossary=[],
        system_prompt="",
        framing="xml",
    )
    assert "English (en) to Maltese (mt)" in msgs[1]["content"]


def test_list_openrouter_models_and_cli_models_command(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from eoat.cli import app

    catalog = {
        "data": [
            {
                "id": "nvidia/nemotron-3.5-super-vl:free",
                "name": "NVIDIA Nemotron VL Free",
                "context_length": 131072,
                "architecture": {"input_modalities": ["text", "image"]},
                "pricing": {"prompt": "0", "completion": "0"},
            },
            {
                "id": "nvidia/nemotron-text-only:free",
                "name": "NVIDIA Text Only Free",
                "context_length": 65536,
                "architecture": {"input_modalities": ["text"]},
                "pricing": {"prompt": "0", "completion": "0"},
            },
            {
                "id": "google/gemini-3.5-flash-lite",
                "name": "Google Gemini 3.5 Flash Lite",
                "context_length": 1000000,
                "architecture": {"input_modalities": ["text", "image"]},
                "pricing": {"prompt": "0.0000003", "completion": "0.0000025"},
            },
        ]
    }
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=catalog))
    )
    cache_path = tmp_path / "catalog.json"

    vis_free = list_openrouter_models(
        vision_only=True,
        free_only=True,
        client=client,
        cache_path=cache_path,
    )
    assert [m.id for m in vis_free] == ["nvidia/nemotron-3.5-super-vl:free"]

    flash_hits = list_openrouter_models(search="flash", client=client, cache_path=cache_path)
    assert len(flash_hits) == 1
    assert flash_hits[0].prompt_per_million == pytest.approx(0.3)

    # Seed EOAT_CACHE_DIR cache so `eoat models` CLI runs purely offline in test.
    seeded_cache = tmp_path / "cli_cache" / "openrouter_models.json"
    seeded_cache.parent.mkdir(parents=True, exist_ok=True)
    # Pad >= 10 entries so default cache loader treats it as a full catalog.
    padded = {"data": catalog["data"] + [{"id": f"pad/m-{i}", "pricing": {"prompt": "0.000001", "completion": "0.000001"}} for i in range(10)]}
    seeded_cache.write_text(json.dumps(padded), encoding="utf-8")
    monkeypatch.setenv("EOAT_CACHE_DIR", str(seeded_cache.parent))

    res = CliRunner().invoke(app, ["models", "--vision", "--free"])
    assert res.exit_code == 0
    assert "nvidia/nemotron-3.5-super-vl:free" in res.stdout
    assert "nemotron-text-only" not in res.stdout


def test_openai_compatible_backend_pricing_headers_reasoning_and_budget(
    tmp_path: Path, monkeypatch
) -> None:
    from eoat.cost import list_models
    from eoat.translate.runner import create_translator, preflight_translation

    custom_base = "https://gateway.example.com/v1"
    monkeypatch.setenv("CUSTOM_GW_KEY", "sk-custom-test")
    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "cache"))

    captured_headers: list[dict[str, str]] = []
    captured_bodies: list[dict] = []
    completions_seen = 0

    catalog = {
        "data": [
            {
                "id": "vendor/fast-vlm",
                "name": "Fast VLM",
                "context_window": 131072,
                "features": {"vision": True},
                "pricing": {"input": 1.0, "output": 4.0, "unit": "per_1m_tokens"},
            },
            {
                "id": "vendor/unpriced-model",
                "name": "Unpriced Model",
                "context_window": 65536,
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal completions_seen
        if str(request.url) == f"{custom_base}/models":
            assert request.headers.get("authorization") == "Bearer sk-custom-test"
            return httpx.Response(200, json=catalog)
        if str(request.url) == f"{custom_base}/chat/completions":
            completions_seen += 1
            captured_headers.append(dict(request.headers))
            body = json.loads(request.content.decode("utf-8"))
            captured_bodies.append(body)
            # First request tests HTTP 400 fallback when strict gateway rejects `reasoning_effort`.
            if completions_seen == 1 and "reasoning_effort" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unknown parameter: reasoning_effort"}},
                )
            user_text = body["messages"][1]["content"]
            seg_id = "ch001-p0000" if "ch001-p0000" in user_text else "ch001-p0001"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": f'<segments><seg id="{seg_id}">OK</seg></segments>'}}
                    ],
                    # No usage.cost field: cost must be computed from <base_url>/models pricing.
                    "usage": {"prompt_tokens": 10_000, "completion_tokens": 5_000},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    listed = list_models(
        base_url=custom_base,
        api_key="sk-custom-test",
        client=client,
        cache_path=tmp_path / "custom_models.json",
    )
    by_id = {m.id: m for m in listed}
    assert by_id["vendor/fast-vlm"].supports_image is True
    assert by_id["vendor/fast-vlm"].prompt_per_million == pytest.approx(1.0)
    assert by_id["vendor/fast-vlm"].completion_per_million == pytest.approx(4.0)
    assert by_id["vendor/unpriced-model"].is_free is False
    assert by_id["vendor/unpriced-model"].prompt_per_million is None

    segs = [
        Segment(id="ch001-p0000", chapter_index=1, seq=0, source="First " * 100),
        Segment(id="ch001-p0001", chapter_index=1, seq=1, source="Second " * 100),
    ]
    cfg = ProjectConfig(source_lang="en", target_lang="fr")
    cfg.translate.context_budget_chars = 650

    pending, report = preflight_translation(
        segs,
        cfg,
        backend="openai-compatible",
        model="vendor/fast-vlm",
        base_url_override=custom_base,
        api_key_env_override="CUSTOM_GW_KEY",
        max_cost_usd=0.02,
        http_client=client,
    )
    assert len(pending) == 2
    assert report.pricing_source == "openai-compatible-live"
    assert report.estimated_cost_usd is not None and report.estimated_cost_usd > 0.0

    store = ProjectStore(tmp_path)
    store.save_segments(segs)
    translator = create_translator(
        cfg,
        backend_override="openai-compatible",
        model_override="vendor/fast-vlm",
        base_url_override=custom_base,
        api_key_env_override="CUSTOM_GW_KEY",
        http_client=client,
    )
    with pytest.raises(BudgetExceededError):
        run_translation(store, cfg, translator, max_cost_usd=0.02)

    assert len(captured_bodies) == 2
    assert captured_bodies[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in captured_bodies[1]
    assert "chat_template_kwargs" not in captured_bodies[1]
    assert "reasoning" not in captured_bodies[1]
    lower_hdrs = {k.lower() for k in captured_headers[1]}
    assert "http-referer" not in lower_hdrs
    assert "x-title" not in lower_hdrs

    saved = store.load_segments()
    assert saved[0].target == "OK"
    assert saved[0].cost_usd == pytest.approx(0.03)
    assert saved[1].target is None


def test_openrouter_base_url_isolation_and_env_override(tmp_path: Path, monkeypatch) -> None:
    from eoat.translate.runner import _resolve_translate_base_url, create_translator

    # `openrouter` must ignore `config.translate.base_url` (e.g. non-8080 llama-server LAN URL).
    assert (
        _resolve_translate_base_url("openrouter", "http://127.0.0.1:8081/v1")
        == "https://openrouter.ai/api/v1"
    )

    override_base = "https://or-mirror.example.com/api/v1"
    monkeypatch.setenv("EOAT_OPENROUTER_BASE_URL", override_base)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-override")
    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "cache"))

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if str(request.url) == f"{override_base}/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "acme/demo", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}]},
            )
        if str(request.url) == f"{override_base}/chat/completions":
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '<segments><seg id="s1">Hi</seg></segments>'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = ProjectConfig(source_lang="en", target_lang="es")
    cfg.translate.base_url = "http://192.168.1.50:8081/v1"
    translator = create_translator(
        cfg,
        backend_override="openrouter",
        model_override="acme/demo",
        http_client=client,
    )
    res = translator.translate_batch(
        [Segment(id="s1", chapter_index=1, seq=0, source="Hello")],
        source_lang="en",
        target_lang="es",
        glossary=[],
    )
    assert res.translations == {"s1": "Hi"}
    assert f"{override_base}/models" in seen_urls
    assert f"{override_base}/chat/completions" in seen_urls


def test_pricing_unit_non_finite_guards_and_invalid_catalog_not_cached(tmp_path: Path, monkeypatch) -> None:
    from eoat.cost import _default_cache_path, _load_models_catalog, _parse_model_pricing

    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "cache"))

    assert _parse_model_pricing({"id": "m", "pricing": {"input": 2.5, "output": 10.0}}) is None
    assert (
        _parse_model_pricing(
            {"id": "m", "pricing": {"input": 2.5, "output": 10.0, "unit": "per_1k_tokens"}}
        )
        is None
    )

    per_tok = _parse_model_pricing(
        {"id": "m", "pricing": {"input": 0.000002, "output": 0.000008, "unit": "per_token"}}
    )
    assert per_tok is not None
    assert per_tok.prompt_per_token == pytest.approx(0.000002)
    assert per_tok.completion_per_token == pytest.approx(0.000008)

    for bad in ("nan", "inf", "-inf", -0.01, -1, True):
        assert _parse_model_pricing({"id": "m", "pricing": {"prompt": bad, "completion": "0.000001"}}) is None
        assert (
            _parse_model_pricing(
                {"id": "m", "pricing": {"input": bad, "output": 1.0, "unit": "per_1m_tokens"}}
            )
            is None
        )

    # Non-catalog 200 OK JSON must NOT be written to disk cache.
    bad_url = "https://broken-catalog.example.com/v1/models"
    bad_client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"error": "not a catalog"}))
    )
    assert _load_models_catalog(models_url=bad_url, client=bad_client) is None
    assert not _default_cache_path(bad_url).exists()


def test_openai_compatible_default_localhost_and_cli_models(tmp_path: Path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from eoat.cli import app
    from eoat.cost import _default_cache_path, models_url_for_base_url
    from eoat.translate.runner import (
        _resolve_translate_base_url,
        create_translator,
        preflight_translation,
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-compat")
    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "cache"))

    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    assert _resolve_translate_base_url("openai-compatible", cfg.translate.base_url) == ""
    assert (
        _resolve_translate_base_url(
            "openai-compatible", cfg.translate.base_url, "http://localhost:8080/v1/"
        )
        == "http://localhost:8080/v1"
    )

    with pytest.raises(RuntimeError, match="Specify `--base-url`"):
        create_translator(
            cfg,
            backend_override="openai-compatible",
            model_override="vendor/demo",
        )

    requests_seen: list[str] = []
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: (requests_seen.append(str(req.url)) or httpx.Response(500))
        )
    )
    segs = [Segment(id="ch001-p0000", chapter_index=1, seq=0, source="Hello world.")]
    _, report = preflight_translation(
        segs,
        cfg,
        backend="openai-compatible",
        model="vendor/demo",
        http_client=client,
    )
    assert requests_seen == []
    assert report.pricing_source == "unpriced-paid"

    runner = CliRunner()
    assert runner.invoke(app, ["init", "-s", "ru", "-t", "en", "--no-install-ocr"]).exit_code == 0
    ProjectStore(tmp_path).save_segments(segs)

    res_translate = runner.invoke(
        app,
        ["translate", "--backend", "openai-compatible", "--model", "vendor/demo", "--yes"],
    )
    assert res_translate.exit_code == 1
    assert "Specify `--base-url`" in res_translate.stdout
    assert "Traceback" not in res_translate.stdout

    res_glossary = runner.invoke(
        app,
        ["glossary", "--backend", "openai-compatible", "--model", "vendor/demo", "--yes"],
    )
    assert res_glossary.exit_code == 1
    assert "Specify `--base-url`" in res_glossary.stdout
    assert "Traceback" not in res_glossary.stdout

    with pytest.raises(ValueError, match="Invalid base URL"):
        models_url_for_base_url("api.example.com/v1")

    res_bad_cli = runner.invoke(app, ["models", "--base-url", "htps://api.example.com/v1"])
    assert res_bad_cli.exit_code == 1
    assert "Invalid base URL" in res_bad_cli.stdout

    custom_base = "https://gateway.example.com/v1"
    catalog = {
        "data": [
            {
                "id": "vendor/vision-pro",
                "name": "Vision Pro",
                "context_window": 131072,
                "features": {"vision": True},
                "pricing": {"input": 1.25, "output": 5.0, "unit": "per_1m_tokens"},
            },
            {
                "id": "vendor/unknown-unit-vlm",
                "name": "Unknown Unit VLM",
                "context_window": 65536,
                "features": {"vision": True},
                "pricing": {"input": 2.5, "output": 10.0, "unit": "per_1k_tokens"},
            },
        ]
    }
    cache_file = _default_cache_path(models_url_for_base_url(custom_base))
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(catalog), encoding="utf-8")

    res = runner.invoke(app, ["models", "--base-url", custom_base, "--vision"])
    assert res.exit_code == 0
    assert f"Models ({custom_base})" in res.stdout
    assert "vendor/vision-pro" in res.stdout
    assert "$1.250" in res.stdout
    assert "vendor/unknown-unit-vlm" in res.stdout
    assert "FREE" not in res.stdout

    res_missing_env = runner.invoke(
        app,
        ["models", "--base-url", custom_base, "--api-key-env", "MISSING_TEST_KEY"],
    )
    assert res_missing_env.exit_code == 1
    assert "MISSING_TEST_KEY" in res_missing_env.stdout


def test_api_error_json_retry_warnings_unmetered_budget_and_incomplete_cli(
    tmp_path: Path, monkeypatch
) -> None:
    from typer.testing import CliRunner

    from eoat.cli import app
    from eoat.translate.openai_compat import OpenAICompatTranslator

    # 1. Embedded HTTP 200 {"error": ...} raises clean RuntimeError instead of KeyError.
    err_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"error": {"message": "Provider timeout", "code": 408}},
            )
        )
    )
    err_tr = OpenAICompatTranslator(
        backend_name="openai-compatible",
        base_url="https://api.example.com/v1",
        model="vendor/m",
        api_key="sk-test",
        http_client=err_client,
    )
    with pytest.raises(RuntimeError, match="Provider timeout"):
        err_tr.translate_batch(
            [Segment(id="s1", chapter_index=1, seq=0, source="Hi")],
            source_lang="en",
            target_lang="es",
            glossary=[],
        )

    # 2. Missing XML tags emit retry warning + trace log, unmetered --max-cost warns once,
    # and incomplete CLI exit reports paused/incomplete (never green "complete").
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-unmetered")
    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "cache"))
    store = ProjectStore(tmp_path)
    segs = [
        Segment(id="ch001-p0000", chapter_index=1, seq=0, source="One"),
        Segment(id="ch001-p0001", chapter_index=1, seq=1, source="Two"),
    ]
    store.save_segments(segs)
    cfg = ProjectConfig(source_lang="en", target_lang="es")

    warnings_seen: list[str] = []
    traces_seen: list[str] = []
    calls = 0

    def partial_handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '<segments><seg id="ch001-p0000">Uno</seg></segments>'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
        # Fallback retry returns empty segments XML -> segment stays untranslated.
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "<segments></segments>"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )

    part_tr = OpenAICompatTranslator(
        backend_name="openai-compatible",
        base_url="https://unpriced.example.com/v1",
        model="vendor/m",
        api_key="sk-unmetered",
        http_client=httpx.Client(transport=httpx.MockTransport(partial_handler)),
        on_warning=warnings_seen.append,
        on_trace=traces_seen.append,
    )
    run_translation(store, cfg, part_tr, max_cost_usd=1.0, on_warning=warnings_seen.append)
    assert any("missed 1/2 segment" in w for w in warnings_seen)
    assert any("could not parse translation for 1 segment" in w for w in warnings_seen)
    assert any("cannot meter this run" in w for w in warnings_seen)
    assert len(traces_seen) == 2

    # Reset and verify CLI prints paused/incomplete (never green "complete") on --max-batches 1.
    store.save_segments(segs)
    (tmp_path / "eoat.toml").write_text(
        'source_lang = "en"\ntarget_lang = "es"\n[translate]\nbackend = "llama-server"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "eoat.cli.create_translator",
        lambda *_a, **_kw: OpenAICompatTranslator(
            backend_name="llama-server",
            base_url="http://localhost:8080/v1",
            model="local-m",
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        200,
                        json={
                            "choices": [{"message": {"content": '<segments><seg id="ch001-p0000">Uno</seg></segments>'}}],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                        },
                    )
                )
            ),
        ),
    )
    cfg_segs = [
        Segment(id="ch001-p0000", chapter_index=1, seq=0, source="A " * 400),
        Segment(id="ch001-p0001", chapter_index=1, seq=1, source="B " * 400),
    ]
    store.save_segments(cfg_segs)
    (tmp_path / "eoat.toml").write_text(
        'source_lang = "en"\ntarget_lang = "es"\n[translate]\nbackend = "llama-server"\ncontext_budget_chars = 600\n',
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["translate", "--max-batches", "1", "--yes"])
    assert res.exit_code == 0
    assert "Translation paused/incomplete" in res.stdout
    assert "Translation complete:" not in res.stdout

    # `--chapters 2` reports complete when chapter 2 finishes even if chapter 1 is untranslated.
    ch_segs = [
        Segment(id="ch001-p0000", chapter_index=1, seq=0, source="Ch 1"),
        Segment(id="ch002-p0000", chapter_index=2, seq=0, source="Ch 2"),
    ]
    store.save_segments(ch_segs)
    monkeypatch.setattr(
        "eoat.cli.create_translator",
        lambda *_a, **_kw: OpenAICompatTranslator(
            backend_name="llama-server",
            base_url="http://localhost:8080/v1",
            model="local-m",
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        200,
                        json={
                            "choices": [{"message": {"content": '<segments><seg id="ch002-p0000">Cap 2</seg></segments>'}}],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                        },
                    )
                )
            ),
        ),
    )
    res_ch2 = CliRunner().invoke(app, ["translate", "--chapters", "2", "--yes"])
    assert res_ch2.exit_code == 0
    assert "Translation complete: 1/1 segments translated in selected chapter(s)" in res_ch2.stdout
    assert "Translation paused/incomplete" not in res_ch2.stdout


def test_partial_token_pricing_treated_as_unpriced_and_openrouter_key_isolated(
    monkeypatch,
) -> None:
    from eoat.cost import _parse_model_pricing
    from eoat.translate.runner import create_translator

    # Missing prompt or completion/output price must return None (never $0), while image stays optional.
    assert _parse_model_pricing({"id": "m", "pricing": {"prompt": "0.000005"}}) is None
    assert _parse_model_pricing({"id": "m", "pricing": {"completion": "0.000010"}}) is None
    assert _parse_model_pricing({"id": "m", "pricing": {"prompt": "0.000005", "completion": ""}}) is None
    assert _parse_model_pricing({"id": "m", "pricing": {"input": 1.0, "unit": "per_1m_tokens"}}) is None
    assert _parse_model_pricing({"id": "m", "pricing": {"output": 2.0, "unit": "per_1m_tokens"}}) is None

    ok_no_image = _parse_model_pricing(
        {"id": "m", "pricing": {"input": 1.0, "output": 2.0, "unit": "per_1m_tokens"}}
    )
    assert ok_no_image is not None and ok_no_image.image_per_unit == 0.0

    # `openrouter` must ignore `config.translate.api_key_env` meant for `openai-compatible` gateways.
    monkeypatch.setenv("MY_GATEWAY_KEY", "sk-wrong-gw")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-correct")
    cfg = ProjectConfig(source_lang="en", target_lang="es")
    cfg.translate.base_url = "https://gateway.example.com/v1"
    cfg.translate.api_key_env = "MY_GATEWAY_KEY"
    tr = create_translator(
        cfg,
        backend_override="openrouter",
        model_override="acme/model:free",
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": []}))),
    )
    assert tr.api_key == "sk-or-correct"  # type: ignore[attr-defined]
    assert tr.base_url == "https://openrouter.ai/api/v1"  # type: ignore[attr-defined]
