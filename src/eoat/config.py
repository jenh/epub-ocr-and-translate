"""Configuration models and TOML loader for EOAT v2."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

DEFAULT_CONFIG_FILENAME = "eoat.toml"

_LANGUAGE_NAMES: dict[str, str] = {
    "ar": "Arabic",
    "az": "Azerbaijani",
    "be": "Belarusian",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "ca": "Catalan",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fr": "French",
    "ga": "Irish",
    "gl": "Galician",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "hy": "Armenian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "ja": "Japanese",
    "ka": "Georgian",
    "kk": "Kazakh",
    "ko": "Korean",
    "la": "Latin",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mk": "Macedonian",
    "mt": "Maltese",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sq": "Albanian",
    "sr": "Serbian",
    "sv": "Swedish",
    "ta": "Tamil",
    "th": "Thai",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "yi": "Yiddish",
    "zh": "Chinese",
}


def language_display_name(code: str) -> str:
    """Return full English language name for an ISO-639 code (falls back to original text)."""
    cleaned = code.strip()
    if not cleaned:
        return code
    short = cleaned.lower().split("-")[0].split("_")[0]
    return _LANGUAGE_NAMES.get(short, cleaned)


def format_lang_prompt(code: str) -> str:
    """Format a language code unambiguously for LLM prompts (e.g. `Maltese (mt)`)."""
    cleaned = code.strip()
    name = language_display_name(cleaned)
    if name.lower() == cleaned.lower():
        return cleaned
    return f"{name} ({cleaned})"


class BookMetadata(BaseModel):
    """Metadata embedded into generated EPUB and Typst PDF editions."""

    title: str = "Untitled Book"
    subtitle: str = ""
    author: str = "Unknown Author"
    year: str = "2026"
    pubdate: str = ""
    isbn10: str = ""
    isbn13: str = ""
    toc_title: str = "Table of Contents"
    paper_size: str = "6x9in"


class IngestConfig(BaseModel):
    """Configuration for PDF/text ingestion and OCR."""

    backend: Literal["auto", "pymupdf", "tesseract", "openrouter", "openai-compatible", "gemini"] = (
        "auto"
    )
    ocr_lang: str = "auto"
    dpi: int = 300
    preprocess: Literal["auto", "on", "off"] = "auto"
    skip_source_toc: bool = True
    vision_model: str = ""
    base_url: str = ""
    api_key_env: str = ""
    max_cost_usd: float | None = Field(default=None, ge=0.0)
    chapter_pattern: str = (
        r"(?i)^(?:#{1,3}\s+.+|(?:chapter|глава|часть|книга|раздел|part|book)\s+(?:[0-9ivxlcdm]+|перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят|one|two|three|four|five|six|seven|eight|nine|ten).*)"
    )


class TranslateConfig(BaseModel):
    """Configuration for translation backends, framing, and cost guardrails."""

    backend: Literal[
        "llama-server",
        "openrouter",
        "openai-compatible",
        "gemini",
        "ctranslate2",
        "cloud-translate",
        "aws-translate",
        "deepl",
    ] = "llama-server"
    model: str = ""
    base_url: str = "http://localhost:8080/v1"
    api_key_env: str = ""
    framing: Literal["xml", "json"] = "xml"
    context_budget_chars: int = Field(default=3000, ge=500, le=100000)
    max_segments_per_batch: int = Field(default=8, ge=1, le=100)
    reasoning_budget: int = Field(default=0, ge=0)
    temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    system_prompt: str = (
        "You are an accurate, literary book translator. Preserve tone, formatting, "
        "paragraph boundaries, and character names consistently."
    )
    max_cost_usd: float | None = Field(default=None, ge=0.0)
    confirm_above_usd: float = Field(default=1.0, ge=0.0)
    timeout_seconds: float = Field(default=300.0, ge=5.0)


class BuildConfig(BaseModel):
    """Configuration for EPUB and Typst PDF generation."""

    pdf_engine: Literal["typst", "pandoc-xelatex", "none"] = "typst"
    epub_engine: Literal["ebooklib", "pandoc"] = "ebooklib"
    bilingual_layout: Literal["interlinear", "side-by-side"] = "interlinear"


class ProjectConfig(BaseModel):
    """Top-level EOAT project configuration."""

    source_lang: str = "ru"
    target_lang: str = "en"
    metadata: BookMetadata = Field(default_factory=BookMetadata)
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    translate: TranslateConfig = Field(default_factory=TranslateConfig)
    build: BuildConfig = Field(default_factory=BuildConfig)


def load_dotenv(project_dir: Path | None = None, env_path: Path | None = None) -> list[str]:
    """Load `KEY=VALUE` pairs from `.env` if present without overriding exported env vars."""
    target = env_path or ((project_dir or Path.cwd()) / ".env")
    if not target.is_file():
        return []

    loaded: list[str] = []
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key or not (key.replace("_", "").isalnum()):
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key not in os.environ:
            os.environ[key] = val
            loaded.append(key)
    return loaded


def load_config(project_dir: Path | None = None, config_path: Path | None = None) -> ProjectConfig:
    """Load `eoat.toml` if present, falling back to safe local-first defaults."""
    target = config_path or ((project_dir or Path.cwd()) / DEFAULT_CONFIG_FILENAME)
    if not target.exists():
        return ProjectConfig()
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    return ProjectConfig.model_validate(data)


def render_default_toml(config: ProjectConfig | None = None) -> str:
    """Render a clean, commented `eoat.toml` starter configuration."""
    cfg = config or ProjectConfig()
    return f"""# EOAT v2 Project Configuration
