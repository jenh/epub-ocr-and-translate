"""EPUB3 and editable Markdown chapter builders."""

from __future__ import annotations

import html
from collections import defaultdict
from pathlib import Path
from typing import Literal

from ebooklib import epub

from eoat.build.typst_pdf import resolve_template_path
from eoat.config import ProjectConfig, language_display_name
from eoat.store import Segment
from eoat.translate.base import sanitize_translated_text

BuildMode = Literal["target", "source", "bilingual"]


def _escape_paragraphs(text: str) -> str:
    return html.escape(text).replace("\n", "<br/>")


def _chapter_html(
    chapter_index: int,
    chapter_title: str,
    segs: list[Segment],
    *,
    mode: BuildMode,
    bilingual_layout: str,
) -> str:
    parts: list[str] = [f'<div class="chapter" id="ch-{chapter_index:03d}">']
    if chapter_index > 0:
        parts.append(f"<h1>{html.escape(chapter_title)}</h1>")

    if mode == "bilingual" and bilingual_layout == "side-by-side":
        parts.append('<table class="bilingual-grid"><tbody>')
        for seg in segs:
            tgt = sanitize_translated_text(seg.target) if seg.target is not None else seg.source
            parts.append(
                "<tr>"
                f'<td class="src">{_escape_paragraphs(seg.source)}</td>'
                f'<td class="tgt">{_escape_paragraphs(tgt)}</td>'
                "</tr>"
            )
        parts.append("</tbody></table>")
    else:
        for seg in segs:
            if seg.kind == "heading" and chapter_index > 0 and seg.seq == 0:
                continue
            if mode == "bilingual":
                tgt = seg.target if seg.target is not None else seg.source
                parts.append('<div class="bilingual-pair">')
                parts.append(f'<p class="bilingual-source">{_escape_paragraphs(seg.source)}</p>')
                parts.append(f'<p class="bilingual-target">{_escape_paragraphs(tgt)}</p>')
                parts.append("</div>")
            else:
                text = (
                    seg.source
                    if mode == "source"
                    else (
                        sanitize_translated_text(seg.target)
                        if seg.target is not None
                        else seg.source
                    )
                )
                if seg.kind == "heading":
                    parts.append(f"<h2>{html.escape(text)}</h2>")
                elif seg.kind in {"blockquote", "epigraph"}:
                    parts.append(f"<blockquote><p>{_escape_paragraphs(text)}</p></blockquote>")
                elif seg.kind == "code":
                    parts.append(f"<pre><code>{html.escape(text)}</code></pre>")
                else:
                    parts.append(f"<p>{_escape_paragraphs(text)}</p>")

    parts.append("</div>")
    return "\n".join(parts)


def build_epub(
    segments: list[Segment],
    config: ProjectConfig,
    output_path: Path,
    *,
    mode: BuildMode = "target",
    project_dir: Path | None = None,
) -> Path:
    """Build a valid EPUB3 ebook directly from aligned `Segment`s."""
    if not segments:
        raise RuntimeError("No segments available to build EPUB.")

    book = epub.EpubBook()
    lang = config.source_lang if mode == "source" else config.target_lang
    title = (
        f"{config.metadata.title} ({language_display_name(config.source_lang)} / {language_display_name(config.target_lang)})"
        if mode == "bilingual"
        else config.metadata.title
    )
    book.set_identifier(config.metadata.isbn13 or config.metadata.isbn10 or f"eoat-{lang}-{title}")
    book.set_title(title)
    book.set_language(lang)
    book.add_author(config.metadata.author)

    css_path = resolve_template_path("epub.css", project_dir=project_dir)
    style_item = epub.EpubItem(
        uid="style_epub",
        file_name="style/epub.css",
        media_type="text/css",
        content=css_path.read_text(encoding="utf-8"),
    )
    book.add_item(style_item)

    grouped: dict[int, list[Segment]] = defaultdict(list)
    for seg in segments:
        grouped[seg.chapter_index].append(seg)

    epub_chapters: list[epub.EpubHtml] = []
    for ch_idx in sorted(grouped):
        segs = grouped[ch_idx]
        first_title = segs[0].chapter_title or (f"Chapter {ch_idx}" if ch_idx > 0 else "Frontmatter")
        if mode == "target" and segs[0].kind == "heading" and segs[0].target:
            first_title = segs[0].target

        ch_file = f"ch_{ch_idx:03d}.xhtml"
        ch_item = epub.EpubHtml(title=first_title, file_name=ch_file, lang=lang)
        ch_item.content = _chapter_html(
            ch_idx,
            first_title,
            segs,
            mode=mode,
            bilingual_layout=config.build.bilingual_layout,
        )
        ch_item.add_item(style_item)
        book.add_item(ch_item)
        epub_chapters.append(ch_item)

    book.toc = tuple(epub_chapters)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", *epub_chapters]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    epub.write_epub(str(output_path), book, {})
    return output_path


def write_chapter_markdown(
    segments: list[Segment],
    output_dir: Path,
    *,
    mode: BuildMode = "target",
) -> list[Path]:
    """Emit clean per-chapter Markdown files for manual editing or inspection."""
    grouped: dict[int, list[Segment]] = defaultdict(list)
    for seg in segments:
        grouped[seg.chapter_index].append(seg)

    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for ch_idx in sorted(grouped):
        segs = grouped[ch_idx]
        lines: list[str] = []
        for seg in segs:
            tgt = sanitize_translated_text(seg.target) if seg.target is not None else seg.source
            if mode == "source":
                text = seg.source
                lines.append(f"# {text}" if seg.kind == "heading" else text)
            elif mode == "target":
                lines.append(f"# {tgt}" if seg.kind == "heading" else tgt)
            else:
                lines.append(f"<!-- {seg.id} source -->\n{seg.source}\n\n<!-- {seg.id} target -->\n{tgt}")
        dest = output_dir / f"{ch_idx:03d}.md"
        dest.write_text("\n\n".join(lines).strip() + "\n", encoding="utf-8")
        written.append(dest)
    return written
