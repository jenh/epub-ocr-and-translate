"""Optional offline CPU/GPU NMT backend via CTranslate2 (OpenNMT's modern successor)."""

from __future__ import annotations

from eoat.store import GlossaryEntry, Segment
from eoat.translate.base import BatchTranslationResult


class CTranslate2Translator:
    """Fast local quantized NMT translation using `ctranslate2` + HuggingFace tokenizers."""

    backend_name = "ctranslate2"

    def __init__(self, *, model: str, device: str = "auto", compute_type: str = "int8") -> None:
        if not model:
            raise RuntimeError(
                "Specify a local CTranslate2 model directory via `--model` "
                "(e.g., converted OPUS-MT or NLLB-200 directory)."
            )
        try:
            import ctranslate2
            from transformers import AutoTokenizer
        except ImportError as exc:
            raise RuntimeError(
                "CTranslate2 backend requires `pip install 'eoat[nmt]'`."
            ) from exc

        self.model_name = model
        self._translator = ctranslate2.Translator(model, device=device, compute_type=compute_type)
        self._tokenizer = AutoTokenizer.from_pretrained(model)

    def translate_batch(
        self,
        segments: list[Segment],
        *,
        source_lang: str,
        target_lang: str,
        glossary: list[GlossaryEntry],
    ) -> BatchTranslationResult:
        del glossary  # Pure NMT models do not take prompt glossaries directly.
        if hasattr(self._tokenizer, "src_lang"):
            self._tokenizer.src_lang = source_lang

        tokenized = [
            self._tokenizer.convert_ids_to_tokens(self._tokenizer.encode(seg.source))
            for seg in segments
        ]
        target_prefix = None
        if hasattr(self._tokenizer, "lang_code_to_id") and target_lang in self._tokenizer.lang_code_to_id:
            target_prefix = [[target_lang] for _ in segments]

        results = self._translator.translate_batch(tokenized, target_prefix=target_prefix)
        translations: dict[str, str] = {}
        for seg, res in zip(segments, results, strict=True):
            tokens = res.hypotheses[0]
            if target_prefix and tokens and tokens[0] == target_lang:
                tokens = tokens[1:]
            ids = self._tokenizer.convert_tokens_to_ids(tokens)
            translations[seg.id] = self._tokenizer.decode(ids, skip_special_tokens=True).strip()

        return BatchTranslationResult(
            translations=translations,
            model=self.model_name,
            cost_usd=0.0,
        )
