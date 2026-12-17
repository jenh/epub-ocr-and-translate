#let data = json("book_data.json")
#let meta = data.metadata
#let layout_mode = data.bilingual_layout

#set document(
  title: meta.title + " (Bilingual)",
  author: meta.author,
)

#set page(
  width: if layout_mode == "side-by-side" { 8.5in } else { 6in },
  height: if layout_mode == "side-by-side" { 11in } else { 9in },
  margin: (top: 0.85in, bottom: 0.85in, inside: 0.85in, outside: 0.75in),
)

#set text(size: 10pt)
#set par(justify: true, leading: 0.6em, first-line-indent: 0pt)

#page(header: none, footer: none)[
  #v(1.5in)
  #align(center)[
    #text(size: 22pt, weight: "bold")[#meta.title]
    #if meta.subtitle != "" [
      #v(0.4em)
      #text(size: 13pt, style: "italic")[#meta.subtitle]
    ]
    #v(0.6em)
    #text(size: 11pt, fill: luma(100))[Bilingual Edition (#data.source_lang_name / #data.target_lang_name)]
    #v(1in)
    #text(size: 12pt)[#meta.author]
  ]
]

#if data.chapters.filter(c => c.index > 0).len() > 0 [
  #page(header: none, footer: none)[
    #outline(title: meta.toc_title, indent: 1.5em, depth: 2)
  ]
]

#set page(
  header: context {
    align(center, text(size: 8.5pt, style: "italic", fill: luma(100), meta.title))
    line(length: 100%, stroke: 0.4pt + luma(195))
  },
  footer: context {
    align(center, text(size: 9pt, counter(page).display()))
  },
)

#let render_bilingual_segments(chapter) = [
  #for seg in chapter.segments [
    #if layout_mode == "side-by-side" [
      #set par(justify: false)
      #grid(
        columns: (1fr, 1fr),
        gutter: 1.4em,
        [#text(fill: luma(75), size: 9.5pt)[#seg.source]],
        [#text(size: 9.5pt)[#seg.target]],
      )
      #v(0.55em)
    ] else [
      #block(breakable: false, below: 0.85em)[
        #text(fill: luma(85), size: 9.2pt, style: "italic")[#seg.source]
        #v(0.2em)
        #seg.target
      ]
    ]
  ]
]

#let frontmatter_chapters = data.chapters.filter(c => c.index == 0)
#let body_chapters = data.chapters.filter(c => c.index > 0)

#if frontmatter_chapters.len() > 0 [
  #set page(numbering: "i")
  #counter(page).update(1)
  #for chapter in frontmatter_chapters [
    #render_bilingual_segments(chapter)
  ]
]

#if body_chapters.len() > 0 [
  #pagebreak(weak: true)
  #set page(numbering: "1")
  #counter(page).update(1)
  #for chapter in body_chapters [
    #pagebreak(weak: true)
    #heading(level: 1)[#chapter.title]
    #v(0.25in)
    #render_bilingual_segments(chapter)
  ]
]
