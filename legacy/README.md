# Legacy EOAT v1 (2018–2019)

This directory preserves the original `epub-ocr-and-translate` v1 bash/Python scripts and `onmt-helpers/` from the 2019 *Seven Minute Server* OpenNMT-py / EC2 Spot / Google Colab workflow.

> For the untouched original repository layout, check out the `master` branch (or `legacy-v1` tag once v2 promotes to `main`).

## Contents
- `v1-scripts/`: Original shell and Python scripts (`eoat-ocr.sh`, `eoat-trans.py`, `eoat-split.py`, `eoat-make.py`, `eoat-build.sh`, `eoat-printlang.py`, `eoat-expandlang.py`, `eoat-tool.py`, `eoat-install.sh`, `eoat-uninstall.sh`, `eoat-cleanup.sh`, `eoat-process.sh`).
- `onmt-helpers/`: OpenNMT-py v0/v1 training/serving helpers (`eoat-trains3.py`, `eoat-onmtpost.py`, `eoat-postprocess.py`, `eoat-corpusclean.py`, `EOAT_OpenNMT_py.ipynb`, etc.).
- `templates/paperback.tex`: Original Pandoc + XeLaTeX 6×9 paperback template (replaced by `templates/book.typ` using Typst in v2).
- `requirements.txt` & `tests/req-gl.py`: Original EC2 `pip freeze` and `guess_language` smoke check.

## v1 → v2 Command Mapping
| v1 Script | v2 Command | Notes |
|---|---|---|
| `eoat-ocr.sh` / `eoat-cleanup.sh` | `eoat ingest` | Uses PyMuPDF + Tesseract 5 (or VLM OCR) instead of ImageMagick + GNU `sed` |
| `eoat-trans.py` / `eoat-onmtpost.py` | `eoat translate` | Local `llama-server` / OpenRouter / `ctranslate2` / Gemini with cost guardrails & checkpoints |
| `eoat-split.py` / `eoat-printlang.py` | *(automatic in IR)* | Segments stored structurally in `.eoat/segments.jsonl` (no `langdetect` guesswork) |
| `eoat-make.py` / `eoat-build.sh` | `eoat build` | Builds target, source, and bilingual EPUB + Typst PDF directly |
| `llm-helpers/create-dataset.py` | `eoat export` | Exports JSONL (golden prompts / tuning), JSON, CSV, and XML/TMX |
