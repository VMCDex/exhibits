"""Stage 2: RFE numbering, parts by size, numbering check, Exhibit List in Word, QC checklist."""
import os
import random
from pathlib import Path

import fitz

from exhibit_builder.assembler import FirmSettings, _norm, build_package
from exhibit_builder.indexer import index_folder
from exhibit_builder.parser import parse_file
from exhibit_builder.pipeline import analyze


def _noise_pdf(path, text, kb=300):
    """A one-page PDF with an incompressible picture, so that its size is about `kb`."""
    rnd = random.Random(text)
    side = int((kb * 1024 / 3) ** 0.5)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, side, side), False)
    pix.set_rect(pix.irect, (255, 255, 255))
    pix.samples_mv[:] = bytes(rnd.getrandbits(8) for _ in range(side * side * 3))
    d = fitz.open()
    pg = d.new_page()
    pg.insert_text((72, 72), text)
    pg.insert_image(fitz.Rect(72, 100, 500, 600), pixmap=pix)
    d.save(str(path))


def _case(tmp_path, n=8, kb=300):
    docs = tmp_path / "docs"
    docs.mkdir()
    lines = ["EXHIBIT LIST — Ivanova, Anna — O-1B", ""]
    for i in range(1, n + 1):
        word = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel", "India", "Juliet"][i - 1]
        lines.append("Exhibit %d %s award certificate" % (i, word))
        _noise_pdf(docs / ("f%d.pdf" % i), "%s AWARD CERTIFICATE issued to Anna Ivanova" % word.upper(), kb)
    lst = tmp_path / "list.txt"
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ex = parse_file(lst)
    res, findings = analyze(ex, index_folder(docs))
    return ex, res, findings


def test_rfe_numbering_is_printed_everywhere(tmp_path):
    ex, res, _ = _case(tmp_path, n=3, kb=50)
    info = build_package(ex, res, str(tmp_path / "o.pdf"), True, FirmSettings(label_prefix="RFE-"))
    pdf = fitz.open(info.path)
    text = " ".join(p.get_text().replace("\xa0", " ").replace("\xad", "-") for p in pdf)
    assert "Exhibit RFE-1" in text and "Exhibit RFE-3 — Page 1" in text
    assert "Exhibit 1 " not in text.replace("Exhibit RFE-1", "")
    assert [t[1] for t in pdf.get_toc() if t[0] == 1][0].startswith("Exhibit RFE-1")
    assert info.numbering_errors == []


def test_a_list_already_numbered_rfe_is_not_prefixed_twice(tmp_path):
    ex, res, _ = _case(tmp_path, n=2, kb=50)
    for e in ex.entries:
        e.id = "RFE-" + e.id
    info = build_package(ex, res, str(tmp_path / "o.pdf"), True, FirmSettings(label_prefix="RFE-"))
    text = " ".join(p.get_text().replace("\xad", "-") for p in fitz.open(info.path))
    assert "RFE-RFE" not in text


def test_package_is_cut_into_parts_without_cutting_an_exhibit(tmp_path):
    ex, res, _ = _case(tmp_path, n=8, kb=300)
    whole = build_package(ex, res, str(tmp_path / "w.pdf"), True)
    limit = int(os.path.getsize(whole.path) / 3)                 # about three parts
    info = build_package(ex, res, str(tmp_path / "p.pdf"), True, FirmSettings(max_bytes=limit))
    assert 2 <= len(info.parts) <= 5
    assert all(p["size"] <= limit for p in info.parts) and info.oversized == []
    assert sum(p["last_page"] - p["first_page"] + 1 for p in info.parts) == info.total_pages
    seen = []
    for p in info.parts:
        pdf = fitz.open(p["path"])
        assert len(pdf) == p["last_page"] - p["first_page"] + 1
        assert Path(p["path"]).name.startswith("p_part") and "of%d" % len(info.parts) in p["path"]
        for lab in p["exhibits"]:
            assert lab not in seen
            seen.append(lab)
            assert any(_norm(lab) in _norm(pg.get_text()) for pg in pdf)     # its divider is in this part
        assert all(1 <= t[2] <= len(pdf) for t in pdf.get_toc())               # bookmarks point inside the part
    assert seen == [e.label for e in ex.entries]                                # every exhibit once, in order


def test_an_exhibit_bigger_than_the_limit_goes_alone_and_is_reported(tmp_path):
    ex, res, _ = _case(tmp_path, n=3, kb=300)
    info = build_package(ex, res, str(tmp_path / "p.pdf"), True, FirmSettings(max_bytes=150_000))
    assert len(info.parts) == 3 and len(info.oversized) == 3


