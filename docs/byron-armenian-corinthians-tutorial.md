# Tutorial: Classical Armenian → English & Byron's English → Maltese

This end-to-end walkthrough uses a public-domain 1819 Venice bilingual edition of **Lord Byron's Armenian Exercises and Poetry** (*Epistle of the Corinthians to St. Paul* & *Epistle of Paul to the Corinthians*) to showcase two very different EOAT v2 workflows:

1. **Part 1 (`hy → en`):** Recovering 19th-century italic Classical Armenian (*Grabar*) trapped inside ornate floral borders and corrupt legacy OCR, then translating it to English under a `$0.10` `--max-cost` cap.
2. **Part 2 (`en → mt`):** Taking Lord Byron's facing-page English translation and translating it into **Maltese** (`ċ`, `ġ`, `ħ`, `ż`), producing target and bilingual EPUB3 + Typst PDF study editions.

Total OpenRouter spend for both runs combined was **~$0.05** (`$0.029` for Part 1 Armenian→English + `$0.024` for Part 2 English→Maltese) with `google/gemini-3.5-flash-lite` — or **$0.00** using OpenRouter `:free` models or local `llama-server` if you prefer running offline.

### Historical Background

These two letters (*3 Corinthians*) began in the late 2nd century CE not as standalone epistles, but as an episode inside the apocryphal ***Acts of Paul*** depicting the Corinthian elders writing to Paul about Gnostic teachers (*Simon and Cleobus*) and Paul replying from prison in Philippi in defense of the bodily resurrection. While Greek and Latin churches excluded the text from the New Testament, **Syriac** churches initially revered it (Ephrem the Syrian wrote a commentary on it as Scripture), and **5th-century Armenian translations** carried it directly into medieval Armenian Bibles. Centuries later, **Hovhannes Zohrabian** preserved it in the appendix of his landmark **1805 Venice critical edition of the Armenian Bible** — where **Lord Byron**, studying Classical Armenian with Father Paschal Aucher at the Mekhitarist monastery of **San Lazzaro degli Armeni** in **1816–1817**, translated both letters into English.

---

## Step 0: Use the Bundled Sample PDFs (or Split from Archive.org)

Pruned 13-page extracts and sample build outputs (including `--mode source` re-typeset archival editions, target editions, and bilingual study editions) are already bundled in [`examples/byron-corinthians/`](examples/byron-corinthians/):
- Armenian source (`hy`): [`examples/byron-corinthians/corinthians_hy.pdf`](examples/byron-corinthians/corinthians_hy.pdf) (348 KB)
- Byron's English (`en`): [`examples/byron-corinthians/corinthians_byron_en.pdf`](examples/byron-corinthians/corinthians_byron_en.pdf) (349 KB)
- Part 1 outputs (`hy → en`): [`examples/byron-corinthians/out/hy-en/`](examples/byron-corinthians/out/hy-en/) (`book_en.*`, `book_bilingual.*`, `book_source.*`)
- Part 2 outputs (`en → mt`): [`examples/byron-corinthians/out/en-mt/`](examples/byron-corinthians/out/en-mt/) (`book_mt.*`, `book_bilingual.*`, `book_source.*`)

