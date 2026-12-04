"""Canonical segment store (JSONL) plus XML / TMX serialization."""

from __future__ import annotations

import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from eoat.config import BookMetadata

SegmentKind = Literal[
    "heading",
    "paragraph",
    "blockquote",
    "epigraph",
    "footnote",
    "verse",
    "code",
]


class Segment(BaseModel):
    """A single aligned structural unit (heading, paragraph, verse, etc.)."""

    id: str
    chapter_index: int = Field(ge=0)
    chapter_title: str = ""
    seq: int = Field(ge=0)
    kind: SegmentKind = "paragraph"
    page: int | None = None
    source: str
    source_lang: str = "und"
    target: str | None = None
    target_lang: str | None = None
    backend: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    verified: bool = False


class GlossaryEntry(BaseModel):
    """Consistent terminology / character-name mapping across chapters."""

    source_term: str
    target_term: str
    category: str = "term"
    notes: str = ""


class RunState(BaseModel):
    """Persistent cumulative token and cost tracking across pipeline runs."""

    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    runs: int = 0


_RUN_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_run_name(run_name: str) -> str:
    """Validate a named A/B run identifier (safe single path component)."""
    cleaned = run_name.strip()
    if not cleaned or cleaned in {".", ".."} or not _RUN_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid run name '{run_name}'. Use letters, digits, `.`, `_`, or `-` only."
        )
    return cleaned


class ProjectStore:
    """Manages `.eoat/` artifacts (`segments.jsonl`, `glossary.json`, `run_state.json`).

    When `run_name` is provided, translation segments, run-specific glossaries, and spend
    state are isolated under `.eoat/runs/<run_name>/` while falling back to shared
    `.eoat/glossary.json` and seeding source segments from `.eoat/segments.jsonl`.
    """

    def __init__(self, project_dir: Path | None = None, *, run_name: str | None = None) -> None:
        self.project_dir = (project_dir or Path.cwd()).resolve()
        self.eoat_dir = self.project_dir / ".eoat"
        self.base_segments_path = self.eoat_dir / "segments.jsonl"
        self.base_glossary_path = self.eoat_dir / "glossary.json"
        self.runs_dir = self.eoat_dir / "runs"

        self.run_name = validate_run_name(run_name) if run_name else None
        if self.run_name is not None:
            self.run_dir = self.runs_dir / self.run_name
            self.segments_path = self.run_dir / "segments.jsonl"
            self.glossary_path = self.run_dir / "glossary.json"
            self.run_state_path = self.run_dir / "run_state.json"
        else:
            self.run_dir = self.eoat_dir
            self.segments_path = self.base_segments_path
            self.glossary_path = self.base_glossary_path
            self.run_state_path = self.eoat_dir / "run_state.json"

    def ensure_dir(self) -> Path:
        self.eoat_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        return self.eoat_dir

    def list_runs(self) -> list[str]:
        """Return sorted names of isolated runs present under `.eoat/runs/`."""
        if not self.runs_dir.exists():
            return []
        return sorted(
            d.name
            for d in self.runs_dir.iterdir()
            if d.is_dir()
            and (
                (d / "segments.jsonl").exists()
                or (d / "run_state.json").exists()
                or (d / "glossary.json").exists()
            )
        )

    @staticmethod
    def _read_segments_file(path: Path) -> list[Segment]:
        segments: list[Segment] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped:
                    segments.append(Segment.model_validate_json(stripped))
        return segments

    def load_segments(self) -> list[Segment]:
        if self.segments_path.exists():
            return self._read_segments_file(self.segments_path)
        if self.run_name is not None and self.base_segments_path.exists():
            # Seed named A/B run from ingested source segments without copying prior targets.
            return [
                seg.model_copy(
                    update={
                        "target": None,
                        "target_lang": None,
                        "backend": None,
                        "model": None,
                        "input_tokens": None,
                        "output_tokens": None,
                        "cost_usd": None,
                        "verified": False,
                    }
                )
                for seg in self._read_segments_file(self.base_segments_path)
            ]
        return []

    def save_segments(self, segments: list[Segment]) -> Path:
        """Atomically persist all segments to `.eoat/segments.jsonl`."""
        self.ensure_dir()
        payload = "\n".join(seg.model_dump_json() for seg in segments)
        if payload:
            payload += "\n"
        _atomic_write_text(self.segments_path, payload)
        return self.segments_path

    def load_glossary(self) -> list[GlossaryEntry]:
        path = self.glossary_path
        if not path.exists() and self.run_name is not None and self.base_glossary_path.exists():
            path = self.base_glossary_path
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [GlossaryEntry.model_validate(item) for item in raw]

    def save_glossary(self, entries: list[GlossaryEntry]) -> Path:
        self.ensure_dir()
        data = [entry.model_dump() for entry in entries]
        _atomic_write_text(
            self.glossary_path,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )
        return self.glossary_path

    def load_run_state(self) -> RunState:
        if not self.run_state_path.exists():
            return RunState()
        return RunState.model_validate_json(self.run_state_path.read_text(encoding="utf-8"))

    def save_run_state(self, state: RunState) -> Path:
        self.ensure_dir()
        _atomic_write_text(self.run_state_path, state.model_dump_json(indent=2) + "\n")
        return self.run_state_path


