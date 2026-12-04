"""Document ingestion, OCR, cleanup, and structural segmentation."""

from eoat.ingest.cleanup import clean_ocr_text
from eoat.ingest.ocr import (
    IngestResult,
    PdfInspection,
    ingest_document,
    ingest_document_resumable,
    inspect_pdf_pages,
    looks_like_garbled_text,
    preprocess_scan_pixmap,
    resolve_ocr_lang,
)
from eoat.ingest.segmenter import segment_pages
from eoat.ingest.tessdata import (
    download_traineddata,
    find_missing_langs,
    inspect_tesseract,
    install_tesseract_binary,
)

__all__ = [
    "IngestResult",
    "PdfInspection",
    "clean_ocr_text",
    "download_traineddata",
    "find_missing_langs",
    "ingest_document",
    "ingest_document_resumable",
    "inspect_pdf_pages",
    "inspect_tesseract",
    "install_tesseract_binary",
    "looks_like_garbled_text",
    "preprocess_scan_pixmap",
    "resolve_ocr_lang",
    "segment_pages",
]
