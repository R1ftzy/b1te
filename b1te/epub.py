"""EPUB -> book model.

An EPUB is already HTML, so this converter mostly cleans it: it follows the spine and the
table of contents, keeps the semantic HTML, turns the book's CSS classes into a few
semantic classes (italic, bold, small caps, centred ...), inlines images as data URIs,
rewrites links between files, and marks footnote references for the popovers.
"""
import io
import posixpath
import re
import sys
import zipfile
from collections import defaultdict
from urllib.parse import unquote, urldefrag
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from PIL import Image

from .util import Ids, data_uri, encode_image, norm, slug

NS = {
    "c": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "ncx": "http://www.daisy.org/z3986/2005/ncx/",
}
KEEP_TAGS = {
    "p", "div", "span", "a", "em", "i", "strong", "b", "u", "s", "small", "big", "sub", "sup", "code", "kbd", "samp", "var",
    "pre", "blockquote", "q", "cite", "abbr", "dfn", "mark", "br", "hr", "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "colgroup", "col", "img", "figure", "figcaption",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "aside", "header", "footer", "nav", "main", "address",
    "ruby", "rt", "rp", "bdi", "bdo", "wbr", "time", "del", "ins", "picture", "svg", "math",
}
DROP_TAGS = {"script", "style", "link", "meta", "head", "title", "iframe", "object", "embed", "form", "input",
             "button", "select", "textarea", "noscript", "template", "audio", "video", "source", "canvas"}
KEEP_ATTRS = {"id", "href", "src", "alt", "title", "colspan", "rowspan", "lang", "start", "type", "value", "reversed",
              "datetime", "dir", "scope", "headers", "span"}
SEM = ("i", "b", "sc", "center", "right", "tt", "sup", "sub", "hide", "uc")


def _local(tag):
    return tag.split("}")[-1]


