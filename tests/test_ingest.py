"""Tests for OCR cleanup, chapter segmentation, and PyMuPDF document ingestion."""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pymupdf
import pytest
from typer.testing import CliRunner

from eoat.cli import app
from eoat.config import ProjectConfig
from eoat.ingest import (
    clean_ocr_text,
    download_traineddata,
    find_missing_langs,
    ingest_document,
    ingest_document_resumable,
    inspect_pdf_pages,
    looks_like_garbled_text,
    preprocess_scan_pixmap,
    resolve_ocr_lang,
    segment_pages,
)
from eoat.ingest.segmenter import PageText
from eoat.ingest.tessdata import (
    detect_platform_install_hint,
    tessdata_dir_for_run,
    verify_tesseract_lang,
)
from eoat.store import ProjectStore


def test_clean_ocr_text_dehyphenates_and_strips_page_numbers() -> None:
    raw = (
        "12\n\n"
        "— 4 —\n\n"
        "This is a hyphen-\n"
        "ated line and soft\u00ad\n"
        "hyphenated word.\n\n"
        "- 3 - Continued line.\n\n"
        "42\n\n"
        "\x0c"
        "# Chapter 1\n\n"
        "Second ''quoted'' paragraph."
    )
    cleaned = clean_ocr_text(raw)
    assert "hyphenated line and softhyphenated word." in cleaned
    assert "— 4 —" not in cleaned
    assert "- 3 -" not in cleaned
    assert "Continued line." in cleaned
    assert "\x0c" not in cleaned
    assert "\n42\n" not in cleaned
    assert 'Second "quoted" paragraph.' in cleaned
    assert "# Chapter 1" in cleaned


def test_segment_pages_does_not_split_on_inline_chapter_word() -> None:
    pages = [
        PageText(page=1, text="Preface text before chapter one."),
        PageText(
            page=2,
            text=(
                "CHAPTER 1\n\n"
                "In this chapter we explain how CHAPTER appears in prose.\n\n"
                "Another paragraph."
            ),
        ),
    ]
    segs = segment_pages(
        pages,
        source_lang="en",
        chapter_pattern=ProjectConfig().ingest.chapter_pattern,
    )
    assert segs[0].chapter_index == 0
    assert segs[0].chapter_title == "Frontmatter"
    assert segs[1].chapter_index == 1
    assert segs[1].kind == "heading"
    assert segs[2].chapter_index == 1
    assert segs[3].chapter_index == 1
    assert len(segs) == 4


def test_ingest_native_pdf_with_pymupdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text((72, 72), "CHAPTER 1")
    page1.insert_text(
        (72, 120),
        "Hello world from a native PDF page with plenty of text for extraction.",
    )
    page2 = doc.new_page()
    page2.insert_text((72, 72), "CHAPTER 2")
    page2.insert_text(
        (72, 120),
        "Second chapter text extracted cleanly without ImageMagick or Tesseract.",
    )
    doc.save(pdf_path)
    doc.close()

    cfg = ProjectConfig(source_lang="en", target_lang="es")
    segs = ingest_document(pdf_path, cfg, backend_override="auto")
    assert len(segs) == 4
    assert segs[0].kind == "heading" and segs[0].chapter_index == 1 and segs[0].page == 1
    assert segs[1].kind == "paragraph" and segs[1].chapter_index == 1
    assert segs[2].kind == "heading" and segs[2].chapter_index == 2 and segs[2].page == 2
    assert segs[3].kind == "paragraph" and segs[3].chapter_index == 2


def test_resolve_ocr_lang_and_garbled_detector() -> None:
    assert resolve_ocr_lang("auto", "ru") == "rus"
    assert resolve_ocr_lang("auto", "fr") == "fra"
    assert resolve_ocr_lang("auto", "hy") == "hye"
    assert resolve_ocr_lang("auto", "ca") == "cat"
    assert resolve_ocr_lang("auto", "sq") == "sqi"
    assert resolve_ocr_lang("auto", "mt") == "mlt"
    assert resolve_ocr_lang("rus+eng", "ru") == "rus+eng"

    assert not looks_like_garbled_text("Привет, мир! Это нормальный русский текст в книге.")
    assert not looks_like_garbled_text("Հայաստանը հնագույն երկիր է։ Սա նորմալ տեքստ է։")
    assert not looks_like_garbled_text("This is completely normal English prose in a book.")
    assert looks_like_garbled_text("t h e  q u i c k  b r o w n  f o x  j u m p s  o v e r")
    assert looks_like_garbled_text("Broken \ufffd\ufffd\ufffd encoding \ufffd text in old PDF.")
    assert looks_like_garbled_text("@@##$$%%^^&&**~~||@@##$$%%^^&&**~~|| 1234567890")
    assert looks_like_garbled_text(
        "13» Ijt. nv ait « \\- * 14. JjL. ^, - /1^ [* 15. \\^- ^ //»«£.^ , ^ t 17. QA ---1",
    )
    assert looks_like_garbled_text(
        "juiunhJujUni-prhujifn LuJbubanLU tuuii SAfi ujnJbnti tjrip",
        expected_lang="hy",
        has_images=True,
    )
    assert not looks_like_garbled_text(
        "English introduction before an Armenian book without scan images.",
        expected_lang="hy",
        has_images=False,
    )


