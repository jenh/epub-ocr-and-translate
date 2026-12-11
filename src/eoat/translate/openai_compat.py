"""OpenAI-compatible translator for local `llama-server`, OpenRouter, and custom endpoints."""

from __future__ import annotations

import os
import time
from collections.abc import Callable

import httpx

from eoat.cost import (
    OPENROUTER_DEFAULT_BASE_URL,
    ModelPricing,
    extract_openrouter_usage,
    fetch_models_pricing,
    fetch_openrouter_pricing,
)
from eoat.store import GlossaryEntry, Segment
from eoat.translate.base import (
    BatchTranslationResult,
    PartialBatchError,
    build_llm_messages,
    parse_llm_response,
)

OPENROUTER_BASE_URL = OPENROUTER_DEFAULT_BASE_URL


class OpenAICompatTranslator:
    """Unified adapter for `llama-server` / Ollama / vLLM, OpenRouter, and OpenAI-compatible APIs."""

    def __init__(
        self,
        *,
        backend_name: str,
        base_url: str,
        model: str,
        api_key: str = "",
        framing: str = "xml",
        reasoning_budget: int = 0,
        temperature: float = 0.3,
        system_prompt: str = "",
        timeout_seconds: float = 300.0,
        http_client: httpx.Client | None = None,
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        self.backend_name = backend_name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.framing = framing
        self.reasoning_budget = reasoning_budget
        self.temperature = temperature
        self.system_prompt = system_prompt
        self.timeout_seconds = timeout_seconds
        self.on_warning = on_warning
        self._owns_client = http_client is None
        self.client = http_client or httpx.Client(timeout=timeout_seconds)
        self.model_name = model or self._discover_active_model()
        self._openrouter_reasoning_mode = "configured"
        self._warned_mandatory_reasoning = False
        self._cached_pricing: ModelPricing | None = None
        if backend_name == "openrouter" and self.model_name:
            self._cached_pricing = fetch_openrouter_pricing(
                self.model_name,
                base_url=self.base_url,
                client=self.client,
            )
        elif backend_name == "openai-compatible" and self.model_name and self.base_url:
            self._cached_pricing = fetch_models_pricing(
                self.model_name,
                base_url=self.base_url,
                api_key=self.api_key,
                source="openai-compatible-live",
                client=self.client,
            )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.backend_name == "openrouter":
            headers["HTTP-Referer"] = os.environ.get(
                "EOAT_OPENROUTER_REFERER",
                "https://github.com/jenh/epub-ocr-and-translate",
            )
            headers["X-Title"] = "EOAT v2"
        return headers

    def _discover_active_model(self) -> str:
        """Query `/v1/models` on local `llama-server` when no `--model` is pinned."""
        if self.backend_name == "openrouter":
            raise RuntimeError(
                "Please specify `--model` when using OpenRouter (e.g., `google/gemini-3.8-flash` or `:free` model)."
            )
        if self.backend_name == "openai-compatible":
            raise RuntimeError(
                "Please specify `--model` (or `translate.model` in `eoat.toml`) when using `openai-compatible`."
            )
        try:
            resp = self.client.get(f"{self.base_url}/models", headers=self._headers())
            resp.raise_for_status()
            models = resp.json().get("data") or []
            if models and isinstance(models[0], dict) and models[0].get("id"):
                return str(models[0]["id"])
        except httpx.HTTPError:
            pass
        return "local-model"

    def _warn(self, message: str) -> None:
        if self.on_warning is not None:
            self.on_warning(message)

    def _chat_complete(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
    ) -> dict:
        payload: dict = {
            "model": self.model_name,
            "messages": messages,
            "temperature": self.temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if self.backend_name == "openrouter":
            if self._openrouter_reasoning_mode == "minimal":
                payload["reasoning"] = {"effort": "minimal", "exclude": True}
            elif self._openrouter_reasoning_mode == "configured":
                if self.reasoning_budget == 0:
                    payload["reasoning"] = {"effort": "none", "exclude": True}
                else:
                    payload["reasoning"] = {"max_tokens": self.reasoning_budget}
        elif self.backend_name == "llama-server" and self.reasoning_budget == 0:
            # Helpful hint for llama-server / local OpenAI-compatible servers that accept chat template kwargs.
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        backoff = 1.5
        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self.client.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                )
                if (
                    self.backend_name == "openrouter"
                    and resp.status_code == 400
                    and "reasoning" in payload
                    and attempt < max_attempts
                ):
                    lower_err = resp.text.lower()
                    if any(
                        marker in lower_err
                        for marker in ("reasoning is mandatory", "cannot be disabled", "reasoning", "effort")
                    ):
                        if not self._warned_mandatory_reasoning:
                            self._warn(
                                f"{self.backend_name} model '{self.model_name}' requires reasoning (cannot disable); "
                                "falling back to minimal/default reasoning (thinking tokens may add cost)."
                            )
                            self._warned_mandatory_reasoning = True
                        if self._openrouter_reasoning_mode == "configured":
                            self._openrouter_reasoning_mode = "minimal"
                            payload["reasoning"] = {"effort": "minimal", "exclude": True}
                            continue
                        if self._openrouter_reasoning_mode == "minimal":
                            self._openrouter_reasoning_mode = "omit"
                            payload.pop("reasoning", None)
                            continue
                if resp.status_code in {429, 502, 503, 504} and attempt < max_attempts:
                    retry_after = min(float(resp.headers.get("Retry-After", backoff)), 30.0)
                    self._warn(
                        f"{self.backend_name} returned HTTP {resp.status_code}; "
                        f"retrying ({attempt}/{max_attempts - 1}) in {retry_after:.1f}s..."
                    )
                    time.sleep(retry_after)
                    backoff *= 2
                    continue
                if resp.status_code >= 400:
                    detail = resp.text.strip()[:300]
                    raise RuntimeError(
                        f"{self.backend_name} HTTP {resp.status_code} error: {detail}"
                    )
                data = resp.json()
                choice = (data.get("choices") or [{}])[0]
                if choice.get("finish_reason") == "length":
                    self._warn(
                        f"{self.backend_name} hit max_tokens/context limit (`finish_reason=length`). "
                        "Consider reducing `--chunk-chars` or `--context-budget`."
                    )
                return data
            except httpx.TimeoutException as exc:
                # Do not blindly re-queue the exact same heavy prompt onto llama-server after timeout.
                raise RuntimeError(
                    f"{self.backend_name} timed out after {self.timeout_seconds:.0f}s ({exc}). "
                    "Try a larger `--timeout` or smaller `--chunk-chars` / `--context-budget`."
                ) from exc
            except httpx.ConnectError as exc:
                raise RuntimeError(
                    f"Could not connect to {self.backend_name} at {self.base_url} ({exc}). "
                    "Verify the server is running."
                ) from exc
            except (httpx.RemoteProtocolError, httpx.TransportError) as exc:
                if attempt < max_attempts:
                    self._warn(
                        f"{self.backend_name} connection dropped ({type(exc).__name__}: {exc}); "
                        f"retrying ({attempt}/{max_attempts - 1}) in {backoff:.1f}s..."
                    )
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                raise RuntimeError(
                    f"{self.backend_name} disconnected repeatedly: {exc}"
                ) from exc
        raise RuntimeError(f"{self.backend_name} request failed after {max_attempts} attempts.")

    def _extract_cost(self, raw_response: dict, prompt_tokens: int, completion_tokens: int) -> float | None:
        if self.backend_name not in {"openrouter", "openai-compatible"}:
            return 0.0
        _in, _out, cost = extract_openrouter_usage(raw_response, self._cached_pricing)
        return cost

    def translate_batch(
        self,
        segments: list[Segment],
        *,
        source_lang: str,
        target_lang: str,
        glossary: list[GlossaryEntry],
    ) -> BatchTranslationResult:
        messages = build_llm_messages(
            segments,
            source_lang=source_lang,
            target_lang=target_lang,
            glossary=glossary,
            system_prompt=self.system_prompt,
            framing=self.framing,
        )
        raw = self._chat_complete(messages)
        content = raw["choices"][0]["message"]["content"] or ""
        usage = raw.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        total_cost = self._extract_cost(raw, in_tok, out_tok)

        expected_ids = [seg.id for seg in segments]
        translations = parse_llm_response(content, expected_ids, framing=self.framing)

        # Retry missing segments individually so a partial framing miss never drops text.
        missing = [seg for seg in segments if seg.id not in translations]
        for seg in missing:
            single_msgs = build_llm_messages(
                [seg],
                source_lang=source_lang,
                target_lang=target_lang,
                glossary=glossary,
                system_prompt=self.system_prompt,
                framing=self.framing,
            )
            try:
                single_raw = self._chat_complete(single_msgs)
            except BaseException as exc:
                if translations:
                    raise PartialBatchError(
                        BatchTranslationResult(
                            translations=translations,
                            model=self.model_name,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cost_usd=total_cost,
                        ),
                        exc,
                    ) from exc
                raise
            single_content = single_raw["choices"][0]["message"]["content"] or ""
            single_usage = single_raw.get("usage") or {}
            s_in = int(single_usage.get("prompt_tokens") or 0)
            s_out = int(single_usage.get("completion_tokens") or 0)
            in_tok += s_in
            out_tok += s_out
            s_cost = self._extract_cost(single_raw, s_in, s_out)
            if total_cost is not None and s_cost is not None:
                total_cost += s_cost
            single_parsed = parse_llm_response(single_content, [seg.id], framing=self.framing)
            if seg.id in single_parsed:
                translations[seg.id] = single_parsed[seg.id]

        return BatchTranslationResult(
            translations=translations,
            model=self.model_name,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=total_cost,
        )

    def complete_raw_with_usage(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> tuple[str, int, int, float | None]:
        """Return `(text, input_tokens, output_tokens, cost_usd)` for metered helper calls."""
        raw = self._chat_complete(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
        )
        text = raw["choices"][0]["message"]["content"] or ""
        usage = raw.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        cost = self._extract_cost(raw, in_tok, out_tok)
        return text, in_tok, out_tok, cost

    def complete_raw(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> str:
        """Helper for glossary extraction or helper scripts."""
        text, _in, _out, _cost = self.complete_raw_with_usage(
            system_prompt,
            user_prompt,
            max_tokens=max_tokens,
        )
        return text