class EpubConverter:
    def __init__(self, path, cfg, draft=False, log=None):
        self.path = str(path)
        self.z = zipfile.ZipFile(self.path)
        self.cfg = cfg
        self.ec = cfg["epub"]
        self.draft = draft
        self.log = log or (lambda *a: print(*a, file=sys.stderr))
        self.ids = Ids()
        self.img_count = 0
        self.img_bytes = 0
        self.img_cache = {}
        self.read_package()

    # ------------------------------------------------------------------ package
    def read(self, name):
        try:
            return self.z.read(name)
        except KeyError:
            low = {n.lower(): n for n in self.z.namelist()}
            return self.z.read(low[name.lower()])

    def read_package(self):
        cont = ET.fromstring(self.read("META-INF/container.xml"))
        rf = cont.find(".//c:rootfile", NS)
        self.opf_path = rf.get("full-path")
        base = posixpath.dirname(self.opf_path)
        opf = ET.fromstring(self.read(self.opf_path))
        md = opf.find("opf:metadata", NS)

        def dc(name):
            el = md.find(f"dc:{name}", NS) if md is not None else None
            return (el.text or "").strip() if el is not None and el.text else ""
        self.meta = {"title": dc("title"), "author": ", ".join((e.text or "").strip() for e in md.findall("dc:creator", NS)) if md is not None else "",
                     "language": dc("language"), "rights": dc("rights"), "description": re.sub(r"<[^>]+>", "", dc("description"))}
        self.manifest = {}
        cover_id = None
        if md is not None:
            for m in md.findall("opf:meta", NS):
                if m.get("name") == "cover":
                    cover_id = m.get("content")
        for it in opf.find("opf:manifest", NS):
            href = unquote(it.get("href", ""))
            full = posixpath.normpath(posixpath.join(base, href)) if base else posixpath.normpath(href)
            self.manifest[it.get("id")] = {"href": full, "type": it.get("media-type", ""), "props": it.get("properties", "") or ""}
            if "cover-image" in (it.get("properties") or ""):
                cover_id = it.get("id")
        self.by_href = {v["href"]: k for k, v in self.manifest.items()}
        spine = opf.find("opf:spine", NS)
        self.spine = []
        for ir in spine.findall("opf:itemref", NS):
            item = self.manifest.get(ir.get("idref"))
            if item and ("html" in item["type"] or item["href"].endswith((".xhtml", ".html", ".htm"))):
                self.spine.append(item["href"])
        self.cover = self.manifest.get(cover_id, {}).get("href") if cover_id else None
        self.toc = []
        nav = next((v for v in self.manifest.values() if "nav" in v["props"].split()), None)
        if nav:
            self.toc = self.parse_nav(nav["href"])
        if not self.toc:
            ncx_id = spine.get("toc")
            ncx = self.manifest.get(ncx_id) if ncx_id else next((v for v in self.manifest.values() if v["type"] == "application/x-dtbncx+xml"), None)
            if ncx:
                self.toc = self.parse_ncx(ncx["href"])
        self.css = self.parse_css()
        self.log(f"EPUB: {len(self.spine)} spine documents, {len(self.toc)} contents entries")

    def parse_nav(self, href):
        soup = BeautifulSoup(self.read(href), "html.parser")
        navs = soup.find_all("nav")
        nav = next((n for n in navs if "toc" in (n.get("epub:type") or "") or n.get("role") == "doc-toc"), navs[0] if navs else None)
        if nav is None:
            return []
        out = []
        base = posixpath.dirname(href)

        def walk(ol, lvl):
            for li in ol.find_all("li", recursive=False):
                a = li.find(["a", "span"], recursive=False) or li.find("a")
                if a is not None and a.name == "a" and a.get("href"):
                    path, frag = urldefrag(unquote(a["href"]))
                    full = posixpath.normpath(posixpath.join(base, path)) if path else href
                    out.append({"lvl": lvl, "title": " ".join(a.get_text(" ").split()), "href": full, "frag": frag})
                sub = li.find(["ol", "ul"], recursive=False)
                if sub is not None:
                    walk(sub, lvl + 1)
        top = nav.find(["ol", "ul"])
        if top is not None:
            walk(top, 1)
        return out

    def parse_ncx(self, href):
        root = ET.fromstring(self.read(href))
        base = posixpath.dirname(href)
        out = []

        def walk(el, lvl):
            for np in el.findall("ncx:navPoint", NS):
                lab = np.find("ncx:navLabel/ncx:text", NS)
                con = np.find("ncx:content", NS)
                if con is not None:
                    path, frag = urldefrag(unquote(con.get("src", "")))
                    out.append({"lvl": lvl, "title": " ".join(((lab.text if lab is not None else "") or "").split()),
                                "href": posixpath.normpath(posixpath.join(base, path)), "frag": frag})
                walk(np, lvl + 1)
        nm = root.find("ncx:navMap", NS)
        if nm is not None:
            walk(nm, 1)
        return out

    def parse_css(self):
        """class name -> set of semantic classes, from the book's stylesheets."""
        rules = defaultdict(set)
        for v in self.manifest.values():
            if v["type"] != "text/css":
                continue
            try:
                css = self.read(v["href"]).decode("utf-8", "replace")
            except KeyError:
                continue
            css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
            for sel, body in re.findall(r"([^{}@]+)\{([^{}]*)\}", css):
                sem = self.style_sem(body)
                if not sem:
                    continue
                for one in sel.split(","):
                    m = re.fullmatch(r"\s*[\w-]*\.([\w-]+)\s*", one)
                    if m:
                        rules[m.group(1)] |= sem
        return rules

    @staticmethod
    def style_sem(body):
        b = body.lower()
        sem = set()
        if re.search(r"font-style\s*:\s*(italic|oblique)", b):
            sem.add("i")
        if re.search(r"font-weight\s*:\s*(bold|bolder|[6-9]00)", b):
            sem.add("b")
        if re.search(r"font-variant\s*:\s*small-caps|font-variant-caps\s*:\s*(all-)?small-caps", b):
            sem.add("sc")
        if re.search(r"text-transform\s*:\s*uppercase", b):
            sem.add("uc")
        if re.search(r"text-align\s*:\s*center", b):
            sem.add("center")
        if re.search(r"text-align\s*:\s*right", b):
            sem.add("right")
        if re.search(r"font-family\s*:[^;]*(mono|courier|consol|code)", b):
            sem.add("tt")
        if re.search(r"vertical-align\s*:\s*super", b):
            sem.add("sup")
        if re.search(r"vertical-align\s*:\s*sub", b):
            sem.add("sub")
        if re.search(r"display\s*:\s*none", b):
            sem.add("hide")
        return sem

    # ------------------------------------------------------------------ assets
    def image_uri(self, full):
        if full in self.img_cache:
            return self.img_cache[full]
        try:
            data = self.read(full)
        except KeyError:
            self.img_cache[full] = None
            return None
        mid = self.by_href.get(full)
        mime = self.manifest[mid]["type"] if mid else ""
        if not mime:
            ext = full.rsplit(".", 1)[-1].lower()
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "svg": "image/svg+xml", "webp": "image/webp"}.get(ext, "image/png")
        uri, w, h = None, None, None
        if mime != "image/svg+xml":
            try:
                im = Image.open(io.BytesIO(data))
                w, h = im.size
                if len(data) > self.ec["recompress_over"] or im.width > self.ec["max_image_width"]:
                    photo = mime == "image/jpeg" or (im.mode in ("RGB", "RGBA") and len(data) > 200_000)
                    im.load()
                    uri, w, h, nb = encode_image(im, photo=photo, draft=self.draft, max_width=self.ec["max_image_width"])
                    data = None
                    self.img_bytes += nb
            except Exception:
                pass
        if uri is None:
            uri = data_uri(data, mime)
            self.img_bytes += len(data)
        self.img_count += 1
        self.img_cache[full] = (uri, w, h)
        return self.img_cache[full]

    # ------------------------------------------------------------------ documents
    def doc_key(self, href):
        return "d" + str(self.spine.index(href)) if href in self.spine else "x" + slug(href)

    def clean(self, el, href):
        """Sanitise one parsed document in place."""
        base = posixpath.dirname(href)
        key = self.doc_key(href)
        for c in el.find_all(string=lambda s: isinstance(s, Comment)):
            c.extract()
        for t in el.find_all(list(DROP_TAGS)):
            t.decompose()
        for t in el.find_all(True):
            name = t.name.lower().split(":")[-1]
            if t.find_parent(["svg", "math"]) is not None:
                for a in list(t.attrs):
                    if a.lower().startswith("on") or a.lower() == "style":
                        del t[a]
                if name == "image":
                    for a in ("xlink:href", "href"):
                        if t.get(a):
                            r = self.image_uri(posixpath.normpath(posixpath.join(base, unquote(t[a]))))
                            if r:
                                t[a] = r[0]
                continue
            etype = t.get("epub:type") or t.get("role") or ""
            sem = set()
            for c in t.get("class") or []:
                sem |= self.css.get(c, set())
            if t.get("style"):
                sem |= self.style_sem(t["style"])
            if name not in KEEP_TAGS:
                t.name = "div" if name in ("body", "html") else "span"
                name = t.name
            else:
                t.name = name
            attrs = {}
            for a, v in t.attrs.items():
                if a in KEEP_ATTRS:
                    attrs[a] = v
            if name in ("svg", "math"):
                attrs = {a: v for a, v in t.attrs.items() if not a.lower().startswith("on") and a.lower() != "style"}
            if etype:
                attrs["data-type"] = etype if isinstance(etype, str) else " ".join(etype)
            if sem - {"hide"}:
                attrs["class"] = " ".join(sorted(x for x in sem if x in SEM and x != "hide"))
            if "hide" in sem and name not in ("a",):
                t.decompose()
                continue
            t.attrs = attrs
            if t.get("id"):
                t["id"] = f"{key}-{t['id']}"
            if name == "img":
                src = t.get("src", "")
                full = posixpath.normpath(posixpath.join(base, unquote(src)))
                r = self.image_uri(full) if src and not src.startswith("data:") else None
                if r:
                    t["src"] = r[0]
                    if r[1] and r[2]:
                        t["width"], t["height"] = str(r[1]), str(r[2])
                t["loading"] = "lazy"
                t["decoding"] = "async"
                alone = t.parent is not None and not t.parent.get_text(strip=True) and len(t.parent.find_all("img")) == 1
                t["class"] = "eimg block" if alone else "eimg"
                if t.get("alt") is None:
                    t["alt"] = ""
            if name == "a" and t.get("href"):
                t["href"] = self.rewrite_href(t["href"], base)
                if t["href"].startswith(("http:", "https:")):
                    t["target"] = "_blank"
                    t["rel"] = "noopener"
            if name == "pre":
                t["class"] = (t.get("class", "") + " code").strip()
        return el

    def rewrite_href(self, href, base):
        if re.match(r"^[a-z][a-z0-9+.-]*:", href, re.I):
            return href
        path, frag = urldefrag(unquote(href))
        full = posixpath.normpath(posixpath.join(base, path)) if path else None
        if full is None:
            return "#" + (self.cur_key + "-" + frag if frag else self.cur_key)
        if full in self.spine:
            k = self.doc_key(full)
            return f"#{k}-{frag}" if frag else f"#{k}"
        return "#"

    def mark_footnotes(self, soup):
        """Give footnote references the class the popover script looks for."""
        for a in soup.find_all("a", href=True):
            t = (a.get("data-type") or "")
            txt = a.get_text(strip=True)
            in_sup = a.find_parent("sup") is not None or a.find("sup") is not None
            looks = "noteref" in t or (in_sup and re.fullmatch(r"\[?(\d{1,3}|[*†‡§¶a-z])\]?", txt or "") and a["href"].startswith("#"))
            if looks:
                sup = a.find_parent("sup")
                if sup is None:
                    sup = soup.new_tag("sup")
                    a.wrap(sup)
                sup["class"] = (sup.get("class", "") + " fnref").strip() if isinstance(sup.get("class"), str) else "fnref"

    # ------------------------------------------------------------------ build
    def convert(self):
        title = self.cfg["book"]["title"] or self.meta["title"] or ""
        author = self.cfg["book"]["author"] or self.meta["author"]
        cl = int(self.cfg["structure"]["chapter_level"])
        skip_re = [re.compile(x, re.I) for x in self.cfg["structure"]["skip"]]
        ex_re = re.compile(self.cfg["structure"]["exercises"], re.I)
        # documents -> list of top-level nodes (parsed and cleaned)
        docs = {}
        for href in self.spine:
            self.cur_key = self.doc_key(href)
            raw = self.read(href)
            soup = BeautifulSoup(raw, "html.parser")
            body = soup.find("body") or soup
            self.clean(body, href)
            self.mark_footnotes(body)
            nodes = [n for n in body.children if not (isinstance(n, NavigableString) and not n.strip())]
            docs[href] = nodes
        # chapter starts from the table of contents
        tops = [e for e in self.toc if e["lvl"] <= cl and e["href"] in docs]
        starts = defaultdict(list)  # href -> [(node_index, entry)]
        for e in tops:
            nodes = docs[e["href"]]
            idx = 0
            if e["frag"]:
                fid = f"{self.doc_key(e['href'])}-{e['frag']}"
                for i, n in enumerate(nodes):
                    if isinstance(n, Tag) and (n.get("id") == fid or n.find(id=fid) is not None):
                        idx = i
                        break
            starts[e["href"]].append((idx, e))
        chapters = []
        cur = None

        def new_chapter(t, kind="chapter", entry=None):
            c = {"id": None, "title": t, "num": "", "kind": kind, "part": None, "nodes": [], "anchors": [], "entry": entry}
            chapters.append(c)
            return c
        for href in self.spine:
            nodes = docs[href]
            st = sorted(starts.get(href, []), key=lambda x: x[0])
            if not st and cur is None:
                cur = new_chapter(self.cfg["structure"]["front_title"], "front")
            if not tops and nodes:
                h = next((n for n in nodes if isinstance(n, Tag) and (n.name in ("h1", "h2", "h3") or n.find(["h1", "h2"]))), None)
                t = h.get_text(" ", strip=True) if h is not None else ""
                cur = new_chapter(t[:120] or f"Section {len(chapters) + 1}")
            cuts = [i for i, _ in st]
            pos = 0
            for j, (i, e) in enumerate(st):
                if i > pos and cur is not None:
                    cur["nodes"].extend(nodes[pos:i])
                    pos = i
                cur = new_chapter(e["title"], "part" if e["lvl"] < cl else "chapter", e)
                if j == 0:
                    cur["anchors"].append(self.doc_key(href))
                if any(r.search(e["title"]) for r in skip_re):
                    cur["skip"] = True
            if not st and cur is not None:
                cur["anchors"].append(self.doc_key(href))
            if cur is None:
                cur = new_chapter(self.cfg["structure"]["front_title"], "front")
            cur["nodes"].extend(nodes[pos:])
        out = []
        for c in chapters:
            if c.get("skip"):
                continue
            ch = self.build_chapter(c, ex_re)
            if ch:
                out.append(ch)
        cover = self.image_uri(self.cover)[0] if self.cover and self.image_uri(self.cover) else None
        self.log(f"EPUB: {len(out)} chapters, {self.img_count} images ({self.img_bytes / 1e6:.1f} MB)")
        return {"title": title, "author": author, "language": self.cfg["book"]["language"] or self.meta["language"] or "en",
                "description": self.meta["description"], "rights": self.meta["rights"], "cover": cover, "chapters": out,
                "source_kind": "EPUB", "stats": {"documents": len(self.spine), "images": self.img_count, "image_bytes": self.img_bytes}}

    def build_chapter(self, c, ex_re):
        frag = BeautifulSoup("<div></div>", "html.parser")
        box = frag.div
        for k in c["anchors"]:
            sp = frag.new_tag("span")
            sp["id"] = k
            sp["class"] = "docanchor"
            box.append(sp)
        for n in c["nodes"]:
            box.append(n)
        text = box.get_text(" ", strip=True)
        if not text and not box.find(["img", "svg", "math"]):
            return None
        hid = self.ids.uniq("ch-" + slug(c["title"] or "chapter"))
        # headings: the first one that matches the chapter title becomes the h1
        heads = box.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
        title_head = None
        for h in heads[:3]:
            ht = norm(h.get_text(" ", strip=True))
            if ht and (ht == norm(c["title"]) or norm(c["title"]) in ht or ht in norm(c["title"])):
                title_head = h
                break
        rest = [h for h in heads if h is not title_head]
        minlvl = min([int(h.name[1]) for h in rest] or [2])
        sections = [(1, hid, c["title"])]
        sec_tags = defaultdict(set)
        for h in rest:
            lvl = max(2, min(6, int(h.name[1]) - minlvl + 2))
            h.name = f"h{lvl}"
            if not h.get("id"):
                h["id"] = self.ids.uniq(slug(h.get_text(" ", strip=True)) or "s")
            else:
                self.ids.seen.add(h["id"])
            t = h.get_text(" ", strip=True)
            if lvl <= 3 and t:
                sections.append((lvl, h["id"], t))
            if ex_re.search(t):
                sec_tags[h["id"]].add("exercises")
        if title_head is not None:
            title_head.decompose()
        # auto tags by section
        cur = hid
        for n in box.descendants:
            if not isinstance(n, Tag):
                continue
            if n.name in ("h2", "h3") and n.get("id"):
                cur = n["id"]
            elif n.name in ("img", "svg", "figure"):
                sec_tags[cur].add("figures")
            elif n.name == "pre":
                sec_tags[cur].add("code")
            elif n.name == "math":
                sec_tags[cur].add("math")
            elif n.name == "table":
                sec_tags[cur].add("tables")
        num = ""
        m = re.match(r"^\s*(?:chapter|part)?\s*(\d+|[IVXLC]+)[.:]?\s+(.+)$", c["title"], re.I)
        title = c["title"]
        if m and c["kind"] == "chapter":
            num, title = m.group(1), m.group(2)
        word = "Part " if re.match(r"\s*part\b", c["title"], re.I) else "Chapter " if (num.isdigit() or re.match(r"\s*chapter\b", c["title"], re.I)) else ""
        numtxt = f'<span class="cn">{word}{num}</span>' if num else ""
        head = f'<header class="chap-head">{numtxt}<h1 id="{hid}">{_esc(title)}<a class="hl" href="#{hid}" aria-label="Link to this section">#</a></h1></header>'
        sections[0] = (1, hid, title)
        html = head + box.decode_contents()
        return {"id": hid, "title": title, "num": num, "kind": c["kind"], "part": None, "html": html,
                "sections": sections, "footnotes": [], "tags": set(), "sec_tags": sec_tags}


def _esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
