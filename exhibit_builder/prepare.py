"""Prepares the pages of a client's document before they go into the package (requirements A11, A12):
photos upright on a Letter page with margins, sideways text pages turned, empty pages removed,
and, on request, an invisible text layer on scans so that the final PDF can be searched."""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import List, Optional

import fitz

from . import ocr

MARGIN = 36                      # half an inch around a photo
PHOTO_MAX_SIDE = 2000            # pixels: about 200 dpi on a Letter page; phone photos are 4000+
JPEG_QUALITY = 85
BLANK_INK = 0.002                # share of dark pixels below which a page counts as empty
OCR_ZOOM = 150 / 72              # resolution for the text layer of a scan
FIX_TURN = {(0, -1): 90, (-1, 0): 180, (0, 1): 270}


def _image_page(path: str, page_size) -> fitz.Document:
    """A photo, turned upright by its camera data and reduced to print size, centred on a Letter page
    (landscape page for a landscape photo)."""
    from PIL import Image, ImageOps
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=JPEG_QUALITY)
        w, h = im.size
    pw, ph = page_size if h >= w else (page_size[1], page_size[0])
    doc = fitz.open()
    page = doc.new_page(width=pw, height=ph)
    box = fitz.Rect(MARGIN, MARGIN, pw - MARGIN, ph - MARGIN)
    scale = min(box.width / w, box.height / h)
    iw, ih = w * scale, h * scale
    x0, y0 = box.x0 + (box.width - iw) / 2, box.y0 + (box.height - ih) / 2
    page.insert_image(fitz.Rect(x0, y0, x0 + iw, y0 + ih), stream=buf.getvalue())
    return doc


def _shown_direction(page: fitz.Page) -> Optional[tuple]:
    """Direction in which most of the page's text runs as the reader sees it; None without text."""
    weight = {}
    for b in page.get_text("dict", flags=fitz.TEXT_PRESERVE_LIGATURES | fitz.TEXT_MEDIABOX_CLIP)["blocks"]:   # no picture bytes
        for line in b.get("lines", []):
            n = sum(len(s["text"].strip()) for s in line["spans"])
            if n:
                d = (round(line["dir"][0]), round(line["dir"][1]))
                weight[d] = weight.get(d, 0) + n
    if not weight or sum(weight.values()) < 40:
        return None
    d, n = max(weight.items(), key=lambda kv: kv[1])
    if n < 0.7 * sum(weight.values()):
        return None                              # mixed directions (a table, a form): leave as it is
    m = page.rotation_matrix
    a, b = fitz.Point(0, 0) * m, fitz.Point(d) * m
    return (round(b.x - a.x), round(b.y - a.y))


def turn_upright(page: fitz.Page) -> bool:
    shown = _shown_direction(page)
    if shown in FIX_TURN:
        page.set_rotation((page.rotation + FIX_TURN[shown]) % 360)
        return True
    return False


def is_blank(page: fitz.Page) -> bool:
    if page.get_text().strip():
        return False
    pix = page.get_pixmap(matrix=fitz.Matrix(0.3, 0.3), colorspace=fitz.csGRAY, alpha=False)
    data = pix.samples
    dark = sum(1 for v in data if v < 200)
    return dark < BLANK_INK * max(1, len(data))


def open_prepared(path: str, page_size, notes: List[str], name: str = "") -> fitz.Document:
    """The document ready for the package. Every change is written to `notes` for the QC report."""
    src = fitz.open(path)
    if not src.is_pdf:
        src.close()
        return _image_page(path, page_size)
    turned, blank = [], []
    for i, page in enumerate(src):
        if turn_upright(page):
            turned.append(i + 1)
    if len(src) > 1:
        blank = [i for i, page in enumerate(src) if is_blank(page)]
        if len(blank) == len(src):
            blank = []                           # never drop a whole document
        for i in reversed(blank):
            src.delete_page(i)
    if turned:
        notes.append("%s: page(s) %s turned upright" % (name, ", ".join(map(str, turned))))
    if blank:
        notes.append("%s: %d empty page(s) removed (page %s of the original)"
                     % (name, len(blank), ", ".join(str(i + 1) for i in blank)))
    return src


# ---------- searchable PDF: invisible text over scans ----------

def _boxes(page: fitz.Page, cache: Optional[Path], key: str):
    f = cache / (key + ".boxes.json") if cache else None
    if f and f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    pix = page.get_pixmap(matrix=fitz.Matrix(OCR_ZOOM, OCR_ZOOM), alpha=False)
    out = [[x0 / OCR_ZOOM, y0 / OCR_ZOOM, x1 / OCR_ZOOM, y1 / OCR_ZOOM, t]
           for x0, y0, x1, y1, t in ocr.recognize_boxes(pix)]
    if f:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def add_text_layer(page: fitz.Page, font: dict, cache: Optional[Path] = None, key: str = "") -> bool:
    """Puts the recognised text invisibly where it is seen on the page. Pages with text are left alone."""
    if page.get_text().strip() or not ocr.available():
        return False
    boxes = _boxes(page, cache, key)
    if not boxes:
        return False
    inv = page.derotation_matrix
    for x0, y0, x1, y1, text in boxes:
        h = max(4.0, (y1 - y0) * 0.8)
        p = fitz.Point(x0, y1 - (y1 - y0) * 0.2) * inv
        try:
            page.insert_text(p, text, fontsize=h, render_mode=3, rotate=page.rotation, **font)
        except Exception:
            continue
    return True
