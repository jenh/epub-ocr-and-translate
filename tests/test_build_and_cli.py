"""Tests for Typst PDF compilation, EPUB3 publishing, and CLI commands."""

from __future__ import annotations

from pathlib import Path

from ebooklib import epub
from typer.testing import CliRunner

from eoat.build import build_epub, build_typst_pdf
from eoat.cli import app
from eoat.config import ProjectConfig
from eoat.store import ProjectStore, RunState, Segment


def _book_segments() -> list[Segment]:
    return [
        Segment(
            id="ch000-p0000",
            chapter_index=0,
            chapter_title="Frontmatter",
            seq=0,
            kind="paragraph",
            source="Предисловие.",
            source_lang="ru",
            target="Foreword.",
            target_lang="en",
        ),
        Segment(
            id="ch001-p0000",
            chapter_index=1,
            chapter_title="Глава 1",
            seq=0,
            kind="heading",
            source="Глава 1",
            source_lang="ru",
            target="Chapter 1",
            target_lang="en",
        ),
        Segment(
            id="ch001-p0001",
            chapter_index=1,
            chapter_title="Глава 1",
            seq=1,
            kind="paragraph",
            source="Привет, мир! Это тест кириллицы и [специальных] символов $100.",
            source_lang="ru",
            target="Hello, world! Testing brackets [here] and $100 safely.",
            target_lang="en",
        ),
    ]


def test_typst_pdf_builds_target_and_bilingual(tmp_path: Path) -> None:
    import pymupdf

    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    cfg.metadata.title = "Typst Test Book"
    cfg.metadata.author = "EOAT Author"
    segs = _book_segments()

    target_pdf = build_typst_pdf(segs, cfg, tmp_path / "target.pdf", mode="target")
    assert target_pdf.read_bytes().startswith(b"%PDF-")
    doc = pymupdf.open(target_pdf)
    try:
        fonts = [f[3] for page in doc for f in page.get_fonts()]
        assert not any("LastResort" in name for name in fonts)
        full_text = "\n".join(page.get_text() for page in doc)
        assert "Copyright" not in full_text
        assert "https://github.com/jenh/epub-ocr-and-translate" in full_text
        # Page 4 is Frontmatter (`i`), and Page 5 starts Chapter 1 cleanly at Arabic `1`.
        assert len(doc) >= 5
        assert "i" in doc[3].get_text()
        assert "1" in doc[4].get_text()
    finally:
        doc.close()

    cfg.build.bilingual_layout = "side-by-side"
    bi_pdf = build_typst_pdf(segs, cfg, tmp_path / "bilingual.pdf", mode="bilingual")
    assert bi_pdf.read_bytes().startswith(b"%PDF-")
    bi_doc = pymupdf.open(bi_pdf)
    try:
        assert "Bilingual Edition (Russian / English)" in bi_doc[0].get_text()
    finally:
        bi_doc.close()


def test_typst_pdf_skips_empty_toc_without_chapters(tmp_path: Path) -> None:
    import pymupdf

    cfg = ProjectConfig(source_lang="hy", target_lang="en")
    cfg.metadata.title = "Corinthians"
    segs = [
        Segment(
            id="ch000-p0000",
            chapter_index=0,
            chapter_title="Frontmatter",
            seq=0,
            kind="paragraph",
            source="Առաջին տող։",
            source_lang="hy",
            target="First line.",
            target_lang="en",
        )
    ]
    out_pdf = build_typst_pdf(segs, cfg, tmp_path / "no_chapters.pdf", mode="target")
    doc = pymupdf.open(out_pdf)
    try:
        all_text = "\n".join(page.get_text() for page in doc)
        assert "Table of Contents" not in all_text
        assert "First line." in all_text
    finally:
        doc.close()


def test_epub_builds_and_reads_back(tmp_path: Path) -> None:
    cfg = ProjectConfig(source_lang="ru", target_lang="en")
    cfg.metadata.title = "EPUB Test"
    segs = _book_segments()

    out_epub = build_epub(segs, cfg, tmp_path / "book_en.epub", mode="target")
    assert out_epub.exists()
    read_back = epub.read_epub(str(out_epub))
    assert read_back.title == "EPUB Test"

    bi_epub = build_epub(segs, cfg, tmp_path / "book_bi.epub", mode="bilingual")
    assert bi_epub.exists()
    assert epub.read_epub(str(bi_epub)).title == "EPUB Test (Russian / English)"