def _atomic_write_text(path: Path, content: str) -> None:
    """Write via a temporary file in the same directory so crashes never truncate data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        tmp_path.replace(path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def segments_to_semantic_xml(
    segments: list[Segment],
    metadata: BookMetadata | None = None,
) -> str:
    """Serialize segments into a clean semantic XML `<book>` document."""
    root = ET.Element("book")
    if metadata is not None:
        meta_el = ET.SubElement(root, "metadata")
        for field_name in ("title", "subtitle", "author", "year", "pubdate", "isbn10", "isbn13"):
            val = getattr(metadata, field_name, "")
            if val:
                child = ET.SubElement(meta_el, field_name)
                child.text = val

    chapters: dict[int, ET.Element] = {}
    for seg in segments:
        if seg.chapter_index not in chapters:
            ch_el = ET.SubElement(
                root,
                "chapter",
                attrib={
                    "index": str(seg.chapter_index),
                    "title": seg.chapter_title,
                },
            )
            chapters[seg.chapter_index] = ch_el
        else:
            ch_el = chapters[seg.chapter_index]

        attrib = {"id": seg.id, "seq": str(seg.seq), "kind": seg.kind}
        if seg.page is not None:
            attrib["page"] = str(seg.page)
        if seg.verified:
            attrib["verified"] = "true"

        seg_el = ET.SubElement(ch_el, "seg", attrib=attrib)
        src_el = ET.SubElement(seg_el, "source", attrib={"lang": seg.source_lang})
        src_el.text = seg.source
        if seg.target is not None:
            tgt_attrib = {"lang": seg.target_lang or "und"}
            if seg.model:
                tgt_attrib["model"] = seg.model
            tgt_el = ET.SubElement(seg_el, "target", attrib=tgt_attrib)
            tgt_el.text = seg.target

    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


def segments_to_tmx(
    segments: list[Segment],
    src_lang: str,
    tgt_lang: str,
) -> str:
    """Serialize aligned translated segments into TMX 1.4b format."""
    tmx = ET.Element("tmx", attrib={"version": "1.4"})
    ET.SubElement(
        tmx,
        "header",
        attrib={
            "creationtool": "eoat",
            "creationtoolversion": "2.0.0",
            "segtype": "paragraph",
            "o-tmf": "eoat-jsonl",
            "adminlang": "en",
            "srclang": src_lang,
            "datatype": "PlainText",
        },
    )
    body = ET.SubElement(tmx, "body")
    for seg in segments:
        if not seg.target:
            continue
        tu = ET.SubElement(body, "tu", attrib={"tuid": seg.id})
        tuv_src = ET.SubElement(tu, "tuv", attrib={"xml:lang": seg.source_lang or src_lang})
        ET.SubElement(tuv_src, "seg").text = seg.source
        tuv_tgt = ET.SubElement(tu, "tuv", attrib={"xml:lang": seg.target_lang or tgt_lang})
        ET.SubElement(tuv_tgt, "seg").text = seg.target

    ET.indent(tmx, space="  ")
    return ET.tostring(tmx, encoding="unicode", xml_declaration=True) + "\n"
