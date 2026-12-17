"""Token estimation, live OpenAI-compatible/OpenRouter pricing lookup, and spend guardrails."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

OPENROUTER_DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_MODELS_URL = f"{OPENROUTER_DEFAULT_BASE_URL}/models"
CACHE_TTL_SECONDS = 86_400

_PER_MILLION_UNITS = {
    "per_1m_tokens",
    "per_million_tokens",
    "per_1m",
    "usd_per_1m_tokens",
}

_PER_TOKEN_UNITS = {
    "per_token",
    "usd_per_token",
}


def validate_base_url(base_url: str) -> str:
    """Normalize and validate that an API base URL uses `http://` or `https://`."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"Invalid base URL '{base_url}': expected an `http://` or `https://` URL "
            "(for example, `https://api.example.com/v1`)."
        )
    return cleaned


def resolve_openrouter_base_url(base_url: str | None = None) -> str:
    """Resolve the OpenRouter API base URL, honoring `EOAT_OPENROUTER_BASE_URL`."""
    raw = (
        base_url or os.environ.get("EOAT_OPENROUTER_BASE_URL") or OPENROUTER_DEFAULT_BASE_URL
    ).strip()
    return validate_base_url(raw)


def models_url_for_base_url(base_url: str) -> str:
    """Build a `/models` catalog URL from an OpenAI-compatible API `base_url`."""
    cleaned = validate_base_url(base_url)
    if cleaned.endswith("/models"):
        return cleaned
    return f"{cleaned}/models"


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
    """Summary entry from a `/models` catalog endpoint for CLI discovery."""

    id: str
    name: str
    context_length: int | None
    prompt_per_million: float | None
    completion_per_million: float | None
    input_modalities: tuple[str, ...] = ()

    @property
    def is_free(self) -> bool:
        return self.id.endswith(":free") or (
            self.prompt_per_million is not None
            and self.completion_per_million is not None
            and self.prompt_per_million == 0.0
            and self.completion_per_million == 0.0
        )

    @property
    def supports_image(self) -> bool:
        return "image" in self.input_modalities


def _default_cache_path(models_url: str | None = None) -> Path:
    cache_root = os.environ.get("EOAT_CACHE_DIR")
    base = Path(cache_root) if cache_root else (Path.home() / ".cache" / "eoat")
    if not models_url or models_url.rstrip("/") == OPENROUTER_MODELS_URL:
        return base / "openrouter_models.json"
    digest = hashlib.sha256(models_url.rstrip("/").encode("utf-8")).hexdigest()[:12]
    return base / f"models_{digest}.json"


def _load_models_catalog(
    *,
    models_url: str | None = None,
    api_key: str = "",
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
    raise_on_error: bool = False,
) -> list[dict] | None:
    """Return raw model dicts from local cache or a `<base_url>/models` endpoint."""
    url = models_url or models_url_for_base_url(resolve_openrouter_base_url())
    is_default_openrouter = url.rstrip("/") == OPENROUTER_MODELS_URL
    cache_file = cache_path or _default_cache_path(url)
    if cache_file.exists() and ttl_seconds > 0:
        age = time.time() - cache_file.stat().st_mtime
        if age <= ttl_seconds:
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                candidate_data = cached.get("data", []) if isinstance(cached, dict) else []
                # Ignore tiny mock/corrupt default OpenRouter caches (< 10 entries) so CLI runs self-heal.
                if (
                    isinstance(candidate_data, list)
                    and (cache_path is not None or not is_default_openrouter or len(candidate_data) >= 10)
                ):
                    return candidate_data
            except (OSError, json.JSONDecodeError):
                pass

    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(url, headers=headers) if headers else http.get(url)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            if raise_on_error:
                raise RuntimeError(
                    f"Model catalog from {url} did not contain a valid `data` list."
                )
            return None
        models_data = payload["data"]
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass
        return models_data
    except (httpx.HTTPError, ValueError) as exc:
        if raise_on_error:
            raise RuntimeError(f"Could not fetch model catalog from {url}: {exc}") from exc
        return None
    finally:
        if owns_client:
            http.close()


def _load_openrouter_catalog(
    *,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
    raise_on_error: bool = False,
) -> list[dict] | None:
    """Return raw model dicts from OpenRouter cache or `/api/v1/models`."""
    return _load_models_catalog(
        models_url=models_url_for_base_url(resolve_openrouter_base_url()),
        client=client,
        cache_path=cache_path,
        ttl_seconds=ttl_seconds,
        raise_on_error=raise_on_error,
    )


