# Tests

Run the unit and pipeline test suite (all tests use local fixtures and `httpx.MockTransport` with zero cloud spend):

```bash
.venv/bin/pytest -v
```

- `test_store_and_export.py`: JSONL segment store, glossary/run-state persistence, XML/TMX, golden prompts, and chat-tuning exporters.
- `test_ingest.py`: OCR text cleanup, line-anchored chapter splitting, and PyMuPDF PDF extraction.
- `test_translate_and_cost.py`: XML/JSON framing, `llama-server` auto-discovery, OpenRouter live pricing + `--max-cost` circuit breaker, and resumable checkpoints.
- `test_build_and_cli.py`: Typst PDF compilation (target + bilingual), EPUB3 builds, and Typer CLI smoke checks.

*(Original 2019 `req-gl.py` is archived in `legacy/tests/req-gl.py`.)*