def test_clean_ocr_text_unwraps_numbered_verse_lines() -> None:
    raw = "1. First line of verse\nsecond line wraps here\nthird line ends.\n\n2. Second verse\nwraps too."
    cleaned = clean_ocr_text(raw, unwrap_paragraphs=True)
    assert cleaned == (
        "1. First line of verse second line wraps here third line ends.\n\n"
        "2. Second verse wraps too."
    )


def test_garbled_pdf_auto_routes_to_ocr_and_resumes(tmp_path: Path, monkeypatch) -> None:
    pdf_path = tmp_path / "garbled_scan.pdf"
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "t h e  b a d  o c r  l a y e r  i s  g a r b a g e  h e r e")
    p2 = doc.new_page()
    p2.insert_text((72, 72), "CHAPTER 2")
    p2.insert_text((72, 120), "Clean digital page with readable text layer.")
    doc.save(pdf_path)
    doc.close()

    inspection = inspect_pdf_pages(pdf_path)
    assert inspection.total_pages == 2
    assert inspection.garbled_pages == 1

    calls: list[str] = []

    def fake_tesseract(png_bytes: bytes, ocr_lang: str) -> str:
        assert len(png_bytes) > 100
        calls.append(ocr_lang)
        if len(calls) == 1:
            return "CHAPTER 1\n\nRecovered text from OCR."
        raise RuntimeError("boom")

    monkeypatch.setattr("eoat.ingest.ocr._ocr_png_with_tesseract", fake_tesseract)

    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    store = ProjectStore(tmp_path)
    res = ingest_document_resumable(pdf_path, cfg, store=store, backend_override="auto")
    assert calls == ["rus"]
    assert res.ocr_pages == 1
    assert res.garbled_pages == 1
    assert any("Recovered text from OCR." in s.source for s in res.segments)


def test_preprocess_scan_pixmap_stretches_contrast() -> None:
    # Low-contrast scan: dark ink at 90, noisy gray paper at 180
    buf = bytes([90] * 100 + [180] * 900)
    pix = pymupdf.Pixmap(pymupdf.csGRAY, 25, 40, buf, False)
    out = preprocess_scan_pixmap(pix)
    assert out.n == 1
    assert min(out.samples) == 0
    assert max(out.samples) == 255


def test_ingest_page_checkpoint_resumes_after_interrupt(tmp_path: Path, monkeypatch) -> None:
    pdf_path = tmp_path / "two_scans.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.new_page()
    doc.save(pdf_path)
    doc.close()

    attempt = 0

    def fake_tesseract(png_bytes: bytes, ocr_lang: str) -> str:
        nonlocal attempt
        del png_bytes, ocr_lang
        attempt += 1
        if attempt == 1:
            return "CHAPTER 1\n\nFirst scanned page."
        if attempt == 2:
            raise KeyboardInterrupt
        return "Second scanned page."

    monkeypatch.setattr("eoat.ingest.ocr._ocr_png_with_tesseract", fake_tesseract)

    cfg = ProjectConfig(source_lang="en", target_lang="es")
    store = ProjectStore(tmp_path)

    res1 = ingest_document_resumable(pdf_path, cfg, store=store)
    assert res1.interrupted is True
    assert res1.pages_completed == 1

    events: list[tuple[int, int, str]] = []
    res2 = ingest_document_resumable(
        pdf_path,
        cfg,
        store=store,
        on_page=lambda p, total, mode: events.append((p, total, mode)),
    )
    assert res2.interrupted is False
    assert res2.pages_completed == 2
    assert events[0] == (1, 2, "cached")
    assert events[1] == (2, 2, "ocr")
    assert any("First scanned page." in s.source for s in res2.segments)
    assert any("Second scanned page." in s.source for s in res2.segments)