If you want to extract them yourself from the full 184-page scan instead, download `lordbyronsarmeni00byro_bw.pdf` from the Internet Archive (<https://archive.org/details/lordbyronsarmeni00byro>):

In the 184-page volume, the **Apocryphal Epistles of the Corinthians** occupy pages **42–67** (1-based PDF page numbers) in facing-page layout:
- **Even pages `42, 44, …, 66`** (13 pages): Classical Armenian text
- **Odd pages `43, 45, …, 67`** (13 pages): Lord Byron's English translation

Extract each language into its own clean 13-page PDF using `pymupdf` (installed automatically with `eoat`):

```bash
python3 -c "import pymupdf; d = pymupdf.open('lordbyronsarmeni00byro_bw.pdf'); d.select(range(41, 66, 2)); d.save('corinthians_hy.pdf', garbage=4, deflate=True)"
python3 -c "import pymupdf; d = pymupdf.open('lordbyronsarmeni00byro_bw.pdf'); d.select(range(42, 67, 2)); d.save('corinthians_byron_en.pdf', garbage=4, deflate=True)"
```

Add your OpenRouter key to a local `.env` file in your book folder (EOAT auto-loads `.env` so keys stay out of `~/.zsh_history` / `~/.bash_history`), or swap in `--backend llama-server` for offline translation:

```bash
# Add your OpenRouter key in `.env` (or use `--backend openai-compatible --base-url ... --api-key-env ...` with another gateway)
nano .env && chmod 600 .env
# Inspect live vision/free OpenRouter options (or pass `--base-url https://...` for another gateway):
eoat models --vision --search flash
```

---

## Part 1: Classical Armenian (`hy`) → English (`en`)

Why VLM OCR shines here: Archive.org's embedded text layer on `corinthians_hy.pdf` is English OCR run over Armenian glyphs (`13» Ijt. nv ait`), and every page is framed by a decorative vine border. EOAT's script-mismatch detector catches all 13 garbled pages automatically, and Vision LLM OCR reads the 1819 italic Armenian while ignoring the borders.

### 1. Create a working directory & initialize

```bash
mkdir -p ~/books/byron-hy-en && cd ~/books/byron-hy-en
cp /path/to/corinthians_hy.pdf .

eoat init \
  --source-lang hy \
  --target-lang en \
  --title "Epistles of the Corinthians" \
  --author "Armenian Bible (Venice, 1819)" \
  --no-install-ocr
```

### 2. Ingest with page-checkpointed VLM OCR

Preview tokens & cost first with `--dry-run`, then ingest under a hard `$0.10` budget cap:

```bash
eoat ingest corinthians_hy.pdf \
  --backend openrouter \
  --vision-model "google/gemini-3.5-flash-lite" \
  --max-cost 0.10 \
  --dry-run

eoat ingest corinthians_hy.pdf \
  --backend openrouter \
  --vision-model "google/gemini-3.5-flash-lite" \
  --max-cost 0.10
```

> **Budget, retries, & resume notes:** All 13 pages cost roughly **$0.01** with `google/gemini-3.5-flash-lite`. If `--max-cost` halts or you press `Ctrl+C`, completed pages stay saved in `.eoat/ingest_pages.jsonl`; re-run without `--force` to resume. Note that `--max-cost` only enforces spend when the endpoint publishes `/models` pricing or returns `usage.cost` (for unpriced endpoints like Google's `/v1beta/openai`, `eoat models` shows `-` so use small PDFs or `--max-batches`). You can list `:free` vision endpoints with `eoat models --vision --free`, though free routers frequently rate-limit or struggle on historical non-Latin scripts.

Check the detected chapters/sections, and optionally build a clean re-typeset edition of the OCR'd Classical Armenian source (`--mode source`) to proof OCR before spending translation tokens:

```bash
eoat status --chapters
eoat build --mode source --format both
```

### 3. Extract a glossary & translate

```bash
eoat glossary \
  --backend openrouter \
  --model "google/gemini-3.5-flash-lite" \
  --max-cost 0.05

eoat translate \
  --backend openrouter \
  --model "google/gemini-3.5-flash-lite" \
  --max-cost 0.10
```

> **Running a local LLM (`llama.cpp` / `llama-server`, Ollama, LM Studio)?** Omit `--backend` and `--model` on both commands (`eoat glossary` and `eoat translate`) — EOAT defaults to `llama-server` at `http://localhost:8080/v1` and auto-detects whichever model you have loaded (for Ollama, pass `--base-url http://localhost:11434/v1 --model <name>`).
>
> Note: If an OpenRouter provider rejects `reasoning_budget = 0` (`"Reasoning is mandatory..."`), EOAT warns once and automatically switches to minimal/default reasoning for the rest of the run.
>
> **Debugging slow endpoints or testing single chapters:** Pass `--chapters 1` (`eoat translate` scopes completion cleanly to the selected chapters), `--timeout 30` (timeout is per HTTP request; EOAT warns if a router like `openrouter/free` falls back to single-segment retries), and `--verbose` (also saved to `.eoat/eoat.log`). Typst PDFs render any `ch000` frontmatter with Roman numerals (`i, ii...`) and start Chapter 1 cleanly at page `1`.

### 4. Build target & bilingual study editions

```bash
eoat build --mode target --format both
eoat build --mode bilingual --layout side-by-side --format both
```

Inspect `dist/` (compare against the bundled previews in [`examples/byron-corinthians/out/hy-en/`](examples/byron-corinthians/out/hy-en/)):
- `dist/book_source.pdf` and `dist/book_source.epub` (clean re-typeset Armenian source)
- `dist/book_en.pdf` and `dist/book_en.epub`
- `dist/book_bilingual.pdf` and `dist/book_bilingual.epub`

---

## Part 2: Lord Byron's English (`en`) → Maltese (`mt`)

Now let's translate Byron's English facing pages into **Maltese** (`L-Ittra tal-Korintin`). All Maltese diacritics (`ċ`, `ġ`, `ħ`, `ż`, `Ċ`, `Ġ`, `Ħ`, `Ż`) render natively in both EPUB3 and Typst PDF (`Libertinus Serif`).

### 1. Create a second working directory & initialize

```bash
mkdir -p ~/books/byron-en-mt && cd ~/books/byron-en-mt
cp /path/to/corinthians_byron_en.pdf .

eoat init \
  --source-lang en \
  --target-lang mt \
  --title "L-Ittra tal-Korintin" \
  --author "Lord Byron (tr.)" \
  --install-ocr
```

### 2. Ingest Byron's English scan

Archive.org's 19th-century embedded text layer has a few scan typos (like `BY LORD BYROX` and `A^cry^al`), so forcing fresh OCR gives cleaner English input. You can use either offline Tesseract or VLM OCR:

```bash
# Option A: Free offline Tesseract (`eng`) with scan contrast preprocessing
eoat ingest corinthians_byron_en.pdf --backend tesseract --ocr-lang eng --force

# Option B: VLM OCR (skips the floral page borders cleanly)
eoat ingest corinthians_byron_en.pdf \
  --backend openrouter \
  --vision-model "google/gemini-3.5-flash-lite" \
  --max-cost 0.10 \
  --force
```

### 3. Extract Maltese-consistent terms & translate

```bash
eoat glossary \
  --backend openrouter \
  --model "google/gemini-3.5-flash-lite" \
  --max-cost 0.05

eoat translate \
  --backend openrouter \
  --model "google/gemini-3.5-flash-lite" \
  --max-cost 0.10
```

> Want `$0` translation? Browse currently active free models with `eoat models --free` (for example `google/gemma-4-31b-it:free`) or omit `--backend` and `--model` to use your local `llama-server`.

### 4. Build the Maltese, bilingual, & clean English source editions

```bash
eoat build --mode target --format both
eoat build --mode bilingual --layout interlinear --format both
eoat build --mode source --format both
```

Deliverables land in `dist/` (compare against the bundled previews in [`examples/byron-corinthians/out/en-mt/`](examples/byron-corinthians/out/en-mt/)):
- `dist/book_mt.pdf` and `dist/book_mt.epub`
- `dist/book_bilingual.pdf` and `dist/book_bilingual.epub`
- `dist/book_source.pdf` and `dist/book_source.epub` (clean re-typeset edition of Byron's English)

---

## Bonus: Compare Another Model Side-by-Side with `--run`

Already ingested and built your glossary in `~/books/byron-en-mt`? Compare a free model against `gemini-3.5-flash-lite` without touching your existing translation:

```bash
eoat translate --run gemma-free \
  --backend openrouter \
  --model "google/gemma-4-31b-it:free"

eoat status
eoat build --run gemma-free --mode bilingual --layout side-by-side --format both
eoat export dist/byron_mt_eval.jsonl --format golden-jsonl --min-chars 20
```
