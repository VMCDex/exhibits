"""Scans a client folder and extracts what the matcher needs from every file."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import List

import fitz

from . import ocr
from .mupdf_lock import LOCK
from .convert import docx_to_pdf, image_to_jpeg, pptx_to_pdf
from .models import DocInfo
from .russian import extra_tokens

MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
WORD = re.compile(r"[A-Za-z]{3,}|\d{4}")
STOP = {"the", "and", "for", "with", "from", "his", "her", "its", "that", "this",
        "english", "translation", "translator", "translators", "beneficiary",
        "petitioner", "applicant", "client", "copy", "document", "documents",
        "img", "scan", "pdf", "docx", "jpg", "jpeg", "png"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
CONVERT_IMG = {".heic", ".heif", ".webp"}      # phone photos and web images: turned into JPEG
SUPPORTED_EXT = {".pdf", ".docx", ".pptx"} | IMAGE_EXT | CONVERT_IMG
TEXT_PAGES = 5            # pages read for matching
OCR_PAGES = 2             # pages recognised in a scan: enough to tell what the document is
TEXT_CHARS = 8000
HASH_PAGES = 40           # pages read for the duplicate fingerprint of a long PDF
INDEX_VERSION = 3         # raise when what is read from a file changes: saved readings are then redone
TRANSLATION_FOLDER = re.compile(r"^(перевод(ы)?|translations?)$", re.I)


MONTH_NUM = {m: i + 1 for i, m in enumerate(MONTHS)}
MONTH_NUM.update({m[:3]: i + 1 for i, m in enumerate(MONTHS)})
MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_PATTERNS = [
    (re.compile(r"\b" + MON + r"\.?\s+(?:\d{1,2}(?:st|nd|rd|th)?,?\s+)?(\d{4})\b", re.I), "my"),
    (re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+" + MON + r"\.?,?\s+(\d{4})\b", re.I), "my"),
    (re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.]\d{1,2}\b"), "ymd"),
    (re.compile(r"\b\d{1,2}[-/.](\d{1,2})[-/.](\d{4})\b"), "dmy"),
]


def find_dates(text: str) -> set:
    """(year, month) pairs written in a text; the month may be unknown (0) for numeric forms."""
    out = set()
    for rx, kind in DATE_PATTERNS:
        for m in rx.finditer(text):
            if kind == "my":
                out.add((int(m.group(2)), MONTH_NUM[m.group(1).lower()[:3]]))
            elif kind == "ymd":
                out.add((int(m.group(1)), int(m.group(2))))
            else:
                a, y = int(m.group(1)), int(m.group(2))
                out.add((y, a if 1 <= a <= 12 else 0))
    return {d for d in out if 1990 <= d[0] <= 2035}


def tokens(text: str) -> set:
    def iso(m):
        return "%s %s" % (MONTHS[int(m.group(2)) - 1] if 1 <= int(m.group(2)) <= 12 else "", m.group(1))

    text = ISO_DATE.sub(iso, text)
    return {w.lower() for w in WORD.findall(text) if w.lower() not in STOP}


def detect_kind(text: str) -> str:
    t = text.lower()
    if re.search(r"passport|паспорт", t):
        return "passport"
    if re.search(r"recommendation|reference letter|рекомендательн", t):
        return "letter"
    if re.search(r"agreement|contract|договор|контракт", t):
        return "contract"
    if re.search(r"article|vogue|forbes|magazine|newspaper|published|статья", t):
        return "article"
    if re.search(r"certificate|diploma|award|свидетельство|диплом", t):
        return "certificate"
    return "other"


CERT_RE = re.compile(
    r"translator|certificate of (?:translation|accuracy)|certification of translation|"
    r"certify that.{0,80}translat", re.I | re.S)


def _lang(text: str) -> str:
    cyr = len(re.findall(r"[Ѐ-ӿ]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    return "ru" if cyr > 10 and cyr / max(cyr + lat, 1) > 0.3 else "en"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cached_ocr(data: bytes, ext: str, key: str, cache: Path):
    f = cache / (key + ".ocr.txt")
    if f.exists():
        return f.read_text(encoding="utf-8")
    text = ocr.recognize_bytes(data, ext, OCR_PAGES)
    if text is not None:
        cache.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return text


def index_file(path: Path, root: Path, cache: Path = None) -> DocInfo:
    d = DocInfo(path=path, rel=str(path.relative_to(root)), name=path.name)
    cache = cache or (root / ".converted")
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXT:
        d.error = "format %s is not supported yet; convert to PDF" % (ext or "(none)")
        return d
    data = path.read_bytes()
    d.file_hash = _sha(data)
    if ext == ".docx":                       # Word -> PDF, then treated as any PDF
        target = cache / (d.file_hash + ".pdf")
        try:
            if not target.exists():
                docx_to_pdf(path, target)
            d.path, d.converted_from = target, "Word"
            data, ext = target.read_bytes(), ".pdf"
        except Exception as exc:
            d.error = "cannot convert Word file: %s" % exc
            return d
    if ext in CONVERT_IMG or ext == ".pptx":
        pdf_ext = ext == ".pptx"
        target = cache / (d.file_hash + (".pdf" if pdf_ext else ".jpg"))
        try:
            if not target.exists():
                (pptx_to_pdf if pdf_ext else image_to_jpeg)(path, target)
            d.path, d.converted_from = target, ("PowerPoint" if pdf_ext else "Photo")
            data, ext = target.read_bytes(), (".pdf" if pdf_ext else ".jpg")
        except Exception as exc:
            d.error = "cannot convert %s file: %s" % (path.suffix.lower(), exc)
            return d
    try:
        if ext in IMAGE_EXT:
            d.pages, d.has_text = 1, False
            text = _cached_ocr(data, ext, d.file_hash, cache)
            if text and len(text.strip()) >= 20:
                d.text, d.has_text, d.ocr = text[:TEXT_CHARS], True, True
        else:
            with fitz.open(stream=data, filetype="pdf") as doc:
                if doc.needs_pass:
                    d.error = "PDF is password-protected"
                    return d
                d.pages = len(doc)
                # a 1000-page file is not read to the end just to fingerprint it: first pages + page count
                full = "\n".join(doc[i].get_text() for i in range(min(len(doc), HASH_PAGES)))
                d.text = full[:TEXT_CHARS] if len(doc) <= TEXT_PAGES else \
                    "\n".join(doc[i].get_text() for i in range(TEXT_PAGES))[:TEXT_CHARS]
                d.has_text = len(full.strip()) >= 20
                if d.has_text:
                    d.text_hash = _sha(re.sub(r"\s+", " ", full.lower()).strip().encode() + b"|%d" % len(doc))
                elif d.pages:
                    text = _cached_ocr(data, ".pdf", d.file_hash, cache)
                    if text and len(text.strip()) >= 20:
                        d.text, d.has_text, d.ocr = text[:TEXT_CHARS], True, True
    except Exception as exc:   # damaged file must not stop the whole run
        d.error = "cannot read file: %s" % exc
        return d

    stem = re.sub(r"[_\-.]+", " ", path.stem)
    d.lang = _lang(d.text)
    d.kind = detect_kind(d.text[:600] + " " + stem)
    head = d.text[:1500]
    d.is_certificate = bool(CERT_RE.search(head)) and "certif" in head.lower()
    d.is_translation = (not d.is_certificate) and (
        "translation" in d.text[:300].lower()
        or bool(re.search(r"(?:^|[_\- ])(en|eng|translation|translated)$", path.stem, re.I)))
    d.tokens = tokens(d.text + " " + stem)
    d.xtokens = extra_tokens(d.text + " " + stem)
    if d.lang == "en" and any(TRANSLATION_FOLDER.match(x.strip()) for x in d.rel.split("/")[:-1]):
        d.in_translation_folder = not d.is_certificate     # a finished translation, if its original is found
    d.dates = find_dates(d.text + " " + stem)
    m = re.search(r"surname\s*:\s*([^\n]+)", d.text, re.I)
    if m:
        d.surname_field = m.group(1).strip().split()[0] if m.group(1).strip() else ""
    return d


def _index_one(args):
    path, root = args
    return index_file(Path(path), Path(root))


def index_folder(folder, workers: int = None, progress=None) -> List[DocInfo]:
    """Indexes every file of the folder. Files are processed in parallel: recognising scans is slow."""
    root = Path(folder)
    paths = [p for p in sorted(root.rglob("*"))
             if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)]
    n = workers if workers is not None else 1      # measured: parallel OCR is not faster here
    heavy = sum(1 for p in paths if p.suffix.lower() in IMAGE_EXT | CONVERT_IMG | {".pdf"})
    if n <= 1 or heavy < 4:
        out = []
        for i, p in enumerate(paths):
            with LOCK:                      # one file at a time: previews and builds share the PDF library
                out.append(index_file(p, root))
            if progress:
                progress(i + 1, len(paths))
        return out
    from concurrent.futures import ProcessPoolExecutor
    try:
        with ProcessPoolExecutor(max_workers=n) as pool:
            return list(pool.map(_index_one, [(str(p), str(root)) for p in paths], chunksize=1))
    except Exception:                      # no process support here: fall back to one by one
        return [index_file(p, root) for p in paths]
