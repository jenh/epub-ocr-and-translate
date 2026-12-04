"""Shared translation interfaces, batch chunking, and XML/JSON prompt framing."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Protocol

from eoat.config import format_lang_prompt
from eoat.store import GlossaryEntry, Segment

_CODE_FENCE_RE = re.compile(r"^```(?:xml|json)?\s*|\s*```$", re.MULTILINE)
_XML_SEG_RE = re.compile(
    r'<seg\b[^>]*\bid=["\']([^"\']+)["\'][^>]*>(.*?)</seg>',
    re.DOTALL | re.IGNORECASE,
)
_OUTER_SEGMENTS_RE = re.compile(r"</?segments\s*>", re.IGNORECASE)
_ANY_SEG_OPEN_RE = re.compile(r"<seg\b[^>]*>", re.IGNORECASE)
_ANY_SEG_CLOSE_RE = re.compile(r"</seg\s*>", re.IGNORECASE)


def sanitize_translated_text(text: str) -> str:
    """Strip accidental `<segments>` / `<seg ...>` XML wrappers if a model leaked them."""
    cleaned = _CODE_FENCE_RE.sub("", text).strip()
    matches = _XML_SEG_RE.findall(cleaned)
    if matches:
        joined = "\n\n".join(html.unescape(body).strip() for _sid, body in matches if body.strip())
        return joined.strip()
    stripped = _OUTER_SEGMENTS_RE.sub("", cleaned)
    stripped = _ANY_SEG_OPEN_RE.sub("", stripped)
    stripped = _ANY_SEG_CLOSE_RE.sub("", stripped)
    return html.unescape(stripped).strip()


@dataclass
class BatchTranslationResult:
    """Output and metered usage from translating one batch of segments."""

    translations: dict[str, str]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None


class PartialBatchError(RuntimeError):
    """Raised when a batch fails or is interrupted after some segments already succeeded."""

    def __init__(self, partial_result: BatchTranslationResult, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.partial_result = partial_result
        self.cause = cause


class Translator(Protocol):
    """Protocol implemented by all local and cloud translation backends."""

    backend_name: str
    model_name: str

    def translate_batch(
        self,
        segments: list[Segment],
        *,
        source_lang: str,
        target_lang: str,
        glossary: list[GlossaryEntry],
    ) -> BatchTranslationResult:
        """Translate an ordered batch of segments and return `{segment_id: translated_text}`."""


def chunk_segments(
    segments: list[Segment],
    *,
    context_budget_chars: int,
    max_segments_per_batch: int,
) -> list[list[Segment]]:
    """Group segments into chapter-coherent batches fitting within `context_budget_chars`."""
    batches: list[list[Segment]] = []
    current: list[Segment] = []
    current_chars = 0
    current_chapter: int | None = None

    for seg in segments:
        seg_len = len(seg.source)
        chapter_changed = current_chapter is not None and seg.chapter_index != current_chapter
        would_exceed_chars = current and (current_chars + seg_len > context_budget_chars)
        would_exceed_count = len(current) >= max_segments_per_batch

        if current and (chapter_changed or would_exceed_chars or would_exceed_count):
            batches.append(current)
            current = []
            current_chars = 0

        current.append(seg)
        current_chars += seg_len
        current_chapter = seg.chapter_index

    if current:
        batches.append(current)
    return batches


def format_glossary_hint(glossary: list[GlossaryEntry], segments: list[Segment]) -> str:
    """Filter glossary entries relevant to the current batch to save prompt tokens."""
    if not glossary:
        return ""
    combined = "\n".join(seg.source for seg in segments)
    relevant = [g for g in glossary if g.source_term in combined]
    if not relevant:
        relevant = glossary[:25]
    lines = [f"- {g.source_term} => {g.target_term}" for g in relevant]
    return "Consistent glossary (use these translations when terms appear):\n" + "\n".join(lines)


def build_llm_messages(
    segments: list[Segment],
    *,
    source_lang: str,
    target_lang: str,
    glossary: list[GlossaryEntry],
    system_prompt: str,
    framing: str,
) -> list[dict[str, str]]:
    """Build chat messages using XML tag framing (default) or JSON framing."""
    glossary_block = format_glossary_hint(glossary, segments)
    glossary_section = f"\n\n{glossary_block}" if glossary_block else ""

    src_label = format_lang_prompt(source_lang)
    tgt_label = format_lang_prompt(target_lang)

    if framing == "json":
        payload = {
            "segments": [
                {"id": seg.id, "kind": seg.kind, "text": seg.source} for seg in segments
            ]
        }
        user_prompt = (
            f"Translate every segment from {src_label} to {tgt_label}. "
            f"Return ONLY valid JSON matching "
            f'`{{"translations": [{{"id": "...", "text": "..."}}]}}` '
            f"with the exact same segment IDs.{glossary_section}\n\n"
            f"{json.dumps(payload, ensure_ascii=False)}"
        )
    else:
        seg_lines = [
            f'<seg id="{html.escape(seg.id, quote=True)}" kind="{seg.kind}">'
            f"{html.escape(seg.source)}</seg>"
            for seg in segments
        ]
        user_prompt = (
            f"Translate every <seg> from {src_label} to {tgt_label}. "
            "Preserve the exact `<seg id=\"...\">...</seg>` tags and IDs. "
            f"Output ONLY the translated `<segments>` block with no extra commentary."
            f"{glossary_section}\n\n"
            "<segments>\n" + "\n".join(seg_lines) + "\n</segments>"
        )

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def parse_llm_response(
    raw_text: str,
    expected_ids: list[str],
    *,
    framing: str,
) -> dict[str, str]:
    """Parse XML or JSON framed translations, tolerating code fences and minor model quirks."""
    cleaned = _CODE_FENCE_RE.sub("", raw_text).strip()
    if framing == "json":
        try:
            data = json.loads(cleaned)
            items = data.get("translations") if isinstance(data, dict) else data
            parsed: dict[str, str] = {}
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and "id" in item and "text" in item:
                        parsed[str(item["id"])] = str(item["text"]).strip()
            if parsed:
                return {sid: parsed[sid] for sid in expected_ids if sid in parsed}
        except json.JSONDecodeError:
            pass

    # XML parser (also serves as fallback if model emitted XML anyway)
    matches = _XML_SEG_RE.findall(cleaned)
    if matches:
        parsed_xml = {sid.strip(): html.unescape(body).strip() for sid, body in matches}
        return {sid: parsed_xml[sid] for sid in expected_ids if sid in parsed_xml}

    # Single-segment fallback: if only one segment was requested, strip any leaked XML tags.
    if len(expected_ids) == 1 and cleaned:
        unwrapped = sanitize_translated_text(cleaned)
        if unwrapped:
            return {expected_ids[0]: unwrapped}

    return {}
