#!/usr/bin/env python3
"""Standalone wrapper to export `.eoat/segments.jsonl` to tuning/eval datasets.

Prefer `eoat export` directly; this script fixes the v1 `create-dataset.py` bugs
and preserves a helper entrypoint under `llm-helpers/`.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from eoat.config import load_config
from eoat.export import export_dataset
from eoat.store import ProjectStore


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export EOAT aligned segments to JSONL, golden prompts, CSV, or XML/TMX."
    )
    parser.add_argument("output_file", type=Path, help="Destination output file.")
    parser.add_argument(
        "-f",
        "--format",
        default="golden-jsonl",
        choices=["jsonl", "chat-jsonl", "golden-jsonl", "json", "csv", "xml", "tmx"],
        help="Output format (default: golden-jsonl).",
    )
    parser.add_argument(
        "-p",
        "--preamble",
        default="",
        help="Optional instruction preamble prepended to each prompt.",
    )
    parser.add_argument("--min-chars", type=int, default=1, help="Minimum source characters.")
    parser.add_argument("--verified-only", action="store_true", help="Only verified segments.")
    args = parser.parse_args()

    config = load_config()
    segments = ProjectStore().load_segments()
    if not segments:
        raise SystemExit("No segments found in `.eoat/segments.jsonl`. Run `eoat ingest` first.")

    template = (
        f"{args.preamble.strip()}\n\n{{source}}"
        if args.preamble.strip()
        else "Translate the following {source_lang} text into {target_lang}:\n\n{source}"
    )
    dest, count = export_dataset(
        segments,
        config,
        args.output_file,
        fmt=args.format,  # type: ignore[arg-type]
        min_chars=args.min_chars,
        verified_only=args.verified_only,
        prompt_template=template,
    )
    print(f"Exported {count} records ({args.format}) to {dest}")


if __name__ == "__main__":
    main()
