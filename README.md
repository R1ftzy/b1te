# b1te

<sub>book2site</sub>

Turn a PDF or EPUB book into one self-contained HTML file: chapters, tags, search, footnote popovers,
nine themes in light and dark, and a font picker. Images are embedded, so the file works offline.

![A chapter in the default light theme](docs/light.webp)
![Catppuccin dark](docs/dark.webp)
![An EPUB in sepia with Literata](docs/epub.webp)
![Settings panel: themes, mode, fonts](docs/settings.webp)

## Use

Python 3.11+.

```sh
git clone https://github.com/R1ftzy/b1te && cd b1te
python -m venv .venv && . .venv/bin/activate && pip install -e .

b1te inspect book.pdf                          # outline, fonts, problems
b1te build book.pdf --pages 1-60 --draft       # quick trial
b1te build book.pdf -c book.toml -o book.html  # full build
b1te check book.pdf book.html                  # broken links, missing notes, word coverage
```

EPUB works the same way. A config is optional: [`examples/book.toml`](examples/book.toml) lists every key.

## With an AI

Give [`PROMPT.md`](PROMPT.md) and your book to an AI coding agent (Claude Code, Codex, Cursor and others).
It inspects the book, tunes the config, builds and checks the result.

## Limits

- Scanned PDFs need OCR first (`ocrmypdf in.pdf out.pdf`).
- PDF figures and equations become images.

MIT license. Only convert books you have the right to share.
