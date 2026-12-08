"""b1te command line: build, inspect, check."""
import argparse
import re
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path

from . import __version__
from .config import load


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def kind_of(path):
    p = str(path).lower()
    if p.endswith(".epub"):
        return "epub"
    if p.endswith(".pdf"):
        return "pdf"
    with open(path, "rb") as f:
        head = f.read(4)
    return "pdf" if head == b"%PDF" else "epub" if head[:2] == b"PK" else ""


# ---------------------------------------------------------------------- build
def cmd_build(a):
    cfg = load(a.config)
    k = kind_of(a.input)
    t0 = time.time()
    if k == "pdf":
        from .pdf import PdfConverter
        conv = PdfConverter(a.input, cfg, pages=a.pages, draft=a.draft, log=log)
    elif k == "epub":
        if a.pages:
            log("--pages applies to PDF input only; ignored")
        from .epub import EpubConverter
        conv = EpubConverter(a.input, cfg, draft=a.draft, log=log)
    else:
        sys.exit(f"b1te: {a.input}: not a PDF or EPUB file")
    book = conv.convert()
    if not book["title"]:
        book["title"] = Path(a.input).stem.replace("_", " ").replace("-", " ")
    from .render import render
    html = render(book, cfg)
    out = Path(a.output or Path(a.input).with_suffix(".html").name)
    out.write_text(html, encoding="utf-8")
    for w in getattr(conv, "warnings", [])[:30]:
        log("warning:", w)
    nfn = sum(len(c["footnotes"]) for c in book["chapters"])
    log(f"wrote {out}  {out.stat().st_size / 1e6:.1f} MB  chapters={len(book['chapters'])} footnotes={nfn} "
        f"images={book['stats'].get('images', 0)}  {time.time() - t0:.0f}s")


