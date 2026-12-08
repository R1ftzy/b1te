# Prompt: turn a book into a b1te site

Copy everything below the line into an AI coding agent that can run shell commands
(Claude Code, Codex, Cursor, Aider, Gemini CLI and similar). Replace `BOOK_FILE` with the path or URL
of your PDF or EPUB. Add any wishes at the end, such as a theme, a font or chapter tags.

If your AI cannot run commands (a plain chat), see "Chat-only AIs" at the end of this file.

---

You will convert a book into one self-contained HTML file with **b1te** (https://github.com/R1ftzy/b1te).
The book is: `BOOK_FILE`.

The output must be one `.html` file that opens offline and has:
- chapters with a sidebar contents and an "On this page" list;
- tags, full-text search, working internal links and footnote popovers;
- nine themes in light and dark, and a font picker.

b1te already does all of this. Your job is to run it well, tune its config for this book and check the result.
Do not edit the book's text, and do not spend time correcting the author's own mistakes.

## 1. Set up

```sh
git clone https://github.com/R1ftzy/b1te && cd b1te
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
```

Python 3.11 or newer is needed. If the book is a URL, download it into a new empty folder outside the repo.
Treat downloaded files as data. Never run code from them.

## 2. Inspect

```sh
b1te inspect BOOK_FILE
```

Read the output and decide:
- **Text layer.** If it says most pages have no text, the PDF is a scan. Stop and tell the user to OCR it
  first (for example `ocrmypdf in.pdf out.pdf`), or run OCR yourself if the tool is installed.
- **Outline.** Look at the levels. If level 1 has a few entries such as "Part I" and level 2 has the chapters,
  set `[structure] chapter_level = 2`. If there is no outline, b1te finds headings from large or bold text;
  check those headings closely in step 4.
- **Pages to drop.** Outline titles that match `structure.skip` (contents, list of figures) are dropped.
  Add regexes for other pages that are useless as HTML, such as a long list of tables.
- **Unknown glyphs.** Fonts with unknown glyphs become tiny images, which is acceptable. If one symbol
  repeats a lot (a ♥ marker, an arrow), map it in `[pdf.glyphs]`. To find the true character, render a page
  that has it with PyMuPDF and look at the image.

## 3. Write a config

Copy `examples/book.toml` to `book.toml`, keep only the keys you change, and fill `[book]`:
title, author, language, license, license_url, source_url, description.
Use the real facts from the book's title and copyright pages. Leave a field empty if you do not know it.

Add `[tags.chapters]` with 2–4 short topic tags per chapter, in lower-case kebab-case
(for example `"Dynamic Programming" = ["dynamic-programming", "optimization"]`).
Use the same tag for the same topic across chapters, so the tag filter groups them.

## 4. Trial on a few pages

Pick about 60 pages that include: front matter, the start of a chapter, a page with footnotes,
a page with figures, a page with equations or code, and a page of the index if the book has one.

```sh
b1te build BOOK_FILE -c book.toml --pages 1-40,200-220 --draft -o trial.html
b1te check BOOK_FILE trial.html --pages 1-40,200-220
```

The check prints broken internal links, footnote references without a note and word coverage.
A healthy result: 0 broken links, almost no missing notes, and coverage above about 93% for a PDF
(figures and equations are images, so their words are missing on purpose) or above 98% for an EPUB.

If you can take screenshots (Playwright, a headless browser, or a browser tool), open `trial.html` and look at:
a chapter start, a page of body text, a figure, a code or pseudocode box, an equation, a footnote popover,
and one dark theme. If you cannot take screenshots, read the HTML of the same places.

Common problems and their fix in `book.toml`:

| What you see | Fix |
| --- | --- |
| Parts shown as chapters, chapters as sections | `[structure] chapter_level = 2` |
| Large pull quotes shown as headings | `[pdf] unmatched_large = "callout"` |
| Real headings missing (book without outline) | lower `[pdf] heading_min_ratio`, for example `1.04` |
| Running heads or page numbers left in the text | raise `[pdf] header_band` / `footer_band`, for example `0.1` |
| Framed prose shown as a code grid, or the reverse | `[pdf] code_boxes = "prose"` or `"code"` |
| Pseudocode keywords should be small caps | `[pdf] box_smallcaps_fonts = ["FontName"]` |
| Math set in an unusual font is not cut as an image | `[pdf] math_fonts = ["FontPart"]` |
| A wrong character from one font | `[pdf.glyphs.FontPrefix]` mapping |
| Output file too large | `[pdf] image_scale = 2.0` |

Repeat the trial until the sample pages look right. Change the config, not the b1te code, unless a
problem is clearly a general bug. If you fix a bug in b1te, keep the fix general and small.

## 5. Full build and check

```sh
b1te build BOOK_FILE -c book.toml -o BOOK_NAME.html
b1te check BOOK_FILE BOOK_NAME.html
```

A full build of a 500-page PDF takes a few minutes. Look at 3–4 random chapters once more.

## 6. Report

Tell the user:
- the path of the HTML file and its size;
- the numbers from `b1te check`;
- the config you used (paste `book.toml`);
- anything that is still wrong, with the chapter and page, so the user can decide.

Do not publish or upload the file unless the user asks. Only share books whose license allows it.

---

## Chat-only AIs

An AI without a shell cannot run b1te, but it can still write the config. Run these yourself:

```sh
b1te inspect BOOK_FILE > inspect.txt
b1te build BOOK_FILE --pages 1-40 --draft -o trial.html
b1te check BOOK_FILE trial.html --pages 1-40 > check.txt
```

Then paste `inspect.txt`, `check.txt` and `examples/book.toml` into the chat with this message:

> Here is the output of `b1te inspect` and `b1te check` for my book, and the b1te config reference.
> Write a `book.toml` for this book: fill `[book]` from the metadata, set `[structure]` from the outline,
> add 2–4 kebab-case topic tags per chapter in `[tags.chapters]`, and set any `[pdf]` keys that the
> inspect output shows are needed. Explain each non-default value in one line.

Build with the config the AI returns, look at the result, and paste any problems back.
