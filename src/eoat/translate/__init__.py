"""Translation backends, prompt framing, glossary extraction, and resumable runner."""

from eoat.translate.base import BatchTranslationResult, Translator, chunk_segments
from eoat.translate.runner import (
    GlossaryRunResult,
    create_translator,
    run_glossary_extraction,
    run_translation,
)

__all__ = [
    "BatchTranslationResult",
    "GlossaryRunResult",
    "Translator",
    "chunk_segments",
    "create_translator",
    "run_glossary_extraction",
    "run_translation",
]