def test_running_headers_toc_skip_and_page_stitching(tmp_path: Path) -> None:
    pdf_path = tmp_path / "book_like.pdf"
    doc = pymupdf.open()

    # Page 1: Title + Roman numeral footer
    p1 = doc.new_page(width=432, height=648)
    p1.insert_text((72, 140), "My Sample Book")
    p1.insert_text((72, 615), "i")

    # Page 2: Source TOC with dot-leaders
    p2 = doc.new_page(width=432, height=648)
    p2.insert_text((72, 42), "Author Name")
    p2.insert_htmlbox((72, 115, 380, 150), "Оглавление")
    p2.insert_htmlbox((72, 165, 380, 210), "1 Первая глава ........................................ 5")
    p2.insert_text((72, 615), "ii")

    # Page 3: Chapter 1 (lowercase!) ending mid-sentence
    p3 = doc.new_page(width=432, height=648)
    p3.insert_text((72, 42), "Author Name")
    p3.insert_htmlbox((72, 78, 380, 115), "глава 1")
    p3.insert_text((72, 140), "This is a long sentence that starts here and continues")
    p3.insert_text((72, 615), "1")

    # Page 4: Running header + lowercase continuation
    p4 = doc.new_page(width=432, height=648)
    p4.insert_text((72, 42), "Author Name")
    p4.insert_text((72, 85), "onto the very next page cleanly.")
    p4.insert_text((72, 615), "2")

    doc.save(pdf_path)
    doc.close()

    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    segs = ingest_document(pdf_path, cfg)
    texts = [s.source for s in segs]

    assert not any("Оглавление" in t or "........" in t for t in texts)
    assert not any(t in {"i", "ii", "1", "2", "Author Name"} for t in texts)
    assert any(s.kind == "heading" and s.chapter_index == 1 and s.source == "глава 1" for s in segs)
    assert any("starts here and continues onto the very next page cleanly." in t for t in texts)


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract binary not installed")
def test_real_tesseract_on_image_only_scanned_pdf(tmp_path: Path) -> None:
    # Render a text page to PNG first, then embed ONLY the image into a new PDF (zero text layer).
    src_doc = pymupdf.open()
    src_page = src_doc.new_page(width=600, height=300)
    src_page.insert_text(
        (40, 100),
        "CHAPTER 1\n\nThis scanned image has no embedded text layer at all.",
        fontsize=20,
    )
    pix = src_page.get_pixmap(dpi=200)
    png_bytes = pix.tobytes("png")
    src_doc.close()

    scan_pdf = tmp_path / "image_only_scan.pdf"
    scan_doc = pymupdf.open()
    img_page = scan_doc.new_page(width=600, height=300)
    img_page.insert_image(img_page.rect, stream=png_bytes)
    scan_doc.save(scan_pdf)
    scan_doc.close()

    cfg = ProjectConfig(source_lang="en", target_lang="es")
    res = ingest_document_resumable(scan_pdf, cfg, backend_override="auto")
    assert res.ocr_pages == 1
    combined = " ".join(s.source for s in res.segments).lower()
    assert "scanned image" in combined
    assert "embedded text" in combined


def test_tessdata_missing_detection_and_download(tmp_path: Path, monkeypatch) -> None:
    assert find_missing_langs("rus+eng", {"eng", "osd"}) == ["rus"]
    assert find_missing_langs("rus+eng", {"eng", "rus"}) == []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/rus.traineddata")
        return httpx.Response(200, content=b"TESSDATA" * 256)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    local_dir = tmp_path / "eoat_tessdata"
    dest = download_traineddata("rus", system_tessdata_dir=None, extra_tessdata_dir=local_dir, client=client)
    assert dest == local_dir / "rus.traineddata"
    assert dest.exists()
    assert tessdata_dir_for_run("rus", extra_tessdata_dir=local_dir) == local_dir

    # Test `eoat init --install-ocr` downloads AND verifies the language pack cleanly.
    downloaded: list[str] = []
    verified: list[str] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("eoat.cli.inspect_tesseract", lambda: (True, local_dir, {"eng"}))
    monkeypatch.setattr(
        "eoat.cli.download_traineddata",
        lambda code, system_tessdata_dir=None: downloaded.append(code) or (local_dir / f"{code}.traineddata"),
    )
    monkeypatch.setattr(
        "eoat.cli.verify_tesseract_lang",
        lambda code: verified.append(code) or (True, "ok"),
    )
    res = CliRunner().invoke(app, ["init", "-s", "ru", "-t", "en", "--install-ocr", "--force"])
    assert res.exit_code == 0
    assert downloaded == ["rus"]
    assert verified == ["rus"]
    assert "Verified Tesseract OCR ready" in res.stdout

    # Also test Linux symlink merge for non-writable system tessdata + Windows/Linux hints
    sys_ro = tmp_path / "sys_tess"
    sys_ro.mkdir()
    (sys_ro / "eng.traineddata").write_bytes(b"ENG" * 512)
    merged_local = tmp_path / "merged_local"
    sys_ro.chmod(0o555)
    try:
        download_traineddata(
            "rus",
            system_tessdata_dir=sys_ro,
            extra_tessdata_dir=merged_local,
            client=client,
        )
    finally:
        sys_ro.chmod(0o755)
    assert (merged_local / "rus.traineddata").exists()
    assert (merged_local / "eng.traineddata").is_symlink()

    monkeypatch.setattr("platform.system", lambda: "Windows")
    win_hint, win_cmd = detect_platform_install_hint()
    assert "Ubuntu" in win_hint and "WSL" in win_hint and win_cmd is None


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract binary not installed")
def test_real_verify_tesseract_lang_eng() -> None:
    ok, detail = verify_tesseract_lang("eng")
    assert ok is True, detail