def test_numbering_check_notices_a_wrong_contents_page(tmp_path):
    from exhibit_builder.assembler import _verify_numbering
    d = fitz.open()
    d.new_page().insert_text((72, 72), "TABLE OF CONTENTS Exhibit 1 Passport 2")
    d.new_page().insert_text((72, 72), "EXHIBIT 1")
    errors = []

    class E:
        id = "1"
    _verify_numbering(d, [E()], [("1", 3)], {"1": "Exhibit 1"}, 1, errors)         # says page 3: there is none
    assert errors


def test_exhibit_list_word_file_has_pages_and_parts(tmp_path):
    from docx import Document
    from exhibit_builder.exhibit_list_docx import write_exhibit_list_docx
    ex, res, _ = _case(tmp_path, n=6, kb=300)
    whole = build_package(ex, res, str(tmp_path / "w.pdf"), True)
    info = build_package(ex, res, str(tmp_path / "p.pdf"), True,
                         FirmSettings(max_bytes=int(os.path.getsize(whole.path) / 2.5)))
    assert len(info.parts) > 1
    write_exhibit_list_docx(tmp_path / "list.docx", ex, info, {e.id: e.label for e in ex.entries})
    rows = [[c.text for c in r.cells] for r in Document(str(tmp_path / "list.docx")).tables[0].rows]
    assert rows[0] == ["Exhibit", "Description", "Page", "File"]
    starts = dict(info.starts)
    assert [r[2] for r in rows[1:]] == [str(starts[e.id]) for e in ex.entries]
    assert rows[1][3].startswith("Part 1 of") and rows[-1][3].endswith("of %d" % len(info.parts))


def test_checklist_marks_every_planted_error_class():
    from types import SimpleNamespace
    from exhibit_builder.qc import Finding
    from exhibit_builder.report import checklist
    from exhibit_builder.matcher import MatchResult
    f = [Finding("MISSING_DOCUMENT", "critical", "x", "1"), Finding("TRANSLATION_MISSING", "critical", "x", "2"),
         Finding("CERTIFICATE_MISSING", "critical", "x", "3")]
    build = SimpleNamespace(notes=[], numbering_errors=[], parts=[], oversized=[])
    state = {key: ok for ok, key, _ in checklist(f, MatchResult(), build, True, 0)}
    assert state["c_present"] is False and state["c_translations"] is False
    assert state["c_numbers"] is True and state["c_size"] is None and state["c_approved"] is True
    build.oversized = ["Exhibit 9"]
    assert {k: o for o, k, _ in checklist([], MatchResult(), build, False, 1000)}["c_size"] is False


def _bundle(path, pages, first_page_text):
    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), first_page_text if i == 0 else "Page %d of %d" % (i + 1, pages))
    doc.save(path)


def _mk_long(tmp_path):
    f = tmp_path / "long"
    f.mkdir()
    _bundle(f / "annual_report.pdf", 200, "Annual report of the company, employer compensation")
    return f


def test_an_earlier_filed_petition_package_is_not_dropped_into_an_exhibit(tmp_path):
    """A 1215-page earlier filing mentions every exhibit; it must not land whole in one of them."""
    from exhibit_builder.matcher import match
    from exhibit_builder.qc import run_qc
    folder = tmp_path / "docs"
    folder.mkdir()
    (tmp_path / "list.txt").write_text("EXHIBIT LIST - Doe, Jane - EB-1A\n\n"
                                       "Exhibit 1 Employer letter confirming compensation\n")
    _bundle(folder / "OLD_EB1_filing.pdf", 200,
            "Form I-140 Department of Homeland Security\nEmployer letter confirming compensation Jane Doe")
    _bundle(folder / "employer_letter.pdf", 2, "Employer letter confirming compensation for Jane Doe")
    exlist = parse_file(tmp_path / "list.txt")
    docs = index_folder(folder)
    res = match(exlist, docs)
    placed = {a.doc.name for a in res.assignments}
    assert "OLD_EB1_filing.pdf" not in placed and "employer_letter.pdf" in placed
    excluded = {x.doc.name: x for x in res.excluded}
    assert excluded["OLD_EB1_filing.pdf"].code == "PRIOR_PACKAGE"
    from exhibit_builder.matcher import prior_package
    long_doc = [d for d in index_folder(_mk_long(tmp_path)) if d.name == "annual_report.pdf"][0]
    assert prior_package(long_doc) is None              # a long document without package signs stays normal
    msgs = [f.message for f in run_qc(exlist, docs, res) if f.code == "PRIOR_PACKAGE"]
    assert msgs and "previously filed petition package (200 pages" in msgs[0]
    from exhibit_builder.report import ru
    assert "ранее поданный пакет петиции (200 стр." in ru(msgs[0])
