"""Export aligned segments into JSONL, chat-tuning, golden-prompt evals, CSV, and XML/TMX."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Literal

from eoat.config import ProjectConfig
from eoat.store import Segment, segments_to_semantic_xml, segments_to_tmx

ExportFormat = Literal[
    "jsonl",
    "chat-jsonl",
    "golden-jsonl",
    "json",
    "csv",
    "xml",
    "tmx",
]

DEFAULT_PROMPT_TEMPLATE = (
    "Translate the following {source_lang} text into {target_lang}:\n\n{source}"
)


def export_dataset(
    segments: list[Segment],
    config: ProjectConfig,
    output_path: Path,
    *,
    fmt: ExportFormat = "jsonl",
    min_chars: int = 1,
    verified_only: bool = False,
    only_translated: bool = True,
    chapter_index: int | None = None,
    prompt_template: str = DEFAULT_PROMPT_TEMPLATE,
) -> tuple[Path, int]:
    """Export filtered segments to the requested dataset or interchange format."""
    filtered: list[Segment] = []
    for seg in segments:
        if chapter_index is not None and seg.chapter_index != chapter_index:
            continue
        if len(seg.source.strip()) < min_chars:
            continue
        if verified_only and not seg.verified:
            continue
        if only_translated and not seg.target:
            continue
        filtered.append(seg)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "xml":
        output_path.write_text(
            segments_to_semantic_xml(filtered, metadata=config.metadata),
            encoding="utf-8",
        )
        return output_path, len(filtered)

    if fmt == "tmx":
        output_path.write_text(
            segments_to_tmx(filtered, config.source_lang, config.target_lang),
            encoding="utf-8",
        )
        return output_path, len(filtered)

    if fmt == "csv":
        with output_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "id",
                    "chapter_index",
                    "chapter_title",
                    "kind",
                    "source_lang",
                    "target_lang",
                    "source",
                    "target",
                    "model",
                    "verified",
                ]
            )
            for seg in filtered:
                writer.writerow(
                    [
                        seg.id,
                        seg.chapter_index,
                        seg.chapter_title,
                        seg.kind,
                        seg.source_lang,
                        seg.target_lang or config.target_lang,
                        seg.source,
                        seg.target or "",
                        seg.model or "",
                        seg.verified,
                    ]
                )
        return output_path, len(filtered)

    records: list[dict] = []
    for seg in filtered:
        src_lang = seg.source_lang or config.source_lang
        tgt_lang = seg.target_lang or config.target_lang
        tgt_text = seg.target or ""

        if fmt == "chat-jsonl":
            records.append(
                {
                    "messages": [
                        {"role": "system", "content": config.translate.system_prompt},
                        {
                            "role": "user",
                            "content": prompt_template.format(
                                source_lang=src_lang,
                                target_lang=tgt_lang,
                                source=seg.source,
                                chapter=seg.chapter_title,
                            ),
                        },
                        {"role": "assistant", "content": tgt_text},
                    ],
                    "metadata": {
                        "id": seg.id,
                        "chapter_index": seg.chapter_index,
                        "kind": seg.kind,
                        "verified": seg.verified,
                    },
                }
            )
        elif fmt == "golden-jsonl":
            records.append(
                {
                    "id": seg.id,
                    "prompt": prompt_template.format(
                        source_lang=src_lang,
                        target_lang=tgt_lang,
                        source=seg.source,
                        chapter=seg.chapter_title,
                    ),
                    "reference": tgt_text,
                    "input": seg.source,
                    "source_lang": src_lang,
                    "target_lang": tgt_lang,
                    "metadata": {
                        "chapter_index": seg.chapter_index,
                        "chapter_title": seg.chapter_title,
                        "kind": seg.kind,
                        "page": seg.page,
                        "verified": seg.verified,
                    },
                }
            )
        else:
            records.append(seg.model_dump())

    if fmt == "json":
        output_path.write_text(
            json.dumps(records, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    else:
        payload = "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records)
        if payload:
            payload += "\n"
        output_path.write_text(payload, encoding="utf-8")

    return output_path, len(records)