def test_openrouter_ingest_max_cost_checkpoints_and_resumes(tmp_path: Path, monkeypatch) -> None:
    pdf_path = tmp_path / "three_pages.pdf"
    doc = pymupdf.open()
    for pno in range(1, 4):
        page = doc.new_page()
        page.insert_text((72, 72), f"Scan placeholder {pno}")
    doc.save(pdf_path)
    doc.close()

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")

    vlm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal vlm_calls
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={"data": [{"id": "vision/test-model", "pricing": {"prompt": "0.00001", "completion": "0.00002"}}]},
            )
        if request.url.path.endswith("/chat/completions"):
            vlm_calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": f"Transcribed page {vlm_calls}."}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "cost": 0.025},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = ProjectStore(tmp_path)
    cfg = ProjectConfig(source_lang="hy", target_lang="en")

    # First run with --max-cost 0.04 stops before page 3 (2 * $0.025 = $0.05 >= $0.04)
    first = ingest_document_resumable(
        pdf_path,
        cfg,
        store=store,
        backend_override="openrouter",
        vision_model_override="vision/test-model",
        max_cost_usd=0.04,
        http_client=client,
    )
    assert first.budget_exceeded is True
    assert first.pages_completed == 2
    assert first.cost_usd == pytest.approx(0.05)
    assert vlm_calls == 2
    assert (store.eoat_dir / "ingest_pages.jsonl").exists()
    assert store.load_run_state().total_cost_usd == pytest.approx(0.05)
    assert len(store.load_segments()) == 2

    # Resuming without force reuses pages 1-2 from checkpoint and only calls VLM once for page 3.
    resumed = ingest_document_resumable(
        pdf_path,
        cfg,
        store=store,
        backend_override="openrouter",
        vision_model_override="vision/test-model",
        max_cost_usd=0.10,
        http_client=client,
    )
    assert resumed.budget_exceeded is False
    assert resumed.pages_completed == 3
    assert resumed.cost_usd == pytest.approx(0.025)
    assert vlm_calls == 3
    assert not (store.eoat_dir / "ingest_pages.jsonl").exists()
    assert store.load_run_state().total_cost_usd == pytest.approx(0.075)
    assert len(store.load_segments()) == 3
    assert resumed.segments[2].source == "Transcribed page 3."


def test_markdown_pagenum_unwrapping_multiline_headings_and_noisy_ocr_count(
    tmp_path: Path, monkeypatch
) -> None:
    from eoat.ingest.ocr import _stitch_broken_pages

    p1_clean = clean_ocr_text("# EPISTLE\n## BY PAUL\n### (Apocrypha)\n\nFirst verse ends ay-", unwrap_paragraphs=False)
    p2_clean = clean_ocr_text("_- 58 -_\n\nsecond half.\n\n*- 4 -*\n\n_iv_\n", unwrap_paragraphs=False)
    assert "_- 58 -_" not in p2_clean
    assert "*- 4 -*" not in p2_clean
    assert "_iv_" not in p2_clean

    stitched = _stitch_broken_pages(
        [PageText(page=1, text=p1_clean), PageText(page=2, text=p2_clean)],
        ProjectConfig().ingest.chapter_pattern,
    )
    segs = segment_pages(
        stitched,
        source_lang="en",
        chapter_pattern=ProjectConfig().ingest.chapter_pattern,
    )
    assert [s.kind for s in segs] == ["heading", "heading", "heading", "paragraph"]
    assert [s.source for s in segs[:3]] == ["EPISTLE", "BY PAUL", "(Apocrypha)"]
    assert segs[3].source == "First verse ends aysecond half."
    assert {s.chapter_index for s in segs} == {1}

    # Verify noisy Tesseract output triggers `noisy_ocr_pages` tip counter
    pdf_path = tmp_path / "noisy.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(pdf_path)
    doc.close()

    monkeypatch.setattr(
        "eoat.ingest.ocr._ocr_png_with_tesseract",
        lambda _png, _lang: "@@##$$%%^^&&**~~||@@##$$%%^^&&**~~||",
    )
    res = ingest_document_resumable(
        pdf_path,
        ProjectConfig(source_lang="en", target_lang="es"),
        backend_override="tesseract",
    )
    assert res.ocr_pages == 1
    assert res.noisy_ocr_pages == 1


