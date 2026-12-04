"""Optional commercial MT APIs (Google Cloud Translate, AWS Translate, DeepL)."""

from __future__ import annotations

import os

from eoat.store import GlossaryEntry, Segment
from eoat.translate.base import BatchTranslationResult


class CommercialMTTranslator:
    """Clean Python SDK wrapper replacing v1 shell-outs for Cloud/AWS/DeepL MT."""

    def __init__(self, *, backend: str) -> None:
        self.backend_name = backend
        self.model_name = backend
        if backend == "cloud-translate":
            try:
                from google.cloud import translate_v2 as translate
            except ImportError as exc:
                raise RuntimeError(
                    "Google Cloud Translate requires `pip install 'eoat[cloud]'`."
                ) from exc
            self._gcloud = translate.Client()
        elif backend == "aws-translate":
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError("AWS Translate requires `pip install 'eoat[cloud]'`.") from exc
            session = boto3.session.Session()
            self._aws = boto3.client(
                service_name="translate",
                region_name=session.region_name,
                use_ssl=True,
            )
        elif backend == "deepl":
            try:
                import deepl
            except ImportError as exc:
                raise RuntimeError("DeepL backend requires `pip install 'eoat[cloud]'`.") from exc
            auth_key = os.environ.get("DEEPL_API_KEY", "")
            if not auth_key:
                raise RuntimeError("DEEPL_API_KEY environment variable is required for DeepL.")
            self._deepl = deepl.Translator(auth_key)
        else:
            raise ValueError(f"Unsupported commercial MT backend: {backend}")

    def translate_batch(
        self,
        segments: list[Segment],
        *,
        source_lang: str,
        target_lang: str,
        glossary: list[GlossaryEntry],
    ) -> BatchTranslationResult:
        del glossary
        translations: dict[str, str] = {}
        for seg in segments:
            if self.backend_name == "cloud-translate":
                res = self._gcloud.translate(
                    seg.source,
                    target_language=target_lang,
                    source_language=source_lang,
                )
                translations[seg.id] = str(res["translatedText"])
            elif self.backend_name == "aws-translate":
                res = self._aws.translate_text(
                    Text=seg.source,
                    SourceLanguageCode=source_lang,
                    TargetLanguageCode=target_lang,
                )
                translations[seg.id] = str(res["TranslatedText"])
            elif self.backend_name == "deepl":
                res = self._deepl.translate_text(
                    seg.source,
                    source_lang=source_lang.upper(),
                    target_lang=target_lang.upper(),
                )
                translations[seg.id] = str(res.text)
        return BatchTranslationResult(
            translations=translations,
            model=self.model_name,
            cost_usd=None,
        )
