"""Optional direct Gemini backend using `google-genai` Interactions API."""

from __future__ import annotations

from eoat.store import GlossaryEntry, Segment
from eoat.translate.base import (
    BatchTranslationResult,
    PartialBatchError,
    build_llm_messages,
    parse_llm_response,
)


class GeminiTranslator:
    """Direct Gemini API translator via `google-genai` (`pip install 'eoat[gemini]'`)."""

    backend_name = "gemini"

    def __init__(
        self,
        *,
        model: str = "",
        framing: str = "xml",
        temperature: float = 0.3,
        system_prompt: str = "",
        timeout_seconds: float = 300.0,
    ) -> None:
        try:
            from google import genai
        except ImportError as exc:
            raise RuntimeError(
                "Gemini translation requires `google-genai`: run `pip install 'eoat[gemini]'`."
            ) from exc

        self._client = genai.Client()
        self.model_name = model or "gemini-4-hydrogen"
        self.framing = framing
        self.temperature = temperature
        self.system_prompt = system_prompt
        self.timeout_seconds = timeout_seconds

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
        interaction = self._client.interactions.create(
            model=self.model_name,
            system_instruction=messages[0]["content"],
            input=messages[1]["content"],
            generation_config={"temperature": self.temperature},
            timeout=self.timeout_seconds,
        )
        raw_text = interaction.output_text or ""
        usage = getattr(interaction, "usage", None)
        in_tok = int(getattr(usage, "input_tokens", 0) or getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(
            getattr(usage, "output_tokens", 0) or getattr(usage, "completion_tokens", 0) or 0
        )

        expected_ids = [seg.id for seg in segments]
        translations = parse_llm_response(raw_text, expected_ids, framing=self.framing)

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
                single = self._client.interactions.create(
                    model=self.model_name,
                    system_instruction=single_msgs[0]["content"],
                    input=single_msgs[1]["content"],
                    generation_config={"temperature": self.temperature},
                    timeout=self.timeout_seconds,
                )
            except BaseException as exc:
                if translations:
                    raise PartialBatchError(
                        BatchTranslationResult(
                            translations=translations,
                            model=self.model_name,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            cost_usd=None,
                        ),
                        exc,
                    ) from exc
                raise
            single_parsed = parse_llm_response(
                single.output_text or "", [seg.id], framing=self.framing
            )
            if seg.id in single_parsed:
                translations[seg.id] = single_parsed[seg.id]

        return BatchTranslationResult(
            translations=translations,
            model=self.model_name,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=None,
        )

    def complete_raw_with_usage(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> tuple[str, int, int, float | None]:
        gen_cfg: dict = {"temperature": self.temperature}
        if max_tokens is not None:
            gen_cfg["max_output_tokens"] = max_tokens
        interaction = self._client.interactions.create(
            model=self.model_name,
            system_instruction=system_prompt,
            input=user_prompt,
            generation_config=gen_cfg,
            timeout=self.timeout_seconds,
        )
        usage = getattr(interaction, "usage", None)
        in_tok = int(getattr(usage, "input_tokens", 0) or getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(
            getattr(usage, "output_tokens", 0) or getattr(usage, "completion_tokens", 0) or 0
        )
        return interaction.output_text or "", in_tok, out_tok, None

    def complete_raw(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int | None = None,
    ) -> str:
        text, _in, _out, _cost = self.complete_raw_with_usage(
            system_prompt,
            user_prompt,
            max_tokens=max_tokens,
        )
        return text
