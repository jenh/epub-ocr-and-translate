---
name: eoat-book-workflow
description: >-
  Guides a user through safely OCR-ing, translating, publishing (EPUB3/Typst PDF),
  and exporting books with EOAT v2. Activate when a user wants help setting up a book
  project, choosing local vs. cloud backends/models, running preflight cost checks,
  or troubleshooting slow runs or OCR issues.
---

# EOAT v2 Book Workflow Runbook

Help the user run `eoat` safely, cheaply, and reproducibly without polluting the git repo or accidentally overspending on unmetered cloud endpoints.

## 1. Safe Project Setup

1. Keep every book project in a **separate directory outside the git repo** (for example `mkdir -p ~/books/<book-slug> && cd ~/books/<book-slug>`).
2. Store API keys in a local `.env` file (`chmod 600 .env`) rather than exporting secrets into shell history.
3. Run initialization with explicit ISO language codes and book metadata:
   `eoat init -s <src_iso> -t <tgt_iso> --title "<Title>" --author "<Author>" --install-ocr`
   (Use `--no-install-ocr` if using only VLM OCR or digital EPUB/MD/TXT.)

## 2. Choose Backend & Verify Pricing Before Spending

- **Local (`$0`, offline):** Use `llama-server` (`http://localhost:8080/v1`) and omit `--backend` / `--model` on `eoat glossary` and `eoat translate`. Use Tesseract (`auto`) for clean modern scans.
- **OpenRouter (`--backend openrouter`, `OPENROUTER_API_KEY`):** Discover models first:
  `eoat models --free` or `eoat models --vision --search flash`
- **Custom OpenAI-compatible gateway (`--backend openai-compatible --base-url <url> --api-key-env <ENV>`):** Always query `/models` first:
  `eoat models --base-url <url> --api-key-env <ENV>`
  - If `In $/1M` / `Out $/1M` show `-` (unpriced — e.g. Google `/v1beta/openai` or OpenAI `/v1/models`), **`--max-cost` cannot meter spend** unless the endpoint returns `usage.cost`. Bound runs with `--max-batches` / `--chapters` for `translate` and small PDF page slices for `ingest`.
- **Direct Gemini (`--backend gemini`, `GEMINI_API_KEY`, requires `.[gemini]` extra):** Uses native full-PDF ingestion; does not read `/models` pricing, so test on small PDFs / `--max-batches` first.

When giving terminal commands to the user, format each command on a **single line** (avoid trailing `\` line continuations that break copy-paste).

## 3. Staged Execution & Verification

Always preview with `--dry-run` before running paid API calls (note that `--dry-run` still fetches/caches `<base_url>/models` catalog metadata when online, while skipping inference calls and project writes):

1. **Ingest & proof OCR:**
   - Run `eoat ingest <input> --dry-run` (or pass `--backend` / `--vision-model` for VLM OCR on historical/garbled scans).
   - Run `eoat ingest <input>` and verify sections with `eoat status --chapters` and optionally `eoat build --mode source --format pdf`.
2. **Glossary extraction:**
   - Run `eoat glossary --run <name> --dry-run`, then `eoat glossary --run <name>`.
3. **Translate (resumable per batch):**
   - Run `eoat translate --run <name> --dry-run`, then start with a small slice (`--chapters 1` or `--max-batches 1`).
4. **Build & export:**
   - Build outputs: `eoat build --run <name> --mode target|source|bilingual --format both`.
   - Export datasets: `eoat export <file> --format jsonl|golden-jsonl|chat-jsonl|tmx|xml --run <name>`.

## 4. Troubleshooting Checklist

- **Legacy garbled text layer:** `eoat ingest` detects wrong-script text automatically; switch `--backend` to VLM OCR (`openrouter`, `openai-compatible`, or `gemini`) to bypass bad text layers, adding `--force` if pages were already ingested (it discards saved page checkpoints and restarts from page 1).
- **`eoat translate` appears frozen at `0%` (especially `openrouter/free`):**
  - `--timeout` (default `300s`) applies **per HTTP request**, not per batch; if XML `<seg>` tags are dropped, EOAT warns and retries missing segments individually.
  - Re-run with `--timeout 30 --max-batches 1 --verbose` and inspect `.eoat/eoat.log` for HTTP statuses and per-request timing.
  - For a slow `eoat glossary`, use `--timeout 30 --max-chunks 1` and a smaller `--chunk-chars` (glossary has no `--verbose` / `--max-batches`).
- **Interrupted or partial runs:** Pressing `Ctrl+C` (or hitting `--max-cost`) preserves completed work; re-run without `--force` to resume cleanly. Checkpoints live in `.eoat/ingest_pages.jsonl` (ingest), `.eoat/glossary.json` and `.eoat/segments.jsonl` (no `--run`), or `.eoat/runs/<name>/glossary.json` and `.eoat/runs/<name>/segments.jsonl` (with `--run <name>`).
