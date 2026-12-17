# epub-ocr-and-translate (`eoat` v2)

> **Branch note:** `main` is EOAT v2. The original 2018–2019 OpenNMT-py + bash v1 release remains preserved on `master` / `v1-legacy` (tag `v1.0.0`) and archived under [`legacy/`](legacy/README.md).

**Local-first, zero-cost-friendly toolkit to ingest scanned or digital PDFs/EPUBs, translate them with local LLMs (`llama-server` / Ollama), OpenRouter, any OpenAI-compatible gateway, offline NMT (`ctranslate2`), or Gemini, publish clean EPUB3 and Typst PDFs (including bilingual editions), and export structured JSONL / XML / golden-prompt datasets.**

---

## Install

Requires Python 3.11+ (and `tesseract` only if OCR-ing scanned PDFs—`eoat init --install-ocr` checks, installs/downloads lightweight language packs, and verifies Tesseract automatically).

### Supported Platforms

- **macOS:** Supported natively (`brew install tesseract`).

- **Linux (Debian / Ubuntu & RHEL / CentOS / Fedora):** Supported natively (`sudo apt-get install -y tesseract-ocr` on Debian/Ubuntu; `sudo dnf install -y tesseract` or `yum` + EPEL on RHEL/CentOS). Missing language packs are downloaded user-locally to `~/.local/share/eoat/tessdata/` with no `sudo` needed.

- **Windows:** Use the **Ubuntu shell via WSL2** (`wsl --install -d Ubuntu`) and follow the Debian/Ubuntu instructions.

Clone the repo (`main` is v2; for the archived 2018 v1 scripts check out `v1-legacy` or tag `v1.0.0`):

```bash
git clone https://github.com/jenh/epub-ocr-and-translate
cd epub-ocr-and-translate
```

### Option A: Global CLI with `pipx` or `uv` (Recommended)

Installing via `pipx` or `uv` puts `eoat` on your `PATH` so you (or an LLM coding harness) can run it from **any separate book working directory** without activating a virtualenv first:

```bash
# Using pipx (run `pipx ensurepath` once if ~/.local/bin isn't in PATH):
pipx install -e .

# Or using uv:
uv tool install -e .

# Optional extras (e.g., direct Gemini SDK, offline CTranslate2, or Cloud MT):
# pipx install -e ".[gemini]"
# pipx install -e ".[nmt]"
# pipx install -e ".[cloud]"
```

### Option B: Local `.venv` inside the repo

If you prefer a repo-local virtualenv instead of `pipx`/`uv`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

When using Option B, either keep that virtualenv activated before `cd`ing into your book folder, or invoke `/path/to/epub-ocr-and-translate/.venv/bin/eoat` directly from your book folder.

---

## Quickstart with an LLM Harness (`eoat-book-workflow` Skill)

Want an AI coding agent (**Claude Code**, **Codex**, **Gemini CLI / Antigravity**, **OpenCode**, **Pi**, etc.) to drive the workflow for you? The repo includes [`AGENTS.md`](AGENTS.md) and a built-in **`eoat-book-workflow`** skill ([`.agents/skills/eoat-book-workflow/SKILL.md`](.agents/skills/eoat-book-workflow/SKILL.md), symlinked at `.claude/skills/eoat-book-workflow/`).

1. **Install `eoat` globally first** (**Option A** above via `pipx` or `uv` is recommended so the agent can call `eoat` from any clean folder without hunting for `.venv`).

2. **Start your harness inside the cloned repo** (so it auto-loads the skill and `AGENTS.md`), or symlink the skill globally if you prefer launching inside `~/books/`:
   ```bash
   # Optional: make the skill available from any directory
   mkdir -p ~/.agents/skills ~/.claude/skills
   ln -sfn "$PWD/.agents/skills/eoat-book-workflow" ~/.agents/skills/eoat-book-workflow
   ln -sfn "$PWD/.agents/skills/eoat-book-workflow" ~/.claude/skills/eoat-book-workflow
   ```

3. **Ask naturally for the book, scope, and outputs you want** (chapters vs. full book, source/target/bilingual EPUB & PDF, or XML/TMX/JSONL exports):
   > *"I copied 'The Story of Malta' into `~/books/malta-story`. Can you help me translate the first 3 chapters into Maltese, publish EPUBs and PDFs in English, Maltese, and bilingual editions, plus an XML dataset?"*

