"""Builds the numbered PDF: contents page, dividers (2 levels), stamps, bookmarks, DRAFT mark."""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

import fitz

from .matcher import Assignment, MatchResult
from .models import ExhibitEntry, ExhibitList
from .prepare import add_text_layer, open_prepared

ROLE_TITLE = {"original": "Original", "translation": "English Translation",
              "certificate": "Translator's Certificate"}
BOLD_FILES = ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"]
FONT_FILES = ["/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/usr/share/fonts/dejavu/DejaVuSans.ttf"]
TOC_ROWS_PER_PAGE = 34


@dataclass
class FirmSettings:
    stamp_template: str = "{label} — Page {n}"
    page_size: Tuple[float, float] = (612, 792)      # US Letter
    toc_title: str = "TABLE OF CONTENTS"
    case_line: str = ""
    divider_footer: str = ""      # e.g. "EB-1A Petition - Anhelina Pohorielova", printed at the foot of dividers
    searchable: bool = False      # recognise scans and photos and put their text invisibly into the PDF (slower)
    ocr_cache: str = ""           # folder where recognised pages are kept, so that a rebuild is fast
    label_prefix: str = ""        # "RFE-": a response to a Request for Evidence has its own numbering (Exhibit RFE-1)
    max_bytes: int = 0            # 0 = one file; otherwise parts of at most this size, never cutting an exhibit


@dataclass
class BuildInfo:
    path: str
    total_pages: int
    draft: bool
    starts: List[Tuple[str, int]] = field(default_factory=list)   # (exhibit id, first page, 1-based)
    notes: List[str] = field(default_factory=list)    # what was changed in the documents (turned, emptied pages)
    searchable_pages: int = 0
    parts: List[dict] = field(default_factory=list)       # [{path, first_page, last_page, size, exhibits: [labels]}]
    oversized: List[str] = field(default_factory=list)    # exhibits that alone exceed the size limit
    numbering_errors: List[str] = field(default_factory=list)   # contents, dividers and stamps that do not agree


def _font() -> dict:
    for p in FONT_FILES:
        if os.path.exists(p):
            return {"fontname": "UF", "fontfile": p}
    return {"fontname": "helv"}


_FONT_OBJ = None


def _fit(text: str, width: float, size: float) -> str:
    """Shortens a line with an ellipsis so that it fits the width (long titles must not vanish)."""
    global _FONT_OBJ
    if _FONT_OBJ is None:
        f = _font()
        _FONT_OBJ = fitz.Font(fontfile=f["fontfile"]) if "fontfile" in f else fitz.Font("helv")
    text = " ".join(text.split())
    if _FONT_OBJ.text_length(text, fontsize=size) <= width:
        return text
    while text and _FONT_OBJ.text_length(text + "…", fontsize=size) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _textbox(page, rect, text, size, align=1, color=(0, 0, 0), **kw):
    page.insert_textbox(rect, text, fontsize=size, align=align, color=color, **_font(), **kw)


def _bold() -> dict:
    for p in BOLD_FILES:
        if os.path.exists(p):
            return {"fontname": "UFB", "fontfile": p}
    return _font()


def _divider(out, label: str, title: str, sub: str = "", size=(612, 792), footer: str = ""):
    """Divider page in the layout of the firm's finished petitions: the label near the top third, the title
    under it in bold, the case line at the bottom."""
    page = out.new_page(width=size[0], height=size[1])
    w, h = size
    top = h * 0.20
    page.insert_textbox(fitz.Rect(40, top, w - 40, top + 44), label.upper(), fontsize=26,
                        align=1, **_bold())
    if title:
        page.insert_textbox(fitz.Rect(60, top + 52, w - 60, top + 230), title, fontsize=13,
                            align=1, **_bold())
    if sub:
        _textbox(page, fitz.Rect(70, top + 240, w - 70, top + 290), sub, 18)
    if footer:
        _textbox(page, fitz.Rect(40, h - 80, w - 40, h - 55), footer, 10)
    return page


