"""Tests for ProjectStore, XML/TMX serialization, and dataset exporters."""

from __future__ import annotations

import csv
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from eoat.config import ProjectConfig
from eoat.export import export_dataset
from eoat.store import GlossaryEntry, ProjectStore, RunState, Segment, validate_run_name


def _sample_segments() -> list[Segment]:
    return [
        Segment(
            id="ch001-p0000",
            chapter_index=1,
            chapter_title="Глава 1",
            seq=0,
            kind="heading",
            page=1,
            source="Глава 1",
            source_lang="ru",
            target="Chapter 1",
            target_lang="en",
            model="qwen-local",
            verified=True,
        ),
        Segment(
            id="ch001-p0001",
            chapter_index=1,
            chapter_title="Глава 1",
            seq=1,
            kind="paragraph",
            page=1,
            source="Это тестовое предложение.",
            source_lang="ru",
            target="This is a test sentence.",
            target_lang="en",
            model="qwen-local",
            verified=False,
        ),
        Segment(
            id="ch001-p0002",
            chapter_index=1,
            chapter_title="Глава 1",
            seq=2,
            kind="paragraph",
            page=2,
            source="Непереведённый абзац.",
            source_lang="ru",
            target=None,
        ),
    ]


def test_store_roundtrip(tmp_path: Path) -> None:
    store = ProjectStore(tmp_path)
    segs = _sample_segments()
    store.save_segments(segs)
    loaded = store.load_segments()
    assert loaded == segs

    glossary = [GlossaryEntry(source_term="Москва", target_term="Moscow", category="place")]
    store.save_glossary(glossary)
    assert store.load_glossary() == glossary

    state = RunState(total_cost_usd=0.125, total_input_tokens=100, total_output_tokens=90, runs=1)
    store.save_run_state(state)
    assert store.load_run_state() == state


def test_export_formats(tmp_path: Path) -> None:
    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    cfg.metadata.title = "Test Book"
    segs = _sample_segments()

    # golden-jsonl
    golden_path, count = export_dataset(
        segs,
        cfg,
        tmp_path / "golden.jsonl",
        fmt="golden-jsonl",
    )
    assert count == 2
    rows = [json.loads(line) for line in golden_path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["id"] == "ch001-p0000"
    assert rows[1]["reference"] == "This is a test sentence."

    # chat-jsonl with verified_only
    chat_path, v_count = export_dataset(
        segs,
        cfg,
        tmp_path / "chat.jsonl",
        fmt="chat-jsonl",
        verified_only=True,
    )
    assert v_count == 1
    chat_row = json.loads(chat_path.read_text(encoding="utf-8").strip())
    assert [m["role"] for m in chat_row["messages"]] == ["system", "user", "assistant"]

    # csv
    csv_path, csv_count = export_dataset(segs, cfg, tmp_path / "pairs.csv", fmt="csv")
    assert csv_count == 2
    with csv_path.open("r", encoding="utf-8") as handle:
        csv_rows = list(csv.reader(handle))
    assert len(csv_rows) == 3

    # semantic XML & TMX
    xml_path, xml_count = export_dataset(
        segs,
        cfg,
        tmp_path / "book.xml",
        fmt="xml",
        only_translated=False,
    )
    assert xml_count == 3
    root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    assert root.tag == "book"
    assert len(root.findall(".//seg")) == 3

    tmx_path, tmx_count = export_dataset(segs, cfg, tmp_path / "corpus.tmx", fmt="tmx")
    assert tmx_count == 2
    tmx_root = ET.fromstring(tmx_path.read_text(encoding="utf-8"))
    assert tmx_root.tag == "tmx"
    assert len(tmx_root.findall(".//tu")) == 2


def test_named_ab_runs_isolate_targets_and_share_glossary(tmp_path: Path) -> None:
    base_store = ProjectStore(tmp_path)
    base_store.save_segments(_sample_segments())
    base_store.save_glossary([GlossaryEntry(source_term="Глава", target_term="Chapter")])

    run_a = ProjectStore(tmp_path, run_name="flash")
    # First load seeds from base segments without leaking base targets.
    seeded = run_a.load_segments()
    assert len(seeded) == 3
    assert all(s.target is None for s in seeded)
    assert run_a.load_glossary() == base_store.load_glossary()

    seeded[0].target = "Flash Chapter 1"
    seeded[0].model = "google/gemini-2.5-flash"
    run_a.save_segments(seeded)
    run_a.save_run_state(RunState(total_cost_usd=0.01, total_input_tokens=50, total_output_tokens=20))

    assert base_store.list_runs() == ["flash"]
    assert base_store.load_segments()[0].target == "Chapter 1"
    assert run_a.load_segments()[0].target == "Flash Chapter 1"

    with pytest.raises(ValueError):
        validate_run_name("../escape")
