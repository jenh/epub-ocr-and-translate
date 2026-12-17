#let data = json("book_data.json")
#let meta = data.metadata

#set document(
  title: meta.title,
  author: meta.author,
)

#set page(
  width: 6in,
  height: 9in,
  margin: (top: 0.9in, bottom: 0.9in, inside: 0.95in, outside: 0.8in),
)

#set text(
  size: 10.5pt,
  lang: data.lang,
)

#set par(
  justify: true,
  leading: 0.65em,
  first-line-indent: 1.5em,
)

// Title page
#page(header: none, footer: none)[
  #v(1.6in)
  #align(center)[
    #text(size: 24pt, weight: "bold")[#meta.title]
    #if meta.subtitle != "" [
      #v(0.5em)
      #text(size: 14pt, style: "italic")[#meta.subtitle]
    ]
    #v(1.2in)
    #text(size: 13pt)[#meta.author]
  ]
]

// Colophon / edition info verso
#page(header: none, footer: none)[
  #v(1fr)
  #set par(first-line-indent: 0pt)
  #text(size: 9pt)[
    *#meta.title* \
    #if meta.author != "" [#meta.author \ ]
    #if meta.pubdate != "" [Published: #meta.pubdate \ ]
    #if meta.isbn13 != "" [ISBN-13: #meta.isbn13 \ ]
    #if meta.isbn10 != "" [ISBN-10: #meta.isbn10 \ ]
    \
    Generated with #link("https://github.com/jenh/epub-ocr-and-translate")[EOAT v2] \
    #link("https://github.com/jenh/epub-ocr-and-translate")[https://github.com/jenh/epub-ocr-and-translate]
  ]
]

#if data.chapters.filter(c => c.index > 0).len() > 0 [
  // Table of Contents
  #page(header: none, footer: none)[
    #outline(title: meta.toc_title, indent: 1.5em, depth: 2)
  ]
]

// Main body headers & footers
#set page(
  header: context {
    let pg = counter(page).get().first()
    if calc.odd(pg) {
      align(right, text(size: 8.5pt, style: "italic", fill: luma(90), meta.title))
    } else {
      align(left, text(size: 8.5pt, style: "italic", fill: luma(90), meta.author))
    }
    line(length: 100%, stroke: 0.4pt + luma(190))
  },
  footer: context {
    align(center, text(size: 9pt, counter(page).display()))
  },
)

#let render_chapter_segments(chapter) = [
  #for seg in chapter.segments [
    #if seg.kind == "heading" and chapter.index == 0 [
      #heading(level: 2)[#seg.text]
    ] else if seg.kind == "heading" [
      // Chapter heading already rendered above when chapter.index > 0
      #if seg.text != chapter.title [
        #heading(level: 2)[#seg.text]
      ]
    ] else if seg.kind == "blockquote" or seg.kind == "epigraph" [
      #pad(left: 1.8em, right: 1.5em, top: 0.4em, bottom: 0.4em)[
        #set par(first-line-indent: 0pt)
        #text(style: "italic")[#seg.text]
      ]
    ] else if seg.kind == "code" [
      #block(fill: luma(245), inset: 8pt, radius: 3pt, width: 100%)[
        #raw(seg.text)
      ]
    ] else [
      #seg.text
      #parbreak()
    ]
  ]
]

#let frontmatter_chapters = data.chapters.filter(c => c.index == 0)
#let body_chapters = data.chapters.filter(c => c.index > 0)

#if frontmatter_chapters.len() > 0 [
  #set page(numbering: "i")
  #counter(page).update(1)
  #for chapter in frontmatter_chapters [
    #render_chapter_segments(chapter)
  ]
]

#if body_chapters.len() > 0 [
  #pagebreak(weak: true)
  #set page(numbering: "1")
  #counter(page).update(1)
  #for chapter in body_chapters [
    #pagebreak(weak: true)
    #v(0.5in)
    #heading(level: 1)[#chapter.title]
    #v(0.35in)
    #render_chapter_segments(chapter)
    #v(1em)
    #align(center, text(size: 11pt, fill: luma(110))[• • •])
  ]
]
