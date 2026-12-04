#!/usr/bin/env python3
"""Query a PDF (including scanned books) with Gemini via `google-genai` or local `llama-server`."""

from __future__ import annotations

import argparse
import os
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Analyze or ask questions about a PDF using Gemini (google-genai)."
    )
    parser.add_argument("pdf_file", type=Path, help="Path to the PDF file.")
    parser.add_argument("prompt", help="Question or instruction for the document.")
    parser.add_argument(
        "--model",
        default="gemini-4-hydrogen",
        help="Gemini model name (default: gemini-4-hydrogen).",
    )
    args = parser.parse_args()

    try:
        from google import genai
    except ImportError as exc:
        raise SystemExit("Install `google-genai`: `pip install -U google-genai`") from exc

    if not os.environ.get("GEMINI_API_KEY"):
        raise SystemExit("Set GEMINI_API_KEY in your environment.")

    client = genai.Client()
    uploaded = client.files.upload(file=str(args.pdf_file))
    try:
        interaction = client.interactions.create(
            model=args.model,
            input=[
                {"type": "document", "uri": uploaded.uri, "mime_type": "application/pdf"},
                {"type": "text", "text": args.prompt},
            ],
        )
        print(interaction.output_text or "")
    finally:
        if getattr(uploaded, "name", None):
            client.files.delete(name=uploaded.name)


if __name__ == "__main__":
    main()