`eoat-book-workflow` instructs the harness to keep book files and `.env` outside the repo, explain local vs. cloud tradeoffs, ask for a `--max-cost` (or batch) cap, and pause after `--dry-run` before making paid calls.

> **Heads-up on harness models:** Guardrails in a skill are only as reliable as the model driving your coding harness. Some models can ignore instructions. Use a strong instruction-following model for the harness, populate `.env` yourself--never share keys in chat, and set a hard budget cap on your API key/provider account as a backstop.

---

## Tutorials

- **[Classical Armenian → English & Byron's English → Maltese](docs/byron-armenian-corinthians-tutorial.md):** Step-by-step walkthrough splitting a facing-page 1819 Venice scan (*Epistle of the Corinthians*), running VLM OCR on Classical Armenian (`hy → en`), translating Byron's English into Maltese (`en → mt`), and comparing runs with `--run`.

---

## Choosing Local vs. Cloud (`OpenRouter` / `OpenAI-Compatible` / `Gemini`)

- **OpenRouter (Fastest, Pennies per Book):** Calling hosted models via `OPENROUTER_API_KEY` is usually **much faster** — an entire 13-page archival pamphlet runs end-to-end (VLM OCR + glossary + translation) for around **$0.02–$0.03** on cheap models like `google/gemini-3.5-flash-lite` (less than a tenth of a cent per batch/page!), or **$0.00** on `:free` models (subject to rate limits).

- **Any OpenAI-Compatible Cloud Gateway (`--backend openai-compatible`):** Point `ingest`, `glossary`, `translate`, and `models` at any OpenAI-compatible `--base-url` with `--api-key-env` (and check `eoat models --base-url ...` first to confirm whether live pricing is exposed).

- **100% Local (`llama-server` + Tesseract + Typst):** Runs completely offline with zero API spend and total privacy — ideal if you have the hardware, time, and want everything local.

---

## Quickstart 1: Zero-Cost Local (`llama-server` + Typst + EPUB)

Start your local OpenAI-compatible model server (e.g., `llama.cpp`'s `llama-server`, Ollama, or LM Studio). On an 8 GB RAM machine, `-c 4096` or `-c 8192` avoids KV-cache swap while comfortably fitting EOAT's 3,000-char batches:

```bash
llama-server --models-dir ~/models --models-max 1 \
  -c 8192 --jinja --reasoning-budget 0 --port 8080
```

> **Tip:** When running a local LLM on `http://localhost:8080/v1`, **omit `--backend` and `--model`** on `eoat glossary` and `eoat translate` — EOAT defaults to `llama-server` and auto-discovers your active model via `/v1/models` (or pass `--base-url http://localhost:11434/v1 --model <name>` for Ollama).

Create a **separate working directory** for your book (so `eoat.toml`, `.eoat/`, and `dist/` don't live inside the git repo), copy your input PDF/EPUB/text file there, and run:

```bash
mkdir ~/my-book && cd ~/my-book
cp /path/to/input.pdf .

# 1. Initialize eoat.toml in this book directory (also checks/installs Tesseract + language pack if needed)
eoat init --source-lang ru --target-lang en --title "My Book" --author "Author Name" --install-ocr

# 2. Ingest PDF / EPUB / MD / TXT (auto-detects native text, garbled OCR layers, scanned pages, and OCR language)
eoat ingest input.pdf

# 3. Inspect detected sections/chapters (optional)
eoat status --chapters

# 4. Optional: extract recurring character/term glossary (skips TOC; Ctrl+C saves partial progress)
eoat glossary

# 5. Preview chunk count and $0.00 dry-run report, then translate (Ctrl+C anytime to pause & resume!)
eoat translate --dry-run
eoat translate --chapters 1     # Or omit --chapters to translate everything

# 6. Build target EPUB3 + Typst PDF, a bilingual study edition, or a re-typeset source edition
eoat build --mode target --format both
eoat build --mode bilingual --layout side-by-side --format both
eoat build --mode source --format both   # Clean EPUB/PDF of the recovered source text (great for proofing OCR!)
```

Deliverables are written to `dist/` (`book_en.epub`, `book_en.pdf`, `book_bilingual.epub`, `book_bilingual.pdf`, `book_source.epub`, `book_source.pdf`).

---

## Quickstart 2: OpenRouter (Free Models, Gemini, Claude, etc.) with Spend Guardrails

One `OPENROUTER_API_KEY` unlocks `:free` models as well as Gemini, Claude, Qwen, and DeepSeek, with live pricing lookup before you spend a cent. Putting the key in a local `.env` file (gitignored automatically) keeps secrets out of your shell history:

```bash
# Recommended: put OPENROUTER_API_KEY=... in .env using an editor (avoids saving secrets in shell history)
nano .env   # or: python3 -c "import getpass; open('.env','a').write('OPENROUTER_API_KEY='+getpass.getpass()+'\n')"
chmod 600 .env

# Discover current `:free`, vision-capable, or low-cost OpenRouter models & live prices
eoat models --free
eoat models --free --vision
eoat models --vision --search flash

# Check live token & cost estimate first
eoat translate --backend openrouter --model "google/gemini-3.8-flash" --dry-run

# Run with a hard $2.00 circuit breaker (checkpoints every batch to .eoat/segments.jsonl)
eoat translate --backend openrouter --model "google/gemini-3.8-flash" --max-cost 2.00

# Or use a free-tier model:
eoat translate --backend openrouter --model "google/gemma-4-31b-it:free"
```

Models whose endpoints require reasoning (such as `google/gemini-3.5-flash-lite`) automatically fall back cleanly from `--reasoning-budget 0` with a one-time warning instead of failing with HTTP 400.

#### Using Any OpenAI-Compatible Cloud Endpoint (`--backend openai-compatible`)

You can also target any OpenAI-compatible cloud provider or gateway for `ingest`, `glossary`, `translate`, and `models` (and override OpenRouter's default URL via `EOAT_OPENROUTER_BASE_URL`):

```bash
# Discover models & live pricing (if exposed by `<base_url>/models`)
eoat models --base-url https://api.example.com/v1 --search flash

# Translate or run VLM OCR with a custom base URL and API key env var (defaults to OPENAI_API_KEY)
eoat translate --backend openai-compatible --base-url https://api.example.com/v1 \
  --api-key-env MY_PROVIDER_API_KEY --model "vendor/model-name" --max-batches 2
eoat ingest scanned_book.pdf --backend openai-compatible --base-url https://api.example.com/v1 \
  --api-key-env MY_PROVIDER_API_KEY --vision-model "vendor/vision-model" --max-cost 0.50
```

> **Note on unpriced endpoints & `--max-cost`:** `--max-cost` only meters spend when the endpoint publishes `/models` pricing or returns `usage.cost` on responses. If `eoat models --base-url ...` shows `-` for token prices, bound test runs with `--max-batches` (for `translate`) or small PDFs (for `ingest`). On `eoat translate`, `--timeout` applies **per HTTP request** (not per batch); if a `:free` router drops XML `<seg>` tags, EOAT warns and retries the missing segments individually. Pass `--verbose` to print live request traces (always logged to `.eoat/eoat.log`).

For direct Gemini PDF understanding (native multimodal PDF transcription) or Gemini translation, install the optional `[gemini]` extra first (`pip install -e ".[gemini]"`). The direct Gemini backend doesn't report per-call cost, so `--max-cost` can't meter it: bound runs with `--chapters` / `--max-batches` (translate) or a small PDF (ingest), and check spend in your Google AI Studio / Cloud billing console.

```bash
# Add GEMINI_API_KEY=... inside .env using your editor (keeps secrets out of shell history)
nano .env
eoat ingest scanned_book.pdf --backend gemini
eoat translate --backend gemini --model gemini-4-hydrogen --chapters 1 --max-batches 2
```

### When Tesseract Isn't Giving Good Results (VLM / LLM OCR)

Tesseract is free and fast on modern prints, but struggles on **19th-century/archival typefaces, italic scripts, ornate page borders, low-DPI scans, dense diacritics, or mixed-script pages**. `eoat ingest` automatically flags wrong-script legacy OCR layers on scanned PDFs and prints a tip if Tesseract output still looks noisy; when that happens, switch to a multimodal Vision LLM with a `--max-cost` cap:

```bash
# Option A: Page-by-page VLM OCR via OpenRouter or any OpenAI-compatible vision endpoint (resumes per page!)
eoat ingest scanned_book.pdf --backend openrouter --vision-model "google/gemini-3.5-flash-lite" --max-cost 0.50 --force
# Or custom OpenAI-compatible gateway (verify `/models` pricing first if relying on `--max-cost`):
# eoat ingest scanned_book.pdf --backend openai-compatible --base-url https://api.example.com/v1 --api-key-env MY_KEY --vision-model "vendor/vlm"
# Browse other vision models & live prices (`:free` tiers vary in accuracy/rate limits): `eoat models --vision`

# Option B: Full-PDF transcription in one call via direct Gemini SDK (`pip install -e ".[gemini]"`)
eoat ingest scanned_book.pdf --backend gemini --force
```

OpenRouter and OpenAI-compatible VLM OCR checkpoint each completed page in `.eoat/ingest_pages.jsonl`, so if `--max-cost` stops partway through or you hit `Ctrl+C`, re-running `eoat ingest` (without `--force`) resumes from the next page without re-paying for completed pages. `--backend gemini` uploads the whole PDF in one call and doesn't report cost, so `--max-cost` can't meter it: test on a small PDF first.

---

## Quickstart 3: A/B Model Testing & Eval Datasets (`--run`, JSONL, XML/TMX)

Ingest and build your glossary **once**, then compare multiple models side-by-side inside the same directory using `--run <name>` (isolating `.eoat/runs/<name>/` and `dist/<name>/` while sharing `eoat.toml`, `.eoat/glossary.json`, and ingested source segments; pass `--run <name>` to `eoat glossary` as well if you want per-run glossaries):

```bash
# Run two models in parallel against the same ingested book & glossary
eoat translate --run local-qwen --chapters 1
eoat translate --run gemini-flash --backend openrouter --model "google/gemini-3.8-flash" --chapters 1 --max-cost 0.50

# Compare completion, tokens, and spend side-by-side
eoat status

# Build separate deliverables (written to dist/<run>/)
eoat build --run gemini-flash --mode bilingual --layout side-by-side --format both

# Export aligned source/target pairs for evals, golden prompts, fine-tuning, or CAT tools
eoat export dist/eval_flash.jsonl --run gemini-flash --format golden-jsonl --min-chars 20
eoat export dist/tuning_chat.jsonl --format chat-jsonl
eoat export dist/memory.tmx --format tmx
eoat export dist/book.xml --format xml --include-untranslated
```

### Where Your `lang:lang` Pairs Live (`.eoat/segments.jsonl`)

If you primarily want the aligned source/target strings for **evals, benchmarks, or fine-tuning**, every ingested and translated segment is stored directly as one JSON object per line in **`.eoat/segments.jsonl`** (and **`.eoat/runs/<name>/segments.jsonl`** for `--run <name>` runs):

```json
{"id":"ch002-p0001","chapter_index":2,"chapter_title":"...","seq":1,"kind":"paragraph","page":1,"source":"...","source_lang":"hy","target":"...","target_lang":"en","backend":"openrouter","model":"google/gemini-3.5-flash-lite","input_tokens":90,"output_tokens":45,"cost_usd":0.00014}
```

You can inspect or filter those `source` / `target` (`source_lang` → `target_lang`) pairs straight from `.eoat/segments.jsonl` with Python/`jq`, or use `eoat export` above to convert them into `golden-jsonl`, `chat-jsonl`, `tmx`, `xml`, or `csv`.

---

## Commands Overview

| Command | Purpose |
|---|---|
| `eoat init` | Create starter `eoat.toml` project config (with optional `--install-ocr` check/download/smoke-test) |
| `eoat ingest <file>` | Extract/OCR PDF, EPUB, MD, or TXT with script/garble detection, contrast cleanup, VLM OCR (`--backend openrouter\|openai-compatible\|gemini`), `--max-cost`, and page checkpoints |
| `eoat glossary` | Mine & extract character/term glossary (`--strategy`, `--run`, `--max-cost`, `--dry-run`, saves every chunk) |
| `eoat translate` | Translate pending segments (`--run`, `--chapters`, `--max-batches`, `--timeout`, `--verbose`, `--dry-run`, `--max-cost`, `Ctrl+C` resume) |
| `eoat build` | Compile Typst PDF and/or EPUB3 (`--run`, `--mode target\|source\|bilingual` where `source` typesets recovered OCR text cleanly, `--format`, `--layout`, `--markdown-dir`) |
| `eoat export <file>` | Export `--run` or default segments to `jsonl`, `chat-jsonl`, `golden-jsonl`, `json`, `csv`, `xml`, or `tmx` |
| `eoat status` | Show chapter/segment completion (`--chapters`), named A/B runs comparison, glossary count, and spend |
| `eoat models` | Browse OpenRouter or custom OpenAI-compatible (`--base-url`) models & live pricing (`--vision`, `--free`, `--search`, `--limit`, `--refresh`) |

---

## Docker (Slim Image, No TeX Live)

```bash
docker build -t eoat:v2 .
# Optional: include the direct Gemini SDK extra in the image
# docker build --build-arg EXTRAS="[gemini]" -t eoat:v2 .

# Run from inside an initialized book working directory (run `eoat init` first so `source_lang` is set):
docker run --rm -v "$PWD:/books" \
  -e OPENROUTER_API_KEY \
  eoat:v2 translate --backend openrouter --model "google/gemini-3.8-flash" --dry-run

# Quick OCR preflight on any mounted folder:
docker run --rm -v "$PWD:/books" eoat:v2 ingest input.pdf --dry-run

# Connecting to a local llama-server running on the host:
# - Linux: pass `--network host`
# - macOS / Windows Docker Desktop: pass `--base-url http://host.docker.internal:8080/v1`
```

---

## Cool New Features

- **Run `$0` against local models (`llama-server`, Ollama, LM Studio):** Omit `--backend` and `--model` to auto-discover whatever model you're running locally (tuned for 8 GB RAM hosts with `--reasoning-budget 0` and compact XML-tagged batches).

- **`--dry-run` cost & token estimates on every stage:** Preview page/chunk/segment counts, estimated input/output tokens, live `/models` pricing (OpenRouter or `--base-url`), vision-compatibility checks, and `--max-cost` warnings before running inference.

- **Built-in free & vision model search (`eoat models`):** Browse OpenRouter's live catalog—or any OpenAI-compatible `--base-url` endpoint—right from your CLI (`eoat models --free`, `eoat models --vision --search flash`) to spot `$0` `:free` endpoints, image-capable VLM OCR models, context lengths, and per-1M token rates.

- **Archival-grade VLM OCR + script-mismatch detection:** Automatically catches wrong-language legacy PDF text layers (such as Latin OCR over Armenian scans), falls back to page-checkpointed Vision LLM OCR when historical fonts/borders trip up Tesseract, and resumes mid-book after `Ctrl+C` or `--max-cost`.

- **Target, bilingual, & `--mode source` publishing + eval exports:** Compile clean EPUB3s and 6×9" Typst PDFs (`interlinear`, `side-by-side`, or re-typeset `--mode source` archival editions), A/B test models via `--run <name>`, and grab aligned `lang:lang` strings straight from `.eoat/segments.jsonl` or `eoat export` (`golden-jsonl`, `chat-jsonl`, `tmx`, `xml`).

## What Changed in v2

- **No ImageMagick / `policy.xml` / Poppler / GNU `sed` hacks:** PyMuPDF extracts native PDF text layers directly, detects garbled legacy OCR layers automatically, applies fast grayscale/contrast cleanup (`--preprocess`), auto-maps Tesseract language codes from `source_lang`, and checkpoints pages so `ingest` is resumable.

- **No multi-GB TeX Live install required:** Typst compiles 6×9" print-ready PDFs (and bilingual side-by-side / interlinear editions) in milliseconds via a single bundled binary.

- **No `langdetect` guesswork:** Aligned segments live in `.eoat/segments.jsonl` (with XML/TMX & dataset exports), making translation runs resumable and bilingual builds trivial.

- **Smart whole-book glossary mining:** Skips Table of Contents & copyright boilerplate, prioritizes *Dramatis Personae* / *Glossary* sections, mines dispersed proper nouns across all chapters locally in Python before calling the LLM (`--strategy auto`), and saves after every chunk.

- **Built for constrained hardware (8 GB RAM) + safe cloud access:** Interruptible & resumable across `ingest`, `glossary`, and `translate` (`Ctrl+C` anytime, `--chapters`, `--max-batches`), XML-tagged batching tuned for small models (`llama-server --reasoning-budget 0`), built-in `eoat models` discovery (`--free`, `--vision`, `--search`) with live OpenRouter pricing, auto-loaded `.env` keys, confirmation prompts, and `--max-cost` spend circuit breakers.