source_lang = "{cfg.source_lang}"
target_lang = "{cfg.target_lang}"

[metadata]
title = "{cfg.metadata.title}"
subtitle = "{cfg.metadata.subtitle}"
author = "{cfg.metadata.author}"
year = "{cfg.metadata.year}"
pubdate = "{cfg.metadata.pubdate}"
isbn10 = "{cfg.metadata.isbn10}"
isbn13 = "{cfg.metadata.isbn13}"
toc_title = "{cfg.metadata.toc_title}"
paper_size = "{cfg.metadata.paper_size}"

[ingest]
backend = "{cfg.ingest.backend}"          # auto | pymupdf | tesseract | openrouter | openai-compatible | gemini
ocr_lang = "{cfg.ingest.ocr_lang}"        # auto (from source_lang) or Tesseract code e.g. eng, rus
dpi = {cfg.ingest.dpi}
preprocess = "{cfg.ingest.preprocess}"    # auto | on | off (grayscale + contrast boost for scans)
skip_source_toc = {str(cfg.ingest.skip_source_toc).lower()}
chapter_pattern = '''{cfg.ingest.chapter_pattern}'''

[translate]
backend = "{cfg.translate.backend}"       # llama-server | openrouter | openai-compatible | gemini | ctranslate2
model = "{cfg.translate.model}"           # Leave blank for active llama-server model
base_url = "{cfg.translate.base_url}"
framing = "{cfg.translate.framing}"       # xml (recommended for small local models) | json
context_budget_chars = {cfg.translate.context_budget_chars}
max_segments_per_batch = {cfg.translate.max_segments_per_batch}
reasoning_budget = {cfg.translate.reasoning_budget}
temperature = {cfg.translate.temperature}
confirm_above_usd = {cfg.translate.confirm_above_usd}
# max_cost_usd = 5.00

[build]
pdf_engine = "{cfg.build.pdf_engine}"     # typst | pandoc-xelatex | none
epub_engine = "{cfg.build.epub_engine}"   # ebooklib | pandoc
bilingual_layout = "{cfg.build.bilingual_layout}"  # interlinear | side-by-side
"""
