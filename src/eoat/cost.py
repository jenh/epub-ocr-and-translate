"""Token estimation, live OpenRouter pricing lookup, and spend guardrails."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
CACHE_TTL_SECONDS = 86_400


@dataclass(frozen=True)
class ModelPricing:
    """Per-token pricing in USD."""

    prompt_per_token: float
    completion_per_token: float
    image_per_unit: float = 0.0
    source: str = "unknown"
    input_modalities: tuple[str, ...] = ()

    @property
    def is_free(self) -> bool:
        return (
            self.prompt_per_token == 0.0
            and self.completion_per_token == 0.0
            and self.image_per_unit == 0.0
        )


@dataclass
class PreflightReport:
    """Preflight volume, cost, and risk assessment before executing a stage."""

    stage: str
    backend: str
    model: str
    item_label: str
    item_count: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    estimated_cost_usd: float | None
    pricing_source: str
    max_cost_usd: float | None = None
    warnings: list[str] = field(default_factory=list)


class BudgetExceededError(RuntimeError):
    """Raised cleanly before a batch if cumulative spend meets or exceeds `--max-cost`."""


def estimate_tokens(text: str) -> int:
    """Estimate token count conservatively across Latin and non-Latin UTF-8 scripts."""
    if not text:
        return 0
    utf8_bytes = len(text.encode("utf-8"))
    return max(1, int(utf8_bytes / 3.2))


def is_local_backend(backend: str) -> bool:
    return backend in {"llama-server", "ctranslate2", "pymupdf", "tesseract", "auto"}


def looks_like_reasoning_model(model: str) -> bool:
    lowered = model.lower()
    markers = ("thinking", "reason", "qwq", "deepseek-r1", "/o1", "/o3", "/o4", "o1-", "o3-", "o4-")
    return any(marker in lowered for marker in markers)


@dataclass(frozen=True)
class OpenRouterModelInfo:
    """Summary entry from OpenRouter `/api/v1/models` for CLI discovery."""

    id: str
    name: str
    context_length: int | None
    prompt_per_million: float
    completion_per_million: float
    input_modalities: tuple[str, ...] = ()

    @property
    def is_free(self) -> bool:
        return self.id.endswith(":free") or (
            self.prompt_per_million == 0.0 and self.completion_per_million == 0.0
        )

    @property
    def supports_image(self) -> bool:
        return "image" in self.input_modalities


def _default_cache_path() -> Path:
    cache_root = os.environ.get("EOAT_CACHE_DIR")
    base = Path(cache_root) if cache_root else (Path.home() / ".cache" / "eoat")
    return base / "openrouter_models.json"


def _load_openrouter_catalog(
    *,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
    raise_on_error: bool = False,
) -> list[dict] | None:
    """Return raw model dicts from OpenRouter cache or `/api/v1/models`."""
    cache_file = cache_path or _default_cache_path()
    if cache_file.exists() and ttl_seconds > 0:
        age = time.time() - cache_file.stat().st_mtime
        if age <= ttl_seconds:
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                candidate_data = cached.get("data", [])
                # Ignore tiny mock/corrupt default caches (< 10 entries) so real CLI runs self-heal.
                if cache_path is not None or len(candidate_data) >= 10:
                    return candidate_data
            except (OSError, json.JSONDecodeError):
                pass

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(OPENROUTER_MODELS_URL)
        resp.raise_for_status()
        payload = resp.json()
        models_data = payload.get("data", [])
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass
        return models_data
    except httpx.HTTPError as exc:
        if raise_on_error:
            raise RuntimeError(f"Could not fetch OpenRouter model catalog: {exc}") from exc
        return None
    finally:
        if owns_client:
            http.close()


def _parse_model_pricing(entry: dict) -> ModelPricing | None:
    pricing = entry.get("pricing") or {}
    arch = entry.get("architecture") or {}
    raw_mods = arch.get("input_modalities") or []
    modalities = tuple(str(m).lower() for m in raw_mods if m)
    try:
        prompt_pt = float(pricing.get("prompt") or 0.0)
        completion_pt = float(pricing.get("completion") or 0.0)
        image_pu = float(pricing.get("image") or 0.0)
        return ModelPricing(
            prompt_per_token=max(0.0, prompt_pt),
            completion_per_token=max(0.0, completion_pt),
            image_per_unit=max(0.0, image_pu),
            source="openrouter-live",
            input_modalities=modalities,
        )
    except (TypeError, ValueError):
        return None


def list_openrouter_models(
    *,
    search: str = "",
    free_only: bool = False,
    vision_only: bool = False,
    refresh: bool = False,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
) -> list[OpenRouterModelInfo]:
    """Query OpenRouter models with optional search, `:free`, and image-input filters."""
    models_data = _load_openrouter_catalog(
        client=client,
        cache_path=cache_path,
        ttl_seconds=0 if refresh else CACHE_TTL_SECONDS,
        raise_on_error=True,
    )
    needle = search.strip().lower()
    results: list[OpenRouterModelInfo] = []
    for entry in models_data or []:
        mid = str(entry.get("id") or "")
        if not mid:
            continue
        parsed = _parse_model_pricing(entry)
        if parsed is None:
            continue
        name = str(entry.get("name") or mid)
        ctx_raw = entry.get("context_length")
        ctx_len = int(ctx_raw) if isinstance(ctx_raw, int) else None
        info = OpenRouterModelInfo(
            id=mid,
            name=name,
            context_length=ctx_len,
            prompt_per_million=parsed.prompt_per_token * 1_000_000,
            completion_per_million=parsed.completion_per_token * 1_000_000,
            input_modalities=parsed.input_modalities,
        )
        if free_only and not info.is_free:
            continue
        if vision_only and not info.supports_image:
            continue
        if needle and needle not in mid.lower() and needle not in name.lower():
            continue
        results.append(info)
    results.sort(key=lambda m: (0 if m.is_free else 1, m.prompt_per_million, m.id))
    return results


def fetch_openrouter_pricing(
    model: str,
    *,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> ModelPricing | None:
    """Look up live per-token pricing for an OpenRouter model, with 24h local cache."""
    if model.endswith(":free"):
        return ModelPricing(0.0, 0.0, 0.0, source="openrouter-free")

    models_data = _load_openrouter_catalog(
        client=client,
        cache_path=cache_path,
        ttl_seconds=ttl_seconds,
        raise_on_error=False,
    )
    for entry in models_data or []:
        if entry.get("id") == model:
            return _parse_model_pricing(entry)
    return None


def extract_openrouter_usage(
    raw_response: dict,
    pricing: ModelPricing | None = None,
    *,
    image_count: int = 0,
) -> tuple[int, int, float | None]:
    """Extract `(prompt_tokens, completion_tokens, cost_usd)` from an OpenRouter response."""
    usage = raw_response.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or 0)
    if isinstance(usage.get("cost"), (int, float)):
        return in_tok, out_tok, float(usage["cost"])
    if pricing is not None:
        return (
            in_tok,
            out_tok,
            in_tok * pricing.prompt_per_token
            + out_tok * pricing.completion_per_token
            + image_count * pricing.image_per_unit,
        )
    return in_tok, out_tok, None


def build_preflight_report(
    *,
    stage: str,
    backend: str,
    model: str,
    item_label: str,
    item_count: int,
    estimated_input_tokens: int,
    estimated_output_tokens: int,
    reasoning_budget: int = 0,
    image_count: int = 0,
    max_cost_usd: float | None = None,
    http_client: httpx.Client | None = None,
    cache_path: Path | None = None,
) -> PreflightReport:
    """Compute volume, cost estimate, and risk warnings for any pipeline stage."""
    warnings: list[str] = []

    if is_local_backend(backend):
        return PreflightReport(
            stage=stage,
            backend=backend,
            model=model or "(local active)",
            item_label=item_label,
            item_count=item_count,
            estimated_input_tokens=estimated_input_tokens,
            estimated_output_tokens=estimated_output_tokens,
            estimated_cost_usd=0.0,
            pricing_source="local",
            max_cost_usd=max_cost_usd,
            warnings=warnings,
        )

    if image_count >= 50 and backend in {"openrouter", "gemini"}:
        warnings.append(
            f"Vision/multimodal OCR across {image_count} pages can consume substantial tokens. "
            "Consider `pymupdf` or `tesseract` for clean text or standard scans."
        )

    if looks_like_reasoning_model(model) and reasoning_budget == 0:
        warnings.append(
            f"Model '{model}' appears to be a reasoning model; hidden thinking tokens may "
            "multiply cost significantly if the provider ignores reasoning caps."
        )
    elif reasoning_budget > 0:
        warnings.append(
            f"Reasoning budget is set to {reasoning_budget} tokens; hidden thinking tokens "
            "will add to completion cost."
        )

    pricing: ModelPricing | None = None
    if backend == "openrouter" and model:
        pricing = fetch_openrouter_pricing(
            model,
            client=http_client,
            cache_path=cache_path,
        )

    if pricing is not None:
        if (
            stage == "ingest"
            and image_count > 0
            and pricing.input_modalities
            and "image" not in pricing.input_modalities
        ):
            warnings.append(
                f"Model '{model}' only accepts {', '.join(pricing.input_modalities)} input "
                "on OpenRouter (no image support). Try a vision model like "
                "`nvidia/nemotron-3.5-super-vl:free`, `google/gemini-3.5-flash-lite`, or `google/gemini-3.8-flash`."
            )
        est_cost = (
            estimated_input_tokens * pricing.prompt_per_token
            + estimated_output_tokens * pricing.completion_per_token
            + image_count * pricing.image_per_unit
        )
        return PreflightReport(
            stage=stage,
            backend=backend,
            model=model,
            item_label=item_label,
            item_count=item_count,
            estimated_input_tokens=estimated_input_tokens,
            estimated_output_tokens=estimated_output_tokens,
            estimated_cost_usd=round(est_cost, 6),
            pricing_source=pricing.source,
            max_cost_usd=max_cost_usd,
            warnings=warnings,
        )

    if max_cost_usd is not None:
        warnings.append(
            f"Exact live pricing unavailable for {backend}/{model or 'default'}; "
            f"actual spend depends on provider rates (capped at `--max-cost` ${max_cost_usd:.4f})."
        )
    else:
        warnings.append(
            f"Exact live pricing unavailable for {backend}/{model or 'default'}; "
            "actual spend depends on provider rates. Use `--max-cost` to cap spend."
        )
    return PreflightReport(
        stage=stage,
        backend=backend,
        model=model or "(default)",
        item_label=item_label,
        item_count=item_count,
        estimated_input_tokens=estimated_input_tokens,
        estimated_output_tokens=estimated_output_tokens,
        estimated_cost_usd=None,
        pricing_source="unpriced-paid",
        max_cost_usd=max_cost_usd,
        warnings=warnings,
    )
