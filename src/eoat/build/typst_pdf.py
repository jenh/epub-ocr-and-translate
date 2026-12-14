"""Typst PDF book builder (replaces v1 Makefile + Pandoc + XeLaTeX + sed pipeline)."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Literal

import typst

from eoat.config import ProjectConfig, language_display_name
from eoat.store import Segment
from eoat.translate.base import sanitize_translated_text

BuildMode = Literal["target", "source", "bilingual"]


def resolve_template_path(filename: str, project_dir: Path | None = None) -> Path:
    """Locate a template in project cwd, repository `templates/`, or installed package data."""
    candidates = []
    if project_dir is not None:
        candidates.append(project_dir / "templates" / filename)
    candidates.append(Path.cwd() / "templates" / filename)
    candidates.append(Path(__file__).resolve().parents[3] / "templates" / filename)
    candidates.append(Path(__file__).resolve().parents[1] / "templates" / filename)
    for cand in candidates:
        if cand.exists():
            return cand
    raise FileNotFoundError(f"Could not locate template '{filename}' in {candidates}")


def _group_chapters(
    segments: list[Segment],
    *,
    mode: BuildMode,
) -> list[dict]:
    grouped: dict[int, list[Segment]] = defaultdict(list)
    titles: dict[int, str] = {}

    for seg in segments:
        grouped[seg.chapter_index].append(seg)
        if seg.chapter_index not in titles:
            if mode == "target" and seg.kind == "heading" and seg.target:
                titles[seg.chapter_index] = seg.target
            else:
                titles[seg.chapter_index] = seg.chapter_title or f"Chapter {seg.chapter_index}"
        elif mode == "target" and seg.kind == "heading" and seg.target and seg.seq == 0:
            titles[seg.chapter_index] = seg.target

    chapters = []
    for ch_idx in sorted(grouped):
        items = []
        for seg in grouped[ch_idx]:
            target_text = (
                sanitize_translated_text(seg.target) if seg.target is not None else seg.source
            )
            if mode == "source":
                items.append({"kind": seg.kind, "text": seg.source})
            elif mode == "target":
                items.append({"kind": seg.kind, "text": target_text})
            else:
                items.append(
                    {
                        "kind": seg.kind,
                        "source": seg.source,
                        "target": target_text,
                    }
                )
        chapters.append(
            {
                "index": ch_idx,
                "title": titles[ch_idx],
                "segments": items,
            }
        )
    return chapters


def build_typst_pdf(
    segments: list[Segment],
    config: ProjectConfig,
    output_path: Path,
    *,
    mode: BuildMode = "target",
    project_dir: Path | None = None,
) -> Path:
    """Compile segments and metadata into a print-ready PDF using Typst."""
    if not segments:
        raise RuntimeError("No segments available to build PDF.")

    template_name = "bilingual.typ" if mode == "bilingual" else "book.typ"
    template_path = resolve_template_path(template_name, project_dir=project_dir)

    lang = config.source_lang if mode == "source" else config.target_lang
    payload = {
        "mode": mode,
        "lang": lang,
        "source_lang": config.source_lang,
        "target_lang": config.target_lang,
        "source_lang_name": language_display_name(config.source_lang),
        "target_lang_name": language_display_name(config.target_lang),
        "bilingual_layout": config.build.bilingual_layout,
        "metadata": config.metadata.model_dump(),
        "chapters": _group_chapters(segments, mode=mode),
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eoat-typst-") as tmp_dir:
        tmp = Path(tmp_dir)
        shutil.copy2(template_path, tmp / template_name)
        (tmp / "book_data.json").write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        pdf_bytes = typst.compile(str(tmp / template_name))

    output_path.write_bytes(pdf_bytes)
    return output_path