def test_openai_compatible_ingest_pricing_headers_and_resume(tmp_path: Path, monkeypatch) -> None:
    pdf_path = tmp_path / "two_pages.pdf"
    doc = pymupdf.open()
    for pno in range(1, 3):
        page = doc.new_page()
        page.insert_text((72, 72), f"Scan {pno}")
    doc.save(pdf_path)
    doc.close()

    custom_base = "https://vlm.example.com/v1"
    monkeypatch.setenv("MY_VLM_KEY", "sk-vlm-custom")
    monkeypatch.setenv("EOAT_CACHE_DIR", str(tmp_path / "cache"))

    vlm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal vlm_calls
        if str(request.url) == f"{custom_base}/models":
            assert request.headers.get("authorization") == "Bearer sk-vlm-custom"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "vendor/ocr-vision",
                            "features": {"vision": True},
                            "pricing": {"input": 10.0, "output": 20.0, "unit": "per_1m_tokens"},
                        }
                    ]
                },
            )
        if str(request.url) == f"{custom_base}/chat/completions":
            lower_hdrs = {k.lower() for k in request.headers}
            assert "http-referer" not in lower_hdrs
            assert "x-title" not in lower_hdrs
            vlm_calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": f"Page {vlm_calls} OCR text."}}],
                    # 2000 * $10/1M + 500 * $20/1M = $0.03 per page
                    "usage": {"prompt_tokens": 2000, "completion_tokens": 500},
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = ProjectStore(tmp_path)
    cfg = ProjectConfig(source_lang="en", target_lang="es")

    first = ingest_document_resumable(
        pdf_path,
        cfg,
        store=store,
        backend_override="openai-compatible",
        vision_model_override="vendor/ocr-vision",
        base_url_override=custom_base,
        api_key_env_override="MY_VLM_KEY",
        max_cost_usd=0.025,
        http_client=client,
    )
    assert first.budget_exceeded is True
    assert first.pages_completed == 1
    assert first.cost_usd == pytest.approx(0.03)
    assert vlm_calls == 1

    resumed = ingest_document_resumable(
        pdf_path,
        cfg,
        store=store,
        backend_override="openai-compatible",
        vision_model_override="vendor/ocr-vision",
        base_url_override=custom_base,
        api_key_env_override="MY_VLM_KEY",
        max_cost_usd=0.10,
        http_client=client,
    )
    assert resumed.budget_exceeded is False
    assert resumed.pages_completed == 2
    assert resumed.cost_usd == pytest.approx(0.03)
    assert vlm_calls == 2
    assert store.load_run_state().total_cost_usd == pytest.approx(0.06)

    # OpenRouter OCR must ignore `config.ingest.api_key_env` and `config.ingest.base_url`.
    seen_or_auth: list[str | None] = []
    seen_or_urls: list[str] = []

    def or_handler(request: httpx.Request) -> httpx.Response:
        seen_or_urls.append(str(request.url))
        if request.url.path.endswith("/chat/completions"):
            seen_or_auth.append(request.headers.get("authorization"))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Page OCR"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
            )
        return httpx.Response(200, json={"data": []})

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-openrouter-real")
    or_cfg = ProjectConfig(source_lang="en", target_lang="es")
    or_cfg.ingest.base_url = "https://other-gateway.example.com/v1"
    or_cfg.ingest.api_key_env = "MY_VLM_KEY"
    one_page_pdf = tmp_path / "one_page.pdf"
    d1 = pymupdf.open()
    d1.new_page().insert_text((72, 72), "Scan 1")
    d1.save(one_page_pdf)
    d1.close()

    or_res = ingest_document_resumable(
        one_page_pdf,
        or_cfg,
        backend_override="openrouter",
        vision_model_override="google/gemini-3.5-flash-lite:free",
        http_client=httpx.Client(transport=httpx.MockTransport(or_handler)),
    )
    assert not or_res.error
    assert seen_or_auth == ["Bearer sk-openrouter-real"]
    assert all(u.startswith("https://openrouter.ai/api/v1/") for u in seen_or_urls)
