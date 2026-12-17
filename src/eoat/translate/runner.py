"""Resumable translation runner, glossary builder, and backend factory."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from eoat.config import ProjectConfig, format_lang_prompt
from eoat.cost import (
    BudgetExceededError,
    PreflightReport,
    build_preflight_report,
    estimate_tokens,
    resolve_openrouter_base_url,
    validate_base_url,
)
from eoat.store import GlossaryEntry, ProjectStore, Segment
from eoat.translate.base import (
    BatchTranslationResult,
    PartialBatchError,
    Translator,
    chunk_segments,
)
from eoat.translate.cloud_legacy import CommercialMTTranslator
from eoat.translate.ctranslate2_mt import CTranslate2Translator
from eoat.translate.gemini import GeminiTranslator
from eoat.translate.glossary_miner import GlossaryStrategy, build_glossary_chunks
from eoat.translate.openai_compat import OpenAICompatTranslator

_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)
_DEFAULT_LOCAL_BASE_URL = "http://localhost:8080/v1"


def _resolve_translate_base_url(
    backend: str,
    config_base_url: str,
    base_url_override: str | None = None,
) -> str:
    cleaned_config = (config_base_url or "").strip().rstrip("/")
    if backend == "openrouter":
        # OpenRouter only overrides via CLI `--base-url` or EOAT_OPENROUTER_BASE_URL,
        # never `config.translate.base_url` meant for `llama-server` / `openai-compatible`.
        return resolve_openrouter_base_url(base_url_override or None)
    if backend == "openai-compatible":
        configured = (
            cleaned_config
            if cleaned_config and cleaned_config != _DEFAULT_LOCAL_BASE_URL
            else ""
        )
        raw = (base_url_override or configured or "").strip()
        return validate_base_url(raw) if raw else ""
    raw = (base_url_override or cleaned_config or "").strip()
    return validate_base_url(raw) if raw else ""


def create_translator(
    config: ProjectConfig,
    *,
    backend_override: str | None = None,
    model_override: str | None = None,
    base_url_override: str | None = None,
    api_key_env_override: str | None = None,
    timeout_override: float | None = None,
    on_warning: Callable[[str], None] | None = None,
    on_trace: Callable[[str], None] | None = None,
    http_client: httpx.Client | None = None,
) -> Translator:
    """Instantiate the configured translation backend."""
    tcfg = config.translate
    backend = backend_override or tcfg.backend
    model = model_override if model_override is not None else tcfg.model
    timeout = timeout_override if timeout_override is not None else tcfg.timeout_seconds
    api_key_env = api_key_env_override if api_key_env_override is not None else tcfg.api_key_env

    if backend == "llama-server":
        return OpenAICompatTranslator(
            backend_name="llama-server",
            base_url=_resolve_translate_base_url(backend, tcfg.base_url, base_url_override),
            model=model,
            api_key=os.environ.get(api_key_env, "") if api_key_env else "",
            framing=tcfg.framing,
            reasoning_budget=tcfg.reasoning_budget,
            temperature=tcfg.temperature,
            system_prompt=tcfg.system_prompt,
            timeout_seconds=timeout,
            http_client=http_client,
            on_warning=on_warning,
            on_trace=on_trace,
        )
    if backend == "openrouter":
        # Never inherit `tcfg.api_key_env` meant for `llama-server` / `openai-compatible` gateways.
        env_name = api_key_env_override or "OPENROUTER_API_KEY"
        api_key = os.environ.get(env_name, "")
        if not api_key:
            raise RuntimeError(
                f"{env_name} environment variable is required when using OpenRouter."
            )
        return OpenAICompatTranslator(
            backend_name="openrouter",
            base_url=_resolve_translate_base_url(backend, tcfg.base_url, base_url_override),
            model=model,
            api_key=api_key,
            framing=tcfg.framing,
            reasoning_budget=tcfg.reasoning_budget,
            temperature=tcfg.temperature,
            system_prompt=tcfg.system_prompt,
            timeout_seconds=timeout,
            http_client=http_client,
            on_warning=on_warning,
            on_trace=on_trace,
        )
    if backend == "openai-compatible":
        resolved_base_url = _resolve_translate_base_url(backend, tcfg.base_url, base_url_override)
        if not resolved_base_url:
            raise RuntimeError(
                "Specify `--base-url` (or `translate.base_url` in `eoat.toml`) when using `openai-compatible`."
            )
        env_name = api_key_env or "OPENAI_API_KEY"
        api_key = os.environ.get(env_name, "")
        if not api_key:
            raise RuntimeError(
                f"{env_name} environment variable is required when using `openai-compatible` "
                "(or set `--api-key-env` / `translate.api_key_env`)."
            )
        return OpenAICompatTranslator(
            backend_name="openai-compatible",
            base_url=resolved_base_url,
            model=model,
            api_key=api_key,
            framing=tcfg.framing,
            reasoning_budget=tcfg.reasoning_budget,
            temperature=tcfg.temperature,
            system_prompt=tcfg.system_prompt,
            timeout_seconds=timeout,
            http_client=http_client,
            on_warning=on_warning,
            on_trace=on_trace,
        )
    if backend == "gemini":
        return GeminiTranslator(
            model=model,
            framing=tcfg.framing,
            temperature=tcfg.temperature,
            system_prompt=tcfg.system_prompt,
            timeout_seconds=timeout,
        )
    if backend == "ctranslate2":
        return CTranslate2Translator(model=model)
    if backend in {"cloud-translate", "aws-translate", "deepl"}:
        return CommercialMTTranslator(backend=backend)
    raise ValueError(f"Unknown translation backend: {backend}")


def parse_chapter_selection(spec: str | None) -> set[int] | None:
    """Parse chapter selector like `'1'`, `'1,3'`, or `'1-5'` into chapter indices."""
    if not spec or not spec.strip():
        return None
    selected: set[int] = set()
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            start_s, end_s = token.split("-", 1)
            start_i, end_i = int(start_s.strip()), int(end_s.strip())
            lo, hi = min(start_i, end_i), max(start_i, end_i)
            selected.update(range(lo, hi + 1))
        else:
            selected.add(int(token))
    return selected


def _filter_pending_segments(
    segments: list[Segment],
    *,
    force: bool,
    chapter_filter: set[int] | None,
) -> list[Segment]:
    pending = segments if force else [s for s in segments if not s.target]
    if chapter_filter is not None:
        pending = [s for s in pending if s.chapter_index in chapter_filter]
    return pending


def preflight_translation(
    segments: list[Segment],
    config: ProjectConfig,
    *,
    backend: str,
    model: str,
    force: bool = False,
    chapter_filter: set[int] | None = None,
    max_cost_usd: float | None = None,
    base_url_override: str | None = None,
    api_key_env_override: str | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[list[Segment], PreflightReport]:
    """Compute pending segments and preflight token/cost report."""
    pending = _filter_pending_segments(segments, force=force, chapter_filter=chapter_filter)
    source_chars = sum(len(s.source) for s in pending)
    total_input_tokens = sum(estimate_tokens(s.source) for s in pending)
    # Account roughly for framing + system/glossary overhead (~15%) and ~1.1x target tokens.
    est_in = int(total_input_tokens * 1.15) if pending else 0
    est_out = int(total_input_tokens * 1.1) if pending else 0

    resolved_base_url: str | None = None
    api_key = ""
    if backend in {"openrouter", "openai-compatible"}:
        resolved_base_url = _resolve_translate_base_url(
            backend, config.translate.base_url, base_url_override
        )
        env_name = (
            (api_key_env_override or "OPENROUTER_API_KEY")
            if backend == "openrouter"
            else (api_key_env_override or config.translate.api_key_env or "OPENAI_API_KEY")
        )
        api_key = os.environ.get(env_name, "")

    report = build_preflight_report(
        stage="translate",
        backend=backend,
        model=model or config.translate.model,
        item_label=f"segments ({source_chars:,} chars)",
        item_count=len(pending),
        estimated_input_tokens=est_in,
        estimated_output_tokens=est_out,
        reasoning_budget=config.translate.reasoning_budget,
        max_cost_usd=max_cost_usd,
        base_url=resolved_base_url,
        api_key=api_key,
        http_client=http_client,
    )
    return pending, report


def _apply_batch_result(
    batch: list[Segment],
    result: BatchTranslationResult,
    *,
    seg_by_id: dict[str, Segment],
    target_lang: str,
    backend_name: str,
    run_state,
) -> float:
    batch_cost = result.cost_usd or 0.0
    run_state.total_cost_usd += batch_cost
    run_state.total_input_tokens += result.input_tokens
    run_state.total_output_tokens += result.output_tokens

    done_count = max(1, len(result.translations))
    per_seg_in = result.input_tokens // done_count
    per_seg_out = result.output_tokens // done_count
    per_seg_cost = (batch_cost / done_count) if result.cost_usd is not None else None

    for seg in batch:
        translated = result.translations.get(seg.id)
        if translated is not None:
            target_seg = seg_by_id[seg.id]
            target_seg.target = translated
            target_seg.target_lang = target_lang
            target_seg.backend = backend_name
            target_seg.model = result.model
            target_seg.input_tokens = per_seg_in
            target_seg.output_tokens = per_seg_out
            target_seg.cost_usd = per_seg_cost
    return batch_cost


def run_translation(
    store: ProjectStore,
    config: ProjectConfig,
    translator: Translator,
    *,
    force: bool = False,
    chapter_filter: set[int] | None = None,
    max_batches: int | None = None,
    max_cost_usd: float | None = None,
    on_batch: Callable[[int, int, float], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
) -> tuple[list[Segment], float]:
    """Translate pending segments in batches, checkpointing after every batch."""
    segments = store.load_segments()
    if not segments:
        raise RuntimeError("No segments found in `.eoat/segments.jsonl`. Run `eoat ingest` first.")

    glossary = store.load_glossary()
    run_state = store.load_run_state()
    run_cost = 0.0
    warn_fn = on_warning or getattr(translator, "on_warning", None)
    warned_unmetered = False

    pending = _filter_pending_segments(segments, force=force, chapter_filter=chapter_filter)
    if not pending:
        return segments, 0.0

    batches = chunk_segments(
        pending,
        context_budget_chars=config.translate.context_budget_chars,
        max_segments_per_batch=config.translate.max_segments_per_batch,
    )
    if max_batches is not None:
        batches = batches[:max_batches]
    seg_by_id = {seg.id: seg for seg in segments}
    any_saved = False

    try:
        for idx, batch in enumerate(batches, start=1):
            if max_cost_usd is not None and run_cost >= max_cost_usd:
                raise BudgetExceededError(
                    f"Halted before batch {idx}/{len(batches)}: run spend ${run_cost:.4f} "
                    f"reached `--max-cost` ${max_cost_usd:.4f}. Progress is checkpointed."
                )

            try:
                result = translator.translate_batch(
                    batch,
                    source_lang=config.source_lang,
                    target_lang=config.target_lang,
                    glossary=glossary,
                )
            except PartialBatchError as pbe:
                if (
                    max_cost_usd is not None
                    and pbe.partial_result.cost_usd is None
                    and not warned_unmetered
                    and warn_fn is not None
                ):
                    warned_unmetered = True
                    warn_fn(
                        f"{translator.backend_name} did not report token cost or catalog pricing; "
                        "`--max-cost` cannot meter this run."
                    )
                run_cost += _apply_batch_result(
                    batch,
                    pbe.partial_result,
                    seg_by_id=seg_by_id,
                    target_lang=config.target_lang,
                    backend_name=translator.backend_name,
                    run_state=run_state,
                )
                store.save_segments(segments)
                store.save_run_state(run_state)
                any_saved = True
                raise pbe.cause from pbe

            if (
                max_cost_usd is not None
                and result.cost_usd is None
                and not warned_unmetered
                and warn_fn is not None
            ):
                warned_unmetered = True
                warn_fn(
                    f"{translator.backend_name} did not report token cost or catalog pricing; "
                    "`--max-cost` cannot meter this run."
                )

            run_cost += _apply_batch_result(
                batch,
                result,
                seg_by_id=seg_by_id,
                target_lang=config.target_lang,
                backend_name=translator.backend_name,
                run_state=run_state,
            )

            # Checkpoint atomically after every batch so crashes/Ctrl+C never lose progress.
            store.save_segments(segments)
            store.save_run_state(run_state)
            any_saved = True

            if on_batch is not None:
                on_batch(idx, len(batches), run_cost)
    finally:
        if any_saved:
            run_state.runs += 1
            store.save_run_state(run_state)

    return segments, run_cost


@dataclass
class GlossaryRunResult:
    """Outcome of incremental glossary extraction (supports partial saves)."""

    entries: list[GlossaryEntry]
    chunks_completed: int
    total_chunks: int
    strategy: str = "auto"
    cost_usd: float = 0.0
    budget_exceeded: bool = False
    interrupted: bool = False
    error: str | None = None


def _parse_glossary_json(raw: str) -> list[GlossaryEntry]:
    match = _JSON_ARRAY_RE.search(raw)
    if not match:
        return []
    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []

    entries: list[GlossaryEntry] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        src = str(item.get("source_term", "")).strip()
        tgt = str(item.get("target_term", "")).strip()
        if src and tgt:
            entries.append(
                GlossaryEntry(
                    source_term=src,
                    target_term=tgt,
                    category=str(item.get("category", "term")),
                    notes=str(item.get("notes", "")),
                )
            )
    return entries


def run_glossary_extraction(
    segments: list[Segment],
    config: ProjectConfig,
    translator: Translator,
    *,
    store: ProjectStore | None = None,
    strategy: GlossaryStrategy = "auto",
    max_chars: int = 8000,
    chunk_chars: int = 1800,
    max_chunks: int | None = None,
    max_cost_usd: float | None = None,
    force: bool = False,
    on_chunk: Callable[[int, int, int], None] | None = None,
) -> GlossaryRunResult:
    """Incrementally extract glossary terms chunk-by-chunk, saving after every chunk.

    Supports skipping TOC/copyright boilerplate, mining whole-book candidates in Python,
    `--max-cost` spend guardrails, stopping early (`Ctrl+C`), and surviving mid-run errors.
    """
    if not hasattr(translator, "complete_raw"):
        raise RuntimeError(
            f"Glossary extraction requires an LLM backend (not `{translator.backend_name}`)."
        )

    chunks, resolved_strategy = build_glossary_chunks(
        segments,
        strategy=strategy,
        max_chars=max_chars,
        chunk_chars=chunk_chars,
        max_chunks=max_chunks,
    )
    entries: list[GlossaryEntry] = [] if (force or store is None) else store.load_glossary()
    seen: dict[str, GlossaryEntry] = {e.source_term.casefold(): e for e in entries}
    run_state = store.load_run_state() if store is not None else None
    run_cost = 0.0

    system_prompt = (
        "You build translation glossaries from book excerpts or mined candidate terms. "
        "Return ONLY a JSON array of up to 20 objects with keys: "
        '`source_term`, `target_term`, `category` (person|place|term), `notes`.'
    )

    chunks_completed = 0
    budget_exceeded = False
    interrupted = False
    error_msg: str | None = None

    for idx, chunk_text in enumerate(chunks, start=1):
        if max_cost_usd is not None and run_cost >= max_cost_usd:
            budget_exceeded = True
            break

        existing_hint = ""
        if entries:
            known = ", ".join(f"{e.source_term}={e.target_term}" for e in entries[:25])
            existing_hint = f"\nAlready known terms (skip duplicates unless clarifying): {known}\n"

        src_label = format_lang_prompt(config.source_lang)
        tgt_label = format_lang_prompt(config.target_lang)
        if resolved_strategy == "candidates":
            user_prompt = (
                f"Review these candidate terms mined across the {src_label} book. "
                f"Keep genuine character names, places, and key recurring domain terms (drop "
                f"ordinary common words) and give consistent {tgt_label} translations."
                f"{existing_hint}\nCandidates:\n{chunk_text}"
            )
        else:
            user_prompt = (
                f"Extract character names, places, and key recurring terms from this "
                f"{src_label} excerpt with consistent {tgt_label} translations."
                f"{existing_hint}\nExcerpt:\n{chunk_text}"
            )

        try:
            if hasattr(translator, "complete_raw_with_usage"):
                raw, in_tok, out_tok, chunk_cost = translator.complete_raw_with_usage(  # type: ignore[attr-defined]
                    system_prompt,
                    user_prompt,
                    max_tokens=1024,
                )
            else:
                raw = translator.complete_raw(  # type: ignore[attr-defined]
                    system_prompt,
                    user_prompt,
                    max_tokens=1024,
                )
                in_tok, out_tok, chunk_cost = 0, 0, None
        except KeyboardInterrupt:
            interrupted = True
            if store is not None:
                store.save_glossary(entries)
            break
        except Exception as exc:
            error_msg = str(exc)
            if store is not None:
                store.save_glossary(entries)
            break

        c_cost = chunk_cost or 0.0
        run_cost += c_cost
        if run_state is not None:
            run_state.total_cost_usd += c_cost
            run_state.total_input_tokens += in_tok
            run_state.total_output_tokens += out_tok

        for entry in _parse_glossary_json(raw):
            key = entry.source_term.casefold()
            if key not in seen:
                seen[key] = entry
                entries.append(entry)

        chunks_completed = idx
        if store is not None:
            store.save_glossary(entries)
            if run_state is not None:
                store.save_run_state(run_state)
        if on_chunk is not None:
            on_chunk(idx, len(chunks), len(entries))

    return GlossaryRunResult(
        entries=entries,
        chunks_completed=chunks_completed,
        total_chunks=len(chunks),
        strategy=resolved_strategy,
        cost_usd=run_cost,
        budget_exceeded=budget_exceeded,
        interrupted=interrupted,
        error=error_msg,
    )
