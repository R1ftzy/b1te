"""Small helpers shared by the PDF and EPUB converters."""
import base64
import html
import io
import re
import unicodedata

from PIL import Image


def esc(s):
    return html.escape(s, quote=False)


def attr(s):
    return html.escape(s, quote=True)


def slug(s, default="x"):
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = re.sub(r"[^\w]+", "-", s.lower()).strip("-")
    return s[:80] or default


def norm(t):
    """Lower-case letters and digits only; used for fuzzy title matching."""
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", t.lower())


class Ids:
    """Hands out unique element ids."""

    def __init__(self):
        self.seen = set()
        self.n = 0

    def uniq(self, s):
        base, k = s, 2
        while s in self.seen:
            s = f"{base}-{k}"
            k += 1
        self.seen.add(s)
        return s

    def next(self, prefix="e"):
        self.n += 1
        return self.uniq(f"{prefix}{self.n}")


def color_class(c):
    """Map a span colour to one of three theme-aware classes (red / blue / green)."""
    r, g, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
    if max(r, g, b) - min(r, g, b) < 40:
        return ""
    if r > g + 40 and r > b + 40:
        return "cr"
    if b > r + 30 and b >= g:
        return "cb"
    if g > r + 30 and g > b:
        return "cg"
    return ""


BOLD_RE = re.compile(r"bold|black|heavy|semibold|demi|cmbx|cmb\d", re.I)
ITALIC_RE = re.compile(r"italic|oblique|slant|-it\b|-it$|ital|cmti|cmsl|cmmi|-ti$", re.I)
MONO_RE = re.compile(r"mono|courier|consol|inconsolata|code|typewriter|cmtt|lmmono|menlo|sfmono|lucidaconsole|fixed|nimbusmono|txtt", re.I)
MATH_RE = re.compile(r"math|cmmi|cmsy|cmex|msam|msbm|symbol|stix|cambria ?math|mtsy|mtex|mtmi|rsfs|eufm|eusm|asana|xits|stmary|wasy|mnsymbol|txsy|txex|pxsy|pxex|esint|lmroman.*math", re.I)
BIGOP_RE = re.compile(r"cmex|-ex$|-ex\b|extension|mtex|txex|pxex|esint|largesymbols", re.I)


def is_bold(span):
    return bool(span.get("flags", 0) & 16) or bool(BOLD_RE.search(span["font"]))


def is_italic(span):
    return bool(span.get("flags", 0) & 2) or bool(ITALIC_RE.search(span["font"]))


def is_mono(font):
    return bool(MONO_RE.search(font))


def is_math(font, extra=()):
    return bool(MATH_RE.search(font)) or any(x in font for x in extra)


def is_bigop(font):
    return bool(BIGOP_RE.search(font))


class Runs:
    """Accumulates inline runs (text, classes, href) and renders them to HTML.

    A run with the class "raw" holds ready-made HTML (inline images).
    A run with a class "fn:<id>" is a footnote reference.
    """

    def __init__(self):
        self.r = []  # [text, cls(tuple), href]

    def add(self, text, cls=(), href=None):
        if not text:
            return
        if self.r and self.r[-1][1] == cls and self.r[-1][2] == href and "raw" not in cls:
            self.r[-1][0] += text
        else:
            self.r.append([text, cls, href])

    def raw(self, h):
        self.r.append([h, ("raw",), None])

    def extend(self, other):
        self.r.extend(other.r)

    def plain(self):
        return "".join(t for t, c, h in self.r if "raw" not in c)

    def ends_with_hyphen(self):
        return bool(self.r) and "raw" not in self.r[-1][1] and self.r[-1][0].endswith("-")

    def last_word(self):
        m = re.search(r"([^\W\d_]+)-$", self.plain())
        return m.group(1) if m else ""

    def strip_trailing_hyphen(self):
        self.r[-1][0] = self.r[-1][0][:-1]

    def html(self):
        out = []
        for text, cls, href in self.r:
            if "raw" in cls:
                out.append(text)
                continue
            s = esc(text)
            fn = [c for c in cls if c.startswith("fn:")]
            if fn:
                ref = fn[0][3:]
                out.append(f'<sup class="fnref"><a href="#fn-{ref}" id="fnr-{ref}">{s}</a></sup>')
                continue
            if "sc" in cls:
                s = f'<span class="sc">{s}</span>'
            if "i" in cls:
                s = f"<i>{s}</i>"
            if "b" in cls:
                s = f"<b>{s}</b>"
            if "tt" in cls:
                s = f"<code>{s}</code>"
            for c in ("cr", "cb", "cg"):
                if c in cls:
                    s = f'<span class="{c}">{s}</span>'
            if "sup" in cls:
                s = f"<sup>{s}</sup>"
            elif "sub" in cls:
                s = f"<sub>{s}</sub>"
            if href:
                ext = href.startswith(("http:", "https:", "mailto:", "ftp:"))
                s = f'<a href="{attr(href)}"{" target=_blank rel=noopener" if ext else ""}>{s}</a>'
            out.append(s)
        return "".join(out)


def encode_image(im, photo=False, draft=False, max_width=None):
    """Encode a PIL image as a WEBP data URI. Returns (uri, width, height, nbytes)."""
    if max_width and im.width > max_width:
        h = round(im.height * max_width / im.width)
        im = im.resize((max_width, h), Image.LANCZOS)
    buf = io.BytesIO()
    if photo:
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.mode else "RGB")
        im.save(buf, "WEBP", quality=60 if draft else 82, method=0 if draft else 6)
    else:
        im.save(buf, "WEBP", lossless=True, quality=0 if draft else 100, method=0 if draft else 6)
    data = buf.getvalue()
    return "data:image/webp;base64," + base64.b64encode(data).decode(), im.width, im.height, len(data)


def data_uri(data, mime):
    return f"data:{mime};base64," + base64.b64encode(data).decode()


def parse_pages(spec, n):
    """'1-20,30,40-' -> sorted set of 0-based page indexes."""
    if not spec:
        return set(range(n))
    out = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a = int(a) if a else 1
            b = int(b) if b else n
            out |= set(range(a - 1, min(b, n)))
        else:
            out.add(int(part) - 1)
    return {p for p in out if 0 <= p < n}