def _stamp(page, text: str):
    r = page.rect
    box = fitz.Rect(r.width - 230, r.height - 30, r.width - 18, r.height - 12)
    rect = box * page.derotation_matrix
    rect.normalize()
    page.draw_rect(rect, color=None, fill=(1, 1, 1), fill_opacity=0.85)
    page.insert_textbox(rect, text, fontsize=9, align=2 if page.rotation == 0 else 1,
                        rotate=page.rotation, **_font())


def _watermark(page, text="DRAFT"):
    r = page.rect
    centre = fitz.Point(r.width / 2 - 120, r.height / 2 + 30)
    page.insert_text(centre, text, fontsize=110, color=(0.85, 0.1, 0.1), fill_opacity=0.18,
                     morph=(fitz.Point(r.width / 2, r.height / 2), fitz.Matrix(40)),
                     **_font())


def _plan(entry: ExhibitEntry, res: MatchResult):
    """What goes under one Exhibit List line: list of (role, assignment)."""
    if entry.is_heading:
        return []
    items = res.for_exhibit(entry.id)
    return [(a.role, a) for a in items]


def _lab(entry, s: "FirmSettings") -> str:
    """The label printed on dividers, stamps and in the contents ("Exhibit 4.3", or "Exhibit RFE-4.3" in an RFE)."""
    if s.label_prefix and not entry.refers_to and not entry.id.upper().startswith(s.label_prefix.upper()):
        return "Exhibit " + s.label_prefix + entry.id
    return entry.label


