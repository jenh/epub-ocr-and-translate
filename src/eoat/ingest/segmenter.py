"""Structural chapter and paragraph segmentation."""

from __future__ import annotations

import re
from dataclasses import dataclass

from eoat.store import Segment, SegmentKind


@dataclass(frozen=True)
class PageText:
    """Extracted or OCR'd text with optional 1-based source page number."""

    page: int | None
    text: str


_ATX_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.*)$")


def _split_blocks(text: str) -> list[str]:
    """Split text into blocks, isolating each ATX Markdown heading line outside code fences."""
    blocks: list[str] = []
    for raw_block in re.split(r"\n\s*\n", text.strip()):
        stripped = raw_block.strip()
        if not stripped:
            continue
        if stripped.startswith("```"):
            blocks.append(stripped)
            continue
        para_lines: list[str] = []
        for line in stripped.splitlines():
            if _ATX_HEADING_RE.match(line):
                if para_lines:
                    blocks.append("\n".join(para_lines).strip())
                    para_lines.clear()
                blocks.append(line.strip())
            else:
                para_lines.append(line)
        if para_lines:
            blocks.append("\n".join(para_lines).strip())
    return blocks


def _classify_block(block: str, chapter_re: re.Pattern[str]) -> tuple[SegmentKind, str, int]:
    stripped = block.strip()
    if stripped.startswith("```"):
        return "code", stripped, 0
    if stripped.startswith(">"):
        inner = "\n".join(line.lstrip("> ").rstrip() for line in stripped.splitlines())
        return "blockquote", inner.strip(), 0
    heading_match = _ATX_HEADING_RE.match(stripped)
    if heading_match:
        return "heading", heading_match.group(2).strip(), len(heading_match.group(1))
    if chapter_re.match(stripped) and len(stripped) <= 140 and "\n" not in stripped:
        return "heading", stripped, 1
    return "paragraph", stripped, 0


def segment_pages(
    pages: list[PageText],
    *,
    source_lang: str,
    chapter_pattern: str,
) -> list[Segment]:
    """Convert cleaned page texts into ordered, chapter-grouped `Segment` records."""
    chapter_re = re.compile(chapter_pattern, re.MULTILINE)

    segments: list[Segment] = []
    chapter_idx = 0
    chapter_title = "Frontmatter"
    chapter_has_body = False
    seq = 0

    for page_item in pages:
        if not page_item.text.strip():
            continue
        for block in _split_blocks(page_item.text):
            kind, content, heading_level = _classify_block(block, chapter_re)
            if not content:
                continue

            # Start a new chapter on top-level headings or any heading once body content exists;
            # consecutive subtitle headings (`##`, `###`) before body stay inside the section.
            starts_new_chapter = (
                kind == "heading"
                and (segments or chapter_idx == 0)
                and (chapter_has_body or chapter_idx == 0 or heading_level <= 1)
            )
            if starts_new_chapter:
                chapter_idx += 1
                chapter_title = content
                chapter_has_body = False
                seq = 0
            elif kind != "heading":
                chapter_has_body = True

            seg_id = f"ch{chapter_idx:03d}-p{seq:04d}"
            segments.append(
                Segment(
                    id=seg_id,
                    chapter_index=chapter_idx,
                    chapter_title=chapter_title,
                    seq=seq,
                    kind=kind,
                    page=page_item.page,
                    source=content,
                    source_lang=source_lang,
                )
            )
            seq += 1

    return segments