def _extract_input_modalities(entry: dict) -> tuple[str, ...]:
    arch = entry.get("architecture") or {}
    raw_mods = arch.get("input_modalities") if isinstance(arch, dict) else None
    if not raw_mods:
        raw_mods = entry.get("input_modalities")
    if not raw_mods:
        modalities_block = entry.get("modalities")
        if isinstance(modalities_block, dict):
            raw_mods = modalities_block.get("input")
    if isinstance(raw_mods, list) and raw_mods:
        return tuple(str(m).lower() for m in raw_mods if m)
    features = entry.get("features")
    if isinstance(features, dict) and features.get("vision") is True:
        return ("text", "image")
    return ()


def _parse_nonneg_float(raw: object) -> float | None:
    """Parse a non-negative finite float, rejecting NaN, Inf, booleans, and negatives."""
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0.0:
        return None
    return value


def _parse_model_pricing(entry: dict, *, source: str = "openrouter-live") -> ModelPricing | None:
    pricing = entry.get("pricing")
    modalities = _extract_input_modalities(entry)
    if not isinstance(pricing, dict) or not pricing:
        return None

    # Schema A: OpenRouter per-token strings/numbers (`prompt`, `completion`, optional `image`).
    if "prompt" in pricing or "completion" in pricing:
        if pricing.get("prompt") is None and pricing.get("completion") is None:
            return None
        prompt_pt = _parse_nonneg_float(pricing.get("prompt"))
        completion_pt = _parse_nonneg_float(pricing.get("completion"))
        image_pu = _parse_nonneg_float(pricing.get("image"))
        if prompt_pt is None or completion_pt is None or image_pu is None:
            return None
        return ModelPricing(
            prompt_per_token=prompt_pt,
            completion_per_token=completion_pt,
            image_per_unit=image_pu,
            source=source,
            input_modalities=modalities,
        )

    # Schema B: Structured gateway pricing (`input`, `output`, with explicit `unit`).
    if "input" in pricing or "output" in pricing:
        if pricing.get("input") is None and pricing.get("output") is None:
            return None
        unit = str(pricing.get("unit") or "").strip().lower()
        if unit in _PER_MILLION_UNITS:
            divisor = 1_000_000.0
        elif unit in _PER_TOKEN_UNITS:
            divisor = 1.0
        else:
            return None
        prompt_raw = _parse_nonneg_float(pricing.get("input"))
        completion_raw = _parse_nonneg_float(pricing.get("output"))
        image_pu = _parse_nonneg_float(pricing.get("image"))
        if prompt_raw is None or completion_raw is None or image_pu is None:
            return None
        return ModelPricing(
            prompt_per_token=prompt_raw / divisor,
            completion_per_token=completion_raw / divisor,
            image_per_unit=image_pu,
            source=source,
            input_modalities=modalities,
        )
    return None


def list_models(
    *,
    base_url: str | None = None,
    api_key: str = "",
    search: str = "",
    free_only: bool = False,
    vision_only: bool = False,
    refresh: bool = False,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
) -> list[OpenRouterModelInfo]:
    """Query models from an OpenAI-compatible `/models` endpoint (defaults to OpenRouter)."""
    resolved_base = resolve_openrouter_base_url() if base_url is None else validate_base_url(base_url)
    models_url = models_url_for_base_url(resolved_base)
    source = "openrouter-live" if base_url is None else "openai-compatible-live"
    models_data = _load_models_catalog(
        models_url=models_url,
        api_key=api_key,
        client=client,
        cache_path=cache_path,
        ttl_seconds=0 if refresh else CACHE_TTL_SECONDS,
        raise_on_error=True,
    )
    needle = search.strip().lower()
    results: list[OpenRouterModelInfo] = []
    for entry in models_data or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "")
        if not mid:
            continue
        parsed = _parse_model_pricing(entry, source=source)
        modalities = parsed.input_modalities if parsed is not None else _extract_input_modalities(entry)
        name = str(entry.get("name") or mid)
        ctx_raw = entry.get("context_length")
        if not isinstance(ctx_raw, int) or isinstance(ctx_raw, bool):
            ctx_raw = entry.get("context_window")
        ctx_len = int(ctx_raw) if isinstance(ctx_raw, int) and not isinstance(ctx_raw, bool) else None
        info = OpenRouterModelInfo(
            id=mid,
            name=name,
            context_length=ctx_len,
            prompt_per_million=(parsed.prompt_per_token * 1_000_000) if parsed is not None else None,
            completion_per_million=(
                parsed.completion_per_token * 1_000_000 if parsed is not None else None
            ),
            input_modalities=modalities,
        )
        if free_only and not info.is_free:
            continue
        if vision_only and not info.supports_image:
            continue
        if needle and needle not in mid.lower() and needle not in name.lower():
            continue
        results.append(info)
    results.sort(
        key=lambda m: (
            0 if m.is_free else 1,
            float("inf") if m.prompt_per_million is None else m.prompt_per_million,
            m.id,
        )
    )
    return results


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
    return list_models(
        base_url=None,
        search=search,
        free_only=free_only,
        vision_only=vision_only,
        refresh=refresh,
        client=client,
        cache_path=cache_path,
    )