def _norm(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").replace("\xad", "-").upper().split())


def _verify_numbering(out, entries, starts, labels, toc_pages, errors: List[str]) -> None:
    """Reads the finished pages back: the divider of every exhibit carries its label and the contents
    lists the page where the exhibit really begins."""
    toc_text = _norm(" ".join(out[i].get_text() for i in range(toc_pages)))
    for entry, (_eid, start) in zip(entries, starts):
        lab = labels[entry.id]
        if not 1 <= start <= len(out):
            errors.append("%s: page %d does not exist" % (lab, start))
            continue
        if _norm(lab) not in _norm(out[start - 1].get_text()):
            errors.append("%s: the divider on page %d does not carry the label" % (lab, start))
        if not re.search(r"(?<![\d.])%d(?![\d.])" % start, toc_text):
            errors.append("%s: the contents does not list page %d" % (lab, start))


def build_package(exlist: ExhibitList, res: MatchResult, out_path: str, draft: bool,
                  settings: FirmSettings = None, progress=None) -> BuildInfo:
    """`progress(done, total)` is called as documents are added; both are weights (file sizes); adding
    is over when they are equal, the final save of the file follows."""
    s = settings or FirmSettings()
    labels = {e.id: _lab(e, s) for e in exlist.entries}
    est: dict = {}                       # exhibit id -> size of its source files: a guide for cutting into parts

    def _size(a) -> int:
        try:
            return max(1, os.path.getsize(str(a.doc.path)))
        except OSError:
            return 1
    work = sum(_size(a) for e in exlist.entries for _r, a in _plan(e, res))
    total_work, done_work = work + 1, 0
    if progress:
        progress(0, total_work)
    out = fitz.open()
    toc_pages = max(1, math.ceil(len(exlist.entries) / TOC_ROWS_PER_PAGE))
    for _ in range(toc_pages):
        out.new_page(width=s.page_size[0], height=s.page_size[1])

    starts: List[Tuple[str, int]] = []
    notes: List[str] = []
    layered = 0
    bookmarks: List[list] = []
    watermark_pages: List[int] = list(range(toc_pages))
    refs: List[Tuple[int, str]] = []          # (divider page index, exhibit it points to)
    for entry in exlist.entries:
        first = len(out) + 1
        starts.append((entry.id, first))
        bookmarks.append([entry.level, "%s — %s" % (labels[entry.id], entry.title), first])
        sub_title = ""
        items = _plan(entry, res)
        if entry.refers_to:
            pg = _divider(out, labels[entry.id], entry.title, "SEE EXHIBIT %s" % entry.refers_to,
                          s.page_size, s.divider_footer)
            refs.append((pg.number, entry.refers_to))
            continue
        if not items and not entry.is_heading:
            sub_title = ("PREVIOUSLY SUBMITTED AS EXHIBIT %s" % entry.previously_submitted
                         if entry.previously_submitted else "DOCUMENT MISSING")
        pg = _divider(out, labels[entry.id], entry.title, sub_title, s.page_size, s.divider_footer)
        if sub_title == "DOCUMENT MISSING":
            watermark_pages.append(pg.number)
        with_subdividers = "translation" in {r for r, _ in items}
        counter = 0
        for role, a in items:
            if with_subdividers:
                sp = _divider(out, labels[entry.id], "", ROLE_TITLE[role], s.page_size, s.divider_footer)
                bookmarks.append([entry.level + 1, ROLE_TITLE[role], len(out)])
            src = open_prepared(str(a.doc.path), s.page_size, notes, a.doc.rel)
            start_idx = len(out)
            try:
                out.insert_pdf(src)
            except Exception:
                # a source with damaged internal links (seen in real client files): the pages matter, not the links
                if len(out) > start_idx:
                    out.delete_pages(start_idx, len(out) - 1)
                out.insert_pdf(src, links=False, annots=False)
            if s.searchable:
                cache = Path(s.ocr_cache) if s.ocr_cache else None
                for i in range(start_idx, len(out)):
                    key = "%s.p%d.r%d" % (a.doc.file_hash or a.doc.rel.replace("/", "_"), i - start_idx, out[i].rotation)
                    if add_text_layer(out[i], _font(), cache, key):
                        layered += 1
            for i in range(start_idx, len(out)):
                counter += 1
                _stamp(out[i], s.stamp_template.format(label=labels[entry.id], n=counter))
                watermark_pages.append(i)
            src.close()
            done_work += _size(a)
            est[entry.id] = est.get(entry.id, 0) + _size(a)
            if progress:
                progress(done_work, total_work)

    # cross-references: say where the document is and make the divider a link to it
    first_page = {eid: start for eid, start in starts}
    for pno, target in refs:
        if target in first_page:
            pg = out[pno]
            h = pg.rect.height
            _textbox(pg, fitz.Rect(70, h * 0.30 + 280, pg.rect.width - 70, h * 0.30 + 310),
                     "page %d of this package" % first_page[target], 12)
            pg.insert_link({"kind": fitz.LINK_GOTO, "from": pg.rect, "page": first_page[target] - 1,
                            "to": fitz.Point(0, 0)})

    # contents page(s), now that start pages are known
    link_rows = []
    row = 0
    for idx, (entry, (_eid, start)) in enumerate(zip(exlist.entries, starts)):
        pno = idx // TOC_ROWS_PER_PAGE
        page = out[pno]
        if idx % TOC_ROWS_PER_PAGE == 0:
            _textbox(page, fitz.Rect(40, 50, s.page_size[0] - 40, 90),
                     s.toc_title if pno == 0 else s.toc_title + " (cont.)", 18)
            if pno == 0 and s.case_line:
                _textbox(page, fitz.Rect(40, 90, s.page_size[0] - 40, 110), s.case_line, 10)
            row = 0
        y = 120 + row * 18
        indent = 14 * (entry.level - 1)
        rect = fitz.Rect(48 + indent, y, s.page_size[0] - 100, y + 16)
        _textbox(page, rect, _fit("%s  %s" % (labels[entry.id], entry.title), rect.width - 4, 10), 10, align=0)
        _textbox(page, fitz.Rect(s.page_size[0] - 100, y, s.page_size[0] - 48, y + 16),
                 str(start), 10, align=2)
        page.insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(48, y, s.page_size[0] - 48, y + 16),
                          "page": start - 1, "to": fitz.Point(0, 0)})
        row += 1

    errors: List[str] = []
    _verify_numbering(out, exlist.entries, starts, labels, toc_pages, errors)
    if draft:
        for i in sorted(set(watermark_pages)):
            _watermark(out[i])
    out.set_toc(bookmarks)
    out.set_metadata({"title": "Exhibit package" + (" (DRAFT)" if draft else ""),
                      "producer": "exhibit-builder"})
    if progress:
        progress(total_work, total_work)             # adding is over; the long final save follows
    total = len(out)
    try:
        out.subset_fonts()               # the firm's font is embedded whole (800 KB) otherwise, in every part
    except Exception:
        pass
    parts, oversized = _write_parts(out, out_path, starts, exlist.entries, labels, bookmarks, est,
                                    toc_pages, s.max_bytes)
    out.close()
    return BuildInfo(parts[0]["path"], total, draft, starts, notes, layered, parts, oversized, errors)


