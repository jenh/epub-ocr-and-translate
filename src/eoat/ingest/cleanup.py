"""Pure-Python OCR text cleanup (replaces GNU sed pipelines in v1 eoat-ocr.sh)."""

from __future__ import annotations

import re

_HYPHEN_BREAK_RE = re.compile(r"([^\W\d_])[-\u00ad]\s*\n\s*([^\W\d_])", re.UNICODE)
_SOFT_HYPHEN_RE = re.compile(r"\u00ad\s*")
_STANDALONE_PAGENUM_RE = re.compile(
    r"^\s*(?:[-—–]\s*)?(?:\d{1,4}|[ivxlcdm]{1,7})(?:\s*[-—–])?\s*$",
    re.IGNORECASE,
)
_LEADING_DECORATED_PAGENO_RE = re.compile(r"^\s*[-—–]\s*\d{1,4}\s*[-—–]\s*")
_HEADING_OR_BLOCK_RE = re.compile(r"^(#{1,6}\s+|>\s+|[-*+]\s+|\d+[.)]\s+|```)")


def _unwrap_emphasis_token(line: str) -> str:
    """Strip symmetric outer Markdown `*`/`_` wrappers from a candidate line."""
    s = line.strip()
    while len(s) >= 2 and s[0] in {"*", "_"} and s[-1] == s[0]:
        s = s[1:-1].strip()
    return s


def clean_ocr_text(raw_text: str, *, unwrap_paragraphs: bool = True) -> str:
    """Clean raw OCR or PDF-extracted text into normalized Markdown paragraphs.

    Handles form-feeds, standalone/decorated page numbers (`— 4 —`, `_- 58 -_`),
    ASCII & soft-hyphen (`\\u00ad`) line breaks, quote artifacts, and hard-wrapped lines.
    """
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\x0c", "\n\n")

    # Strip isolated or decorated page numbers (`4`, `iv`, `— 4 —`, `- 3 -`, `_- 58 -_`).
    lines = text.split("\n")
    filtered_lines: list[str] = []
    for idx, line in enumerate(lines):
        candidate = _unwrap_emphasis_token(line)
        if _STANDALONE_PAGENUM_RE.match(candidate):
            prev_blank = idx == 0 or not lines[idx - 1].strip()
            next_blank = idx == len(lines) - 1 or not lines[idx + 1].strip()
            has_dashes = any(ch in candidate for ch in ("-", "—", "–"))
            if has_dashes or (prev_blank and next_blank):
                continue
        cleaned_line = _LEADING_DECORATED_PAGENO_RE.sub("", line)
        filtered_lines.append(cleaned_line)
    text = "\n".join(filtered_lines)

    # Rejoin words hyphenated across line breaks (both ASCII `-` and soft hyphen `\u00ad`).
    text = _HYPHEN_BREAK_RE.sub(r"\1\2", text)
    # Remove any remaining mid-word soft hyphens left behind by PDF OCR layers.
    text = _SOFT_HYPHEN_RE.sub("", text)

    # Normalize common OCR quote artifacts (`''` -> `"`).
    text = text.replace("''", '"')

    if not unwrap_paragraphs:
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    # Unwrap hard-wrapped prose lines inside paragraphs while keeping headings/lists/fences intact.
    blocks = re.split(r"\n\s*\n", text)
    cleaned_blocks: list[str] = []
    for block in blocks:
        block_lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not block_lines:
            continue
        if len(block_lines) == 1:
            cleaned_blocks.append(block_lines[0])
            continue
        if block_lines[0].startswith("```"):
            cleaned_blocks.append("\n".join(block_lines))
            continue

        merged: list[str] = [block_lines[0]]
        for ln in block_lines[1:]:
            if _HEADING_OR_BLOCK_RE.match(ln) or merged[-1].startswith("#"):
                merged.append(ln)
            else:
                merged[-1] = f"{merged[-1]} {ln}"
        cleaned_blocks.append("\n".join(merged))

    return "\n\n".join(cleaned_blocks).strip()
