# AGENTS.md — Contributor & Agent Guide for EOAT v2

## Branching & Repository Rules
- **`main` is active v2; `master` / `v1-legacy` (tag `v1.0.0`) remain frozen on v1** for existing users. Do all v2 development on `main` or feature branches (never commit v2 changes directly to `master`).
- Original v1 scripts and OpenNMT-py helpers are preserved under [`legacy/`](legacy/README.md). Do not break `legacy/` references without reason.
- Scratch/test book directories (such as `tests-delete/`) must remain gitignored and outside tracked source; bundled sample inputs/outputs live under [`docs/examples/`](docs/examples/byron-corinthians/) with explicit `.gitignore` exceptions, and assets/contributors belong in [`credits.md`](credits.md).

## Architecture Overview
EOAT v2 is a staged, resumable Python 3.11+ package (`src/eoat/`) designed for two complementary modes:
- **Local-first / 8 GB RAM:** PyMuPDF + Tesseract 5 (auto-installed language packs via `~/.local/share/eoat/tessdata/`) + local `llama-server --models-max 1 --reasoning-budget 0`, or offline `ctranslate2`.
- **Fast, low-cost / free OpenRouter & Gemini:** Works out of the box with `OPENROUTER_API_KEY` across cheap (`google/gemini-3.5-flash-lite`, `google/gemini-3.8-flash`) and `:free` models (`nvidia/nemotron-3.5-super-vl:free` for VLM OCR, `google/gemma-4-31b-it:free` for text), plus optional direct Gemini (`pip install -e ".[gemini]"`).

### Core Modules
- [`src/eoat/config.py`](src/eoat/config.py): Pydantic models + `tomllib` loader for `eoat.toml`, zero-dependency `load_dotenv` (reads local `.env` without overriding exported env vars), plus `language_display_name` and `format_lang_prompt` (mapping ISO codes like `hy` → `Armenian (hy)`, `mt` → `Maltese (mt)`). Defaults: `ocr_lang = "auto"`, `preprocess = "auto"`, `skip_source_toc = true`, `context_budget_chars = 3000`, `max_segments_per_batch = 8`, `timeout_seconds = 300.0`, optional `max_cost_usd` across both `IngestConfig` and `TranslateConfig`.
- [`src/eoat/store.py`](src/eoat/store.py): Atomic JSONL store (`ProjectStore`) for `.eoat/segments.jsonl`, `.eoat/glossary.json`, `.eoat/run_state.json`, plus semantic XML & TMX 1.4b serializers. Passing `run_name` (`--run` on `glossary`, `translate`, `build`, `export`, `status`) isolates `segments.jsonl`, `glossary.json`, and `run_state.json` under `.eoat/runs/<name>/` while falling back to shared `.eoat/glossary.json` and seeding blank-target segments from `.eoat/segments.jsonl`.
- [`src/eoat/ingest/`](src/eoat/ingest/ocr.py):
  - `ocr.py`: PyMuPDF block extraction, repeated running header/footer stripping, Roman/Arabic margin page-number removal, source-TOC filtering, mid-sentence page stitching, script-aware & symbol-soup garbled-OCR detection (`looks_like_garbled_text` with `expected_lang` + `has_images`), fast C-LUT scan contrast preprocessing (`preprocess_scan_pixmap`), Tesseract 5 + `noisy_ocr_pages` post-OCR VLM tip, metered OpenRouter VLM OCR (`--max-cost` + `.eoat/ingest_pages.jsonl` per-page checkpoints + `429`/`5xx` retries), Gemini native PDF, and ISO→Tesseract mapping including `mt` → `mlt`.
  - `tessdata.py`: Cross-platform macOS / Debian / RHEL / WSL2 Tesseract binary & traineddata checks, user-local `~/.local/share/eoat/tessdata/` downloads, and live OCR smoke verification.
  - `cleanup.py`: Pure-Python de-hyphenation, symmetric Markdown emphasis unwrapping around standalone page numbers (`_- 58 -_`), and list-aware paragraph unwrapping.
  - `segmenter.py`: Line-anchored chapter segmentation splitting consecutive ATX `#`/`##`/`###` headings cleanly without leaking Markdown prefixes into headings/TOCs.
