"""Text recognition for scans and photos (Russian and English, fully local: nothing leaves the machine)."""
from __future__ import annotations

import logging
from typing import List, Optional

import fitz

_engine = None
_failed = False
OCR_DPI = 200
MAX_SIDE = 3500          # pixels; a huge page or photo must not exhaust memory


def _get_engine():
    global _engine, _failed
    if _engine is not None or _failed:
        return _engine
    try:
        logging.getLogger("RapidOCR").setLevel(logging.ERROR)
        from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
        # the Cyrillic model reads Latin letters and digits as well
        _engine = RapidOCR(params={"Rec.lang_type": LangRec.CYRILLIC,
                                   "Rec.ocr_version": OCRVersion.PPOCRV5,
                                   "Rec.model_type": ModelType.MOBILE,
                                   "Global.log_level": "error"})
    except Exception:       # package or model missing: caller falls back to "needs OCR"
        _failed = True
    return _engine


def available() -> bool:
    return _get_engine() is not None


def _lines(result) -> List[str]:
    """Text lines in reading order (top to bottom, then left to right)."""
    if result is None or result.boxes is None or result.txts is None:
        return []
    items = []
    for box, txt in zip(result.boxes, result.txts):
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        items.append((sum(ys) / len(ys), min(xs), max(ys) - min(ys), txt))
    items.sort(key=lambda t: t[0])
    rows, cur, cur_y, cur_h = [], [], None, 1.0
    for y, x, h, txt in items:           # group boxes that sit on one visual line
        if cur and abs(y - cur_y) <= 0.6 * max(cur_h, h):
            cur.append((x, txt))
        else:
            if cur:
                rows.append(cur)
            cur, cur_y, cur_h = [(x, txt)], y, h
    if cur:
        rows.append(cur)
    return [" ".join(t for _, t in sorted(r)) for r in rows]


def recognize_pixmap(pix: "fitz.Pixmap") -> str:
    eng = _get_engine()
    if eng is None:
        return ""
    # no per-line orientation check: measured 20-50% faster with identical text on real scans
    return "\n".join(_lines(eng(pix.tobytes("png"), use_cls=False)))


def recognize_boxes(pix: "fitz.Pixmap"):
    """[(x0, y0, x1, y1, text)] in pixmap pixels, one item per recognised line piece."""
    eng = _get_engine()
    if eng is None:
        return []
    r = eng(pix.tobytes("png"), use_cls=False)
    if r is None or r.boxes is None or r.txts is None:
        return []
    out = []
    for box, txt in zip(r.boxes, r.txts):
        xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
        if txt and txt.strip():
            out.append((min(xs), min(ys), max(xs), max(ys), txt.strip()))
    return out


def recognize_bytes(data: bytes, ext: str, max_pages: int = 5) -> Optional[str]:
    """Text of an image file or of the first pages of a PDF without a text layer.
    None when OCR is not available on this machine."""
    if not available():
        return None
    try:
        if ext.lower() == ".pdf":
            doc = fitz.open(stream=data, filetype="pdf")
            pages = []
            for i in range(min(len(doc), max_pages)):
                r = doc[i].rect
                zoom = min(OCR_DPI / 72.0, MAX_SIDE / max(r.width, r.height, 1.0))
                pages.append(doc[i].get_pixmap(matrix=fitz.Matrix(zoom, zoom)))
        else:
            pages = [fitz.Pixmap(data)]
            if pages[0].alpha or pages[0].colorspace.n not in (1, 3):
                pages = [fitz.Pixmap(fitz.csRGB, pages[0])]
            while max(pages[0].width, pages[0].height) > MAX_SIDE:
                pages[0].shrink(1)
        return "\n".join(recognize_pixmap(p) for p in pages)
    except Exception:
        return None
