"""Document ingestion: PyMuPDF extraction, garbled-OCR detection, preprocessing, Tesseract 5, VLM."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pymupdf
from ebooklib import ITEM_DOCUMENT, epub

from eoat.config import ProjectConfig
from eoat.cost import (
    ModelPricing,
    extract_openrouter_usage,
    fetch_models_pricing,
    fetch_openrouter_pricing,
    parse_chat_completion_json,
    resolve_openrouter_base_url,
    validate_base_url,
)
from eoat.ingest.cleanup import clean_ocr_text
from eoat.ingest.segmenter import PageText, segment_pages
from eoat.ingest.tessdata import tessdata_dir_for_run
from eoat.store import ProjectStore, Segment

_MIN_NATIVE_PAGE_CHARS = 24
_NORMAL_PUNCT = set(".,;:!?\"'()-—–[]{}/*#%+$€£¥«»„“”‘’…–—։՝՞՜՛0123456789 \t\n\r")
_MARGIN_PAGENO_RE = re.compile(
    r"^(?:[-—–]\s*)?(?:\d{1,4}|[ivxlcdm]{1,7})(?:\s*[-—–])?$",
    re.IGNORECASE,
)
_TOC_TITLE_RE = re.compile(
    r"^(?:table\s+of\s+contents|contents|содержание|оглавление|índice|sommaire|inhalt)$",
    re.IGNORECASE,
)
_TOC_DOT_LINE_RE = re.compile(r"\.{3,}\s*\d+\s*$")
_TERMINAL_SENTENCE_RE = re.compile(r"[.!?…։՞՜»\"')\]\d]\s*$")

_ISO_TO_TESSERACT: dict[str, str] = {
    "ar": "ara",
    "az": "aze",
    "be": "bel",
    "bg": "bul",
    "bn": "ben",
    "ca": "cat",
    "cs": "ces",
    "cy": "cym",
    "da": "dan",
    "de": "deu",
    "el": "ell",
    "en": "eng",
    "es": "spa",
    "et": "est",
    "eu": "eus",
    "fa": "fas",
    "fi": "fin",
    "fr": "fra",
    "ga": "gle",
    "gl": "glg",
    "he": "heb",
    "hi": "hin",
    "hr": "hrv",
    "hu": "hun",
    "hy": "hye",
    "id": "ind",
    "is": "isl",
    "it": "ita",
    "ja": "jpn",
    "ka": "kat",
    "kk": "kaz",
    "ko": "kor",
    "la": "lat",
    "lt": "lit",
    "lv": "lav",
    "mk": "mkd",
    "mt": "mlt",
    "nl": "nld",
    "no": "nor",
    "pl": "pol",
    "pt": "por",
    "ro": "ron",
    "ru": "rus",
    "sk": "slk",
    "sl": "slv",
    "sq": "sqi",
    "sr": "srp",
    "sv": "swe",
    "ta": "tam",
    "th": "tha",
    "tr": "tur",
    "uk": "ukr",
    "ur": "urd",
    "uz": "uzb",
    "vi": "vie",
    "yi": "yid",
    "zh": "chi_sim",
}


@dataclass(frozen=True)
class PdfInspection:
    """Summary of PDF pages requiring native extraction vs. OCR."""

    total_pages: int
    empty_pages: int
    garbled_pages: int

    @property
    def ocr_pages(self) -> int:
        return self.empty_pages + self.garbled_pages


@dataclass
class IngestResult:
    """Outcome of resumable document ingestion."""

    segments: list[Segment]
    total_pages: int = 0
    ocr_pages: int = 0
    garbled_pages: int = 0
    noisy_ocr_pages: int = 0
    pages_completed: int = 0
    cost_usd: float = 0.0
    budget_exceeded: bool = False
    interrupted: bool = False
    error: str | None = None


class _HTMLTextExtractor(HTMLParser):
    """Lightweight stdlib HTML-to-Markdown-ish text extractor for EPUB chapters."""

    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        lower = tag.lower()
        if lower in {"script", "style"}:
            self._skip = True
        elif lower in {"h1", "h2", "h3"}:
            self._chunks.append("\n\n# ")
        elif lower in {"p", "div", "li", "blockquote"}:
            self._chunks.append("\n\n")
        elif lower == "br":
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style"}:
            self._skip = False
        elif lower in {"h1", "h2", "h3"}:
            self._chunks.append("\n\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._chunks.append(data)

    def text(self) -> str:
        return "".join(self._chunks)


def resolve_ocr_lang(ocr_lang: str, source_lang: str) -> str:
    """Resolve `auto` to a Tesseract 3-letter language code from `source_lang`."""
    cleaned = ocr_lang.strip()
    if cleaned and cleaned.lower() != "auto":
        return cleaned
    short = source_lang.strip().lower().split("-")[0].split("_")[0]
    if len(short) == 3:
        return short
    return _ISO_TO_TESSERACT.get(short, "eng")


def _matches_expected_script(ch: str, lang_short: str) -> bool:
    """Return True if alphabetic `ch` belongs to the primary script for `lang_short`."""
    cp = ord(ch)
    if lang_short == "hy":
        return 0x0530 <= cp <= 0x058F or 0xFB13 <= cp <= 0xFB17
    if lang_short in {"ru", "uk", "be", "bg", "mk", "sr", "kk", "uz"}:
        return 0x0400 <= cp <= 0x052F
    if lang_short == "el":
        return 0x0370 <= cp <= 0x03FF or 0x1F00 <= cp <= 0x1FFF
    if lang_short in {"ar", "fa", "ur"}:
        return 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F
    if lang_short in {"he", "yi"}:
        return 0x0590 <= cp <= 0x05FF
    if lang_short == "ka":
        return 0x10A0 <= cp <= 0x10FF or 0x1C90 <= cp <= 0x1CBF
    if lang_short == "hi":
        return 0x0900 <= cp <= 0x097F
    if lang_short == "bn":
        return 0x0980 <= cp <= 0x09FF
    if lang_short == "ta":
        return 0x0B80 <= cp <= 0x0BFF
    if lang_short == "th":
        return 0x0E00 <= cp <= 0x0E7F
    if lang_short == "ja":
        return 0x3040 <= cp <= 0x30FF or 0x4E00 <= cp <= 0x9FFF
    if lang_short == "zh":
        return 0x4E00 <= cp <= 0x9FFF
    if lang_short == "ko":
        return 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF
    return True


_NON_LATIN_SCRIPTS = {
    "hy", "ru", "uk", "be", "bg", "mk", "sr", "kk", "el",
    "ar", "fa", "ur", "he", "yi", "ka", "hi", "bn", "ta",
    "th", "ja", "zh", "ko",
}


def looks_like_garbled_text(
    text: str,
    *,
    expected_lang: str | None = None,
    has_images: bool = False,
) -> bool:
    """Detect broken PDF font encodings or mangled legacy embedded OCR layers."""
    stripped = re.sub(r"\.{3,}", " ", text.strip())
    if not stripped.strip():
        return False

    non_ws = [ch for ch in stripped if not ch.isspace()]
    if len(non_ws) < _MIN_NATIVE_PAGE_CHARS:
        return False

    # Replacement chars, control chars, or Private Use Area glyphs indicate broken CMap fonts.
    bad_glyphs = sum(
        1
        for ch in non_ws
        if ch == "\ufffd" or ord(ch) < 32 or (0xE000 <= ord(ch) <= 0xF8FF)
    )
    if bad_glyphs >= 3 or (bad_glyphs / len(non_ws)) >= 0.03:
        return True

    alpha_chars = [ch for ch in non_ws if ch.isalpha()]
    alpha_count = len(alpha_chars)
    weird_symbols = sum(
        1 for ch in non_ws if not ch.isalpha() and ch not in _NORMAL_PUNCT
    )
    if (weird_symbols / len(non_ws)) > 0.22:
        return True
    if len(non_ws) >= 40 and (alpha_count / len(non_ws)) < 0.35:
        return True

    # Legacy English/Latin OCR run on a non-Latin scanned page (e.g. Archive.org Latin OCR on Armenian).
    if has_images and expected_lang and alpha_count >= 12:
        lang_short = expected_lang.strip().lower().split("-")[0].split("_")[0]
        if lang_short in _NON_LATIN_SCRIPTS:
            script_matches = sum(1 for ch in alpha_chars if _matches_expected_script(ch, lang_short))
            if (script_matches / alpha_count) < 0.15:
                return True

    # Spaced-out single-character OCR noise like "t h e  q u i c k", or fragmented symbol soup.
    tokens = stripped.split()
    if len(tokens) >= 15:
        avg_len = sum(len(tok) for tok in tokens) / len(tokens)
        if avg_len < 2.0:
            return True
        frag_tokens = sum(
            1 for tok in tokens if len(tok) <= 2 or not any(ch.isalpha() for ch in tok)
        )
        if (frag_tokens / len(tokens)) >= 0.72:
            return True

    return False


def preprocess_scan_pixmap(pix: pymupdf.Pixmap) -> pymupdf.Pixmap:
    """Stretch contrast & brighten paper background on grayscale scans using a fast C LUT."""
    gray = pix if pix.n == 1 else pymupdf.Pixmap(pymupdf.csGRAY, pix)
    samples = gray.samples
    total_px = len(samples)
    if total_px == 0:
        return gray

    step = max(1, total_px // 50_000)
    counts = [0] * 256
    sampled = 0
    for byte_val in samples[::step]:
        counts[byte_val] += 1
        sampled += 1

    # Find 2nd percentile (ink floor) and 88th percentile (paper background ceiling).
    lo_target = max(1, int(sampled * 0.02))
    hi_target = max(lo_target + 1, int(sampled * 0.88))

    cumulative = 0
    p_lo = 0
    p_hi = 255
    found_lo = False
    for val, count in enumerate(counts):
        cumulative += count
        if not found_lo and cumulative >= lo_target:
            p_lo = val
            found_lo = True
        if cumulative >= hi_target:
            p_hi = val
            break

    if p_hi <= p_lo + 16:
        return gray

    span = p_hi - p_lo
    lut = bytearray(256)
    for val in range(256):
        if val <= p_lo:
            lut[val] = 0
        elif val >= p_hi:
            lut[val] = 255
        else:
            norm = (val - p_lo) / span
            # Slight S-curve contrast boost while keeping anti-aliased edges smooth.
            boosted = norm**1.15
            lut[val] = min(255, max(0, int(boosted * 255)))

    stretched = samples.translate(bytes(lut))
    return pymupdf.Pixmap(pymupdf.csGRAY, gray.width, gray.height, stretched, False)


def _ocr_png_with_tesseract(png_bytes: bytes, ocr_lang: str) -> str:
    if shutil.which("tesseract") is None:
        raise RuntimeError(
            "Tesseract binary not found in PATH. Install tesseract (e.g., `brew install tesseract`) "
            "or use `--backend pymupdf` for text-based PDFs."
        )
    cmd = ["tesseract"]
    extra_dir = tessdata_dir_for_run(ocr_lang)
    if extra_dir is not None:
        cmd.extend(["--tessdata-dir", str(extra_dir)])

    with tempfile.NamedTemporaryFile(suffix=".png", delete=True) as tmp:
        tmp.write(png_bytes)
        tmp.flush()
        proc = subprocess.run(
            [*cmd, tmp.name, "stdout", "-l", ocr_lang],
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if "Error opening data file" in err:
            err += (
                f"\nHint: Install the Tesseract '{ocr_lang}' language pack "
                "(e.g., `brew install tesseract-lang` on macOS or `apt install tesseract-ocr-<lang>` on Linux), "
                "or specify `--ocr-lang eng` / `--backend openrouter`."
            )
        raise RuntimeError(f"Tesseract failed ({proc.returncode}): {err}")
    return proc.stdout


def _ocr_png_with_openrouter_with_usage(
    png_bytes: bytes,
    *,
    model: str,
    api_key: str,
    base_url: str | None = None,
    backend_name: str = "openrouter",
    pricing: ModelPricing | None = None,
    client: httpx.Client | None = None,
) -> tuple[str, int, int, float | None]:
    """Run vision OCR on one page PNG via OpenRouter or an OpenAI-compatible endpoint."""
    b64 = base64.b64encode(png_bytes).decode("ascii")
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Transcribe this book page faithfully into clean Markdown. "
                            "Preserve headings (#), italics (*...*), and paragraphs; "
                            "omit running page headers and isolated page numbers."
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                    },
                ],
            }
        ],
    }
    resolved_base = (
        resolve_openrouter_base_url(base_url)
        if backend_name == "openrouter"
        else (validate_base_url(base_url) if (base_url or "").strip() else "")
    )
    if not resolved_base:
        raise RuntimeError(f"A non-empty base_url is required for `{backend_name}` vision OCR.")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if backend_name == "openrouter":
        headers["HTTP-Referer"] = os.environ.get(
            "EOAT_OPENROUTER_REFERER",
            "https://github.com/jenh/epub-ocr-and-translate",
        )
        headers["X-Title"] = "EOAT v2"
    owns_client = client is None
    http = client or httpx.Client(timeout=120.0)
    try:
        backoff = 1.5
        max_attempts = 4
        for attempt in range(1, max_attempts + 1):
            try:
                resp = http.post(
                    f"{resolved_base}/chat/completions",
                    json=payload,
                    headers=headers,
                )
                if resp.status_code in {429, 502, 503, 504} and attempt < max_attempts:
                    retry_after = min(float(resp.headers.get("Retry-After", backoff)), 30.0)
                    time.sleep(retry_after)
                    backoff *= 2
                    continue
                if resp.status_code >= 400:
                    detail = resp.text.strip()[:300]
                    raise RuntimeError(f"{backend_name} HTTP {resp.status_code} error: {detail}")
                data = parse_chat_completion_json(resp, backend_name)
                text = data["choices"][0]["message"].get("content") or ""
                in_tok, out_tok, cost = extract_openrouter_usage(
                    data, pricing, image_count=1
                )
                return text, in_tok, out_tok, cost
            except (httpx.RemoteProtocolError, httpx.TransportError) as exc:
                if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
                    raise
                if attempt < max_attempts:
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                raise
        raise RuntimeError(f"{backend_name} vision request failed after max retries.")
    finally:
        if owns_client:
            http.close()


def _ocr_png_with_openrouter(
    png_bytes: bytes,
    *,
    model: str,
    api_key: str,
    client: httpx.Client | None = None,
) -> str:
    text, _in, _out, _cost = _ocr_png_with_openrouter_with_usage(
        png_bytes,
        model=model,
        api_key=api_key,
        client=client,
    )
    return text


def _ocr_pdf_with_gemini_with_usage(
    pdf_path: Path, *, model: str
) -> tuple[str, int, int, float | None]:
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "Gemini ingest requires the optional `gemini` extra: `pip install 'eoat[gemini]'`."
        ) from exc

    client = genai.Client()
    uploaded = client.files.upload(file=str(pdf_path))
    try:
        interaction = client.interactions.create(
            model=model or "gemini-4-hydrogen",
            input=[
                {"type": "document", "uri": uploaded.uri, "mime_type": "application/pdf"},
                {
                    "type": "text",
                    "text": (
                        "Transcribe the full book into clean Markdown. Preserve chapter headings (#), "
                        "paragraphs, epigraphs, and italics; rejoin hyphenated line breaks and omit "
                        "running headers/footers and page numbers."
                    ),
                },
            ],
        )
        usage = getattr(interaction, "usage", None)
        in_tok = int(getattr(usage, "input_tokens", 0) or getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(
            getattr(usage, "output_tokens", 0) or getattr(usage, "completion_tokens", 0) or 0
        )
        return (interaction.output_text or ""), in_tok, out_tok, None
    finally:
        if getattr(uploaded, "name", None):
            client.files.delete(name=uploaded.name)


def _ocr_pdf_with_gemini(pdf_path: Path, *, model: str) -> str:
    text, _in, _out, _cost = _ocr_pdf_with_gemini_with_usage(pdf_path, model=model)
    return text


def _detect_running_margin_texts(doc: pymupdf.Document) -> set[str]:
    """Find repeated short header/footer strings in the top/bottom 10% page margins."""
    if len(doc) < 3:
        return set()
    counts: Counter[str] = Counter()
    for page in doc:
        page_h = float(page.rect.height) or 1.0
        seen_on_page: set[str] = set()
        for blk in page.get_text("blocks"):
            if len(blk) < 7 or blk[6] != 0:
                continue
            y0, y1 = float(blk[1]), float(blk[3])
            if y1 > page_h * 0.11 and y0 < page_h * 0.89:
                continue
            norm = " ".join(str(blk[4]).split()).casefold()
            if norm and len(norm) <= 100 and norm not in seen_on_page:
                seen_on_page.add(norm)
                counts[norm] += 1
    return {text for text, cnt in counts.items() if cnt >= 2}


def _extract_native_page_text(
    page: pymupdf.Page,
    running_margins: set[str] | None = None,
) -> str:
    """Extract layout blocks while stripping running headers and margin page numbers."""
    page_h = float(page.rect.height) or 1.0
    blocks = page.get_text("blocks")
    text_blocks = [
        blk for blk in blocks if len(blk) >= 7 and blk[6] == 0 and str(blk[4]).strip()
    ]
    text_blocks.sort(key=lambda blk: (round(float(blk[1]), 1), round(float(blk[0]), 1)))

    kept: list[str] = []
    margins = running_margins or set()
    for blk in text_blocks:
        raw = str(blk[4]).strip()
        y0, y1 = float(blk[1]), float(blk[3])
        in_margin = y1 <= page_h * 0.11 or y0 >= page_h * 0.89
        if in_margin:
            norm = " ".join(raw.split()).casefold()
            if norm in margins or _MARGIN_PAGENO_RE.fullmatch(raw):
                continue
        if kept and kept[-1].endswith(("-", "\u00ad")) and raw and raw[0].islower():
            kept[-1] = kept[-1][:-1] + raw
        else:
            kept.append(raw)

    if not kept and not margins:
        return page.get_text("text").strip()
    return "\n\n".join(kept)


def _strip_source_toc_blocks(text: str) -> str:
    """Remove source-PDF Table of Contents blocks (dot-leaders and TOC heading)."""
    blocks = re.split(r"\n\s*\n", text.strip())
    kept: list[str] = []
    for block in blocks:
        stripped = block.strip()
        if not stripped:
            continue
        if _TOC_TITLE_RE.fullmatch(stripped):
            continue
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        dot_lines = sum(1 for ln in lines if _TOC_DOT_LINE_RE.search(ln))
        if dot_lines >= 1 and (dot_lines / max(1, len(lines))) >= 0.4:
            continue
        kept.append(stripped)
    return "\n\n".join(kept)


def _stitch_broken_pages(
    pages: list[PageText],
    chapter_pattern: str,
) -> list[PageText]:
    """Merge sentences split across consecutive PDF page boundaries."""
    if len(pages) < 2:
        return pages
    chapter_re = re.compile(chapter_pattern, re.MULTILINE)
    stitched: list[PageText] = []

    for page_item in pages:
        curr_blocks = [b.strip() for b in re.split(r"\n\s*\n", page_item.text.strip()) if b.strip()]
        if not curr_blocks:
            continue

        if stitched:
            prev = stitched[-1]
            prev_blocks = [b.strip() for b in re.split(r"\n\s*\n", prev.text.strip()) if b.strip()]
            if prev_blocks and curr_blocks:
                last_prev = prev_blocks[-1]
                first_curr = curr_blocks[0]
                prev_is_heading = last_prev.startswith("#") or bool(chapter_re.match(last_prev))
                curr_is_heading = first_curr.startswith("#") or bool(chapter_re.match(first_curr))
                starts_continuation = bool(first_curr) and (
                    first_curr[0].islower() or first_curr.startswith(("—", "–", ",", ";"))
                )
                if (
                    not prev_is_heading
                    and not curr_is_heading
                    and not _TERMINAL_SENTENCE_RE.search(last_prev)
                    and starts_continuation
                ):
                    if last_prev.endswith(("-", "\u00ad")) and first_curr[0].islower():
                        prev_blocks[-1] = f"{last_prev[:-1]}{first_curr}"
                    else:
                        prev_blocks[-1] = f"{last_prev} {first_curr}"
                    stitched[-1] = PageText(page=prev.page, text="\n\n".join(prev_blocks))
                    curr_blocks = curr_blocks[1:]

        if curr_blocks:
            stitched.append(PageText(page=page_item.page, text="\n\n".join(curr_blocks)))

    return stitched


def _is_native_text_usable(
    page: pymupdf.Page,
    native_text: str,
    *,
    expected_lang: str | None = None,
) -> tuple[bool, bool]:
    """Return `(usable_without_ocr, is_garbled)` for a PDF page."""
    stripped = native_text.strip()
    if not stripped:
        return False, False
    has_images = bool(page.get_images(full=False))
    if looks_like_garbled_text(stripped, expected_lang=expected_lang, has_images=has_images):
        return False, True
    if len(stripped) >= _MIN_NATIVE_PAGE_CHARS:
        return True, False
    # Short digital title/half-title pages with no images don't need OCR.
    if not has_images:
        return True, False
    return False, False


def inspect_pdf_pages(
    pdf_path: Path,
    *,
    expected_lang: str | None = None,
) -> PdfInspection:
    """Inspect pages for missing or garbled text layers without rendering bitmaps."""
    doc = pymupdf.open(pdf_path)
    try:
        total = len(doc)
        empty = 0
        garbled = 0
        for page in doc:
            text = page.get_text("text").strip()
            usable, is_garbled = _is_native_text_usable(page, text, expected_lang=expected_lang)
            if not usable:
                if is_garbled:
                    garbled += 1
                else:
                    empty += 1
        return PdfInspection(total_pages=total, empty_pages=empty, garbled_pages=garbled)
    finally:
        doc.close()


def _load_page_checkpoint(
    checkpoint_path: Path,
    *,
    source_name: str,
    backend: str,
    ocr_lang: str,
) -> dict[int, str]:
    if not checkpoint_path.exists():
        return {}
    cached: dict[int, str] = {}
    with checkpoint_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if (
                rec.get("source") == source_name
                and rec.get("backend") == backend
                and rec.get("ocr_lang") == ocr_lang
                and isinstance(rec.get("page"), int)
            ):
                cached[rec["page"]] = str(rec.get("text", ""))
    return cached


def _append_page_checkpoint(
    checkpoint_path: Path,
    *,
    source_name: str,
    backend: str,
    ocr_lang: str,
    page: int,
    text: str,
) -> None:
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "source": source_name,
        "backend": backend,
        "ocr_lang": ocr_lang,
        "page": page,
        "text": text,
    }
    with checkpoint_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def ingest_document_resumable(
    input_path: Path,
    config: ProjectConfig,
    *,
    store: ProjectStore | None = None,
    backend_override: str | None = None,
    ocr_lang_override: str | None = None,
    preprocess_override: str | None = None,
    vision_model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_env_override: str | None = None,
    max_cost_usd: float | None = None,
    force: bool = False,
    http_client: httpx.Client | None = None,
    on_page: Callable[[int, int, str], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
) -> IngestResult:
    """Ingest PDF/EPUB/MD/TXT with smart scan routing, contrast cleanup, and page checkpoints."""
    suffix = input_path.suffix.lower()
    backend = backend_override or config.ingest.backend
    ocr_lang = resolve_ocr_lang(ocr_lang_override or config.ingest.ocr_lang, config.source_lang)
    preprocess = preprocess_override or config.ingest.preprocess
    vision_model = vision_model_override or config.ingest.vision_model

    pages: list[PageText] = []
    total_pages = 0
    ocr_pages = 0
    garbled_pages = 0
    noisy_ocr_pages = 0
    pages_completed = 0
    run_cost = 0.0
    warned_unmetered_budget = False
    budget_exceeded = False
    interrupted = False
    error_msg: str | None = None

    run_state = store.load_run_state() if store is not None else None

    def _record_usage(in_tok: int, out_tok: int, cost: float | None) -> None:
        nonlocal run_cost, warned_unmetered_budget
        if cost is not None:
            run_cost += cost
        elif max_cost_usd is not None and not warned_unmetered_budget and on_warning is not None:
            warned_unmetered_budget = True
            on_warning(
                f"{backend} did not return token cost or catalog pricing; `--max-cost` cannot meter this run."
            )
        if store is not None and run_state is not None and (in_tok or out_tok or cost):
            run_state.total_input_tokens += in_tok
            run_state.total_output_tokens += out_tok
            if cost is not None:
                run_state.total_cost_usd += cost
            store.save_run_state(run_state)

    if suffix in {".txt", ".md", ".markdown"}:
        raw = input_path.read_text(encoding="utf-8")
        cleaned = clean_ocr_text(raw, unwrap_paragraphs=(suffix == ".txt"))
        pages = [PageText(page=None, text=cleaned)]
    elif suffix == ".epub":
        book = epub.read_epub(str(input_path))
        for item in book.get_items_of_type(ITEM_DOCUMENT):
            parser = _HTMLTextExtractor()
            parser.feed(item.get_content().decode("utf-8", errors="replace"))
            cleaned = clean_ocr_text(parser.text(), unwrap_paragraphs=False)
            if cleaned:
                pages.append(PageText(page=None, text=cleaned))
    elif suffix == ".pdf":
        if backend == "gemini":
            if max_cost_usd is not None and run_cost >= max_cost_usd:
                budget_exceeded = True
            else:
                md_text, in_tok, out_tok, call_cost = _ocr_pdf_with_gemini_with_usage(
                    input_path,
                    model=vision_model or "gemini-4-hydrogen",
                )
                _record_usage(in_tok, out_tok, call_cost)
                pages = [PageText(page=None, text=clean_ocr_text(md_text, unwrap_paragraphs=False))]
        else:
            is_vlm_api = backend in {"openrouter", "openai-compatible"}
            resolved_base_url: str | None = None
            api_key = ""
            pricing: ModelPricing | None = None
            if is_vlm_api:
                if backend == "openrouter":
                    # OpenRouter only overrides via CLI `--base-url` / `--api-key-env` or
                    # EOAT_OPENROUTER_BASE_URL, never `config.ingest.base_url`/`api_key_env`
                    # meant for custom `openai-compatible` gateways.
                    resolved_base_url = resolve_openrouter_base_url(base_url_override or None)
                    env_name = api_key_env_override or "OPENROUTER_API_KEY"
                else:
                    raw_base_url = (base_url_override or config.ingest.base_url or "").strip()
                    if not raw_base_url:
                        raise RuntimeError(
                            "Specify `--base-url` (or `ingest.base_url` in `eoat.toml`) "
                            "for `openai-compatible` OCR."
                        )
                    resolved_base_url = validate_base_url(raw_base_url)
                    env_name = api_key_env_override or config.ingest.api_key_env or "OPENAI_API_KEY"
                api_key = os.environ.get(env_name, "")
                if not api_key:
                    raise RuntimeError(
                        f"{env_name} environment variable is required for `{backend}` OCR "
                        "(or set `--api-key-env` / `ingest.api_key_env`)."
                    )
                if not vision_model:
                    raise RuntimeError(
                        f"Specify `--vision-model` (or `ingest.vision_model`) for `{backend}` OCR."
                    )
                if backend == "openrouter":
                    pricing = fetch_openrouter_pricing(
                        vision_model,
                        base_url=resolved_base_url,
                        client=http_client,
                    )
                else:
                    pricing = fetch_models_pricing(
                        vision_model,
                        base_url=resolved_base_url,
                        api_key=api_key,
                        source="openai-compatible-live",
                        client=http_client,
                    )

            checkpoint_path = (store.eoat_dir / "ingest_pages.jsonl") if store is not None else None
            if force and checkpoint_path is not None and checkpoint_path.exists():
                checkpoint_path.unlink()
            cached_pages = (
                _load_page_checkpoint(
                    checkpoint_path,
                    source_name=input_path.name,
                    backend=backend,
                    ocr_lang=ocr_lang,
                )
                if checkpoint_path is not None and not force
                else {}
            )

            doc = pymupdf.open(input_path)
            try:
                total_pages = len(doc)
                running_margins = _detect_running_margin_texts(doc)
                for idx, page in enumerate(doc, start=1):
                    if idx in cached_pages:
                        cleaned = cached_pages[idx]
                        pages_completed = idx
                        if cleaned:
                            pages.append(PageText(page=idx, text=cleaned))
                        if on_page is not None:
                            on_page(idx, total_pages, "cached")
                        continue

                    try:
                        native_text = _extract_native_page_text(page, running_margins)
                        usable_native, is_garbled = _is_native_text_usable(
                            page,
                            native_text,
                            expected_lang=config.source_lang,
                        )
                        if is_garbled:
                            garbled_pages += 1

                        use_native = backend == "pymupdf" or (
                            backend == "auto" and usable_native
                        )
                        if use_native:
                            mode_label = "text"
                            cleaned = clean_ocr_text(native_text, unwrap_paragraphs=True)
                        else:
                            if (
                                is_vlm_api
                                and max_cost_usd is not None
                                and run_cost >= max_cost_usd
                            ):
                                budget_exceeded = True
                                break

                            ocr_pages += 1
                            mode_label = "vlm" if is_vlm_api else "ocr"
                            use_gray_pre = (not is_vlm_api) and preprocess in {"auto", "on"}
                            pix = (
                                page.get_pixmap(
                                    dpi=config.ingest.dpi,
                                    colorspace=pymupdf.csGRAY,
                                    alpha=False,
                                )
                                if use_gray_pre
                                else page.get_pixmap(dpi=config.ingest.dpi)
                            )
                            try:
                                if use_gray_pre:
                                    processed = preprocess_scan_pixmap(pix)
                                    try:
                                        png_bytes = processed.tobytes("png")
                                    finally:
                                        del processed
                                else:
                                    png_bytes = pix.tobytes("png")
                            finally:
                                del pix

                            if is_vlm_api:
                                raw_page, in_tok, out_tok, page_cost = (
                                    _ocr_png_with_openrouter_with_usage(
                                        png_bytes,
                                        model=vision_model,
                                        api_key=api_key,
                                        base_url=resolved_base_url,
                                        backend_name=backend,
                                        pricing=pricing,
                                        client=http_client,
                                    )
                                )
                                _record_usage(in_tok, out_tok, page_cost)
                                cleaned = clean_ocr_text(raw_page, unwrap_paragraphs=False)
                            else:
                                raw_page = _ocr_png_with_tesseract(png_bytes, ocr_lang)
                                cleaned = clean_ocr_text(raw_page, unwrap_paragraphs=True)
                                if cleaned and looks_like_garbled_text(
                                    cleaned,
                                    expected_lang=config.source_lang,
                                    has_images=True,
                                ):
                                    noisy_ocr_pages += 1
                        if config.ingest.skip_source_toc and cleaned:
                            cleaned = _strip_source_toc_blocks(cleaned)
                    except KeyboardInterrupt:
                        interrupted = True
                        break
                    except Exception as exc:
                        error_msg = f"Page {idx}/{total_pages}: {exc}"
                        break

                    pages_completed = idx
                    if checkpoint_path is not None:
                        _append_page_checkpoint(
                            checkpoint_path,
                            source_name=input_path.name,
                            backend=backend,
                            ocr_lang=ocr_lang,
                            page=idx,
                            text=cleaned,
                        )
                    if cleaned:
                        pages.append(PageText(page=idx, text=cleaned))
                    if on_page is not None:
                        on_page(idx, total_pages, mode_label)
            finally:
                doc.close()

            # Clean up page checkpoint once the whole PDF completes cleanly.
            if (
                not interrupted
                and not budget_exceeded
                and error_msg is None
                and checkpoint_path is not None
                and checkpoint_path.exists()
            ):
                checkpoint_path.unlink(missing_ok=True)
    else:
        raise ValueError(f"Unsupported input format '{suffix}'. Expected PDF, EPUB, MD, or TXT.")

    pages = _stitch_broken_pages(pages, config.ingest.chapter_pattern)

    segments = segment_pages(
        pages,
        source_lang=config.source_lang,
        chapter_pattern=config.ingest.chapter_pattern,
    )
    if store is not None and segments:
        store.save_segments(segments)

    return IngestResult(
        segments=segments,
        total_pages=total_pages,
        ocr_pages=ocr_pages,
        garbled_pages=garbled_pages,
        noisy_ocr_pages=noisy_ocr_pages,
        pages_completed=pages_completed,
        cost_usd=run_cost,
        budget_exceeded=budget_exceeded,
        interrupted=interrupted,
        error=error_msg,
    )


def ingest_document(
    input_path: Path,
    config: ProjectConfig,
    *,
    backend_override: str | None = None,
    ocr_lang_override: str | None = None,
    preprocess_override: str | None = None,
    vision_model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_env_override: str | None = None,
    http_client: httpx.Client | None = None,
) -> list[Segment]:
    """Ingest a PDF, EPUB, Markdown, or plain text file into structured `Segment`s."""
    result = ingest_document_resumable(
        input_path,
        config,
        backend_override=backend_override,
        ocr_lang_override=ocr_lang_override,
        preprocess_override=preprocess_override,
        vision_model_override=vision_model_override,
        base_url_override=base_url_override,
        api_key_env_override=api_key_env_override,
        http_client=http_client,
    )
    if result.error:
        raise RuntimeError(result.error)
    return result.segments
