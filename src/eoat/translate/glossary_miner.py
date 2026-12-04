"""Fast, zero-LLM local candidate mining, TOC filtering, and stratified glossary chunking."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from eoat.store import Segment

GlossaryStrategy = Literal["auto", "candidates", "stratified", "head"]

_TOC_HEADING_RE = re.compile(
    r"^(?:table\s+of\s+contents|contents|содержание|оглавление|índice|sommaire|inhalt|"
    r"copyright|colophon|acknowledg(?:e)?ments|about\s+the\s+author)\b",
    re.IGNORECASE,
)
_DRAMATIS_HEADING_RE = re.compile(
    r"^(?:dramatis\s+personae|cast\s+of\s+characters|characters|glossary|list\s+of\s+terms|"
    r"персонажи|действующие\s+лица|словарь|глоссарий)\b",
    re.IGNORECASE,
)
_DOT_LEADER_OR_PAGENO_RE = re.compile(r"(?:\.{3,}\s*\d+|\s+\d{1,4}\s*$)")
_COPYRIGHT_BOILERPLATE_RE = re.compile(
    r"(?:\bISBN\b|all\s+rights\s+reserved|copyright\s*©|printed\s+in\b|first\s+edition\b)",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…։՞՜])\s+|\n+")
# Matches Title-case words and multi-word capitalized phrases (Latin, Cyrillic, Armenian)
_CAP_PHRASE_RE = re.compile(
    r"\b([A-ZА-ЯЁԱ-Ֆ][a-zа-яёա-ևa-zA-Zа-яА-ЯёЁԱ-Ֆա-և'-]{2,}(?:\s+[A-ZА-ЯЁԱ-Ֆ][a-zа-яёա-ևa-zA-Zа-яА-ЯёЁԱ-Ֆա-և'-]{2,}){0,2})\b"
)
_ROMAN_NUMERAL_RE = re.compile(r"^[IVXLCDM]+$")
_COMMON_CAP_STOPWORDS = {
    # Common sentence/verse-line starters in Russian & English that aren't proper nouns
    "ах", "без", "бы", "вот", "все", "всё", "где", "да", "для", "до", "если", "еще", "ещё",
    "же", "за", "и", "из", "или", "их", "как", "когда", "кто", "мы", "на", "над", "не",
    "нет", "ни", "но", "ну", "об", "ой", "он", "она", "они", "оно", "от", "по", "под",
    "при", "про", "с", "со", "так", "там", "те", "то", "только", "тот", "ты", "у", "уж",
    "хорошо", "что", "чтоб", "чтобы", "эй", "эта", "эти", "это", "этот", "я", "наши",
    "который", "которые", "веселей",
    "and", "but", "for", "from", "how", "not", "our", "that", "the", "then", "there",
    "they", "this", "what", "when", "where", "which", "while", "who", "why", "with", "you",
}


@dataclass(frozen=True)
class CandidateTerm:
    """A locally mined candidate term with chapter dispersion and a sample context line."""

    term: str
    chapters: int
    count: int
    score: float
    sample_sentence: str


def is_toc_or_boilerplate(seg: Segment) -> bool:
    """Detect Table of Contents, copyright pages, and publisher boilerplate."""
    text = seg.source.strip()
    if not text:
        return True
    if _TOC_HEADING_RE.match(seg.chapter_title.strip()):
        return True
    if seg.kind == "heading" and _TOC_HEADING_RE.match(text):
        return True
    if seg.chapter_index == 0 and _COPYRIGHT_BOILERPLATE_RE.search(text):
        return True

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 3:
        toc_like = sum(1 for ln in lines if _DOT_LEADER_OR_PAGENO_RE.search(ln))
        if toc_like / len(lines) >= 0.4:
            return True
    return False


def is_dramatis_or_glossary_section(seg: Segment) -> bool:
    """Detect explicit character lists or glossaries in front/back matter."""
    return bool(_DRAMATIS_HEADING_RE.match(seg.chapter_title.strip()))


def _filter_body_segments(segments: list[Segment]) -> tuple[list[Segment], list[Segment]]:
    """Return `(priority_glossary_segments, clean_body_segments)` excluding TOC/copyright."""
    priority: list[Segment] = []
    body: list[Segment] = []
    has_real_chapters = any(seg.chapter_index > 0 and not is_toc_or_boilerplate(seg) for seg in segments)

    for seg in segments:
        if is_toc_or_boilerplate(seg):
            continue
        if is_dramatis_or_glossary_section(seg):
            priority.append(seg)
            continue
        # If the book has numbered/titled chapters, skip miscellaneous chapter 0 frontmatter
        # (dedications, praise, epigraph blurbs) unless no real chapters exist.
        if has_real_chapters and seg.chapter_index == 0:
            continue
        body.append(seg)

    return priority, body


def _canonical_stem(phrase: str) -> str:
    """Normalize single-word inflections via a >=5-char prefix for grouping."""
    words = phrase.split()
    if len(words) == 1 and len(words[0]) >= 6:
        return words[0][:5].casefold()
    return phrase.casefold()


def mine_candidate_terms(
    segments: list[Segment],
    *,
    max_candidates: int = 75,
) -> list[CandidateTerm]:
    """Mine proper-noun / recurring-term candidates across ALL chapters in O(N) time."""
    _, body = _filter_body_segments(segments)
    if not body:
        return []

    stem_forms: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    stem_chapters: dict[str, set[int]] = defaultdict(set)
    stem_sample: dict[str, str] = {}

    for seg in body:
        if seg.kind == "code":
            continue
        sentences = _SENTENCE_SPLIT_RE.split(seg.source.strip())
        for sent in sentences:
            sent_clean = " ".join(sent.split())
            if len(sent_clean) < 12:
                continue
            # Scan after the first token so ordinary sentence-initial words aren't mined.
            first_space = sent_clean.find(" ")
            tail = sent_clean[first_space + 1 :] if first_space != -1 else ""
            if not tail:
                continue

            for match in _CAP_PHRASE_RE.finditer(tail):
                phrase = match.group(1).strip("'-")
                if not phrase or _ROMAN_NUMERAL_RE.match(phrase):
                    continue
                if phrase.casefold() in _COMMON_CAP_STOPWORDS:
                    continue
                if phrase.isupper() and len(phrase) <= 3:
                    continue
                stem = _canonical_stem(phrase)
                stem_forms[stem][phrase] += 1
                stem_chapters[stem].add(seg.chapter_index)
                if stem not in stem_sample:
                    snippet = sent_clean[:200] + ("..." if len(sent_clean) > 200 else "")
                    stem_sample[stem] = snippet

    candidates: list[CandidateTerm] = []
    for stem, forms in stem_forms.items():
        total_count = sum(forms.values())
        chapters_count = len(stem_chapters[stem])
        # Require recurrence (>=2 occurrences or >=2 chapters) to filter random capitalized typos.
        if total_count < 2 and chapters_count < 2:
            continue
        # Prefer the most common shortest surface form (usually the nominative/base form).
        best_form = sorted(forms.items(), key=lambda kv: (-kv[1], len(kv[0]), kv[0]))[0][0]
        multi_bonus = 1.25 if " " in best_form else 1.0
        score = chapters_count * (1.0 + math.log1p(total_count)) * multi_bonus
        candidates.append(
            CandidateTerm(
                term=best_form,
                chapters=chapters_count,
                count=total_count,
                score=score,
                sample_sentence=stem_sample[stem],
            )
        )

    candidates.sort(key=lambda c: (-c.score, -c.count, c.term))
    return candidates[:max_candidates]


def _pack_lines_into_chunks(
    lines: list[str],
    *,
    max_chars: int,
    chunk_chars: int,
    max_chunks: int | None,
) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    total_used = 0

    for item in lines:
        if total_used >= max_chars:
            break
        remaining = max_chars - total_used
        piece = item[:remaining] if len(item) > remaining else item

        if current and current_len + len(piece) > chunk_chars:
            chunks.append("\n\n".join(current))
            if max_chunks is not None and len(chunks) >= max_chunks:
                return chunks
            current = []
            current_len = 0

        current.append(piece)
        current_len += len(piece)
        total_used += len(piece)

    if current and (max_chunks is None or len(chunks) < max_chunks):
        chunks.append("\n\n".join(current))
    return chunks


def build_glossary_chunks(
    segments: list[Segment],
    *,
    strategy: GlossaryStrategy = "auto",
    max_chars: int = 8000,
    chunk_chars: int = 1800,
    max_chunks: int | None = None,
) -> tuple[list[str], str]:
    """Build compact glossary extraction chunks while skipping TOC/copyright noise.

    Returns `(chunks, resolved_strategy)`.
    """
    priority, body = _filter_body_segments(segments)
    all_usable = priority + body
    if not all_usable:
        # Fallback if everything looked like frontmatter (e.g., tiny snippet tests).
        all_usable = [s for s in segments if s.source.strip()]

    resolved = strategy
    if resolved == "auto":
        candidates = mine_candidate_terms(all_usable, max_candidates=75)
        if len(candidates) >= 4:
            resolved = "candidates"
        else:
            total_body_chars = sum(len(s.source) for s in all_usable)
            resolved = "stratified" if total_body_chars > max_chars else "head"
    elif resolved == "candidates":
        candidates = mine_candidate_terms(all_usable, max_candidates=75)
    else:
        candidates = []

    if resolved == "candidates":
        lines: list[str] = []
        for seg in priority:
            lines.append(seg.source.strip())
        for cand in candidates:
            lines.append(
                f"TERM: {cand.term} (appears {cand.count}x across {cand.chapters} chapters)\n"
                f"CONTEXT: {cand.sample_sentence}"
            )
        if lines:
            return (
                _pack_lines_into_chunks(
                    lines,
                    max_chars=max_chars,
                    chunk_chars=chunk_chars,
                    max_chunks=max_chunks,
                ),
                "candidates",
            )
        resolved = "stratified"

    if resolved == "stratified":
        by_chapter: dict[int, list[Segment]] = defaultdict(list)
        for seg in body:
            by_chapter[seg.chapter_index].append(seg)
        chapter_ids = sorted(by_chapter)
        lines = [seg.source.strip() for seg in priority]
        if chapter_ids:
            target_samples = max(4, min(len(chapter_ids), max(1, max_chars // max(400, chunk_chars))))
            step = max(1, len(chapter_ids) / target_samples)
            picked_indices = sorted({int(i * step) for i in range(target_samples) if int(i * step) < len(chapter_ids)})
            for ch_pos in picked_indices:
                ch_id = chapter_ids[ch_pos]
                ch_chars = 0
                for seg in by_chapter[ch_id]:
                    text = seg.source.strip()
                    if not text:
                        continue
                    lines.append(text)
                    ch_chars += len(text)
                    if ch_chars >= chunk_chars:
                        break
        return (
            _pack_lines_into_chunks(
                lines,
                max_chars=max_chars,
                chunk_chars=chunk_chars,
                max_chunks=max_chunks,
            ),
            "stratified",
        )

    # "head" strategy (sequential, still skipping TOC/copyright)
    head_lines = [seg.source.strip() for seg in all_usable if seg.source.strip()]
    return (
        _pack_lines_into_chunks(
            head_lines,
            max_chars=max_chars,
            chunk_chars=chunk_chars,
            max_chunks=max_chunks,
        ),
        "head",
    )
