"""Book model -> one self-contained HTML file.

A book model is a dict from a converter:
  {title, author, language, description?, cover?, source_kind, stats, chapters: [
     {id, title, num, kind ("front" | "part" | "chapter" | "index"), html, sections: [(lvl, id, title)],
      footnotes: [{id, label, html}], tags: set, sec_tags: {section_id: set}}]}
"""
import html as _html
import json
import re
from pathlib import Path

from .util import attr, esc, norm, slug

TEMPLATE = Path(__file__).with_name("template.html")
AUTO_TAGS = {"figures", "code", "math", "tables", "exercises", "boxes"}
REPO = "https://github.com/R1ftzy/b1te"


def about_chapter(book, cfg):
    b = cfg["book"]
    st = book.get("stats", {})
    rows = []
    if book.get("author"):
        rows.append(("Author", esc(book["author"])))
    src = book["source_kind"]
    if st.get("pages"):
        src += f", {st['pages']} pages"
    elif st.get("documents"):
        src += f", {st['documents']} documents"
    rows.append(("Source", src))
    if b["source_url"]:
        rows.append(("Original", f'<a href="{attr(b["source_url"])}" target=_blank rel=noopener>{esc(b["source_url"])}</a>'))
    lic = b["license"] or book.get("rights") or ""
    if lic:
        rows.append(("License", f'<a href="{attr(b["license_url"])}" target=_blank rel=noopener>{esc(lic)}</a>' if b["license_url"] else esc(lic)))
    rows.append(("Chapters", str(sum(1 for c in book["chapters"] if c["kind"] == "chapter"))))
    out = ['<header class="chap-head"><span class="cn">About</span><h1 id="about">About this edition</h1></header>']
    if book.get("cover"):
        out.append(f'<img class="cover" src="{book["cover"]}" alt="Cover">')
    out.append(f'<p class="byline"><b>{esc(book["title"])}</b>{" by " + esc(book["author"]) if book.get("author") else ""}</p>')
    desc = b["description"] or book.get("description") or ""
    if desc:
        out.append(f"<p>{esc(desc)}</p>")
    out.append('<dl class="meta">' + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>")
    if b["note"]:
        out.extend(f"<p>{esc(p.strip())}</p>" for p in b["note"].split("\n\n") if p.strip())
    out.append('<aside class="note"><p><b>Reading this file.</b> Use the contents on the left, or press <kbd>/</kbd> to search. '
               'Type <kbd>#</kbd> in the search box to search by tag. Use <kbd>[</kbd> and <kbd>]</kbd> to go to the previous or next chapter. '
               'The <b>Aa</b> button sets the theme, the mode, the font and the text size.</p>'
               f'<p>This file was made from the {esc(book["source_kind"])} with <a href="{REPO}" target=_blank rel=noopener>b1te</a>. '
               'Figures and equations are images cut from the original. Some layout may differ from the original.</p></aside>')
    return {"id": "about", "title": "About this edition", "num": "", "kind": "front", "html": "\n".join(out),
            "sections": [(1, "about", "About this edition")], "footnotes": [], "tags": set(), "sec_tags": {}}


def chapter_tags(c, cfg):
    tags = set(c.get("tags") or ())
    sec = {k: set(v) for k, v in (c.get("sec_tags") or {}).items()}
    want = cfg["tags"]["chapters"]
    for key, tl in want.items():
        if norm(key) and (norm(key) == norm(c["title"]) or (c["num"] and str(key) == str(c["num"]))):
            tags |= set(tl if isinstance(tl, list) else [tl])
    if not cfg["tags"]["auto"]:
        tags -= AUTO_TAGS
        sec = {k: v - AUTO_TAGS for k, v in sec.items()}
    tags = {slug(t) for t in tags if t}
    sec = {k: {slug(t) for t in v if t} for k, v in sec.items()}
    allt = set(tags)
    for v in sec.values():
        allt |= v
    return sorted(allt), sec


def render(book, cfg, template=None):
    chapters = list(book["chapters"])
    if cfg["site"]["about_page"]:
        chapters.insert(0, about_chapter(book, cfg))
    nav, body = [], []
    for ci, c in enumerate(chapters):
        tags, sec = chapter_tags(c, cfg)
        content = c["html"]
        if f'id="{c["id"]}"' not in content:
            content = f'<header class="chap-head"><h1 id="{c["id"]}">{esc(c["title"])}</h1></header>\n' + content
        if c["footnotes"]:
            fn = ['<section class="footnotes"><h2 class="fnh">Notes</h2><ol>']
            for f in c["footnotes"]:
                fn.append(f'<li id="fn-{f["id"]}"><span class="fnl">{esc(str(f["label"]))}</span> {f["html"]} '
                          f'<a class="back" href="#fnr-{f["id"]}" aria-label="Back to text">↩</a></li>')
            fn.append("</ol></section>")
            content += "\n" + "".join(fn)
        label = (f"{c['num']}. " if c["num"] and c["kind"] == "chapter" else "") + c["title"]
        if tags:
            tagdiv = '<div class="chap-tags">' + "".join(f'<button class="tag" data-tag="{t}">#{t}</button>' for t in tags) + "</div>"
            if "</header>" in content:
                content = content.replace("</header>", tagdiv + "</header>", 1)
            else:
                content = re.sub(r"(</h1>)", lambda m: m.group(1) + tagdiv, content, count=1)
        body.append(f'<article class="chapter k-{c["kind"]}" id="chap-{c["id"]}" data-chapter="{ci}" data-title="{attr(_html.unescape(re.sub(r"<[^>]+>", "", label)))}" '
                    f'data-tags="{" ".join(tags)}" hidden>{content}</article>')
        items = []
        for lvl, hid, title in c["sections"][1:]:
            if lvl > 3:
                continue
            st = " ".join(sorted(sec.get(hid, ())))
            items.append(f'<li class="l{lvl}"><a href="#{hid}" data-tags="{st}">{esc(title)}</a></li>')
        cls = "nch npart" if c["kind"] == "part" else "nch"
        nav.append(f'<li class="{cls}" data-chapter="{ci}" data-tags="{" ".join(tags)}"><a class="nch-a" href="#{c["id"]}">'
                   f'<span class="nnum">{esc(c["num"] or "")}</span><span class="ntitle">{esc(c["title"])}</span></a>'
                   + (f'<ul>{"".join(items)}</ul>' if items else "") + "</li>")
    html_body = "\n".join(body)
    html_body = fix_links(html_body)
    tpl = Path(template or TEMPLATE).read_text(encoding="utf-8")
    site = cfg["site"]
    defaults = {"theme": site["theme"], "mode": site["mode"], "font": site["font"], "size": 15, "width": "normal",
                "pages": False, "justify": False}
    desc = cfg["book"]["description"] or book.get("description") or f"{book['title']} as a single searchable HTML book."
    first = chapters[0]["id"] if chapters else ""
    rep = {
        "{{TITLE}}": esc(book["title"] or "Untitled"),
        "{{AUTHOR}}": esc(book.get("author") or ""),
        "{{LANG}}": attr(book.get("language") or "en"),
        "{{DESCRIPTION}}": attr(desc[:300]),
        "{{BOOK_ID}}": slug(book["title"] or "book")[:40],
        "{{DEFAULTS_JSON}}": json.dumps(defaults),
        "{{FIRST}}": first,
        "{{NAV}}": "\n".join(nav),
    }
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    return tpl.replace("{{BODY}}", html_body)


A_RE = re.compile(r'<a ([^>]*?)href="#([^"]*)"([^>]*)>(.*?)</a>', re.S)


def fix_links(h):
    """Drop links whose target id is missing (pages that were skipped, notes that were not found)."""
    ids = set(re.findall(r'\sid="([^"]+)"', h))
    h = re.sub(r' ?<a class="back" href="#([^"]+)"[^>]*>↩</a>', lambda m: m.group(0) if m.group(1) in ids else "", h)

    def sub(m):
        target = _html.unescape(m.group(2))
        if target in ids:
            return m.group(0)
        if not target:
            return m.group(4)
        own = re.search(r'\sid="([^"]+)"', " " + m.group(1) + m.group(3))
        return (f'<span id="{own.group(1)}">' if own else "") + m.group(4) + ("</span>" if own else "")
    return A_RE.sub(sub, h)
