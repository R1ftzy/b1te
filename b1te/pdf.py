"""PDF -> book model.

The converter reads a text PDF (not a scan) with PyMuPDF and rebuilds its structure:
chapters and sections from the PDF outline (or from font sizes when there is none),
paragraphs, lists, footnotes, captions, framed pseudocode, monospace code, display
math (cut out as images), figures (cut out as images), indexes and internal links.
All numbers that depend on the book's layout are measured from the book itself.
"""
import difflib
import re
import sys
from collections import Counter, defaultdict

import pymupdf as fitz
from PIL import Image

from .util import (Ids, Runs, color_class, encode_image, esc, attr, is_bigop, is_bold, is_italic,
                   is_math, is_mono, norm, parse_pages, slug)

LIG = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st", "­": ""})
LIST_RE = re.compile(r"^\s*([♥♦♣♠★☆✱*]*\s*(?:\d{1,3}\.|\(\d{1,3}\)|\([a-z]{1,4}\)|\([ivx]+\)|[•●◦▪‣–]|\[\d+\]|[a-z]\)))\s")
NUM_RE = re.compile(r"^\s*(?:(?:chapter|part|appendix|lecture|section|unit|book|lesson)\s+)?([0-9]+(?:\.[0-9]+)*|[IVXLC]+|[A-Z](?:\.[0-9]+)+)[.:]?\s+(?=\S)", re.I)
CHAPNUM_RE = re.compile(r"^\s*(?:chapter|part|lecture|appendix|unit|lesson)?\s*([0-9]+|[IVXLC]+|[A-Z])\s*$", re.I)
FN_LABEL_RE = re.compile(r"^\s*(\d{1,3}|[*†‡§¶‖#]{1,3}|[a-z])\s*$")