- [`src/eoat/translate/`](src/eoat/translate/runner.py):
  - `base.py`: Batch chunking (`chunk_segments`), XML/JSON prompt framing (`build_llm_messages` with spelled-out language names), tolerant parsing (`parse_llm_response`), `sanitize_translated_text`, and `PartialBatchError`.
  - `glossary_miner.py`: Zero-LLM dispersion proper-noun miner (`candidates`), *Dramatis Personae* prioritization, TOC/copyright filtering, and `stratified` fallback.
  - `openai_compat.py`: Shared adapter for `llama-server` and OpenRouter (`HTTP-Referer`, `X-Title`, `complete_raw_with_usage`, automatic HTTP 400 fallback for mandatory-reasoning OpenRouter endpoints via `minimal` → omitted, fail-fast on `TimeoutException`/`ConnectError`, retry warnings on `RemoteProtocolError`/`429`/`5xx`).
  - `gemini.py`: Direct `google-genai` Interactions API translator (`complete_raw_with_usage`).
  - `runner.py`: Resumable batch loop checkpointing after every batch (and on `PartialBatchError`), `--chapters`, `--max-batches`, `--max-cost` circuit breakers across both `translate` and `glossary`, incremental chunked glossary extraction, and `preflight_translation`.
- [`src/eoat/cost.py`](src/eoat/cost.py): Token heuristic (`estimate_tokens`), `EOAT_CACHE_DIR`-configurable 24h-cached live OpenRouter `/api/v1/models` catalog/pricing & `input_modalities` lookup (`fetch_openrouter_pricing`, `list_openrouter_models`), `extract_openrouter_usage`, reasoning/vision warnings, and `--max-cost`-aware `build_preflight_report`.
- [`src/eoat/build/`](src/eoat/build/typst_pdf.py): Typst PDF ([`templates/book.typ`](templates/book.typ), [`templates/bilingual.typ`](templates/bilingual.typ) consuming `book_data.json` with empty-TOC guard, `Libertinus Serif`-native `• • •` dividers, GitHub colophon verso, and spelled-out bilingual language names) and EPUB3 (`ebooklib` + `templates/epub.css`) builders supporting `target`, `source`, and `bilingual` (`interlinear` / `side-by-side`). Both builders call `sanitize_translated_text` defensively.
- [`src/eoat/export/datasets.py`](src/eoat/export/datasets.py): Exporters for `jsonl`, `chat-jsonl`, `golden-jsonl`, `json`, `csv`, `xml`, and `tmx`.
- [`src/eoat/cli.py`](src/eoat/cli.py): Typer + Rich CLI entrypoint (`eoat`) with automatic `.env` loading, clean non-traceback backend/key error handling, and `eoat models` discovery command.
- [`Dockerfile`](Dockerfile) & [`.dockerignore`](.dockerignore): Slim Debian Python 3.12 image with Tesseract and bundled wheel templates (supports `--build-arg EXTRAS="[gemini]"`).

## Critical Invariants
1. **Never lose completed work:** Any long-running loop (`ingest`, `glossary`, `translate`) must checkpoint incrementally and catch `KeyboardInterrupt` / `PartialBatchError` / `--max-cost` without discarding completed items.
2. **XML framing attributes:** `build_llm_messages` emits `<seg id="..." kind="...">`. Parsers must tolerate arbitrary attributes on `<seg ...>` and never store raw `<segments>` / `<seg>` wrapper tags as `target`.
3. **Zero live spend or host cache pollution in tests:** All unit tests mock HTTP via `httpx.MockTransport` and use `tests/conftest.py`'s autouse `EOAT_CACHE_DIR` fixture (`tmp_path`) so tests never make live API calls or overwrite `~/.cache/eoat/openrouter_models.json`.
4. **Spelled-out language names for LLMs:** Always pass unambiguous language labels (`format_lang_prompt`) rather than bare ISO codes (prevents models misinterpreting codes like `mt` as Spanish).

## Development & Verification
```bash
# Lint & run full test suite (always update README/docs when CLI behavior changes)
.venv/bin/ruff check src tests llm-helpers
.venv/bin/pytest -v
```
