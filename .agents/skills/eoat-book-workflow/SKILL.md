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
2. Have the user store API keys in a local `.env` file (`chmod 600 .env`) rather than exporting secrets into shell history. **Never read, `cat`, or print `.env` contents or API keys in chat.**
3. Run initialization with explicit ISO language codes and book metadata:
   `eoat init -s <src_iso> -t <tgt_iso> --title "<Title>" --author "<Author>" --install-ocr`
   (Use `--no-install-ocr` if using only VLM OCR or digital EPUB/MD/TXT.)

## 2. Ask Backend, Time Tradeoffs & Price Cap Before Spending

Before configuring a cloud key or running any model stage, **explain the options clearly and ask the user** (1) which backend/model they want and (2) what **price cap (`--max-cost` USD)**—or batch/page cap if unpriced—they want enforced:

- **Local (`$0`, offline, private):** `llama-server` (`http://localhost:8080/v1`, omit `--backend` / `--model` on `glossary`/`translate`) + Tesseract (`auto` for clean scans). *Speed:* slower on 8 GB RAM hosts (minutes to hours for full books).
- **OpenRouter `:free` (`$0`):** Discover pinned `:free` endpoints first with `eoat models --free` (or `--vision --free`). *Speed:* variable; subject to rate limits and slower routers (avoid `openrouter/free` if formatting fails).
- **OpenRouter paid (`OPENROUTER_API_KEY`):** Fast, typically seconds to a few minutes and pennies per pamphlet on models like `google/gemini-3.5-flash-lite` or `google/gemini-3.8-flash` (`eoat models --vision --search flash`). Exposes live pricing + `usage.cost` so `--max-cost` halts cleanly.
- **Custom OpenAI-compatible gateway (`--backend openai-compatible --base-url <url> --api-key-env <ENV>`):** Always query `eoat models --base-url <url> --api-key-env <ENV>` first. If `In $/1M` / `Out $/1M` show `-` (e.g., Google `/v1beta/openai` or OpenAI `/v1/models`), **`--max-cost` cannot meter spend** unless `usage.cost` is returned—ask for `--max-batches` / `--chapters` (or small PDF page slices for `ingest`) instead.
- **Direct Gemini (`--backend gemini`, `GEMINI_API_KEY`, `.[gemini]`):** Native full-PDF ingestion; does not read `/models` pricing and cannot pause mid-PDF via `--max-cost`.

When giving terminal commands to the user, format each command on a **single line** (avoid trailing `\` line continuations that break copy-paste).

## 3. Staged Execution, `--dry-run` Gate & Spend Approval

Always run `--dry-run` before any paid API stage (note `--dry-run` may fetch/cache `<base_url>/models` metadata when online while skipping inference calls and project writes). **Never auto-pass `--yes` / `-y` on a paid or unpriced stage.**

After `--dry-run`, show the user the preflight table (`Est. Tokens`, `Est. Cost`, `Pricing Source`, page/chunk/batch counts, `Warnings`) along with a rough time expectation (and recommend timing a `--max-batches 1` or `--chapters 1` pilot run on longer books). **Stop and ask explicit permission before executing live** whenever `Est. Cost > $0` or pricing is `Unknown` / `-` (`unpriced-paid` or `--backend gemini`), stating the estimated cost and active `--max-cost` / batch cap:

1. **Ingest & proof OCR:**
   - Run `eoat ingest <input> --dry-run` (or pass `--backend` / `--vision-model` + `--max-cost` for VLM OCR on historical/garbled scans).
   - After user sign-off (if paid/VLM), run `eoat ingest <input>` and verify sections with `eoat status --chapters` and optionally `eoat build --mode source --format pdf`.
2. **Glossary extraction:**
   - Run `eoat glossary --run <name> --dry-run` (+ `--max-cost` if cloud), get OK if paid/unpriced, then run `eoat glossary --run <name>`.
3. **Translate (resumable per batch):**
   - Run `eoat translate --run <name> --dry-run` (+ `--max-cost` if cloud), get OK if paid/unpriced, then start with a small timed slice (`--chapters 1` or `--max-batches 1`).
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