def U(a, b):
    """Union of two rects that also works for zero-height / zero-width rects."""
    return fitz.Rect(min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


class Line:
    __slots__ = ("page", "x0", "y0", "x1", "y1", "spans", "base", "size", "font", "block")

    def __init__(self, page, spans, block):
        self.page = page
        self.spans = spans
        self.block = block
        self._calc()

    def _calc(self):
        sp = self.spans
        self.x0 = min(s["bbox"][0] for s in sp)
        self.y0 = min(s["bbox"][1] for s in sp)
        self.x1 = max(s["bbox"][2] for s in sp)
        self.y1 = max(s["bbox"][3] for s in sp)
        w = Counter()
        for s in sp:
            if s["text"].strip():
                w[(round(s["size"], 1), round(s["origin"][1], 1), s["font"])] += len(s["text"].strip())
        if w:
            mx = max(k[0] for k in w)
            (size, base, font), _ = max(w.items(), key=lambda kv: (kv[0][0] >= mx * 0.85, kv[1]))
        else:
            size, base, font = sp[0]["size"], sp[0]["origin"][1], sp[0]["font"]
        self.size, self.base, self.font = size, base, font

    @property
    def text(self):
        return "".join(s["text"] for s in self.spans)

    @property
    def rect(self):
        return fitz.Rect(self.x0, self.y0, self.x1, self.y1)

    def merge(self, other):
        self.spans = sorted(self.spans + other.spans, key=lambda s: s["bbox"][0])
        self._calc()

    def bold(self):
        chars = [(len(s["text"].strip()), is_bold(s)) for s in self.spans if s["text"].strip()]
        tot = sum(n for n, _ in chars)
        return tot > 0 and sum(n for n, b in chars if b) >= 0.7 * tot

    def italic(self):
        chars = [(len(s["text"].strip()), is_italic(s)) for s in self.spans if s["text"].strip()]
        tot = sum(n for n, _ in chars)
        return tot > 0 and sum(n for n, b in chars if b) >= 0.6 * tot

    def mono_share(self):
        tot = sum(len(s["text"].strip()) for s in self.spans)
        return sum(len(s["text"].strip()) for s in self.spans if is_mono(s["font"]) or s.get("flags", 0) & 8) / max(1, tot)


def merge_vlines(lines):
    """Merge PyMuPDF lines that share one visual line."""
    lines = sorted(lines, key=lambda l: (l.base, l.x0))
    out = []
    for l in lines:
        hit = None
        for v in out[-6:]:
            ov = min(v.y1, l.y1) - max(v.y0, l.y0)
            h = min(v.y1 - v.y0, l.y1 - l.y0)
            if h > 0 and ov >= 0.55 * h and (abs(v.base - l.base) < 2.5 or l.size < v.size * 0.85 or v.size < l.size * 0.85):
                hit = v
                break
        if hit:
            hit.merge(l)
        else:
            out.append(l)
    return sorted(out, key=lambda l: (round(l.y0), l.x0))


def family(font):
    return re.split(r"[-,+]", font.split("+")[-1])[0].lower()


class PdfConverter:
    def __init__(self, path, cfg, pages=None, draft=False, log=None):
        self.path = str(path)
        self.doc = fitz.open(self.path)
        if self.doc.is_encrypted:
            self.doc.authenticate("")
        self.cfg = cfg
        self.pc = cfg["pdf"]
        self.draft = draft
        self.log = log or (lambda *a: print(*a, file=sys.stderr))
        self.zoom = float(self.pc["image_scale"]) * (0.67 if draft else 1)
        self.selected = parse_pages(pages, len(self.doc))
        self.ids = Ids()
        self.cap_re = re.compile(self.pc["caption_regex"], re.I)
        self.glyphs = {k: v for k, v in (self.pc.get("glyphs") or {}).items()}
        self.math_extra = tuple(self.pc.get("math_fonts") or ())
        self.sc_fonts = tuple(self.pc.get("box_smallcaps_fonts") or ())
        self.img_count = 0
        self.img_bytes = 0
        self.block_right = {}
        self.warnings = []
        self.H = self.doc[0].rect.height
        self.W = self.doc[0].rect.width
        self.analyze()
        self.collect_links()
        self.plan_outline()

    # ------------------------------------------------------------------ analysis
    def analyze(self):
        """Measure body text size, body fonts, running heads/feet and build the hyphenation vocabulary."""
        doc = self.doc
        sizes = Counter()
        fonts = Counter()
        band = defaultdict(Counter)  # key -> pages
        self.vocab = Counter()
        plines = {}
        self.hyph = set()
        self.labels = []
        hb, fb = self.pc["header_band"], self.pc["footer_band"]
        n = len(doc)
        for pno in range(n):
            pg = doc[pno]
            try:
                lab = pg.get_label()
            except Exception:
                lab = ""
            self.labels.append(lab or str(pno + 1))
            d = pg.get_text("dict", flags=0)
            H = pg.rect.height
            pl = []
            plines[pno] = (H, pl)
            for b in d["blocks"]:
                for l in b.get("lines", []):
                    t = "".join(s["text"] for s in l["spans"]).strip()
                    if not t:
                        continue
                    for s in l["spans"]:
                        k = len(s["text"].strip())
                        if k and not is_mono(s["font"]):
                            sizes[round(s["size"] * 2) / 2] += k
                            fonts[(s["font"], round(s["size"] * 2) / 2)] += k
                    pl.append((l["bbox"][1], l["bbox"][3], max(s["size"] for s in l["spans"]), t))
            for ln in pg.get_text().translate(LIG).splitlines():
                toks = ln.split()
                for t in toks[:-1]:
                    t = t.strip(".,;:!?()[]“”\"'’‘").lower()
                    if t:
                        self.vocab[t] += 1
                        if "-" in t:
                            self.hyph.add(t)
        self.body = sizes.most_common(1)[0][0] if sizes else 10.0
        self.u = self.body / 10.5
        self.body_fonts = {f for (f, sz), c in fonts.items() if abs(sz - self.body) <= 0.5 and c >= 0.03 * sizes[self.body]}
        self.body_families = {family(f) for f in self.body_fonts}
        need = max(3, int(0.04 * n))
        self.find_edges(plines)
        for pno, (H, pl) in plines.items():
            et, eb = self.edges[pno]
            for y0, y1, sz, tx in pl:
                if y1 < H * hb or y0 > H * (1 - fb) or y1 <= et or y0 >= eb:
                    key = ("top" if y1 < H / 2 else "bot", re.sub(r"\d+|\b[ivxlc]+\b", "#", tx.lower()))
                    band[key][pno] += 1
        self.furniture = {k for k, v in band.items() if len(v) >= need}
        self.log(f"body text {self.body}pt, fonts: {', '.join(sorted(self.body_fonts)[:6])}; {len(self.furniture)} running head/foot patterns")

    def find_edges(self, plines):
        """Running heads and page numbers that sit just outside the fixed bands.

        The top (bottom) row of a page counts when it is small text, a gap separates it from the
        body, and the same position is the top (bottom) row on many pages.
        """
        body = self.body
        tops, bots = {}, {}
        for pno, (H, pl) in plines.items():
            if len(pl) < 3:
                continue
            s = sorted(pl)
            row = [x for x in s if x[0] <= s[0][0] + 2]
            rest = [x for x in s if x[0] > s[0][0] + 2]
            ry1 = max(x[1] for x in row)
            if rest and ry1 < H * 0.15 and rest[0][0] - ry1 >= 0.6 * body and all(x[2] <= body * 1.05 for x in row):
                tops[pno] = (round(s[0][0]), ry1)
            e = sorted(pl, key=lambda x: -x[1])
            row = [x for x in e if x[1] >= e[0][1] - 2]
            rest = [x for x in e if x[1] < e[0][1] - 2]
            ry0 = min(x[0] for x in row)
            if rest and ry0 > H * 0.82 and ry0 - max(x[1] for x in rest) >= 0.6 * body and all(x[2] <= body * 1.05 for x in row):
                bots[pno] = (round(e[0][1]), ry0)
        need = max(3, int(0.25 * len(plines)))

        def common(d):
            c = Counter(v[0] for v in d.values())
            ok = {y for y in c if sum(n for y2, n in c.items() if abs(y2 - y) <= 2) >= need}
            return {p for p, v in d.items() if v[0] in ok}
        ct, cb = common(tops), common(bots)
        self.edges = {p: (tops[p][1] + 0.5 if p in ct else -1, bots[p][1] - 0.5 if p in cb else 1e9) for p in plines}

    def is_furniture(self, ln, H):
        t = ln.text.strip()
        et, eb = self.edges.get(ln.page, (-1, 1e9))
        if ln.y1 <= et or ln.y0 >= eb:
            return True
        hb, fb = self.pc["header_band"], self.pc["footer_band"]
        top, bot = ln.y1 < H * hb, ln.y0 > H * (1 - fb)
        if not (top or bot):
            return False
        if re.fullmatch(r"[\divxlcIVXLC\s\-–—|·•.§]+", t):
            return True
        key = ("top" if top else "bot", re.sub(r"\d+|\b[ivxlc]+\b", "#", t.lower()))
        if key in self.furniture:
            return True
        if top and family(ln.font) not in self.body_families and ln.size <= self.body * 1.05:
            return True
        return False

    def join_hyphen(self, w1, w2):
        a, b = w1.lower(), w2.lower()
        if not (a[-1:].isalpha() and b[:1].isalpha()):
            return False
        if (a + "-" + b) in self.hyph:
            return False
        if (a + b) in self.vocab:
            return True
        if len(a) >= 3 and len(b) >= 3 and a in self.vocab and b in self.vocab:
            return False
        return True

    # ------------------------------------------------------------------ links
    def collect_links(self):
        self.pending_links = []
        self.page_links = defaultdict(list)
        for pno, pg in enumerate(self.doc):
            for lk in pg.get_links():
                r = lk["from"]
                if lk["kind"] == fitz.LINK_URI and lk.get("uri"):
                    self.page_links[pno].append((r, lk["uri"]))
                elif lk["kind"] in (fitz.LINK_GOTO, fitz.LINK_NAMED):
                    page = lk.get("page")
                    if isinstance(page, str):  # "#page=5&view=Fit" links: text, counted from 1
                        page = int(page) - 1 if page.isdecimal() else None
                    if page is None or page < 0:
                        continue
                    to = lk.get("to")
                    ty = self.H - to.y if to is not None else 0
                    if not 0 <= ty <= self.H:
                        ty = 0
                    key = len(self.pending_links)
                    self.pending_links.append((page, ty, lk.get("nameddest", "") or ""))
                    self.page_links[pno].append((r, f"@@L{key}@@"))

    def pieces(self, pno, s):
        """Split a span into (text, href) pieces using per-character x positions."""
        links = self.page_links.get(pno)
        t = s["text"]
        cx = s.get("cx")
        if not links:
            return [(t, None)]
        if not cx or len(cx) != len(t):
            return [(t, self.link_for(pno, s["bbox"]))]
        cy = (s["bbox"][1] + s["bbox"][3]) / 2
        out = []
        for ch, x in zip(t, cx):
            key = None
            for r, k in links:
                if r.x0 - 0.5 <= x <= r.x1 + 0.5 and r.y0 - 1 <= cy <= r.y1 + 1:
                    key = k
                    break
            if ch.isspace() and out and out[-1][1] is not None:
                key = out[-1][1] if key is None else key
            if out and out[-1][1] == key:
                out[-1][0] += ch
            else:
                out.append([ch, key])
        res = []
        for txt, key in out:
            if key is not None and txt.strip():
                core = txt.strip()
                a = txt.index(core)
                if a:
                    res.append((txt[:a], None))
                res.append((core, key))
                if a + len(core) < len(txt):
                    res.append((txt[a + len(core):], None))
            else:
                res.append((txt, None if not txt.strip() else key))
        return res

    def link_for(self, pno, bbox):
        cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        for r, key in self.page_links.get(pno, ()):
            if r.x0 - 0.5 <= cx <= r.x1 + 0.5 and r.y0 - 0.5 <= cy <= r.y1 + 0.5:
                return key
        return None

    # ------------------------------------------------------------------ outline
    def plan_outline(self):
        st = self.cfg["structure"]
        cl = int(st["chapter_level"])
        toc = self.doc.get_toc(simple=False)
        entries = []
        for t in toc:
            lvl, title, page = t[0], t[1].strip(), t[2] - 1
            if page < 0 or not title:
                continue
            dest = t[3] if len(t) > 3 and isinstance(t[3], dict) else {}
            to = dest.get("to")
            hint = None
            if to is not None:
                hint = self.H - to.y
                if not 0 <= hint <= self.H:
                    hint = None
            entries.append({"lvl": lvl, "title": title, "page": page, "hint": hint, "used": False})
        if not entries:
            entries = self.auto_outline()
            cl = 1
            self.log(f"no PDF outline: built {len(entries)} headings from font sizes")
        self.cl = cl
        skip_re = [re.compile(x, re.I) for x in st["skip"]]
        index_re = [re.compile(x, re.I) for x in st["index"]]
        self.skip_pages, self.index_pages = set(), set()
        tops = [e for e in entries if e["lvl"] <= cl]
        for i, e in enumerate(tops):
            nxt = tops[i + 1]["page"] if i + 1 < len(tops) else len(self.doc)
            rng = set(range(e["page"], max(e["page"] + 1, nxt)))
            if any(r.search(e["title"]) for r in skip_re):
                self.skip_pages |= rng if nxt > e["page"] else set()
                e["skip"] = True
            elif any(r.search(e["title"]) for r in index_re):
                self.index_pages |= rng
                e["index"] = True
        # a page that also starts a normal chapter is not skipped
        for e in tops:
            if not e.get("skip") and e["page"] in self.skip_pages:
                self.skip_pages.discard(e["page"])
        self.by_page = defaultdict(list)
        for e in entries:
            if not e.get("skip"):
                self.by_page[e["page"]].append(e)
        self.entries = entries

    def auto_outline(self):
        """Headings from font sizes, for PDFs without an outline."""
        cands = []
        for pno in range(len(self.doc)):
            for l in merge_vlines(self.page_raw_lines(pno, quick=True)):
                t = l.text.strip()
                if l.size >= self.body * 1.18 and 2 <= len(t) <= 120 and not re.fullmatch(r"[\d\W]+", t):
                    cands.append((round(l.size * 2) / 2, pno, l.y0, t))
        sizes = Counter(c[0] for c in cands)
        levels = [s for s, k in sorted(sizes.items(), reverse=True) if k >= 2][:3]
        out = []
        prev = None
        for size, pno, y, t in cands:
            if size not in levels:
                continue
            lvl = levels.index(size) + 1
            if prev and prev["page"] == pno and prev["lvl"] == lvl and 0 < y - prev["y"] < size * 1.6:
                prev["title"] += " " + t
                prev["y"] = y
                continue
            prev = {"lvl": lvl, "title": t, "page": pno, "hint": y, "y": y, "used": False}
            out.append(prev)
        return out

    def heading_lines(self, pno, lines):
        """Match this page's outline entries to text lines. Returns {id(line): info} and synthetic headings."""
        ents = [e for e in self.by_page.get(pno, []) if not e["used"]]
        found, synthetic = {}, []
        if not ents:
            return found, synthetic
        hmin = float(self.pc["heading_min_ratio"])
        cands = [l for l in lines if (l.size >= self.body * hmin or l.bold()) and len(l.text.strip()) < 250]
        cands.sort(key=lambda l: (l.y0, l.x0))
        taken = set()
        for e in ents:
            want = norm(self.strip_num(e["title"]))
            best, score, span = None, 0.0, []
            for i, c in enumerate(cands):
                if id(c) in taken:
                    continue
                options = [[c]]
                grp = [c]
                for c2 in cands[i + 1:i + 3]:
                    if id(c2) in taken or c2.y0 - grp[-1].y1 > c.size * 1.3 or abs(c2.size - c.size) > 1:
                        break
                    grp = grp + [c2]
                    options.append(list(grp))
                for opt in options:
                    txt = " ".join(x.text for x in opt)
                    have = norm(self.strip_num(txt))
                    if not have and not want:
                        continue
                    r = difflib.SequenceMatcher(None, want, have).ratio()
                    if want and want in have and len(have) <= len(want) + 10:
                        r = max(r, 0.95)
                    if e["hint"] is not None:
                        r -= min(0.12, abs(opt[0].y0 - e["hint"]) / self.H * 0.25)
                    if r > score:
                        best, score, span = opt, r, opt
            if best and score >= 0.62:
                txt = " ".join(x.text for x in span).lstrip("".join(self.cfg["tags"]["markers"]) + " ")
                num = ""
                m = NUM_RE.match(txt)
                if m and not norm(e["title"]).startswith(norm(m.group(1))):
                    num = m.group(1)
                info = {"entry": e, "lines": span, "num": num}
                for x in span:
                    taken.add(id(x))
                    found[id(x)] = info
                e["used"] = True
            else:
                e["used"] = True
                synthetic.append({"entry": e, "y": e["hint"] if e["hint"] is not None else 0, "num": ""})
        # chapter numbers set in a separate big line ("1", "Chapter 3", "II")
        for info in list(found.values()) + synthetic:
            if info["entry"]["lvl"] != self.cl or info.get("num"):
                continue
            hy = info["lines"][0].y0 if info.get("lines") else info["y"]
            for l in lines:
                if id(l) in found or l.size < self.body * 1.3:
                    continue
                m = CHAPNUM_RE.match(l.text)
                if m and -40 <= hy - l.y1 <= 250 or (m and 0 <= l.y0 - hy <= 60):
                    info["num"] = m.group(1)
                    found[id(l)] = {"chapnum": True}
                    break
        return found, synthetic

    @staticmethod
    def strip_num(t):
        t = t.replace("♥", "").replace("★", "")
        m = NUM_RE.match(t)
        return t[m.end():] if m else t

    # ------------------------------------------------------------------ page text
    def page_raw_lines(self, pno, quick=False):
        pg = self.doc[pno]
        H = pg.rect.height
        d = pg.get_text("dict" if quick else "rawdict", flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_MEDIABOX_CLIP)
        lines = []
        for bi, b in enumerate(d["blocks"]):
            if b["type"] != 0:
                continue
            for l in b["lines"]:
                spans = []
                for s in l["spans"]:
                    if quick:
                        s = dict(s)
                        s["text"] = s["text"].translate(LIG)
                        if s["text"]:
                            spans.append(s)
                        continue
                    f = s["font"]
                    gmap = next((v for k, v in self.glyphs.items() if f.startswith(k)), None)
                    text, cx, cb = [], [], []
                    for ch in s["chars"]:
                        c = ch["c"]
                        if gmap and c in gmap:
                            c = gmap[c]
                        c = c.translate(LIG)
                        x = (ch["bbox"][0] + ch["bbox"][2]) / 2
                        for cc in c:
                            text.append(cc)
                            cx.append(x)
                            cb.append((ch["bbox"][0], ch["bbox"][2]))
                    s = {k: v for k, v in s.items() if k != "chars"}
                    s["text"] = "".join(text)
                    s["cx"] = cx
                    s["cb"] = cb
                    if s["text"]:
                        spans.append(s)
                if not spans or not "".join(s["text"] for s in spans).strip():
                    continue
                ln = Line(pno, spans, bi)
                if self.is_furniture(ln, H):
                    continue
                lines.append(ln)
        if not quick:
            per = defaultdict(list)
            for ln in lines:
                per[ln.block].append(ln)
            for b, ls in per.items():
                if len(ls) >= 2:
                    self.block_right[(pno, b)] = max(x.x1 for x in ls)
        return lines

    # ------------------------------------------------------------------ inline runs
    def need_space(self, prev, s, line):
        if prev is None:
            return False
        a, b = prev["text"], s["text"]
        if not a or not b or a[-1].isspace() or b[0].isspace():
            return False
        return s["bbox"][0] - prev["bbox"][2] > 0.13 * line.size

    def span_classes(self, s, line, boxed=False):
        f = s["font"]
        cls = []
        if is_bold(s):
            cls.append("b")
        if is_italic(s):
            cls.append("i")
        if is_mono(f) and not boxed:
            cls.append("tt")
        cc = color_class(s.get("color", 0))
        if cc:
            cls.append(cc)
        if s["size"] < line.size * 0.86 and s["text"].strip():
            dy = s["origin"][1] - line.base
            if dy < -1.2 * self.u:
                cls.append("sup")
            elif dy > 0.8 * self.u:
                cls.append("sub")
        if boxed and self.sc_fonts and f.startswith(self.sc_fonts) and not is_bold(s) and s["text"].strip()[:1].isupper():
            cls.append("sc")
        return tuple(sorted(cls))

    def glyph_img(self, pno, s, i):
        """Render one character the PDF gives no Unicode for as a small inline image."""
        x0, x1 = s["cb"][i]
        y0, y1 = s["bbox"][1], s["bbox"][3]
        r = fitz.Rect(x0 - 0.3, y0, x1 + 0.3, y1)
        if r.width < 0.5 or r.height < 0.5:
            return ""
        pix = self.doc[pno].get_pixmap(matrix=fitz.Matrix(self.zoom, self.zoom), clip=r, alpha=True)
        im = Image.frombytes("RGBA", (pix.width, pix.height), pix.samples)
        uri, w, h, nb = encode_image(im, draft=self.draft)
        self.img_count += 1
        self.img_bytes += nb
        size = max(1.0, s["size"])
        va = -(y1 - s["origin"][1]) / size
        return (f'<img class="glyph" alt="" src="{uri}" width="{w}" height="{h}" '
                f'style="height:{(y1 - y0) / size:.2f}em;vertical-align:{va:.2f}em">')

    def add_span(self, R, l, s, cls):
        t = s["text"]
        if "�" in t and s.get("cb") and len(s["cb"]) == len(t):
            start = 0
            for i, ch in enumerate(t):
                if ch == "�":
                    if i > start:
                        sub = dict(s, text=t[start:i], cx=s["cx"][start:i], cb=s["cb"][start:i])
                        for txt, href in self.pieces(l.page, sub):
                            R.add(txt, cls, href)
                    R.raw(self.glyph_img(l.page, s, i))
                    start = i + 1
            if start < len(t):
                sub = dict(s, text=t[start:], cx=s["cx"][start:], cb=s["cb"][start:])
                for txt, href in self.pieces(l.page, sub):
                    R.add(txt, cls, href)
            return
        for txt, href in self.pieces(l.page, s):
            R.add(txt, cls, href)

    def add_spans(self, R, l, spans, boxed=False, strip_cls=(), fn_labels=None):
        prev = None
        for s in spans:
            if self.need_space(prev, s, l):
                R.add(" ")
            cls = self.span_classes(s, l, boxed)
            if strip_cls:
                cls = tuple(c for c in cls if c not in strip_cls)
            t = s["text"].strip()
            if fn_labels is not None and "sup" in cls and t in fn_labels:
                R.add(t, (f"fn:{fn_labels.pop(t)}",))
            else:
                self.add_span(R, l, s, cls)
            if s["text"].strip():
                prev = s

    # ------------------------------------------------------------------ drawings
    def page_clusters(self, pno):
        pg = self.doc[pno]
        H, W = pg.rect.height, pg.rect.width
        hb, fb = self.pc["header_band"], self.pc["footer_band"]
        items = []
        for dr in pg.get_drawings():
            r = fitz.Rect(dr["rect"])
            if (r.y1 < H * hb or r.y0 > H * (1 - fb)) and r.height < 3 and r.width > 0.4 * W:
                continue  # rule under a running head / over a running foot
            if r.width < 0.3 and r.height < 0.3:
                continue
            if dr.get("fill") is not None and dr.get("color") is None:
                f = dr["fill"]
                if f and min(f) > 0.985 and r.width > 0.8 * W:
                    continue  # white page background
            if r.width > 0.95 * W and r.height > 0.95 * H:
                continue
            items.append({"r": r, "kind": "d", "items": dr["items"]})
        for im in pg.get_image_info():
            r = fitz.Rect(im["bbox"]) & pg.rect
            if r.width > 2 and r.height > 2 and not (r.width > 0.95 * W and r.height > 0.95 * H and pno not in self.index_pages and self.mostly_text(pno)):
                items.append({"r": r, "kind": "img"})
        n = len(items)
        par = list(range(n))

        def find(a):
            while par[a] != a:
                par[a] = par[par[a]]
                a = par[a]
            return a

        tol = 3.5
        order = sorted(range(n), key=lambda i: items[i]["r"].y0)
        for a in range(n):
            i = order[a]
            ri = items[i]["r"]
            for b in range(a + 1, n):
                j = order[b]
                rj = items[j]["r"]
                if rj.y0 - tol > ri.y1:
                    break
                if ri.x0 - tol <= rj.x1 and rj.x0 - tol <= ri.x1 and ri.y0 - tol <= rj.y1 and rj.y0 - tol <= ri.y1:
                    par[find(i)] = find(j)
        groups = defaultdict(list)
        for i in range(n):
            groups[find(i)].append(items[i])
        clusters = []
        for g in groups.values():
            r = fitz.Rect(g[0]["r"])
            for it in g[1:]:
                r = U(r, it["r"])
            c = {"r": r, "items": g, "has_img": any(it["kind"] == "img" for it in g)}
            c["cls"] = self.classify_cluster(c)
            clusters.append(c)
        return clusters

    def mostly_text(self, pno):
        return len(self.doc[pno].get_text().strip()) > 200

    def classify_cluster(self, c):
        r = c["r"]
        u = self.u
        if c["has_img"]:
            return "graphic"
        if r.height < 2.2 * u and r.width < 0.6 * self.W:
            return "deco"
        if r.width < 30 * u or r.height < 14 * u:
            return "deco" if r.height < 6 * u else "graphic"
        under = 0
        filled_bg = False
        for it in c["items"]:
            for sub in it["items"]:
                if sub[0] == "re":
                    rr = fitz.Rect(sub[1])
                    if abs(rr.x0 - r.x0) < 2 and abs(rr.x1 - r.x1) < 2 and abs(rr.y0 - r.y0) < 2 and abs(rr.y1 - r.y1) < 2:
                        filled_bg = True
                        continue
                    if rr.height < 1.2 and rr.width < r.width * 0.95:
                        under += 1
                        continue
                    return "graphic"
                if sub[0] == "qu":
                    q = sub[1].rect
                    if abs(q.x0 - r.x0) < 2 and abs(q.x1 - r.x1) < 2 and abs(q.y0 - r.y0) < 2 and abs(q.y1 - r.y1) < 2:
                        continue
                    return "graphic"
                if sub[0] == "l":
                    p, q = sub[1], sub[2]
                    if abs(p.y - q.y) < 0.6:
                        if (abs(p.y - r.y0) < 2 or abs(p.y - r.y1) < 2) and abs(abs(p.x - q.x) - r.width) < 3:
                            continue
                        if abs(p.x - q.x) < r.width * 0.95:
                            under += 1
                            continue
                        return "graphic"
                    if abs(p.x - q.x) < 0.6:
                        if abs(p.x - r.x0) < 2 or abs(p.x - r.x1) < 2:
                            continue
                        return "graphic"
                    return "graphic"
                if sub[0] == "c":
                    # rounded frame corners are small curves on the bbox edge
                    pts = sub[1:]
                    if all(min(abs(pt.x - r.x0), abs(pt.x - r.x1)) < 8 and min(abs(pt.y - r.y0), abs(pt.y - r.y1)) < 8 for pt in pts):
                        continue
                    return "graphic"
                return "graphic"
        if under > 2:
            return "graphic"
        return "frame"

    # ------------------------------------------------------------------ images
    def render(self, pno, rect, photo=False):
        rect = rect & self.doc[pno].rect
        pix = self.doc[pno].get_pixmap(matrix=fitz.Matrix(self.zoom, self.zoom), clip=rect, alpha=not photo)
        im = Image.frombytes("RGBA" if pix.alpha else "RGB", (pix.width, pix.height), pix.samples)
        uri, w, h, nb = encode_image(im, photo=photo, draft=self.draft)
        self.img_count += 1
        self.img_bytes += nb
        return uri, w, h

    def img_tag(self, pno, rect, cls, alt, photo=False):
        uri, w, h = self.render(pno, rect, photo)
        return (f'<img class="{cls}{" photo" if photo else ""}" loading="lazy" decoding="async" alt="{attr(alt)}" '
                f'width="{w}" height="{h}" src="{uri}" style="--w:{rect.width / self.u:.1f}">')

    # ------------------------------------------------------------------ boxes
    def box_html(self, lines, frame, unders):
        vl = merge_vlines(lines)
        if not vl:
            return ""
        mode = self.pc["code_boxes"]
        if mode == "auto":
            mono = sum(l.mono_share() for l in vl) / len(vl) > 0.6
            xs = sorted({round(l.x0 / 3) for l in vl})
            widths = sorted(l.x1 - l.x0 for l in vl)
            short = widths[len(widths) // 2] < 0.7 * frame.width
            mode = "code" if (mono or (len(xs) >= 2 and len(vl) >= 2) or short) else "prose"
        if mode == "prose":
            return self.prose_box(vl, frame)
        return self.pseudo_box(vl, unders)

    def pseudo_box(self, vl, unders):
        minx = min(l.x0 for l in vl)
        size = Counter(round(l.size, 1) for l in vl).most_common(1)[0][0]
        rows = []
        for l in vl:
            segs = [[]]
            prev_x1 = None
            for s in sorted(l.spans, key=lambda s: s["bbox"][0]):
                if prev_x1 is not None and s["bbox"][0] - prev_x1 > 9 * self.u and s["text"].strip():
                    segs.append([])
                if s["text"].strip() or segs[-1]:
                    segs[-1].append(s)
                prev_x1 = max(prev_x1 or 0, s["bbox"][2]) if s["text"].strip() else prev_x1
            cells = []
            for seg in segs:
                R = Runs()
                self.add_spans(R, l, seg, boxed=True)
                cells.append(re.sub(r" {2,}", " ", R.html().strip()))
            code, cmt = cells[0], " ".join(cells[1:])
            ind = (l.x0 - minx) / size
            sig = any(abs(u.y0 - l.y1) < 3.5 and u.x0 <= l.x0 + 3 for u in unders)
            rows.append(f'<div class="{"pl sig" if sig else "pl"}" style="--in:{ind:.2f}"><span class="pc">{code}</span><span class="pk">{cmt}</span></div>')
        return '<div class="pseudo">' + "".join(rows) + "</div>"

    def prose_box(self, vl, frame):
        paras, R, prev = [], None, None
        for l in vl:
            new = R is None or (l.y0 - prev.y1 > 0.5 * l.size) or (prev.x1 < frame.x1 - 2.5 * l.size)
            if new:
                if R is not None:
                    paras.append(R)
                R = Runs()
            elif R.ends_with_hyphen():
                w1, w2 = R.last_word(), re.match(r"\W*([^\W\d_]*)", l.text).group(1)
                if w1 and w2 and self.join_hyphen(w1, w2):
                    R.strip_trailing_hyphen()
            else:
                R.add(" ")
            self.add_spans(R, l, l.spans)
            prev = l
        if R is not None:
            paras.append(R)
        return '<aside class="box">' + "".join(f"<p>{p.html().strip()}</p>" for p in paras) + "</aside>"

    @staticmethod
    def frame_unders(c):
        out = []
        r = c["r"]
        for it in c["items"]:
            for sub in it.get("items", []):
                if sub[0] == "l" and abs(sub[1].y - sub[2].y) < 0.6 and abs(sub[1].y - r.y0) > 2 and abs(sub[1].y - r.y1) > 2:
                    out.append(fitz.Rect(min(sub[1].x, sub[2].x), sub[1].y, max(sub[1].x, sub[2].x), sub[1].y + 0.5))
                elif sub[0] == "re":
                    rr = fitz.Rect(sub[1])
                    if rr.height < 1.2 and abs(rr.y0 - r.y0) > 2:
                        out.append(rr)
        return out

    def region_html(self, pno, rect, clusters_in, lines_in, label):
        frames = [c for c in clusters_in if c["cls"] == "frame"]
        others = [c for c in clusters_in if c["cls"] not in ("frame", "deco")]
        if frames and not others:
            assigned, stray = defaultdict(list), []
            for l in lines_in:
                fr = next((f for f in frames if f["r"].x0 - 2 <= l.x0 and l.x1 <= f["r"].x1 + 2 and f["r"].y0 - 2 <= l.y0 and l.y1 <= f["r"].y1 + 2), None)
                (assigned[id(fr)] if fr else stray).append(l)
            if not stray:
                frames.sort(key=lambda f: (round(f["r"].y0 / 40), f["r"].x0))
                parts = [self.box_html(assigned[id(f)], f["r"], self.frame_unders(f)) for f in frames]
                return '<div class="pseudo-row">' + "".join(parts) + "</div>"
        photo = any(c["has_img"] and (c["r"].width * c["r"].height) > 0.4 * rect.width * rect.height for c in clusters_in)
        rr = fitz.Rect(rect.x0 - 3, rect.y0 - 3, rect.x1 + 3, rect.y1 + 3)
        return self.img_tag(pno, rr, "fimg", label, photo)

    # ------------------------------------------------------------------ one page
    def is_body(self, l):
        return abs(l.size - self.body) <= 0.9 * self.u and l.mono_share() < 0.5

    def process_page(self, pno):
        u = self.u
        raw = self.page_raw_lines(pno)
        heads, synthetic = self.heading_lines(pno, raw)
        clusters = self.page_clusters(pno)
        items = []

        bl = [l for l in raw if self.is_body(l) and l.x1 - l.x0 > 0.45 * self.W]
        if bl:
            margin = Counter(round(l.x0) for l in bl).most_common(1)[0][0]
            right = max(l.x1 for l in bl)
        else:
            xs = [round(l.x0) for l in raw]
            margin = min(Counter(xs).most_common(3))[0] if xs else self.W * 0.15
            right = max([l.x1 for l in raw] or [self.W * 0.85])
        col = (margin, right)
        colw = max(50, right - margin)

        # footnote area: a short rule at the left margin with smaller text below
        fn_y = None
        for c in clusters:
            r = c["r"]
            if c["cls"] != "deco" or r.height > 1.5 or r.y0 < self.H * 0.35:
                continue
            if not (0.12 * colw <= r.width <= 0.55 * colw):
                continue
            left_edge = min([l.x0 for l in raw if l.y1 < r.y0] or [margin])
            if abs(r.x0 - margin) > 6 * u and abs(r.x0 - left_edge) > 6 * u:
                continue
            below = [l for l in raw if l.y0 > r.y1 - 1]
            if below and sum(l.size < self.body * 0.93 for l in below) >= 0.8 * len(below):
                if fn_y is None or r.y0 < fn_y:
                    fn_y = r.y0
                c["cls"] = "fnrule"
        foot = [l for l in raw if fn_y is not None and l.y0 > fn_y]
        rest = [l for l in raw if not (fn_y is not None and l.y0 > fn_y)]
        protected = {id(l) for l in rest if id(l) in heads}
        used = set(protected)

        # captions
        live = [c for c in clusters if c["cls"] in ("frame", "graphic")]
        caps = []
        for l in rest:
            if id(l) in used:
                continue
            m = self.cap_re.match(l.text)
            if not m:
                continue
            first = next(s for s in l.spans if s["text"].strip())
            styled = family(first["font"]) not in self.body_families or is_bold(first) or l.size < self.body * 0.97
            near = any((0 <= l.y0 - c["r"].y1 <= 45 * u or 0 <= c["r"].y0 - l.y1 <= 45 * u) and c["r"].x0 < l.x1 + 100 and c["r"].x1 > l.x0 - 100 for c in live)
            if not (styled or near):
                continue
            block = sorted([x for x in rest if x.block == l.block and x.y0 >= l.y0 - 1 and id(x) not in used], key=lambda x: x.y0)
            for x in block:
                used.add(id(x))
            caps.append((block, m))

        for cap, m in caps:
            reg, members_c, members_l = self.grow_region(cap, rest, live, used, "up")
            if reg is None:
                reg, members_c, members_l = self.grow_region(cap, rest, live, used, "down")
            label = m.group(2) if m.lastindex and m.lastindex >= 2 else ""
            kind = m.group(1).lower().rstrip(".") if m.lastindex else "figure"
            R = Runs()
            for i, l in enumerate(cap):
                if i:
                    if R.ends_with_hyphen():
                        R.strip_trailing_hyphen()
                    else:
                        R.add(" ")
                self.add_spans(R, l, l.spans, strip_cls=("b",))
            body = self.region_html(pno, reg, members_c, members_l, f"{m.group(0).strip()}") if reg is not None and (members_c or members_l) else ""
            fid = self.ids.uniq(("tab-" if kind.startswith("tab") else "fig-") + slug(label or "x"))
            self.fig_ids[(kind[:3], label)] = fid
            y = reg.y0 if reg is not None else cap[0].y0
            items.append({"kind": "fig", "y": min(y, cap[0].y0), "page": pno, "id": fid, "body": body, "cap": R, "prefix": m.group(0).strip()})

        # uncaptioned frames and graphics
        for c in live:
            if c.get("used"):
                continue
            r = c["r"]
            inl = [l for l in rest if id(l) not in used and r.x0 - 3 <= l.x0 and l.x1 <= r.x1 + 3 and r.y0 - 3 <= l.y0 and l.y1 <= r.y1 + 3]
            for l in inl:
                used.add(id(l))
            c["used"] = True
            if c["cls"] == "frame" and inl:
                body = '<div class="pseudo-row">' + self.box_html(inl, r, self.frame_unders(c)) + "</div>"
            else:
                reg = fitz.Rect(r)
                for l in rest:
                    if id(l) in used:
                        continue
                    if l.rect.intersects(fitz.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1)) and not (self.is_body(l) and l.x1 - l.x0 > 0.6 * colw):
                        used.add(id(l))
                        reg = U(reg, l.rect)
                body = self.region_html(pno, reg, [c], [], "figure")
            items.append({"kind": "block", "y": r.y0, "page": pno, "body": body})

        # display math
        if self.pc["display_math"]:
            self.display_math(pno, rest, used, clusters, margin, right, items)

        # headings that were not found as text
        for s in synthetic:
            items.append({"kind": "head", "y": s["y"], "page": pno, "info": s})

        flow = merge_vlines([l for l in rest if id(l) not in used or id(l) in protected])
        for l in flow:
            items.append({"kind": "line", "y": l.y0, "page": pno, "line": l})
        items.sort(key=lambda it: (it["y"], 0 if it["kind"] != "line" else 1))
        return items, merge_vlines(foot), col, heads

    def grow_region(self, cap, rest, live, used, direction):
        u = self.u
        cx0, cx1 = min(x.x0 for x in cap), max(x.x1 for x in cap)
        top, bot = cap[0].y0, cap[-1].y1
        edge = top if direction == "up" else bot
        reg, members_c, members_l = None, [], []
        changed = True
        while changed:
            changed = False
            for c in live:
                if c.get("used"):
                    continue
                r = c["r"]
                if direction == "up":
                    ok = r.y1 <= top + 2 and r.y1 >= edge - 16 * u
                else:
                    ok = r.y0 >= bot - 2 and r.y0 <= edge + 16 * u
                if ok:
                    if reg is None and not (r.x0 < cx1 + 150 and r.x1 > cx0 - 150):
                        continue
                    c["used"] = True
                    members_c.append(c)
                    reg = fitz.Rect(r) if reg is None else U(reg, r)
                    edge = min(edge, r.y0) if direction == "up" else max(edge, r.y1)
                    changed = True
            if reg is None:
                break
            for l in rest:
                if id(l) in used:
                    continue
                if direction == "up" and l.y1 > top + 1:
                    continue
                if direction == "down" and l.y0 < bot - 1:
                    continue
                inside = reg.x0 - 4 <= l.x0 and l.x1 <= reg.x1 + 4 and reg.y0 - 2 <= l.y0 and l.y1 <= reg.y1 + 2
                near = (l.y1 >= edge - 12 * u) if direction == "up" else (l.y0 <= edge + 12 * u)
                horiz = l.x0 < reg.x1 + 4 and l.x1 > reg.x0 - 4
                if inside or (near and horiz and not self.is_body(l)):
                    used.add(id(l))
                    members_l.append(l)
                    reg = U(reg, l.rect)
                    edge = min(edge, l.y0) if direction == "up" else max(edge, l.y1)
                    changed = True
        if reg is not None:
            for l in rest:
                if id(l) not in used and reg.x0 - 2 <= l.x0 and l.x1 <= reg.x1 + 2 and reg.y0 - 2 <= l.y0 and l.y1 <= reg.y1 + 2:
                    used.add(id(l))
                    members_l.append(l)
        return reg, members_c, members_l

    def display_math(self, pno, rest, used, clusters, margin, right, items):
        u = self.u
        decos = [c["r"] for c in clusters if c["cls"] == "deco"]
        cand = []
        for l in rest:
            if id(l) in used:
                continue
            mchars = sum(len(s["text"].strip()) for s in l.spans if is_math(s["font"], self.math_extra))
            tot = max(1, len(l.text.replace(" ", "")))
            has_ex = any(is_bigop(s["font"]) for s in l.spans)
            centered = abs((l.x0 + l.x1) / 2 - (margin + right) / 2) < 45 * u and l.x0 > margin + 28 * u and l.x1 < right - 20 * u
            touches = any(d.x0 <= l.x1 and d.x1 >= l.x0 and d.y0 <= l.y1 + 2 and d.y1 >= l.y0 - 2 for d in decos)
            if (centered and (mchars / tot > 0.35 or has_ex or touches)) or (has_ex and l.x0 > margin + 15 * u):
                cand.append(l)
        cand.sort(key=lambda l: l.y0)
        groups = []
        for l in cand:
            if groups and l.y0 - groups[-1][-1].y1 < 5 * u:
                groups[-1].append(l)
            else:
                groups.append([l])
        for g in groups:
            reg = g[0].rect
            for l in g[1:]:
                reg = U(reg, l.rect)
            changed = True
            while changed:
                changed = False
                for l in rest:
                    if id(l) in used or l in g:
                        continue
                    if l.y0 < reg.y1 + 3 and l.y1 > reg.y0 - 3 and (l.x1 - l.x0) < (right - margin) * 0.8 and l.x0 > margin + 10 * u:
                        g.append(l)
                        reg = U(reg, l.rect)
                        changed = True
                for d in decos:
                    if d.x0 <= reg.x1 + 2 and d.x1 >= reg.x0 - 2 and d.y0 <= reg.y1 + 2 and d.y1 >= reg.y0 - 2 and not (reg.x0 <= d.x0 and d.x1 <= reg.x1 and reg.y0 <= d.y0 and d.y1 <= reg.y1):
                        reg = U(reg, d)
                        changed = True
            for l in g:
                used.add(id(l))
            rr = fitz.Rect(reg.x0 - 2, reg.y0 - 1.5, reg.x1 + 2, reg.y1 + 1.5)
            alt = " ".join(l.text.strip() for l in sorted(g, key=lambda l: l.y0))
            items.append({"kind": "math", "y": reg.y0, "page": pno, "body": self.img_tag(pno, rr, "mimg", alt)})

    # ------------------------------------------------------------------ index pages
    def process_index_page(self, pno):
        raw = self.page_raw_lines(pno)
        heads, synthetic = self.heading_lines(pno, raw)
        head_lines = [l for l in raw if id(l) in heads]
        rest = [l for l in raw if id(l) not in heads]
        fams = Counter()
        for l in rest:
            fams[family(l.font)] += len(l.text)
        main = fams.most_common(1)[0][0] if fams else ""
        epi = [l for l in rest if family(l.font) != main and (l.italic() or l.size < self.body * 0.9) and l.y0 < self.H * 0.5]
        rest = [l for l in rest if l not in epi]
        # columns: split at wide empty gutters between line starts
        cols = [rest]
        if rest:
            xs = sorted(l.x0 for l in rest)
            best = None
            for a, b in zip(xs, xs[1:]):
                gap = b - a
                left = sum(1 for x in xs if x <= a)
                if gap > 60 * self.u and 0.15 * len(xs) <= left <= 0.85 * len(xs) and (best is None or gap > best[0]):
                    best = (gap, (a + b) / 2)
            if best:
                split = best[1]
                cols = [[l for l in rest if l.x0 < split], [l for l in rest if l.x0 >= split]]
                for k in (0, 1):
                    sub = sorted(l.x0 for l in cols[k])
                    for a, b in zip(sub, sub[1:]):
                        left = sum(1 for x in sub if x <= a)
                        if b - a > 60 * self.u and 0.2 * len(sub) <= left <= 0.8 * len(sub):
                            s2 = (a + b) / 2
                            cols = cols[:k] + [[l for l in cols[k] if l.x0 < s2], [l for l in cols[k] if l.x0 >= s2]] + cols[k + 1:]
                            break
                    else:
                        continue
                    break
        entries = []
        has_links = bool(self.page_links.get(pno))
        for colines in cols:
            colines = merge_vlines(colines)
            if not colines:
                continue
            cx = min(l.x0 for l in colines)
            for l in colines:
                R = Runs()
                self.add_spans(R, l, l.spans)
                h = R.html()
                if not has_links:
                    h = self.link_page_numbers(h)
                entries.append((max(0, round((l.x0 - cx) / (9 * self.u))), h))
        epis = self.epigraph_runs(merge_vlines(epi))
        return heads, head_lines, synthetic, entries, epis

    def link_page_numbers(self, h):
        """Turn bare page numbers after the first comma of an index entry into links."""
        if "," not in h:
            return h
        head, tail = h.split(",", 1)

        def sub(m):
            lab = m.group(1)
            if lab in self.label_to_page:
                return f'<a href="#pg{self.label_to_page[lab]}">{lab}</a>' + (m.group(2) or "")
            return m.group(0)
        tail = re.sub(r"(?<![\w#])(\d{1,4}|[ivxlc]{1,7})((?:[–-]\d{1,4})?)(?![\w])", sub, tail)
        return head + "," + tail

    def epigraph_runs(self, lines):
        epis = []
        for l in lines:
            R = Runs()
            self.add_spans(R, l, l.spans, strip_cls=("i",))
            t = l.text.strip()
            kind = "q" if l.italic() else "by"
            if t[:1] in "—–" or t.startswith("- "):
                kind = "by"
            if epis and epis[-1][0] == "by" and t[:1] not in "—–" and abs(l.x1 - epis[-1][2]) < 3:
                kind = "by"
            if epis and epis[-1][0] == kind and not (kind == "by" and t[:1] in "—–"):
                epis[-1][1].add(" " if kind == "by" else "\n")
                epis[-1][1].extend(R)
                epis[-1][2] = l.x1
            else:
                epis.append([kind, R, l.x1])
        return epis

    @staticmethod
    def epigraph_html(epis):
        return '<div class="epigraphs">' + "".join(f'<p class="epi-{k}">{R.html().strip()}</p>'.replace("\n", "<br>") for k, R, _ in epis) + "</div>"

    # ------------------------------------------------------------------ assemble
    def convert(self):
        self.fig_ids = {}
        self.label_to_page = {lab: i for i, lab in reversed(list(enumerate(self.labels)))}
        self.chapters = []
        self.cur = None
        self.para = None
        self.deferred = []
        self.code = []
        self.anchors = defaultdict(list)
        self.cur_sec = None
        self.fn_last = None
        self.fn_count = 0
        self.part = None
        ex_re = re.compile(self.cfg["structure"]["exercises"], re.I)
        self.ex_re = ex_re
        pages = sorted(self.selected - self.skip_pages)
        for k, pno in enumerate(pages):
            self.do_page(pno)
            if k % 50 == 0:
                self.log(f"page {pno + 1}/{len(self.doc)}  images={self.img_count} ({self.img_bytes / 1e6:.1f} MB)")
        self.flush_para()
        self.flush_code()
        for p in self.anchors:
            self.anchors[p].sort()
        for c in self.chapters:
            c["html"] = self.finish("\n".join(c["html"]))
            for f in c["footnotes"]:
                f["html"] = self.finish(f["runs"].html().strip())
                del f["runs"]
        title = self.cfg["book"]["title"] or (self.doc.metadata or {}).get("title") or ""
        author = self.cfg["book"]["author"] or (self.doc.metadata or {}).get("author") or ""
        return {
            "title": title, "author": author, "language": self.cfg["book"]["language"] or "en",
            "chapters": [c for c in self.chapters if c["html"].strip()],
            "source_kind": "PDF",
            "stats": {"pages": len(pages), "images": self.img_count, "image_bytes": self.img_bytes},
        }

    # chapter / paragraph state ------------------------------------------------
    def start_chapter(self, title, num=None, kind="chapter", page=0):
        self.flush_para()
        self.flush_code()
        hid = self.ids.uniq(slug(("ch-" + num + "-" if num else "") + title))
        c = {"id": hid, "title": title, "num": num or "", "kind": kind, "part": self.part, "html": [], "sections": [],
             "footnotes": [], "tags": set(), "sec_tags": defaultdict(set)}
        self.chapters.append(c)
        self.cur = c
        self.cur_sec = hid
        return c

    def emit(self, h):
        if self.cur is None:
            self.start_chapter(self.cfg["structure"]["front_title"], kind="front")
        self.cur["html"].append(h)

    def tag_section(self, tag):
        if self.cur is not None and self.cur_sec:
            self.cur["sec_tags"][self.cur_sec].add(tag)

    def pb_span(self, pno):
        return f'<span class="pb" id="pg{pno}" data-p="{attr(self.labels[pno])}"></span>'

    def flush_para(self):
        p = self.para
        if p is None:
            return
        self.para = None
        cls = ["p"]
        style = ""
        if p["marker"]:
            cls.append("li")
        lvl = max(0.0, p["left"] / self.body)
        if lvl > 0.4:
            style = f' style="--ind:{lvl:.2f}"'
        if p["small"]:
            cls.append("small")
        inner = p["runs"].html().strip()
        if p["marker"]:
            inner = f'<span class="mk">{esc(p["marker"])}</span>{inner}'
        self.emit(f'<p id="{p["id"]}" class="{" ".join(cls)}"{style}>{inner}</p>')
        self.anchors[p["page"]].append((p["y"], p["id"]))
        for d in self.deferred:
            self.emit(d)
        self.deferred.clear()

    def flush_code(self):
        if not self.code:
            return
        ls = self.code
        self.code = []
        cws = []
        for l in ls:
            for s in l.spans:
                t = s["text"]
                if t.strip() and (is_mono(s["font"]) or s.get("flags", 0) & 8):
                    cws.append((s["bbox"][2] - s["bbox"][0]) / max(1, len(t)))
        cw = sorted(cws)[len(cws) // 2] if cws else self.body * 0.6
        x0 = min(l.x0 for l in ls)
        out = []
        for l in ls:
            line = " " * max(0, round((l.x0 - x0) / cw))
            prev = None
            for s in l.spans:
                if prev is not None:
                    gap = s["bbox"][0] - prev["bbox"][2]
                    if gap > cw * 0.6 and not prev["text"].endswith(" ") and not s["text"].startswith(" "):
                        line += " " * max(1, round(gap / cw))
                line += s["text"]
                prev = s
            out.append(esc(line.rstrip()))
        i = self.ids.next("code")
        self.anchors[ls[0].page].append((ls[0].y0, i))
        self.emit(f'<pre class="code" id="{i}"><code>' + "\n".join(out) + "</code></pre>")
        self.tag_section("code")

    def emit_float(self, h):
        if self.para is not None:
            self.deferred.append(h)
        else:
            self.emit(h)

    def add_line(self, l, col, page_break, fn_labels):
        u = self.u
        margin, right = col
        lx0 = l.x0 - margin
        text = l.text
        small = l.size < self.body * 0.905
        if self.para is not None:
            p = self.para
            prev = p["last"]
            new = False
            if p["small"] != small:
                new = True
            elif not page_break and l.y0 - prev.y1 > 7.5 * u:
                new = True
            if not new:
                if prev.x1 < min(p["right"], self.block_right.get((prev.page, prev.block), p["right"])) - 18 * u:
                    new = True
                elif LIST_RE.match(text):
                    new = True
                elif p["cont_x"] is None:
                    if p["marker"]:
                        if lx0 < p["first_x"] - 3 * u or lx0 > p["text_x"] + 40 * u:
                            new = True
                    elif lx0 > p["first_x"] + 6 * u and lx0 > 6 * u:
                        new = True
                    elif lx0 < p["first_x"] - 8 * u and not (p["first_x"] > 12 * u):
                        new = True
                elif abs(lx0 - p["cont_x"]) > 4 * u:
                    new = True
            if not new:
                if p["runs"].ends_with_hyphen():
                    w1 = p["runs"].last_word()
                    w2 = re.match(r"\W*([^\W\d_]*)", text).group(1)
                    if w1 and w2 and self.join_hyphen(w1, w2):
                        p["runs"].strip_trailing_hyphen()
                elif not p["runs"].plain().endswith((" ", "\u0000")):
                    p["runs"].add(" ")
                if page_break:
                    p["runs"].raw(f"\u0000PB{l.page}\u0000")
                if p["cont_x"] is None:
                    p["cont_x"] = lx0
                    p["left"] = lx0
                self.add_spans(p["runs"], l, l.spans, fn_labels=fn_labels)
                p["last"] = l
                p["right"] = right
                return
            self.flush_para()
            if page_break:
                self.emit(self.pb_span(l.page))
        m = LIST_RE.match(text)
        R = Runs()
        marker = None
        text_x = lx0
        spans = l.spans
        l2 = l
        if m:
            marker = m.group(1)
            cut = m.end()
            spans2, pos, text_x = [], 0, None
            for sp in spans:
                t = sp["text"]
                a, b = pos, pos + len(t)
                pos = b
                if b <= cut:
                    continue
                if a < cut:
                    k = cut - a
                    xk = sp["cx"][k] if sp.get("cx") and len(sp["cx"]) > k else sp["bbox"][0] + (sp["bbox"][2] - sp["bbox"][0]) * k / max(1, len(t))
                    sp = dict(sp, text=t[k:], cx=sp.get("cx", [])[k:], cb=sp.get("cb", [])[k:], bbox=(xk, sp["bbox"][1], sp["bbox"][2], sp["bbox"][3]))
                if text_x is None and sp["text"].strip():
                    text_x = sp["bbox"][0] - margin
                spans2.append(sp)
            if text_x is None:
                text_x = lx0 + 20 * u
            l2 = Line(l.page, spans2, l.block) if spans2 else None
        if l2 is not None:
            self.add_spans(R, l2, l2.spans, fn_labels=fn_labels)
        self.para = {"id": self.ids.next(), "runs": R, "first_x": lx0, "cont_x": None, "text_x": text_x,
                     "left": text_x if marker else lx0, "right": right, "last": l, "marker": marker,
                     "small": small, "page": l.page, "y": l.y0}
        if not marker and 6 * u < lx0 < 22 * u:
            self.para["left"] = 0

    def emit_heading(self, info, page, y):
        e = info["entry"]
        title = e["title"]
        num = info.get("num") or ""
        lvl = e["lvl"] - self.cl + 1
        markers = self.cfg["tags"]["markers"]
        if e["lvl"] < self.cl:
            self.part = (num + " " if num else "") + title
            c = self.start_chapter(title, num, "part", page)
            self.emit(f'<header class="chap-head">{"<span class=cn>Part " + esc(num) + "</span>" if num else ""}<h1 id="{c["id"]}">{esc(title)}</h1></header>')
            self.anchors[page].append((y, c["id"]))
            c["sections"].append((1, c["id"], title))
            return
        if lvl == 1:
            kind = "index" if e.get("index") else "chapter"
            c = self.start_chapter(title, num, kind, page)
            hid = c["id"]
            numtxt = f'<span class="cn">{"Chapter " if num.isdigit() else ""}{esc(num)}</span>' if num else ""
            self.emit(self.pb_span(page) if not self.pb_done else "")
            self.pb_done = True
            self.emit(f'<header class="chap-head">{numtxt}<h1 id="{hid}">{self.mark_html(title)}<a class="hl" href="#{hid}" aria-label="Link to this section">#</a></h1></header>')
            self.anchors[page].append((y, hid))
            c["sections"].append((1, hid, title))
            for mk, tg in markers.items():
                if mk in title:
                    c["tags"].add(tg)
            return
        self.flush_para()
        self.flush_code()
        hid = self.ids.uniq(slug((num + " " if num else "") + title.replace("♥", "").replace("★", "")))
        tag = f"h{min(lvl, 4)}"
        numtxt = f'<span class="hn">{esc(num)}</span> ' if num else ""
        self.emit(f'<{tag} id="{hid}">{numtxt}{self.mark_html(title)}<a class="hl" href="#{hid}" aria-label="Link to this section">#</a></{tag}>')
        self.anchors[page].append((y, hid))
        if lvl <= 3:
            self.cur["sections"].append((lvl, hid, (num + " " if num else "") + title))
            self.cur_sec = hid
        st = self.cur["sec_tags"][hid]
        for mk, tg in markers.items():
            if mk in title:
                st.add(tg)
        if self.ex_re.search(self.strip_num(title).strip()):
            st.add("exercises")

    def mark_html(self, title):
        h = esc(title)
        for mk in self.cfg["tags"]["markers"]:
            if mk in ("*",):
                continue
            h = h.replace(esc(mk), f'<span class="heart" title="Advanced">{esc(mk)}</span>')
        return h

    def process_footnotes(self, feet, labels):
        for l in feet:
            first = next((s for s in l.spans if s["text"].strip()), None)
            if first is None:
                continue
            t = first["text"].strip()
            cls = self.span_classes(first, l)
            lab = None
            if FN_LABEL_RE.match(t) and ("sup" in cls or first["size"] < l.size * 0.86):
                lab = t
            else:
                m = re.match(r"^\s*(\d{1,3}|[*†‡§¶]{1,3})[.)]?\s+\S", l.text)
                if m and abs(l.x0 - min(x.x0 for x in feet)) < 2 and (self.fn_last is None or self.fn_last["runs"].plain().rstrip().endswith((".", ")", "”", "!", "?"))):
                    lab = m.group(1)
            if lab is not None:
                self.fn_count += 1
                fid = f"n{self.fn_count}"
                R = Runs()
                self.fn_last = {"id": fid, "label": lab, "runs": R}
                if self.cur is None:
                    self.emit("")
                self.cur["footnotes"].append(self.fn_last)
                labels[lab] = fid
                spans = l.spans[l.spans.index(first) + 1:] if first["text"].strip() == lab else None
                if spans is None:
                    txt = l.text
                    k = txt.index(lab) + len(lab)
                    spans = self.cut_spans(l.spans, k)
                self.add_spans(R, l, spans)
                R.r[:] = [[x[0].lstrip(".) ") if i == 0 else x[0], x[1], x[2]] for i, x in enumerate(R.r)]
            elif self.fn_last is not None:
                R = self.fn_last["runs"]
                if R.ends_with_hyphen():
                    w1, w2 = R.last_word(), re.match(r"\W*([^\W\d_]*)", l.text).group(1)
                    if w1 and w2 and self.join_hyphen(w1, w2):
                        R.strip_trailing_hyphen()
                else:
                    R.add(" ")
                self.add_spans(R, l, l.spans)

    @staticmethod
    def cut_spans(spans, k):
        out, pos = [], 0
        for sp in spans:
            t = sp["text"]
            a, b = pos, pos + len(t)
            pos = b
            if b <= k:
                continue
            if a < k:
                j = k - a
                sp = dict(sp, text=t[j:], cx=sp.get("cx", [])[j:], cb=sp.get("cb", [])[j:])
            out.append(sp)
        return out

    def do_page(self, pno):
        if pno in self.index_pages:
            self.do_index_page(pno)
            return
        items, feet, col, heads = self.process_page(pno)
        self.pb_done = False
        first_on_page = True
        labels = dict(getattr(self, "carry_labels", {}))
        before = set(labels.items())
        self.process_footnotes(feet, labels)
        created = set(labels.items()) - before
        chapter_here = any(v.get("entry", {}).get("lvl", 99) <= self.cl for v in heads.values()) or \
            any(it["kind"] == "head" and it["info"]["entry"]["lvl"] <= self.cl for it in items)
        first_body_y = min([it["y"] for it in items if it["kind"] == "line" and self.is_body(it["line"]) and id(it["line"]) not in heads] or [self.H])
        epis = []
        done_heads = set()
        consumed = set()

        def ensure_pb():
            if not self.pb_done and self.para is None:
                self.emit(self.pb_span(pno))
                self.pb_done = True

        for it in items:
            k = it["kind"]
            l = it.get("line")
            if epis and not (l is not None and (id(l) in heads or self.is_epigraph(l, chapter_here, first_body_y, heads))):
                self.flush_para()
                self.emit(self.epigraph_html(epis))
                epis = []
            if k == "head":
                self.flush_para()
                self.flush_code()
                if it["info"]["entry"]["lvl"] > self.cl:
                    ensure_pb()
                self.emit_heading(it["info"], pno, it["y"])
                continue
            if k == "line":
                if id(l) in heads:
                    info = heads[id(l)]
                    if info.get("chapnum") or id(info) in done_heads:
                        continue
                    done_heads.add(id(info))
                    self.flush_para()
                    self.flush_code()
                    if info["entry"]["lvl"] > self.cl:
                        ensure_pb()
                    self.emit_heading(info, pno, l.y0)
                    if epis and info["entry"]["lvl"] <= self.cl:
                        self.emit(self.epigraph_html(epis))
                        epis = []
                    continue
                if self.is_epigraph(l, chapter_here, first_body_y, heads):
                    self.flush_para()
                    epis.extend(self.epigraph_runs([l])) if not epis else self.extend_epis(epis, l)
                    continue
                mode = self.pc["unmatched_large"]
                if mode != "text" and l.size >= self.body * 1.15 and len(l.text.strip()) < 160 and id(l) not in consumed:
                    self.flush_para()
                    self.flush_code()
                    ensure_pb()
                    group = [l]
                    for it2 in items[items.index(it) + 1:]:
                        l2 = it2.get("line")
                        if l2 is None or abs(l2.size - l.size) > 0.5 or l2.y0 - group[-1].y1 > l.size * 1.2 or id(l2) in heads:
                            break
                        group.append(l2)
                        consumed.add(id(l2))
                    R = Runs()
                    for j, g in enumerate(group):
                        if j:
                            R.add(" ")
                        self.add_spans(R, g, g.spans, strip_cls=("b", "sup", "sub"))
                    if mode == "callout" or self.cur is None:
                        self.emit(f'<p class="callout">{R.html().strip()}</p>')
                    else:
                        lvl = 2 if l.size >= self.body * 1.3 else 3
                        self.emit_heading({"entry": {"lvl": self.cl + lvl - 1, "title": R.plain().strip()}, "num": ""}, pno, l.y0)
                    continue
                if id(l) in consumed:
                    continue
                if l.mono_share() >= 0.8:
                    self.flush_para()
                    ensure_pb()
                    if self.code and (l.y0 - self.code[-1].y1 > 1.6 * l.size and l.page == self.code[-1].page):
                        self.flush_code()
                    self.code.append(l)
                    first_on_page = False
                    continue
                self.flush_code()
                page_break = first_on_page and self.para is not None
                if not self.pb_done and not page_break:
                    self.flush_para()
                    self.emit(self.pb_span(pno))
                    self.pb_done = True
                if page_break:
                    self.pb_done = True
                self.add_line(l, col, page_break, labels)
                first_on_page = False
                continue
            self.flush_code()
            if k == "fig":
                cap = it["cap"].html().strip()
                pre = esc(it["prefix"])
                if cap.startswith(pre):
                    cap = f"<b>{pre}</b>" + cap[len(pre):]
                h = f'<figure id="{it["id"]}" class="fig">{it["body"]}<figcaption>{cap}</figcaption></figure>'
                self.anchors[pno].append((it["y"], it["id"]))
                self.tag_section("figures")
                if "pseudo" in it["body"]:
                    self.tag_section("code")
                ensure_pb()
                self.emit_float(h)
                continue
            i2 = self.ids.next()
            self.anchors[pno].append((it["y"], i2))
            blk = f'<div id="{i2}" class="blk {k}">{it["body"]}</div>'
            if k == "math":
                self.tag_section("math")
            elif "pseudo" in it["body"] or "box" in it["body"]:
                self.tag_section("code" if "pseudo" in it["body"] else "boxes")
            else:
                self.tag_section("figures")
            if self.para is not None and first_on_page and k == "block":
                self.deferred.append(blk)
                continue
            self.flush_para()
            ensure_pb()
            self.emit(blk)
        if epis:
            self.flush_para()
            self.emit(self.epigraph_html(epis))
        if not self.pb_done:
            if self.para is not None:
                self.para["runs"].raw(f"\u0000PB{pno}\u0000")
            else:
                self.emit(self.pb_span(pno))
        self.carry_labels = {k: v for k, v in labels.items() if (k, v) in created}

    def extend_epis(self, epis, l):
        more = self.epigraph_runs([l])
        kind, R, x1 = more[0]
        t = l.text.strip()
        last = epis[-1]
        if last[0] == "by" and t[:1] not in "—–" and abs(l.x1 - last[2]) < 3:
            kind = "by"
        if last[0] == kind and not (kind == "by" and t[:1] in "—–"):
            last[1].add(" " if kind == "by" else "\n")
            last[1].extend(R)
            last[2] = l.x1
        else:
            epis.append([kind, R, x1])

    def is_epigraph(self, l, chapter_here, first_body_y, heads):
        return (chapter_here and id(l) not in heads and l.size < self.body * 0.95 and l.y0 < first_body_y
                and l.mono_share() < 0.5)

    def do_index_page(self, pno):
        self.flush_para()
        self.flush_code()
        heads, head_lines, synthetic, entries, epis = self.process_index_page(pno)
        self.pb_done = True
        done = set()
        for l in head_lines:
            info = heads[id(l)]
            if info.get("chapnum") or id(info) in done:
                continue
            done.add(id(info))
            self.emit_heading(info, pno, l.y0)
        for s in synthetic:
            self.emit_heading(s, pno, s["y"])
        if epis:
            self.emit(self.epigraph_html(epis))
        self.emit(f'<div class="ixpage">{self.pb_span(pno)}')
        for lvl, h in entries:
            self.emit(f'<div class="ix" style="--lv:{lvl}">{h}</div>')
        self.emit("</div>")
        if self.cur is not None:
            self.cur["tags"].add("index")

    # ------------------------------------------------------------------ links
    def resolve(self, key):
        tp, ty, nd = self.pending_links[key]
        m = re.match(r"(figure|table|fig|tab)\.(.+)$", nd, re.I)
        if m:
            kind = m.group(1).lower()[:3]
            fid = self.fig_ids.get((kind, m.group(2))) or self.fig_ids.get(("fig", m.group(2)))
            if fid:
                return "#" + fid
        if nd.startswith("page."):
            return f"#pg{tp}"
        best = None
        for y, aid in self.anchors.get(tp, []):
            if y <= ty + 14:
                best = aid
            else:
                break
        return "#" + best if best else f"#pg{tp}"

    def finish(self, h):
        h = re.sub(r"@@L(\d+)@@", lambda m: self.resolve(int(m.group(1))), h)
        h = re.sub(r"\x00PB(\d+)\x00", lambda m: self.pb_span(int(m.group(1))), h)
        return h