def test_cli_end_to_end_smoke(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    src_txt = tmp_path / "sample.txt"
    src_txt.write_text("CHAPTER 1\n\nFirst paragraph.\n\nSecond paragraph.\n", encoding="utf-8")

    res_init = runner.invoke(app, ["init", "-s", "en", "-t", "es", "--title", "CLI Book"])
    assert res_init.exit_code == 0
    assert (tmp_path / "eoat.toml").exists()

    res_ingest = runner.invoke(app, ["ingest", str(src_txt)])
    assert res_ingest.exit_code == 0

    res_dry = runner.invoke(app, ["translate", "--dry-run"])
    assert res_dry.exit_code == 0
    assert "EOAT Preflight" in res_dry.stdout

    res_build = runner.invoke(app, ["build", "--mode", "source", "--format", "both"])
    assert res_build.exit_code == 0
    assert (tmp_path / "dist" / "book_source.pdf").exists()
    assert (tmp_path / "dist" / "book_source.epub").exists()

    res_status = runner.invoke(app, ["status", "--chapters"])
    assert res_status.exit_code == 0
    assert "Chapters / Sections" in res_status.stdout


def test_cli_missing_chapter_filter_reports_available_sections(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    src_txt = tmp_path / "no_headings.txt"
    src_txt.write_text("Just a plain paragraph without chapter headings.\n", encoding="utf-8")

    assert runner.invoke(app, ["init", "-s", "ru", "-t", "en"]).exit_code == 0
    assert runner.invoke(app, ["ingest", str(src_txt)]).exit_code == 0

    res = runner.invoke(app, ["translate", "--chapters", "1", "--dry-run", "--force"])
    assert res.exit_code == 1
    assert "No segments match" in res.stdout
    assert "Frontmatter" in res.stdout


def test_cli_named_run_build_export_and_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(app, ["init", "-s", "ru", "-t", "en", "--title", "AB Book"]).exit_code == 0

    base = ProjectStore(tmp_path)
    base.save_segments(_book_segments())

    run_store = ProjectStore(tmp_path, run_name="flash")
    seeded = run_store.load_segments()
    seeded[0].target = "Flash Foreword"
    seeded[0].model = "gemini-flash"
    run_store.save_segments(seeded)
    run_store.save_run_state(RunState(total_cost_usd=0.02, total_input_tokens=100, total_output_tokens=40))

    res_build = runner.invoke(app, ["build", "--run", "flash", "--format", "epub"])
    assert res_build.exit_code == 0
    assert (tmp_path / "dist" / "flash" / "book_en.epub").exists()

    res_export = runner.invoke(
        app,
        ["export", str(tmp_path / "eval_flash.jsonl"), "--run", "flash", "-f", "golden-jsonl"],
    )
    assert res_export.exit_code == 0
    assert (tmp_path / "eval_flash.jsonl").exists()

    res_status = runner.invoke(app, ["status"])
    assert res_status.exit_code == 0
    assert "Named A/B Runs" in res_status.stdout
    assert "flash" in res_status.stdout


def test_cli_build_refuses_silent_untranslated_target_and_hints_named_run(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert runner.invoke(app, ["init", "-s", "ru", "-t", "en"]).exit_code == 0

    base = ProjectStore(tmp_path)
    untranslated = [seg.model_copy(update={"target": None}) for seg in _book_segments()]
    base.save_segments(untranslated)

    run_store = ProjectStore(tmp_path, run_name="or-free")
    seeded = run_store.load_segments()
    seeded[0].target = "Translated"
    run_store.save_segments(seeded)

    res_fail = runner.invoke(app, ["build", "--mode", "target"])
    assert res_fail.exit_code == 1
    assert "or-free" in res_fail.stdout
    assert "--run" in res_fail.stdout

    res_ok = runner.invoke(app, ["build", "--run", "or-free", "--mode", "target", "--format", "epub"])
    assert res_ok.exit_code == 0


def test_dotenv_autoload_and_clean_missing_api_key_error(tmp_path: Path, monkeypatch) -> None:
    import os

    from eoat.config import load_dotenv

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("KEEP_EXISTING", "from_shell")

    runner = CliRunner()
    assert runner.invoke(app, ["init", "-s", "ru", "-t", "en"]).exit_code == 0
    ProjectStore(tmp_path).save_segments(_book_segments()[:1])

    # Missing API key exits cleanly with exit_code=1, friendly tip, and no Python traceback.
    res_missing = runner.invoke(
        app,
        ["translate", "--backend", "openrouter", "--model", "google/gemini-3.8-flash", "--force", "--yes"],
    )
    assert res_missing.exit_code == 1
    assert "Error:" in res_missing.stdout
    assert "OPENROUTER_API_KEY" in res_missing.stdout
    assert ".env" in res_missing.stdout
    assert "Traceback" not in res_missing.stdout

    # `.env` auto-loads on CLI startup and respects comments/quotes without overwriting exported vars.
    (tmp_path / ".env").write_text(
        '# secret key\nOPENROUTER_API_KEY="sk-or-from-dotenv"\nexport KEEP_EXISTING="override"\n',
        encoding="utf-8",
    )
    loaded = load_dotenv(tmp_path)
    assert loaded == ["OPENROUTER_API_KEY"]
    assert os.environ["OPENROUTER_API_KEY"] == "sk-or-from-dotenv"
    assert os.environ["KEEP_EXISTING"] == "from_shell"