PER_UNIT_OVERHEAD = 25_000       # bytes: divider and stamps of an exhibit, on top of its source files


def _write_parts(out, out_path, starts, entries, labels, bookmarks, est, toc_pages, limit):
    """Saves the package as one file, or as parts of at most `limit` bytes that never cut an exhibit.
    Returns (parts, labels of exhibits that alone exceed the limit)."""
    total = len(out)
    if not limit:
        out.save(out_path, garbage=4, deflate=True)
        return [{"path": out_path, "first_page": 1, "last_page": total, "size": os.path.getsize(out_path),
                 "exhibits": []}], []
    n = len(starts)
    units = []                                   # (first page index, last page index) of every line of the list
    for i, (_eid, st) in enumerate(starts):
        first = 0 if i == 0 else st - 1
        last = (starts[i + 1][1] - 2) if i + 1 < n else total - 1
        units.append((first, last))
    cost = [est.get(starts[i][0], 0) + PER_UNIT_OVERHEAD * (1 + (toc_pages if i == 0 else 0)) for i in range(n)]
    oversized: List[str] = []
    stem = out_path[:-4] if out_path.lower().endswith(".pdf") else out_path

    def save_range(ia: int, ib: int, tag: str) -> List[dict]:
        first, last = units[ia][0], units[ib][1]
        sub, prev = [], 0
        for lvl, title, pg in bookmarks:
            if first + 1 <= pg <= last + 1:
                lvl = min(lvl, prev + 1)
                sub.append([lvl, title, pg - first])
                prev = lvl
        doc = fitz.open()
        doc.insert_pdf(out, from_page=first, to_page=last)
        doc.set_toc(sub)
        doc.set_metadata(out.metadata)
        path = "%s.%s.tmp" % (stem, tag)
        doc.save(path, garbage=4, deflate=True)
        doc.close()
        size = os.path.getsize(path)
        if size > limit and ib > ia:             # the guess was too small: cut this part in two at an exhibit border
            os.remove(path)
            half, acc, m = sum(cost[ia:ib + 1]) / 2, 0, ia
            for k in range(ia, ib):
                acc += cost[k]
                m = k
                if acc >= half:
                    break
            return save_range(ia, m, tag + "a") + save_range(m + 1, ib, tag + "b")
        if size > limit:
            oversized.append(labels[starts[ia][0]])
        return [{"path": path, "first_page": first + 1, "last_page": last + 1, "size": size,
                 "exhibits": [labels[starts[k][0]] for k in range(ia, ib + 1)]}]

    parts, ia, acc = [], 0, 0
    groups = []
    for k in range(n):
        if k > ia and acc + cost[k] > limit * 0.92:
            groups.append((ia, k - 1))
            ia, acc = k, 0
        acc += cost[k]
    groups.append((ia, n - 1))
    for gi, (a, b) in enumerate(groups):
        parts += save_range(a, b, "p%d" % gi)
    for i, part in enumerate(parts, 1):
        final = out_path if len(parts) == 1 else "%s_part%dof%d.pdf" % (stem, i, len(parts))
        os.replace(part["path"], final)
        part["path"] = final
    return parts, oversized
