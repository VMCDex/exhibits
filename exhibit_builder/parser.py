"""Reads an Exhibit List from .txt / .docx / .pdf into ExhibitList.

Handles: "Exhibit 1  Title", "1. Title", nested "4.3 Title", prefixed "RFE-12 Title",
and flat tables (number cell + title cell) in Word.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List

from .models import ExhibitEntry, ExhibitList

ENTRY_RE = re.compile(
    r"""^\s*
    (?P<word>exhibit|ex\.?)?\s*
    (?P<id>(?:[A-Za-z]{1,6}-)?\d+(?:\.\d+)*[A-Za-z]?)
    (?P<sep>\s*[.:)\-–—]+\s*|\s{2,}|\s+)
    (?P<title>\S.*?)\s*$""",
    re.I | re.X,
)
HEADER_RE = re.compile(
    r"exhibit\s+list\s*[—–-]\s*(?P<sur>[^,—–]+?)\s*,\s*(?P<giv>[^—–]+?)"
    r"\s*(?:[—–-]\s*(?P<type>.+))?$",
    re.I,
)
PAREN_TR = re.compile(r"\s*[\(\[]([^)\]]*translat[^)\]]*)[\)\]]", re.I)
TAIL_TR = re.compile(r"[,;]?\s*with\s+(?:an?\s+)?(?:english\s+)?translation.*$", re.I)
PREV_RE = re.compile(r"previously\s+submitted\s+as\s+exhibit\s+([\w.\-]+)", re.I)


def _clean_title(raw: str):
    needs_tr = needs_cert = False
    title = raw
    m = PAREN_TR.search(title)
    if m:
        needs_tr = True
        needs_cert = "certif" in m.group(1).lower()
        title = PAREN_TR.sub("", title)
    else:
        m = TAIL_TR.search(title)
        if m:
            needs_tr = True
            needs_cert = "certif" in m.group(0).lower()
            title = TAIL_TR.sub("", title)
    prev = None
    pm = PREV_RE.search(title)
    if pm:
        prev = pm.group(1)
        title = PREV_RE.sub("", title)
        title = re.sub(r"[\(\[]\s*[\)\]]", "", title)
    return title.strip(" ,;.-"), needs_tr, needs_cert, prev


NOISE_LINE = re.compile(r"^\s*(page\s+\d+(\s+of\s+\d+)?|exhibit\s+description|no\.?\s+description)\s*$", re.I)
BENEF_RE = re.compile(r"beneficiary\s*:\s*(?:(?:ms|mr|mrs|dr)\.?\s+)?(\S+)\s+(\S+)", re.I)
NUM_AT = re.compile(r"(?<![\w.,/$§-])(\d{1,3})(?=\s+[\"“‘(A-Za-zЀ-ӿ])")


def parse_sequential(lines: Iterable[str]) -> ExhibitList:
    """Flat numbered list where several entries may share one line/paragraph:
    '... IBATAJ). 2 American Salon article ... 3 The Ritz Herald ...'.
    An entry starts where the expected next number (1, 2, 3, ...) appears."""
    text = " ".join(l.strip() for l in lines if l.strip() and not NOISE_LINE.match(l))
    # table header repeated at the top of every PDF page, glued to the previous entry
    text = re.sub(r"(?:Page\s+\d+\s+)?Exhibit\s+Description", " ", text)
    text = re.sub(r"\s+", " ", text)
    starts, expected = [], 1
    for m in NUM_AT.finditer(text):
        if int(m.group(1)) == expected:
            starts.append((m.start(), m.end(), expected))
            expected += 1
    result = ExhibitList()
    if not starts:
        return result
    head = text[:starts[0][0]].strip()
    result.header = head
    bm = BENEF_RE.search(head)
    if bm:
        result.given_name, result.surname = bm.group(1).strip(",."), bm.group(2).strip(",.")
    tm = (re.search(r"\b(EB-?\d[A-Z]?|O-?1[AB]?|NIW)\b", head)
          or re.search(r"\b(I-\d{3}[A-Z]?)\b", head))
    result.case_type = tm.group(1) if tm else ""
    for i, (s, e, n) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(text)
        raw = text[e:end].strip()
        title, ntr, ncert, prev = _clean_title(raw)
        result.entries.append(ExhibitEntry(id=str(n), title=title, raw_title=raw,
                                           needs_translation=ntr, needs_certificate=ncert,
                                           previously_submitted=prev))
    return result


HDR_RE = re.compile(
    r"^\s*exhibit\s+((?:[A-Za-z]{1,6}-)?\d+[A-Za-z]?)\s*[:.\-–—]*\s*(.*?)\s*$", re.I)
MARK_RE = re.compile(
    r"(?:^|(?<=[\s;]))(?:\((\d{1,3})\)|(\d{1,3})([.)]))(?=\s*[\"“‘(A-Za-zЀ-ӿ])")
TERMINATORS = ";.:!?)\"”"


def _short_title(text: str) -> str:
    """Long legal headings ('... 8 CFR 204.5(h)(3)(iv)') -> short title; full text stays in raw_title."""
    t = text.split(";")[0].strip()
    if len(t) > 100:
        t = t[:100].rsplit(" ", 1)[0] + "…"
    return t


class _Block:
    def __init__(self, eid: str):
        self.eid = eid
        self.c = [0, 0, 0, 0]        # own counters per level (1..3)
        self.p = [0, 0, 0, 0]        # numbers as printed in the document
        self.group_mode = False      # unnumbered sub-heading: items under it are one level deeper


def parse_structured(lines: Iterable[str]) -> ExhibitList:
    """Exhibit headings ('EXHIBIT 3: ...') with numbered or unnumbered sub-items.

    Ids: 3 -> 3.1 -> 3.1.1. Handles several items in one line, '1.' and '1)' styles,
    and numbering that restarts or repeats (reported in result.warnings)."""
    result = ExhibitList()
    texts: List[List] = []                 # [entry, text]
    blk = None
    last = None

    def new_entry(eid, text=""):
        e = ExhibitEntry(id=eid, title="", level=eid.count(".") + 1)
        texts.append([e, text])
        result.entries.append(e)
        return texts[-1]

    for raw_line in lines:
        s = raw_line.strip()
        if not s:
            continue
        hm = HEADER_RE.search(s)
        if hm and not result.header:
            result.header = s
            result.surname, result.given_name = hm.group("sur").strip(), hm.group("giv").strip()
            result.case_type = (hm.group("type") or "").strip()
            continue
        h = HDR_RE.match(s)
        if h:
            eid = h.group(1).upper() if "-" in h.group(1) else h.group(1)
            blk = _Block(eid)
            last = new_entry(eid, h.group(2))
            continue
        if blk is None:
            continue

        opened = False
        cursor = 0

        def flush(seg: str, opened_here: bool):
            nonlocal last
            seg = seg.strip()
            if not seg or last is None:
                return
            if opened_here or not last[1] or last[1].rstrip()[-1] not in TERMINATORS:
                last[1] = (last[1] + " " + seg).strip()
            else:                                   # unnumbered line after a finished item: group heading
                blk.c[1] += 1
                blk.c[2] = blk.c[3] = 0
                blk.p = [0, 0, 0, 0]
                blk.group_mode = True
                last = new_entry("%s.%d" % (blk.eid, blk.c[1]), seg)

        for m in MARK_RE.finditer(s):
            num = int(m.group(1) or m.group(2))
            kind = "A" if m.group(3) == "." else "B"
            inline = m.start() > 0
            base = 2 if blk.group_mode else 1
            if kind == "A":
                lvl = base
            else:
                lvl = base + 1
                if blk.c[base] == 0:
                    lvl = base                       # no parent item yet
                elif num == blk.p[lvl] + 1:
                    pass                             # next sub-item
                elif inline and m.group(3) == ")" and num == blk.p[base] + 1:
                    lvl = base                       # "5. ...; 6) ..." written inline
            lvl = min(lvl, 3)
            if num != blk.p[lvl] + 1:
                if inline:
                    continue                         # just a number inside the text
                result.warnings.append(
                    "Exhibit %s: item written as '%d' where '%d' was expected; renumbered automatically"
                    % (blk.eid, num, blk.p[lvl] + 1))
            flush(s[cursor:m.start()], opened)
            blk.c[lvl] += 1
            blk.p[lvl] = num
            for d in range(lvl + 1, 4):
                blk.c[d] = blk.p[d] = 0
            eid = blk.eid + "." + ".".join(str(blk.c[i]) for i in range(1, lvl + 1))
            last = new_entry(eid)
            opened = True
            cursor = m.end()
        flush(s[cursor:], opened)

    for e, text in texts:
        e.raw_title = text
        title, e.needs_translation, e.needs_certificate, e.previously_submitted = _clean_title(text)
        e.title = _short_title(title) if e.level == 1 else title
    ids = [e.id for e in result.entries]
    for e in result.entries:
        e.is_heading = any(o.startswith(e.id + ".") for o in ids)
    return result


BULLET_RE = re.compile(r"^\s*[•·▪●◦■\u2022\*]+\s*")


GROUP_RE = re.compile(r"^\s*\(([IVXL]+)\)\s*(\S.*?)\s*$")
GITEM_RE = re.compile(r"^\s*exhibit\s+(\d+\.\d+)\s*[-\u2013\u2014:.]\s*(\S.*?)\s*$", re.I)
REUSED_RE = re.compile(r"\(\s*reused[^)]*\)?\s*$", re.I)
CFR_RE = re.compile(r"^\s*\(\s*\d+\s*C\.?F\.?R", re.I)
ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50}


def _roman(s: str) -> int:
    total = 0
    for i, ch in enumerate(s):
        v = ROMAN[ch]
        total += -v if i + 1 < len(s) and ROMAN[s[i + 1]] > v else v
    return total


def parse_grouped(lines: Iterable[str]) -> ExhibitList:
    """Lists grouped by criteria: '(I) Evidence of ...' followed by '* Exhibit 1.1 - Title' lines.

    A criterion is a heading, 'Exhibit 1.1' is a document. Lines marked '(reused)' point to a
    document already listed under another criterion; it is placed in the package once."""
    lines = list(lines)
    result = ExhibitList()
    reused = 0
    for ln in lines:
        m = BENEF_RE.search(ln)
        if m and not result.header:
            result.given_name, result.surname = m.group(1).strip(), m.group(2).strip()
            result.header = "Exhibit List - %s %s" % (result.given_name, result.surname)
        em = re.search(r"\b(EB-\d[A-Z]?|O-1[AB]?|NIW|I-130)\b", ln, re.I)
        if em and not result.case_type:
            result.case_type = em.group(1).upper()
    seen = set()
    for ln in lines:
        g = GROUP_RE.match(ln)
        if g and not GITEM_RE.match(ln):
            n = _roman(g.group(1))
            result.entries.append(ExhibitEntry(id=str(n), title=g.group(2).strip(), level=1, is_heading=True))
            continue
        it = GITEM_RE.match(ln)
        if not it:
            continue
        raw = it.group(2)
        if REUSED_RE.search(raw):
            # the id on a '(reused)' line is the exhibit that holds the document
            reused += 1
            title, _, _, _ = _clean_title(REUSED_RE.sub("", raw))
            result.entries.append(ExhibitEntry(id="%s@%d" % (it.group(1), len(result.entries)),
                                               title=title.rstrip("."), raw_title=raw, level=2,
                                               refers_to=it.group(1)))
            continue
        title, tr, cert, prev = _clean_title(raw)
        eid = it.group(1)
        if eid in seen:
            result.warnings.append("Exhibit %s appears more than once in the list" % eid)
            continue
        seen.add(eid)
        result.entries.append(ExhibitEntry(id=eid, title=title.rstrip("."), raw_title=raw, level=2,
                                           needs_translation=tr, needs_certificate=cert,
                                           previously_submitted=prev))
    for e in result.entries:
        if e.refers_to and e.refers_to not in seen:
            result.warnings.append("'%s' is marked as reused, but Exhibit %s is not in the list"
                                   % (e.title[:50], e.refers_to))
    return result


def _looks_grouped(lines: List[str]) -> bool:
    groups = sum(1 for ln in lines if GROUP_RE.match(ln) and not GITEM_RE.match(ln))
    items = sum(1 for ln in lines if GITEM_RE.match(ln))
    return groups >= 3 and items >= 5


DOTTED_RE = re.compile(r"^\s*(\d+(?:\.\d+)+)\s+(\S.*?)\s*$")


def _looks_dotted(lines: List[str]) -> bool:
    """'EXHIBIT 1 - ...' headings followed by lines that carry their own number: '1.2.1  Title'."""
    heads = sum(1 for ln in lines if HDR_RE.match(ln) and HDR_RE.match(ln).group(2))
    items = sum(1 for ln in lines if DOTTED_RE.match(ln))
    return heads >= 1 and items >= 5


def parse_dotted(lines: Iterable[str]) -> ExhibitList:
    """Numbers are taken exactly as printed ('1.2', '1.2.1'): the lawyer's numbering must not change.
    Unnumbered lines between items (company names, sub-headings) are not documents and are skipped."""
    result = ExhibitList()
    seen = set()
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        hm = BENEF_RE.search(s)
        if hm and not result.header:
            result.given_name, result.surname = hm.group(1).strip(), hm.group(2).strip()
            result.header = "Exhibit List - %s %s" % (result.given_name, result.surname)
        em = re.search(r"\b(EB-\d[A-Z]?|O-1[AB]?|NIW|I-130)\b", s, re.I)
        if em and not result.case_type:
            result.case_type = em.group(1).upper()
        d = DOTTED_RE.match(s)
        if d and result.entries:
            eid, raw = d.group(1), d.group(2)
            if eid in seen:
                result.warnings.append("Exhibit %s appears more than once in the list" % eid)
                continue
            seen.add(eid)
            title, tr, cert, prev = _clean_title(raw)
            result.entries.append(ExhibitEntry(id=eid, title=title, raw_title=raw, level=eid.count(".") + 1,
                                               needs_translation=tr, needs_certificate=cert,
                                               previously_submitted=prev))
            continue
        h = HDR_RE.match(s)
        if h and h.group(2):
            eid = h.group(1).upper() if "-" in h.group(1) else h.group(1)
            if eid in seen:
                continue                       # the same heading repeated on a following page
            seen.add(eid)
            title = _short_title(h.group(2))
            result.entries.append(ExhibitEntry(id=eid, title=title, raw_title=h.group(2), level=1,
                                               is_heading=True))
    return result


def parse_lines(lines: Iterable[str]) -> ExhibitList:
    lines = [BULLET_RE.sub("", ln) for ln in lines]      # list bullets are not part of the entry
    if _looks_grouped(lines):
        return parse_grouped(lines)
    if _looks_dotted(lines):
        return parse_dotted(lines)
    structured = parse_structured(lines)
    if any(e.is_heading for e in structured.entries):
        return structured
    by_line = _parse_by_line(lines)
    seq = parse_sequential(lines)
    # a flat list read as one long paragraph is found only by the sequential reader
    if len(seq.entries) >= 3 and len(seq.entries) > len(by_line.entries):
        return seq
    return by_line


def _parse_by_line(lines: List[str]) -> ExhibitList:
    result = ExhibitList()
    for line in lines:
        line = line.rstrip()
        if not line.strip():
            continue
        hm = HEADER_RE.search(line)
        if hm and not result.header:
            result.header = line.strip()
            result.surname = hm.group("sur").strip()
            result.given_name = hm.group("giv").strip()
            result.case_type = (hm.group("type") or "").strip()
            continue
        m = ENTRY_RE.match(line)
        if m:
            eid = m.group("id")
            digits = re.match(r"(?:[A-Za-z]{1,6}-)?(\d+)", eid).group(1)
            if not m.group("word"):
                # without the word "Exhibit" accept only short numbers and a clear separator,
                # so that lines such as "2025 report" are not read as exhibits
                single_space = bool(re.fullmatch(r"\s", m.group("sep") or ""))
                nested_or_prefixed = "." in eid or "-" in eid
                if len(digits) > 3 or (single_space and not nested_or_prefixed):
                    m = None
        if m:
            raw = m.group("title")
            title, ntr, ncert, prev = _clean_title(raw)
            result.entries.append(
                ExhibitEntry(
                    id=eid.upper() if "-" in eid else eid,
                    title=title,
                    raw_title=raw,
                    level=eid.count(".") + 1,
                    needs_translation=ntr,
                    needs_certificate=ncert,
                    previously_submitted=prev,
                )
            )
        elif result.entries and line[:1].isspace():
            # continuation of a long title on the next indented line
            last = result.entries[-1]
            last.raw_title += " " + line.strip()
            title, ntr, ncert, prev = _clean_title(last.raw_title)
            last.title, last.needs_translation = title, ntr or last.needs_translation
            last.needs_certificate = ncert or last.needs_certificate
            last.previously_submitted = prev or last.previously_submitted
    ids = [e.id for e in result.entries]
    for e in result.entries:
        e.is_heading = any(o.startswith(e.id + ".") for o in ids)
    return result


def parse_text(text: str) -> ExhibitList:
    return parse_lines(text.splitlines())


def _docx_lines(path: Path) -> List[str]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(str(path))
    lines: List[str] = []
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            lines.extend(Paragraph(child, document).text.split("\n"))   # soft line breaks inside a paragraph
        elif tag == "tbl":
            for row in Table(child, document).rows:
                cells = []
                for c in row.cells:
                    t = c.text.strip().replace("\n", " ")
                    if t and (not cells or t != cells[-1]):   # merged cells repeat
                        cells.append(t)
                if cells:
                    lines.append("  ".join(cells))
    return lines


def _pdf_lines(path: Path) -> List[str]:
    import fitz

    out: List[str] = []
    with fitz.open(str(path)) as d:
        for page in d:
            out.extend(page.get_text().splitlines())
    return out


def parse_file(path) -> ExhibitList:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".docx":
        return parse_lines(_docx_lines(p))
    if ext == ".pdf":
        return parse_lines(_pdf_lines(p))
    return parse_text(p.read_text(encoding="utf-8", errors="replace"))