def fetch_models_pricing(
    model: str,
    *,
    base_url: str,
    api_key: str = "",
    source: str = "openai-compatible-live",
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> ModelPricing | None:
    """Look up live per-token pricing for a model from `<base_url>/models`."""
    if not model or not base_url:
        return None
    models_data = _load_models_catalog(
        models_url=models_url_for_base_url(base_url),
        api_key=api_key,
        client=client,
        cache_path=cache_path,
        ttl_seconds=ttl_seconds,
        raise_on_error=False,
    )
    for entry in models_data or []:
        if isinstance(entry, dict) and entry.get("id") == model:
            return _parse_model_pricing(entry, source=source)
    return None


def fetch_openrouter_pricing(
    model: str,
    *,
    base_url: str | None = None,
    client: httpx.Client | None = None,
    cache_path: Path | None = None,
    ttl_seconds: int = CACHE_TTL_SECONDS,
) -> ModelPricing | None:
    """Look up live per-token pricing for an OpenRouter model, with 24h local cache."""
    if model.endswith(":free"):
        return ModelPricing(0.0, 0.0, 0.0, source="openrouter-free")

    return fetch_models_pricing(
        model,
        base_url=resolve_openrouter_base_url(base_url),
        source="openrouter-live",
        client=client,
        cache_path=cache_path,
        ttl_seconds=ttl_seconds,
    )


def parse_chat_completion_json(resp: httpx.Response, backend_name: str) -> dict:
    """Decode a `/chat/completions` JSON payload and raise cleanly on embedded API errors."""
    try:
        data = resp.json()
    except ValueError as exc:
        preview = resp.text.strip()[:200]
        raise RuntimeError(
            f"{backend_name} returned invalid JSON (HTTP {resp.status_code}): {preview}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"{backend_name} returned unexpected payload type ({type(data).__name__})."
        )
    if data.get("error"):
        err = data["error"]
        if isinstance(err, dict):
            msg = err.get("message") or err.get("detail") or json.dumps(err)
            code = err.get("code")
            suffix = f" (code {code})" if code is not None else ""
            raise RuntimeError(f"{backend_name} API error{suffix}: {msg}")
        raise RuntimeError(f"{backend_name} API error: {err}")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise RuntimeError(
            f"{backend_name} response missing `choices` (keys: {', '.join(sorted(data)) or 'none'})."
        )
    if not isinstance(choices[0].get("message"), dict):
        raise RuntimeError(f"{backend_name} response missing `choices[0].message`.")
    return data


def extract_openrouter_usage(
    raw_response: dict,
    pricing: ModelPricing | None = None,
    *,
    image_count: int = 0,
) -> tuple[int, int, float | None]:
    """Extract `(prompt_tokens, completion_tokens, cost_usd)` from an OpenAI-compatible response."""
    usage = raw_response.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("completion_tokens") or 0)
    raw_cost = usage.get("cost")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        cost_val = float(raw_cost)
        if math.isfinite(cost_val) and cost_val >= 0.0:
            return in_tok, out_tok, cost_val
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
    base_url: str | None = None,
    api_key: str = "",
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

    if image_count >= 50 and backend in {"openrouter", "openai-compatible", "gemini"}:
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
            base_url=base_url,
            client=http_client,
            cache_path=cache_path,
        )
    elif backend == "openai-compatible" and model and base_url:
        pricing = fetch_models_pricing(
            model,
            base_url=base_url,
            api_key=api_key,
            source="openai-compatible-live",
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
            provider_label = "OpenRouter" if backend == "openrouter" else backend
            warnings.append(
                f"Model '{model}' only accepts {', '.join(pricing.input_modalities)} input "
                f"on {provider_label} (no image support). Run `eoat models --vision` or pick a vision model "
                "such as `google/gemini-3.5-flash-lite` or `google/gemini-3.8-flash`."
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
            f"`--max-cost` ${max_cost_usd:.4f} can only enforce spend if the provider returns `usage.cost` "
            "(use `--max-batches` to bound batches safely)."
        )
    else:
        warnings.append(
            f"Exact live pricing unavailable for {backend}/{model or 'default'}; "
            "actual spend depends on provider rates (use `--max-batches` or `--max-cost` if supported)."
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
