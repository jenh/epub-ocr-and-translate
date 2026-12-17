"""EOAT v2 CLI: local-first OCR, translation, publishing, and dataset toolkit."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn
from rich.table import Table

from eoat import __version__
from eoat.build import build_epub, build_typst_pdf
from eoat.build.epub_builder import write_chapter_markdown
from eoat.config import (
    DEFAULT_CONFIG_FILENAME,
    ProjectConfig,
    load_config,
    load_dotenv,
    render_default_toml,
)
from eoat.cost import (
    BudgetExceededError,
    PreflightReport,
    build_preflight_report,
    is_local_backend,
    list_models,
    resolve_openrouter_base_url,
    validate_base_url,
)
from eoat.export import ExportFormat, export_dataset
from eoat.ingest.ocr import (
    ingest_document_resumable,
    inspect_pdf_pages,
    resolve_ocr_lang,
)
from eoat.ingest.tessdata import (
    detect_platform_install_hint,
    download_traineddata,
    find_missing_langs,
    inspect_tesseract,
    install_tesseract_binary,
    verify_tesseract_lang,
)
from eoat.store import ProjectStore
from eoat.translate.base import chunk_segments
from eoat.translate.glossary_miner import GlossaryStrategy, build_glossary_chunks
from eoat.translate.runner import (
    _resolve_translate_base_url,
    create_translator,
    parse_chapter_selection,
    preflight_translation,
    run_glossary_extraction,
    run_translation,
)

app = typer.Typer(
    name="eoat",
    help="Local-first OCR, LLM/MT translation, Typst/EPUB publishing, and eval dataset toolkit.",
    no_args_is_help=True,
)
console = Console()


def _open_store(run: str | None = None) -> ProjectStore:
    try:
        return ProjectStore(run_name=run)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


def _render_preflight(report: PreflightReport) -> None:
    cost_str = (
        f"${report.estimated_cost_usd:.4f} ({report.pricing_source})"
        if report.estimated_cost_usd is not None
        else f"Unknown ({report.pricing_source})"
    )
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_row("[bold]Stage[/bold]", report.stage)
    table.add_row("[bold]Backend / Model[/bold]", f"{report.backend} / {report.model}")
    table.add_row("[bold]Work[/bold]", f"{report.item_count} {report.item_label}")
    table.add_row(
        "[bold]Est. Tokens[/bold]",
        f"{report.estimated_input_tokens:,} in / {report.estimated_output_tokens:,} out",
    )
    table.add_row("[bold]Est. Cost[/bold]", cost_str)
    if report.max_cost_usd is not None:
        table.add_row("[bold]Max Cost[/bold]", f"${report.max_cost_usd:.4f}")
    console.print(Panel(table, title="EOAT Preflight", border_style="cyan"))

    for warning in report.warnings:
        console.print(f"[yellow]Warning:[/yellow] {warning}")


def _confirm_if_paid(
    report: PreflightReport,
    *,
    confirm_above_usd: float,
    yes: bool,
    dry_run: bool,
) -> bool:
    _render_preflight(report)
    if dry_run:
        console.print(
            "[cyan]Dry run complete; no inference API calls or project writes performed "
            "(model pricing catalog may be fetched/cached).[/cyan]"
        )
        return False
    known_free = report.pricing_source == "openrouter-free" or (
        report.estimated_cost_usd == 0.0 and report.backend == "openrouter"
    )
    if yes or is_local_backend(report.backend) or known_free:
        return True
    needs_confirm = report.estimated_cost_usd is None or report.estimated_cost_usd >= confirm_above_usd
    if not needs_confirm:
        return True
    return typer.confirm("Proceed with paid API calls?", default=False)


def _ensure_tesseract_ready(
    ocr_lang: str,
    *,
    auto_install: bool = False,
    allow_prompt: bool = False,
    verify_smoke: bool = False,
    strict: bool = False,
) -> bool:
    """Check Tesseract binary + language packs, install if requested, and verify OCR works."""
    installed, sys_dir, available = inspect_tesseract()
    if not installed:
        install_hint, install_cmd = detect_platform_install_hint()
        should_install = (auto_install and install_cmd is not None) or (
            allow_prompt
            and install_cmd is not None
            and typer.confirm(
                f"Tesseract OCR binary not found. Install via `{install_hint}` now?",
                default=True,
            )
        )
        if should_install:
            console.print(f"[cyan]Installing Tesseract via `{install_hint}`...[/cyan]")
            if install_tesseract_binary():
                installed, sys_dir, available = inspect_tesseract()
            else:
                console.print("[red]Tesseract install failed.[/red]")
        if not installed:
            console.print(
                f"[{'red' if strict else 'yellow'}]Note:[/] Tesseract OCR is not installed "
                f"(needed only for scanned PDFs). {install_hint}"
            )
            return False

    missing = find_missing_langs(ocr_lang, available)
    if missing:
        should_dl = auto_install or (
            allow_prompt
            and typer.confirm(
                f"Tesseract language pack(s) {missing} missing. Download lightweight tessdata_fast file(s) now?",
                default=True,
            )
        )
        if should_dl:
            for code in missing:
                try:
                    with console.status(f"Downloading {code}.traineddata..."):
                        dest = download_traineddata(code, system_tessdata_dir=sys_dir)
                    console.print(f"[green]Installed Tesseract language pack:[/green] {dest}")
                except Exception as exc:
                    console.print(f"[red]Failed downloading {code}.traineddata:[/red] {exc}")
                    return False
        else:
            console.print(
                f"[{'red' if strict else 'yellow'}]Tesseract language pack(s) {missing} not installed.[/] "
                "Run `eoat init --install-ocr` or re-run `eoat ingest` interactively to download."
            )
            return False

    if verify_smoke:
        ok, detail = verify_tesseract_lang(ocr_lang)
        if not ok:
            console.print(
                f"[{'red' if strict else 'yellow'}]Tesseract verification failed for '{ocr_lang}':[/] {detail}"
            )
            return False
        console.print(f"[green]Verified Tesseract OCR ready for '{ocr_lang}'.[/green]")

    return True


def _fail_cleanly(exc: BaseException) -> None:
    msg = str(exc)
    console.print(f"[red]Error:[/red] {msg}")
    if "API_KEY" in msg or "environment variable" in msg:
        console.print(
            "[dim]Tip: Put your key (e.g. `OPENROUTER_API_KEY=...`, `OPENAI_API_KEY=...`, or "
            "`GEMINI_API_KEY=...`) in a local `.env` file in this folder instead of keeping it in shell history.[/dim]"
        )
    raise typer.Exit(1) from exc


def _make_trace_logger(store: ProjectStore, *, verbose: bool):
    log_path = store.eoat_dir / "eoat.log"

    def _trace(message: str) -> None:
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = f"[{stamp}] {message}"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        if verbose:
            console.print(f"[dim]{line}[/dim]")

    return _trace


def _create_translator_or_exit(*args, **kwargs):
    try:
        return create_translator(*args, **kwargs)
    except (RuntimeError, ValueError) as exc:
        _fail_cleanly(exc)


@app.callback()
def main(
    version: bool = typer.Option(False, "--version", help="Show EOAT version and exit."),
) -> None:
    load_dotenv()
    if version:
        console.print(f"eoat {__version__}")
        raise typer.Exit()


@app.command()
def init(
    source_lang: str = typer.Option("ru", "--source-lang", "-s", help="Source ISO language code."),
    target_lang: str = typer.Option("en", "--target-lang", "-t", help="Target ISO language code."),
    title: str = typer.Option("Untitled Book", "--title", help="Book title."),
    author: str = typer.Option("Unknown Author", "--author", help="Book author."),
    backend: str = typer.Option("llama-server", "--backend", "-b", help="Default translate backend."),
    model: str = typer.Option("", "--model", "-m", help="Default model ID (blank = active local model)."),
    install_ocr: bool | None = typer.Option(
        None,
        "--install-ocr/--no-install-ocr",
        help="Check/install Tesseract binary and source-language OCR pack now.",
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite existing eoat.toml."),
) -> None:
    """Create a starter `eoat.toml` configuration in the current directory."""
    dest = Path.cwd() / DEFAULT_CONFIG_FILENAME
    if dest.exists() and not force:
        console.print(f"[yellow]{dest.name} already exists.[/yellow] Use `--force` to overwrite.")
        raise typer.Exit(1)

    cfg = ProjectConfig(source_lang=source_lang, target_lang=target_lang)
    cfg.metadata.title = title
    cfg.metadata.author = author
    cfg.translate.backend = backend  # type: ignore[assignment]
    cfg.translate.model = model
    dest.write_text(render_default_toml(cfg), encoding="utf-8")
    ProjectStore().ensure_dir()
    console.print(f"[green]Initialized EOAT project:[/green] {dest}")

    if install_ocr is not False:
        resolved_lang = resolve_ocr_lang(cfg.ingest.ocr_lang, cfg.source_lang)
        _ensure_tesseract_ready(
            resolved_lang,
            auto_install=(install_ocr is True),
            allow_prompt=(install_ocr is None and sys.stdin.isatty()),
            verify_smoke=True,
            strict=False,
        )


@app.command()
def ingest(
    input_file: Path = typer.Argument(..., exists=True, readable=True, help="PDF, EPUB, MD, or TXT file."),
    backend: str | None = typer.Option(
        None,
        "--backend",
        "-b",
        help="Ingest backend: auto | pymupdf | tesseract | openrouter | openai-compatible | gemini",
    ),
    ocr_lang: str | None = typer.Option(
        None,
        "--ocr-lang",
        "-l",
        help="Tesseract language code (defaults to `auto`, mapped from `source_lang`).",
    ),
    preprocess: str | None = typer.Option(
        None,
        "--preprocess",
        help="Scan contrast/grayscale preprocessing before Tesseract: auto | on | off",
    ),
    vision_model: str | None = typer.Option(
        None,
        "--vision-model",
        help="Vision/multimodal model for OpenRouter, OpenAI-compatible, or Gemini OCR.",
    ),
    base_url: str | None = typer.Option(
        None, "--base-url", help="Base URL for `openai-compatible` (or custom OpenRouter) VLM OCR."
    ),
    api_key_env: str | None = typer.Option(
        None, "--api-key-env", help="Env var holding the API key for VLM OCR (e.g. OPENAI_API_KEY)."
    ),
    max_cost: float | None = typer.Option(
        None, "--max-cost", help="Hard cost limit in USD for paid OCR; keeps page checkpoints if exceeded."
    ),
    force: bool = typer.Option(
        False, "--force", help="Ignore page checkpoints and re-ingest from page 1."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Estimate pages/cost without running."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt for paid OCR."),
) -> None:
    """Ingest a PDF, EPUB, Markdown, or text file into `.eoat/segments.jsonl`."""
    config = load_config()
    store = ProjectStore()
    effective_backend = backend or config.ingest.backend
    effective_model = vision_model or config.ingest.vision_model
    effective_max_cost = max_cost if max_cost is not None else config.ingest.max_cost_usd
    resolved_lang = resolve_ocr_lang(ocr_lang or config.ingest.ocr_lang, config.source_lang)

    if input_file.suffix.lower() == ".pdf":
        inspection = inspect_pdf_pages(input_file, expected_lang=config.source_lang)
        pages_for_ocr = (
            inspection.total_pages
            if effective_backend in {"tesseract", "openrouter", "openai-compatible", "gemini"}
            else inspection.ocr_pages
        )
        is_paid_vlm = effective_backend in {"openrouter", "openai-compatible", "gemini"}
        est_in = pages_for_ocr * 1500 if is_paid_vlm else 0
        est_out = pages_for_ocr * 500 if is_paid_vlm else 0
        detail = (
            f"pages ({inspection.empty_pages} scanned, {inspection.garbled_pages} garbled "
            f"of {inspection.total_pages}; ocr_lang={resolved_lang})"
        )
        preflight_base_url: str | None = None
        preflight_api_key = ""
        try:
            if effective_backend == "openrouter":
                preflight_base_url = resolve_openrouter_base_url(base_url or None)
            elif effective_backend == "openai-compatible":
                raw_ingest_url = (base_url or config.ingest.base_url or "").strip()
                preflight_base_url = validate_base_url(raw_ingest_url) if raw_ingest_url else None
                env_name = api_key_env or config.ingest.api_key_env or "OPENAI_API_KEY"
                preflight_api_key = os.environ.get(env_name, "")
        except (RuntimeError, ValueError) as exc:
            _fail_cleanly(exc)
        display_model = effective_model or (
            f"(auto: native + tesseract[{resolved_lang}])"
            if effective_backend in {"auto", "tesseract", "pymupdf"}
            else "(unspecified)"
        )
        report = build_preflight_report(
            stage="ingest",
            backend=effective_backend,
            model=display_model,
            item_label=detail,
            item_count=inspection.total_pages,
            estimated_input_tokens=est_in,
            estimated_output_tokens=est_out,
            image_count=pages_for_ocr,
            max_cost_usd=effective_max_cost,
            base_url=preflight_base_url,
            api_key=preflight_api_key,
        )
        if not _confirm_if_paid(
            report,
            confirm_above_usd=config.translate.confirm_above_usd,
            yes=yes,
            dry_run=dry_run,
        ):
            raise typer.Exit()
        if inspection.garbled_pages > 0 and effective_backend == "auto":
            console.print(
                f"[cyan]Note:[/cyan] {inspection.garbled_pages} pages had garbled embedded text "
                "and will be automatically routed through OCR."
            )
        if pages_for_ocr > 0 and effective_backend in {"auto", "tesseract"}:
            ready = _ensure_tesseract_ready(
                resolved_lang,
                auto_install=yes,
                allow_prompt=sys.stdin.isatty(),
                verify_smoke=True,
                strict=True,
            )
            if not ready:
                raise typer.Exit(1)
    elif dry_run:
        console.print(f"[cyan]Dry run:[/cyan] would ingest {input_file.name} via {effective_backend}.")
        raise typer.Exit()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(f"Ingesting {input_file.name}", total=1)

        def _on_page(page_num: int, total: int, mode_label: str) -> None:
            progress.update(
                task,
                total=max(1, total),
                completed=page_num,
                description=f"Ingesting {input_file.name} ({mode_label})",
            )

        def _ingest_warn(msg: str) -> None:
            console.print(f"[yellow]Warning:[/yellow] {msg}")

        try:
            result = ingest_document_resumable(
                input_file,
                config,
                store=store,
                backend_override=backend,
                ocr_lang_override=ocr_lang,
                preprocess_override=preprocess,
                vision_model_override=vision_model,
                base_url_override=base_url,
                api_key_env_override=api_key_env,
                max_cost_usd=effective_max_cost,
                force=force,
                on_page=_on_page,
                on_warning=_ingest_warn,
            )
        except (RuntimeError, ValueError) as exc:
            progress.stop()
            _fail_cleanly(exc)

    if result.budget_exceeded:
        console.print(
            f"[yellow]Halted at page {result.pages_completed}/{result.total_pages}: "
            f"spend ${result.cost_usd:.4f} reached `--max-cost` ${effective_max_cost:.4f}.[/yellow] "
            "Page checkpoints saved; raise `--max-cost` and re-run `eoat ingest` to resume."
        )
        raise typer.Exit(2)

    if result.interrupted:
        console.print(
            f"[yellow]Stopped early at page {result.pages_completed}/{result.total_pages}.[/yellow] "
            "Page checkpoints saved; re-run `eoat ingest` to resume."
        )
        raise typer.Exit(0)

    if result.error:
        console.print(f"[red]Ingest stopped on error:[/red] {result.error}")
        if result.pages_completed > 0:
            console.print(
                f"[yellow]Saved {result.pages_completed}/{result.total_pages} page checkpoints;[/yellow] "
                "re-run `eoat ingest` to resume."
            )
        raise typer.Exit(1)

    chapters = len({seg.chapter_index for seg in result.segments})
    cost_note = f", cost: ${result.cost_usd:.4f}" if result.cost_usd > 0 else ""
    console.print(
        f"[green]Ingest complete:[/green] {len(result.segments)} segments across {chapters} sections "
        f"({result.ocr_pages} OCR'd{cost_note}) saved to {store.segments_path}"
    )
    if result.noisy_ocr_pages > 0:
        console.print(
            f"[yellow]Tip:[/yellow] {result.noisy_ocr_pages} OCR'd page(s) still look noisy/garbled. "
            "For archival fonts, italics, or ornate borders, try VLM OCR "
            "(`--backend openrouter --vision-model ... --max-cost ...` or `--backend gemini`)."
        )


@app.command()
def glossary(
    backend: str | None = typer.Option(None, "--backend", "-b", help="LLM backend."),
    model: str | None = typer.Option(None, "--model", "-m", help="Model ID."),
    base_url: str | None = typer.Option(None, "--base-url", help="OpenAI-compatible base URL."),
    api_key_env: str | None = typer.Option(
        None, "--api-key-env", help="Env var holding the API key (e.g. OPENAI_API_KEY)."
    ),
    strategy: GlossaryStrategy = typer.Option(
        "auto",
        "--strategy",
        help="Sampling strategy: auto | candidates | stratified | head",
    ),
    max_chars: int = typer.Option(8000, "--max-chars", help="Total sample character budget."),
    chunk_chars: int = typer.Option(
        1800, "--chunk-chars", help="Max characters per request chunk (smaller = faster/safer)."
    ),
    max_chunks: int | None = typer.Option(
        None, "--max-chunks", help="Optional cap on number of chunks to process."
    ),
    timeout: float | None = typer.Option(
        None, "--timeout", help="HTTP read timeout in seconds per request (default: 300)."
    ),
    max_cost: float | None = typer.Option(
        None, "--max-cost", help="Hard spend cap in USD before halting cleanly."
    ),
    run: str | None = typer.Option(
        None,
        "--run",
        help="Optional named A/B run (stores glossary & spend in `.eoat/runs/<name>/`).",
    ),
    force: bool = typer.Option(
        False, "--force", help="Replace existing glossary instead of merging new terms."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show estimate without calling backend."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
) -> None:
    """Extract recurring names and domain terms incrementally into `.eoat/glossary.json`."""
    config = load_config()
    store = _open_store(run)
    segments = store.load_segments()
    if not segments:
        console.print("[red]No segments found.[/red] Run `eoat ingest` first.")
        raise typer.Exit(1)

    chunks, resolved_strategy = build_glossary_chunks(
        segments,
        strategy=strategy,
        max_chars=max_chars,
        chunk_chars=chunk_chars,
        max_chunks=max_chunks,
    )
    sample_chars = sum(len(c) for c in chunks)
    effective_backend = backend or config.translate.backend
    effective_model = model if model is not None else config.translate.model
    effective_max_cost = max_cost if max_cost is not None else config.translate.max_cost_usd
    g_base_url: str | None = None
    g_api_key = ""
    if effective_backend in {"openrouter", "openai-compatible"}:
        try:
            g_base_url = (
                _resolve_translate_base_url(effective_backend, config.translate.base_url, base_url)
                or None
            )
        except (RuntimeError, ValueError) as exc:
            _fail_cleanly(exc)
        if effective_backend == "openai-compatible":
            env_name = api_key_env or config.translate.api_key_env or "OPENAI_API_KEY"
            g_api_key = os.environ.get(env_name, "")
    report = build_preflight_report(
        stage=f"glossary ({resolved_strategy})",
        backend=effective_backend,
        model=effective_model,
        item_label=f"chunks ({sample_chars:,} chars)",
        item_count=len(chunks),
        estimated_input_tokens=sample_chars // 3,
        estimated_output_tokens=len(chunks) * 350,
        reasoning_budget=config.translate.reasoning_budget,
        max_cost_usd=effective_max_cost,
        base_url=g_base_url,
        api_key=g_api_key,
    )
    if not _confirm_if_paid(
        report,
        confirm_above_usd=config.translate.confirm_above_usd,
        yes=yes,
        dry_run=dry_run,
    ):
        raise typer.Exit()

    def _warn(msg: str) -> None:
        console.print(f"[yellow]Warning:[/yellow] {msg}")

    translator = _create_translator_or_exit(
        config,
        backend_override=backend,
        model_override=model,
        base_url_override=base_url,
        api_key_env_override=api_key_env,
        timeout_override=timeout,
        on_warning=_warn,
    )
    console.print(
        f"[dim]Strategy: {resolved_strategy} (TOC/copyright skipped). "
        "Press Ctrl+C anytime to stop early and keep extracted terms.[/dim]"
    )

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(
            f"Glossary ({translator.model_name})",
            total=max(1, len(chunks)),
        )

        def _on_chunk(done_chunks: int, total_chunks: int, term_count: int) -> None:
            progress.update(
                task,
                total=total_chunks,
                completed=done_chunks,
                description=f"Glossary ({translator.model_name}) | {term_count} terms",
            )

        result = run_glossary_extraction(
            segments,
            config,
            translator,
            store=store,
            strategy=strategy,
            max_chars=max_chars,
            chunk_chars=chunk_chars,
            max_chunks=max_chunks,
            max_cost_usd=effective_max_cost,
            force=force,
            on_chunk=_on_chunk,
        )

    if result.budget_exceeded:
        console.print(
            f"[yellow]Halted at {result.chunks_completed}/{result.total_chunks} chunks: "
            f"spend ${result.cost_usd:.4f} reached `--max-cost` ${effective_max_cost:.4f}.[/yellow] "
            f"Saved {len(result.entries)} glossary entries to {store.glossary_path}"
        )
        raise typer.Exit(2)

    if result.interrupted:
        console.print(
            f"[yellow]Stopped early at {result.chunks_completed}/{result.total_chunks} chunks.[/yellow] "
            f"Saved {len(result.entries)} glossary entries to {store.glossary_path}"
        )
        raise typer.Exit(0)

    if result.error:
        console.print(f"[red]Glossary stopped on chunk error:[/red] {result.error}")
        if result.entries:
            console.print(
                f"[yellow]Preserved {len(result.entries)} glossary entries[/yellow] in {store.glossary_path} "
                f"({result.chunks_completed}/{result.total_chunks} chunks completed)."
            )
            raise typer.Exit(0)
        raise typer.Exit(1)

    console.print(
        f"[green]Saved {len(result.entries)} glossary entries[/green] "
        f"({result.chunks_completed}/{result.total_chunks} chunks, cost: ${result.cost_usd:.4f}) "
        f"to {store.glossary_path}"
    )


@app.command()
def translate(
    backend: str | None = typer.Option(
        None,
        "--backend",
        "-b",
        help="Backend: llama-server | openrouter | openai-compatible | gemini | ctranslate2 | cloud-translate | aws-translate | deepl",
    ),
    model: str | None = typer.Option(None, "--model", "-m", help="Model ID or CTranslate2 path."),
    base_url: str | None = typer.Option(None, "--base-url", help="Override OpenAI-compat URL."),
    api_key_env: str | None = typer.Option(
        None, "--api-key-env", help="Env var holding the API key (e.g. OPENAI_API_KEY)."
    ),
    framing: str | None = typer.Option(None, "--framing", help="Prompt framing: xml | json"),
    reasoning_budget: int | None = typer.Option(
        None, "--reasoning-budget", help="Thinking token budget (0 disables thinking)."
    ),
    context_budget: int | None = typer.Option(
        None, "--context-budget", help="Max source chars per batch."
    ),
    chapters: str | None = typer.Option(
        None, "--chapters", help="Optional chapter filter (e.g. '1', '1,3', '1-5')."
    ),
    max_batches: int | None = typer.Option(
        None, "--max-batches", help="Stop cleanly after N batches (resume anytime later)."
    ),
    timeout: float | None = typer.Option(
        None, "--timeout", help="HTTP read timeout in seconds per request (default: 300)."
    ),
    max_cost: float | None = typer.Option(
        None, "--max-cost", help="Hard spend cap in USD before halting cleanly."
    ),
    run: str | None = typer.Option(
        None,
        "--run",
        help="Optional named A/B run (stores state in `.eoat/runs/<name>/`, shares glossary & source).",
    ),
    force: bool = typer.Option(False, "--force", help="Re-translate already completed segments."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Estimate tokens/cost and exit."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt on paid runs."),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Print per-request HTTP traces (always saved to `.eoat/eoat.log`)."
    ),
) -> None:
    """Translate segments in `.eoat/segments.jsonl` (or `.eoat/runs/<name>/`) with checkpoints."""
    config = load_config()
    store = _open_store(run)
    segments = store.load_segments()
    if not segments:
        console.print("[red]No segments found.[/red] Run `eoat ingest` first.")
        raise typer.Exit(1)

    if framing is not None:
        config.translate.framing = framing  # type: ignore[assignment]
    if reasoning_budget is not None:
        config.translate.reasoning_budget = reasoning_budget
    if context_budget is not None:
        config.translate.context_budget_chars = context_budget

    try:
        chapter_filter = parse_chapter_selection(chapters)
    except ValueError as exc:
        console.print(f"[red]Invalid `--chapters` selector '{chapters}':[/red] {exc}")
        raise typer.Exit(1) from exc

    effective_backend = backend or config.translate.backend
    effective_model = model if model is not None else config.translate.model
    effective_max_cost = max_cost if max_cost is not None else config.translate.max_cost_usd

    if chapter_filter is not None and not any(
        s.chapter_index in chapter_filter for s in segments
    ):
        avail: dict[int, tuple[str, int]] = {}
        for s in segments:
            title_s, cnt = avail.get(s.chapter_index, (s.chapter_title or f"Section {s.chapter_index}", 0))
            avail[s.chapter_index] = (title_s, cnt + 1)
        preview = ", ".join(
            f"{idx} ({title_s[:30]}, {cnt} segs)" for idx, (title_s, cnt) in sorted(avail.items())[:8]
        )
        console.print(f"[red]No segments match `--chapters {chapters}`.[/red]")
        console.print(f"Available chapters/sections: {preview}")
        console.print("[dim]Tip: Omit `--chapters` to translate everything, or run `eoat status --chapters`.[/dim]")
        raise typer.Exit(1)

    try:
        pending, report = preflight_translation(
            segments,
            config,
            backend=effective_backend,
            model=effective_model,
            force=force,
            chapter_filter=chapter_filter,
            max_cost_usd=effective_max_cost,
            base_url_override=base_url,
            api_key_env_override=api_key_env,
        )
    except (RuntimeError, ValueError) as exc:
        _fail_cleanly(exc)
    if not pending:
        console.print("[green]All matching segments are already translated.[/green] Use `--force` to re-run.")
        raise typer.Exit()

    planned_batches = chunk_segments(
        pending,
        context_budget_chars=config.translate.context_budget_chars,
        max_segments_per_batch=config.translate.max_segments_per_batch,
    )
    if max_batches is not None:
        planned_batches = planned_batches[:max_batches]

    if not _confirm_if_paid(
        report,
        confirm_above_usd=config.translate.confirm_above_usd,
        yes=yes,
        dry_run=dry_run,
    ):
        raise typer.Exit()

    def _warn(msg: str) -> None:
        console.print(f"[yellow]Warning:[/yellow] {msg}")

    trace_fn = _make_trace_logger(store, verbose=verbose)
    translator = _create_translator_or_exit(
        config,
        backend_override=backend,
        model_override=model,
        base_url_override=base_url,
        api_key_env_override=api_key_env,
        timeout_override=timeout,
        on_warning=_warn,
        on_trace=trace_fn,
    )
    console.print(
        "[dim]Progress checkpoints after every batch. Press Ctrl+C anytime to pause and resume later.[/dim]"
    )

    try:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            task = progress.add_task(
                f"Translating ({translator.model_name})",
                total=max(1, len(planned_batches)),
            )

            def _update(batch_idx: int, total_batches: int, run_cost: float) -> None:
                progress.update(
                    task,
                    total=total_batches,
                    completed=batch_idx,
                    description=f"Translating ({translator.model_name}) | ${run_cost:.4f}",
                )

            updated, run_cost = run_translation(
                store,
                config,
                translator,
                force=force,
                chapter_filter=chapter_filter,
                max_batches=max_batches,
                max_cost_usd=effective_max_cost,
                on_batch=_update,
                on_warning=_warn,
            )
    except KeyboardInterrupt as exc:
        saved = store.load_segments()
        scoped_saved = [
            seg for seg in saved if chapter_filter is None or seg.chapter_index in chapter_filter
        ]
        done_now = sum(1 for seg in scoped_saved if seg.target)
        console.print(
            f"\n[yellow]Paused by user.[/yellow] {done_now}/{len(scoped_saved)} segments saved in "
            f"{store.segments_path}; re-run `eoat translate` to resume."
        )
        raise typer.Exit(0) from exc
    except BudgetExceededError as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        raise typer.Exit(2) from exc
    except Exception as exc:
        saved = store.load_segments()
        scoped_saved = [
            seg for seg in saved if chapter_filter is None or seg.chapter_index in chapter_filter
        ]
        done_now = sum(1 for seg in scoped_saved if seg.target)
        console.print(f"[red]Translation stopped on error:[/red] {exc}")
        console.print(
            f"[yellow]Saved {done_now}/{len(scoped_saved)} segments[/yellow] in {store.segments_path}; "
            "re-run `eoat translate` to resume."
        )
        raise typer.Exit(1) from exc

    scoped_updated = [
        seg for seg in updated if chapter_filter is None or seg.chapter_index in chapter_filter
    ]
    done = sum(1 for seg in scoped_updated if seg.target)
    scope_note = " in selected chapter(s)" if chapter_filter is not None else ""
    if done < len(scoped_updated):
        remaining = len(scoped_updated) - done
        console.print(
            f"[yellow]Translation paused/incomplete:[/yellow] {done}/{len(scoped_updated)} segments translated"
            f"{scope_note} ({remaining} remaining; run cost: ${run_cost:.4f}). Re-run `eoat translate` to finish."
        )
    else:
        console.print(
            f"[green]Translation complete:[/green] {done}/{len(scoped_updated)} segments translated"
            f"{scope_note} (run cost: ${run_cost:.4f})."
        )


@app.command()
def build(
    output_dir: Path | None = typer.Option(
        None, "--output-dir", "-o", help="Output directory (defaults to `dist/` or `dist/<run>/`)."
    ),
    fmt: str = typer.Option("both", "--format", "-f", help="Output format: epub | pdf | both"),
    mode: str = typer.Option("target", "--mode", "-m", help="Edition: target | source | bilingual"),
    layout: str | None = typer.Option(
        None, "--layout", help="Bilingual layout: interlinear | side-by-side"
    ),
    run: str | None = typer.Option(
        None, "--run", help="Build from named A/B run `.eoat/runs/<name>/`."
    ),
    allow_untranslated: bool = typer.Option(
        False,
        "--allow-untranslated",
        help="Allow building target/bilingual editions even when 0 segments are translated.",
    ),
    markdown_dir: Path | None = typer.Option(
        None, "--markdown-dir", help="Also emit editable per-chapter Markdown files."
    ),
) -> None:
    """Build EPUB3 and/or Typst PDF deliverables from `.eoat/segments.jsonl`."""
    config = load_config()
    if layout is not None:
        config.build.bilingual_layout = layout  # type: ignore[assignment]

    store = _open_store(run)
    segments = store.load_segments()
    if not segments:
        console.print("[red]No segments found.[/red] Run `eoat ingest` first.")
        raise typer.Exit(1)

    if mode in {"target", "bilingual"}:
        translated_count = sum(1 for s in segments if s.target)
        if translated_count == 0 and not allow_untranslated:
            run_label = f"run '{run}'" if run else "the default workspace"
            console.print(f"[red]No translated segments found in {run_label}.[/red]")
            if run is None:
                named_runs = store.list_runs()
                translated_runs = []
                for name in named_runs:
                    r_segs = ProjectStore(run_name=name).load_segments()
                    r_done = sum(1 for s in r_segs if s.target)
                    if r_done > 0:
                        translated_runs.append(f"{name} ({r_done}/{len(r_segs)})")
                if translated_runs:
                    console.print(
                        "Translated named runs found: "
                        + ", ".join(translated_runs)
                        + ". Pass `--run <name>` (e.g., `eoat build --run "
                        + translated_runs[0].split(" ", 1)[0]
                        + "`)."
                    )
                    raise typer.Exit(1)
            console.print("Run `eoat translate` first (or pass `--mode source` / `--allow-untranslated`).")
            raise typer.Exit(1)
        if 0 < translated_count < len(segments):
            console.print(
                f"[yellow]Note:[/yellow] {translated_count}/{len(segments)} segments translated; "
                "remaining segments will fall back to source text."
            )

    resolved_out_dir = output_dir if output_dir is not None else (Path("dist") / run if run else Path("dist"))
    slug = mode if mode != "target" else config.target_lang
    built_paths: list[Path] = []

    if fmt in {"pdf", "both"}:
        pdf_path = resolved_out_dir / f"book_{slug}.pdf"
        build_typst_pdf(segments, config, pdf_path, mode=mode)  # type: ignore[arg-type]
        built_paths.append(pdf_path)

    if fmt in {"epub", "both"}:
        epub_path = resolved_out_dir / f"book_{slug}.epub"
        build_epub(segments, config, epub_path, mode=mode)  # type: ignore[arg-type]
        built_paths.append(epub_path)

    if markdown_dir is not None:
        md_paths = write_chapter_markdown(segments, markdown_dir, mode=mode)  # type: ignore[arg-type]
        console.print(f"[green]Wrote {len(md_paths)} Markdown chapter files[/green] to {markdown_dir}")

    for path in built_paths:
        console.print(f"[green]Built:[/green] {path}")


@app.command("export")
def export_cmd(
    output_file: Path = typer.Argument(..., help="Destination dataset or XML/TMX file."),
    fmt: ExportFormat = typer.Option(
        "jsonl",
        "--format",
        "-f",
        help="Format: jsonl | chat-jsonl | golden-jsonl | json | csv | xml | tmx",
    ),
    min_chars: int = typer.Option(1, "--min-chars", help="Minimum source character length."),
    verified_only: bool = typer.Option(False, "--verified-only", help="Export only verified pairs."),
    include_untranslated: bool = typer.Option(
        False, "--include-untranslated", help="Include segments missing target translations."
    ),
    chapter: int | None = typer.Option(None, "--chapter", help="Filter to a single chapter index."),
    run: str | None = typer.Option(
        None, "--run", help="Export from named A/B run `.eoat/runs/<name>/`."
    ),
    prompt_template: str | None = typer.Option(
        None,
        "--prompt-template",
        help="Python format string with {source_lang}, {target_lang}, {source}, {chapter}.",
    ),
) -> None:
    """Export aligned segments to JSONL, golden eval prompts, chat tuning data, CSV, XML, or TMX."""
    config = load_config()
    store = _open_store(run)
    segments = store.load_segments()
    if not segments:
        console.print("[red]No segments found.[/red] Run `eoat ingest` first.")
        raise typer.Exit(1)

    kwargs = {}
    if prompt_template is not None:
        kwargs["prompt_template"] = prompt_template

    dest, count = export_dataset(
        segments,
        config,
        output_file,
        fmt=fmt,
        min_chars=min_chars,
        verified_only=verified_only,
        only_translated=not include_untranslated,
        chapter_index=chapter,
        **kwargs,
    )
    console.print(f"[green]Exported {count} records[/green] ({fmt}) to {dest}")


@app.command()
def status(
    chapters_detail: bool = typer.Option(
        False, "--chapters", help="Show per-chapter segment and translation counts."
    ),
    run: str | None = typer.Option(
        None, "--run", help="Inspect a specific named A/B run."
    ),
) -> None:
    """Show segment progress, glossary count, and cumulative token/cost spend."""
    config = load_config()
    store = _open_store(run)
    segments = store.load_segments()
    glossary_entries = store.load_glossary()
    run_state = store.load_run_state()

    translated = sum(1 for seg in segments if seg.target)
    chapters = len({seg.chapter_index for seg in segments})
    title_suffix = f" [run: {run}]" if run else ""
    table = Table(title=f"EOAT Status — {config.metadata.title}{title_suffix}")
    table.add_column("Metric", style="bold")
    table.add_column("Value")
    if run:
        table.add_row("Run", run)
    table.add_row("Languages", f"{config.source_lang} -> {config.target_lang}")
    table.add_row("Default Backend", f"{config.translate.backend} ({config.translate.model or 'auto'})")
    table.add_row("Chapters / Sections", str(chapters))
    table.add_row("Segments Translated", f"{translated} / {len(segments)}")
    table.add_row("Glossary Terms", str(len(glossary_entries)))
    table.add_row("Total Tokens", f"{run_state.total_input_tokens:,} in / {run_state.total_output_tokens:,} out")
    table.add_row("Cumulative Spend", f"${run_state.total_cost_usd:.4f}")
    console.print(table)

    if run is None:
        named_runs = store.list_runs()
        if named_runs:
            runs_table = Table(title="Named A/B Runs (.eoat/runs/)")
            runs_table.add_column("Run", style="bold")
            runs_table.add_column("Model(s)")
            runs_table.add_column("Translated", justify="right")
            runs_table.add_column("Tokens", justify="right")
            runs_table.add_column("Spend", justify="right")
            for name in named_runs:
                r_store = ProjectStore(run_name=name)
                r_segs = r_store.load_segments()
                r_state = r_store.load_run_state()
                r_done = sum(1 for s in r_segs if s.target)
                models = sorted({s.model for s in r_segs if s.model})
                model_str = ", ".join(models) if models else "-"
                runs_table.add_row(
                    name,
                    model_str[:40],
                    f"{r_done}/{len(r_segs)}",
                    f"{r_state.total_input_tokens:,}/{r_state.total_output_tokens:,}",
                    f"${r_state.total_cost_usd:.4f}",
                )
            console.print(runs_table)

    if chapters_detail and segments:
        ch_table = Table(title="Chapters / Sections")
        ch_table.add_column("Index", justify="right")
        ch_table.add_column("Title")
        ch_table.add_column("Translated", justify="right")
        grouped: dict[int, list] = {}
        for seg in segments:
            grouped.setdefault(seg.chapter_index, []).append(seg)
        for ch_idx in sorted(grouped):
            segs = grouped[ch_idx]
            done = sum(1 for s in segs if s.target)
            title_ch = segs[0].chapter_title or f"Section {ch_idx}"
            ch_table.add_row(str(ch_idx), title_ch[:60], f"{done}/{len(segs)}")
        console.print(ch_table)


@app.command()
def models(
    search: str = typer.Option("", "--search", "-q", help="Filter model IDs/names."),
    free: bool = typer.Option(False, "--free", help="Show only `$0` `:free` models."),
    vision: bool = typer.Option(False, "--vision", help="Show only image-capable (VLM OCR) models."),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help="Optional OpenAI-compatible API base URL (defaults to OpenRouter / EOAT_OPENROUTER_BASE_URL).",
    ),
    api_key_env: str | None = typer.Option(
        None, "--api-key-env", help="Optional env var name if the `/models` endpoint requires Bearer auth."
    ),
    limit: int = typer.Option(30, "--limit", "-n", help="Max rows to display."),
    refresh: bool = typer.Option(False, "--refresh", help="Bypass 24h cache and fetch fresh list."),
) -> None:
    """List OpenRouter or custom OpenAI-compatible models with live token pricing and vision support."""
    api_key = ""
    if api_key_env:
        api_key = os.environ.get(api_key_env, "")
        if not api_key:
            _fail_cleanly(
                RuntimeError(f"{api_key_env} environment variable is not set (passed via `--api-key-env`).")
            )
    try:
        items = list_models(
            base_url=base_url,
            api_key=api_key,
            search=search,
            free_only=free,
            vision_only=vision,
            refresh=refresh,
        )
    except (RuntimeError, ValueError) as exc:
        _fail_cleanly(exc)

    label = f"Models ({base_url})" if base_url else "OpenRouter Models"
    if not items:
        console.print(f"[yellow]No matching {label.lower()} found.[/yellow]")
        raise typer.Exit(0)

    shown = items[: max(1, limit)]
    table = Table(title=f"{label} ({len(shown)} of {len(items)} matching)")
    table.add_column("Model ID", style="cyan", no_wrap=True)
    table.add_column("Input", style="dim")
    table.add_column("Context", justify="right")
    table.add_column("In $/1M", justify="right")
    table.add_column("Out $/1M", justify="right")
    for m in shown:
        if m.is_free:
            in_str = "[green]FREE[/green]"
            out_str = "[green]FREE[/green]"
        else:
            in_str = f"${m.prompt_per_million:.3f}" if m.prompt_per_million is not None else "-"
            out_str = f"${m.completion_per_million:.3f}" if m.completion_per_million is not None else "-"
        ctx_str = f"{m.context_length:,}" if m.context_length else "-"
        mods = ", ".join(m.input_modalities) if m.input_modalities else "text"
        table.add_row(m.id, mods, ctx_str, in_str, out_str)
    console.print(table)
    if len(items) > len(shown):
        console.print(
            f"[dim]Showing first {len(shown)} results. Refine with `--search`, `--free`, `--vision`, or `--limit`.[/dim]"
        )