# ---------------------------------------------------------------------- inspect
def inspect_pdf(path):
    import pymupdf as fitz
    doc = fitz.open(path)
    md = doc.metadata or {}
    print(f"PDF  pages={len(doc)}  size={doc[0].rect.width:.0f}x{doc[0].rect.height:.0f}pt")
    for k in ("title", "author", "subject", "creator", "producer"):
        if md.get(k):
            print(f"  {k}: {md[k]}")
    labels = []
    for i in (0, 1, 2, 10, 20, len(doc) // 2, len(doc) - 1):
        if 0 <= i < len(doc):
            try:
                labels.append(f"{i + 1}->{doc[i].get_label() or '-'}")
            except Exception:
                pass
    print("  page labels (index->label):", ", ".join(labels))
    toc = doc.get_toc()
    lv = Counter(e[0] for e in toc)
    print(f"\nOutline: {len(toc)} entries, by level {dict(sorted(lv.items()))}")
    for e in toc[:80]:
        print(f"  {'  ' * (e[0] - 1)}L{e[0]} p{e[2]:<4} {e[1][:90]}")
    if len(toc) > 80:
        print(f"  ... {len(toc) - 80} more")
    sizes, fonts, chars, imgs, draws = Counter(), Counter(), 0, 0, 0
    step = max(1, len(doc) // 60)
    sample = range(0, len(doc), step)
    empty = 0
    for p in sample:
        pg = doc[p]
        d = pg.get_text("dict", flags=0)
        n = 0
        for b in d["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    t = s["text"].strip()
                    if t:
                        sizes[round(s["size"] * 2) / 2] += len(t)
                        fonts[s["font"]] += len(t)
                        n += len(t)
                        chars += len(t)
        if n < 20:
            empty += 1
        imgs += len(pg.get_image_info())
        draws += len(pg.get_drawings())
    print(f"\nSampled {len(sample)} pages: {chars} characters, {imgs} images, {draws} vector drawings, {empty} pages with almost no text")
    if empty > len(sample) * 0.6:
        print("  WARNING: most pages have no text layer. This looks like a scan: run OCR first (for example `ocrmypdf in.pdf out.pdf`).")
    print("\nText sizes (pt: share of characters):")
    tot = sum(sizes.values()) or 1
    for s, n in sorted(sizes.items(), key=lambda x: -x[1])[:12]:
        print(f"  {s:5.1f}  {100 * n / tot:5.1f}%")
    print("\nFonts:")
    for f, n in fonts.most_common(25):
        print(f"  {100 * n / tot:5.1f}%  {f}")
    bad = Counter()
    for p in sample:
        for b in doc[p].get_text("rawdict", flags=0)["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    for c in s["chars"]:
                        if c["c"] == "�" or (0xE000 <= ord(c["c"]) <= 0xF8FF):
                            bad[s["font"]] += 1
    if bad:
        print("\nFonts with unknown glyphs (shown as small images unless mapped in [pdf.glyphs]):")
        for f, n in bad.most_common(10):
            print(f"  {n:5d}  {f}")
    print("\nNext: write a config TOML if the defaults need help (see config.toml in the b1te repo), then `b1te build`.")
    if not toc:
        print("  No outline: chapters will be found from large or bold lines. Check the result, or add [structure] settings.")
    elif lv and min(lv) == 1 and lv.get(1, 0) < 6 and lv.get(2, 0) > 6:
        print("  Level 1 has few entries: if they are parts, set [structure] chapter_level = 2.")


def inspect_epub(path):
    from .config import DEFAULTS
    from .epub import EpubConverter
    c = EpubConverter(path, DEFAULTS, log=lambda *a: None)
    print(f"EPUB  spine documents={len(c.spine)}  contents entries={len(c.toc)}  stylesheet classes={len(c.css)}")
    for k, v in c.meta.items():
        if v:
            print(f"  {k}: {v[:200]}")
    print(f"  cover: {c.cover or '-'}")
    lv = Counter(e["lvl"] for e in c.toc)
    print(f"\nContents by level {dict(sorted(lv.items()))}")
    for e in c.toc[:80]:
        print(f"  {'  ' * (e['lvl'] - 1)}L{e['lvl']} {e['title'][:80]}  -> {e['href']}{'#' + e['frag'] if e['frag'] else ''}")
    if len(c.toc) > 80:
        print(f"  ... {len(c.toc) - 80} more")
    print("\nSpine:")
    for h in c.spine[:40]:
        print("  ", h)
    if len(c.spine) > 40:
        print(f"   ... {len(c.spine) - 40} more")


def cmd_inspect(a):
    k = kind_of(a.input)
    if k == "pdf":
        inspect_pdf(a.input)
    elif k == "epub":
        inspect_epub(a.input)
    else:
        sys.exit(f"b1te: {a.input}: not a PDF or EPUB file")


# ---------------------------------------------------------------------- check
WORD = re.compile(r"[^\W\d_]{3,}")


def words(text):
    return (w.lower() for w in WORD.findall(unicodedata.normalize("NFKC", text)))


def html_text(h):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(h, "html.parser")
    for t in soup(["script", "style", "nav", "header"]):
        t.decompose()
    main = soup.find("main") or soup
    return main.get_text(" ")


def cmd_check(a):
    h = Path(a.output).read_text(encoding="utf-8")
    m = re.search(r"<main.*?</main>", h, re.S)
    body = m.group(0) if m else h
    ids = set(re.findall(r'\sid="([^"]+)"', h))
    hrefs = re.findall(r'href="#([^"]*)"', body + "".join(re.findall(r'<nav><ol class="toc".*?</ol></nav>', h, re.S)))
    broken = Counter(x for x in hrefs if x and x not in ids)
    refs = re.findall(r'<sup class="fnref"><a [^>]*?href="#([^"]+)"', h)
    fn_missing = [r for r in refs if r not in ids]
    chapters = len(re.findall(r'<article class="chapter', h))
    imgs = len(re.findall(r"<img ", h))
    print(f"{a.output}: {len(h) / 1e6:.1f} MB, {chapters} chapters, {imgs} images")
    print(f"internal links: {len(hrefs)}, broken: {sum(broken.values())}")
    for x, n in broken.most_common(10):
        print(f"  #{x} x{n}")
    print(f"footnote references: {len(refs)}, without a note: {len(fn_missing)}")
    words_out = Counter(words(html_text(h)))
    k = kind_of(a.input)
    if k == "pdf":
        import pymupdf as fitz
        from .util import parse_pages
        doc = fitz.open(a.input)
        src = Counter()
        for p in sorted(parse_pages(a.pages, len(doc))):
            src.update(words(doc[p].get_text()))
    elif k == "epub":
        import zipfile
        z = zipfile.ZipFile(a.input)
        src = Counter()
        for n in z.namelist():
            if n.lower().endswith((".xhtml", ".html", ".htm")):
                src.update(words(html_text(z.read(n).decode("utf-8", "replace"))))
    else:
        return
    tot = sum(src.values())
    found = sum(min(n, words_out.get(w, 0)) for w, n in src.items())
    print(f"word coverage: {100 * found / max(tot, 1):.1f}% of {tot} source words appear in the output")
    miss = Counter({w: n - words_out.get(w, 0) for w, n in src.items() if n > words_out.get(w, 0)})
    print("most missing words:", ", ".join(f"{w}({n})" for w, n in miss.most_common(15)))
    print("(figures and equations are images, so their words count as missing; running heads are dropped on purpose.)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="b1te", description="Turn a PDF or EPUB book into one self-contained, themed HTML file.")
    ap.add_argument("--version", action="version", version=f"b1te {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="convert a book to HTML")
    b.add_argument("input")
    b.add_argument("-c", "--config", help="TOML config (see config.toml in the b1te repo)")
    b.add_argument("-o", "--output", help="output .html (default: input name with .html, in the current folder)")
    b.add_argument("--pages", help="PDF pages to convert, e.g. 1-40,100- (for quick trials)")
    b.add_argument("--draft", action="store_true", help="smaller, faster images (for trials)")
    b.set_defaults(fn=cmd_build)
    i = sub.add_parser("inspect", help="show what b1te sees in a book: outline, fonts, sizes, glyph problems")
    i.add_argument("input")
    i.set_defaults(fn=cmd_inspect)
    c = sub.add_parser("check", help="check an output file: links, footnotes, word coverage against the source")
    c.add_argument("input")
    c.add_argument("output")
    c.add_argument("--pages", help="the same --pages used for build")
    c.set_defaults(fn=cmd_check)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
