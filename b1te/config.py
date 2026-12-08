"""Book configuration: built-in defaults, deep-merged with an optional TOML file.

Every key is optional. See examples/*.toml and the README for what each one does.
"""
import copy
import tomllib

DEFAULTS = {
    "book": {
        "title": "",          # default: from PDF/EPUB metadata, else the file name
        "author": "",
        "language": "",
        "description": "",
        "license": "",        # e.g. "CC BY 4.0"
        "license_url": "",
        "source_url": "",     # where readers can get the original
        "note": "",           # extra text for the "About this edition" page
    },
    "site": {
        "theme": "default",   # default, catppuccin, nord, gruvbox, solarized, rosepine, tokyonight, sepia, oled
        "mode": "auto",       # auto, light, dark
        "font": "jetbrains",  # see FONTS in template.html
        "about_page": True,   # add an "About this edition" page first
    },
    "structure": {
        "chapter_level": 1,   # outline level that is a chapter; levels above it become part labels
        "skip": [r"^(table of )?contents$", r"^list of (figures|tables)$"],   # outline titles (regex) whose pages are dropped
        "index": [r"^index\b", r"^index of\b"],                          # outline titles (regex) laid out as an index
        "exercises": r"^(exercises|problems|questions|homework)\b",        # heading regex -> #exercises tag
        "front_title": "Front matter",
    },
    "pdf": {
        "image_scale": 3.0,          # pixels per PDF point for figures and equations
        "header_band": 0.075,        # top fraction of a page searched for running heads
        "footer_band": 0.075,        # bottom fraction searched for page numbers / running feet
        "caption_regex": r"^\s*(Figure|Fig\.|Table|Listing|Algorithm|Exhibit|Plate|Chart|Diagram|Map|Box|Scheme)\s*([\dA-Z]+(?:[.\-–][\dA-Z]+)*)\s*[.:—–-]?",
        "display_math": True,        # cut centred equations out as images
        "math_fonts": [],            # extra font-name substrings that count as math
        "box_smallcaps_fonts": [],   # in boxed pseudocode, capitalised words in these fonts are shown in small caps
        "code_boxes": "auto",        # framed text: "auto", "code" (always grid), "prose" (always box)
        "heading_min_ratio": 1.08,   # a heading line is at least this much larger than body text (or bold)
        "unmatched_large": "heading",  # large text the outline does not list: "heading", "callout" (pull quote) or "text"
        "glyphs": {},                # {"FontPrefix": {"x": "♥", "\\ufffd": "→"}} character fixes per font
    },
    "epub": {
        "max_image_width": 1600,     # larger raster images are scaled down
        "recompress_over": 300_000,  # raster images over this many bytes are re-encoded as WEBP
    },
    "tags": {
        "chapters": {},              # {"Chapter title": ["tag", ...]}
        "markers": {"♥": "advanced", "★": "advanced", "*": "advanced"},  # heading marker -> tag
        "auto": True,                # add figures / code / math / tables / exercises tags
    },
}


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path=None):
    if not path:
        return copy.deepcopy(DEFAULTS)
    with open(path, "rb") as f:
        user = tomllib.load(f)
    return deep_merge(DEFAULTS, user)
