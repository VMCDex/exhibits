from pathlib import Path

import fitz
import pytest

from exhibit_builder.cli import run
from exhibit_builder.parser import parse_file, parse_text

DATA = Path(__file__).parent / "data" / "ivanova"


# ---------- parser ----------

def test_parse_header_and_entries_txt():
    ex = parse_file(DATA / "Exhibit_List.txt")
    assert (ex.surname, ex.given_name, ex.case_type) == ("Ivanova", "Anna", "O-1B")
    assert [e.id for e in ex.entries] == ["1", "2", "3", "4", "5", "6"]
    e2 = ex.entries[1]
    assert e2.needs_translation and e2.needs_certificate
    assert "translation" not in e2.title.lower()


def test_parse_docx_same_as_txt():
    a, b = parse_file(DATA / "Exhibit_List.txt"), parse_file(DATA / "Exhibit_List.docx")
    assert [(e.id, e.title) for e in a.entries] == [(e.id, e.title) for e in b.entries]


def test_nested_numbering_and_headings():
    ex = parse_text("1. Passport\n4. Criterion: Awards\n4.1 Cup winner certificate\n4.2 Press about the cup\n")
    assert [e.id for e in ex.entries] == ["1", "4", "4.1", "4.2"]
    assert ex.entries[1].is_heading and not ex.entries[2].is_heading
    assert ex.entries[2].level == 2


def test_rfe_prefix_and_previously_submitted():
    ex = parse_text("RFE-1  Cover letter\nRFE-2  Diploma (previously submitted as Exhibit 7)\n")
    assert [e.id for e in ex.entries] == ["RFE-1", "RFE-2"]
    assert ex.entries[1].previously_submitted == "7"
    assert "previously" not in ex.entries[1].title.lower()


def test_year_line_is_not_an_exhibit():
    ex = parse_text("Exhibit 1  Report\n2025 annual results were strong\n")
    assert len(ex.entries) == 1


# ---------- full pipeline on the fictional case with 6 planted errors ----------

@pytest.fixture(scope="module")
def result(tmp_path_factory):
    out = tmp_path_factory.mktemp("out")
    return run(DATA / "Client_Folder", DATA / "Exhibit_List.txt", out), out


def codes(findings, **kw):
    return [(f.code, f.exhibit_id, f.file) for f in findings
            if all(getattr(f, k) == v for k, v in kw.items())]


def test_planted_errors_found(result):
    (ex, res, findings, info), _ = result
    got = {(f.code, f.exhibit_id) for f in findings}
    assert ("MISSING_DOCUMENT", "6") in got                      # 1 missing exhibit
    assert any(f.code == "DUPLICATE_FILE" and "article_vogue_copy" in f.file for f in findings)  # 2
    assert any(f.code == "FOREIGN_NAME" and "other_client_passport" in f.file for f in findings)  # 3
    assert ("CERTIFICATE_MISSING", "2") in got                   # 4 translation without certificate
    assert ("TRANSLATION_MISSING", "4") in got                   # 5 Russian contract
    assert ("CERTIFICATE_MISSING", "4") in got


def test_random_file_names_matched_by_content(result):
    (ex, res, findings, info), _ = result
    by_ex = {e.id: [a.doc.name for a in res.for_exhibit(e.id)] for e in ex.entries}
    assert by_ex["1"] == ["scan1.pdf"]
    assert by_ex["2"] == ["IMG_4421.pdf", "IMG_4421_EN.pdf"]     # original then translation
    assert by_ex["3"] == ["article_vogue.pdf"]
    assert "contract_agency.pdf" in by_ex["4"] and "contract_ru.pdf" in by_ex["4"]
    assert by_ex["5"] == ["recommendation_letter.pdf"]
    assert by_ex["6"] == []


def test_foreign_passport_never_in_package(result):
    (ex, res, findings, info), _ = result
    assert all("other_client_passport" not in a.doc.name for a in res.assignments)
    pdf = fitz.open(info.path)
    assert "PETROV" not in "".join(p.get_text() for p in pdf)


def test_critical_problems_give_draft_with_watermark(result):
    (ex, res, findings, info), out = result
    assert info.draft and info.path.endswith("Exhibit_Package_DRAFT.pdf")
    assert not (out / "Exhibit_Package.pdf").exists()
    assert (out / "QC_Report_ru.pdf").exists() and (out / "QC_Report_en.pdf").exists() and (out / "matches.json").exists()


def test_stamps_bookmarks_and_toc_pages(result):
    (ex, res, findings, info), _ = result
    pdf = fitz.open(info.path)
    toc = pdf.get_toc()
    assert [t[2] for t in toc if t[0] == 1] == [p for _, p in info.starts]
    # stamp counts pages inside an exhibit: Exhibit 2 = original, translation
    text = {i: pdf[i].get_text().replace("\xa0", " ") for i in range(len(pdf))}
    assert any("Exhibit 2 — Page 1" in t for t in text.values())
    assert any("Exhibit 2 — Page 2" in t for t in text.values())
    # contents page lists page numbers and links to them
    links = pdf[0].get_links()
    assert len(links) == 6 and links[0]["page"] == info.starts[0][1] - 1


# ---------- a clean case must give the FINAL package ----------

def _make_pdf(path, text, pages=1):
    d = fitz.open()
    for i in range(pages):
        d.new_page().insert_text((72, 72), text + ("" if pages == 1 else " p%d" % (i + 1)))
    d.save(str(path))


def test_clean_case_builds_final_without_watermark(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    _make_pdf(docs / "a1.pdf", "PASSPORT Surname: IVANOVA Given names: ANNA")
    _make_pdf(docs / "zz.pdf", "LETTER OF RECOMMENDATION Written by John Carter About Anna Ivanova", pages=3)
    lst = tmp_path / "list.txt"
    lst.write_text("EXHIBIT LIST — Ivanova, Anna — O-1B\n\nExhibit 1 Passport of the beneficiary\n"
                   "Exhibit 2 Letter of recommendation from John Carter\n", encoding="utf-8")
    ex, res, findings, info = run(docs, lst, tmp_path / "out")
    assert not info.draft and info.path.endswith("Exhibit_Package.pdf")
    assert [f for f in findings if f.severity == "critical"] == []
    pdf = fitz.open(info.path)
    assert len(pdf) == 1 + 2 + 1 + 3          # contents + 2 dividers + 1 + 3 pages
    assert not any("DRAFT" in p.get_text() for p in pdf)
    assert "Exhibit 2 — Page 3" in pdf[-1].get_text().replace("\xa0", " ")


# ---------- structures taken from real firm lists (text is synthetic) ----------

def test_flat_list_written_as_one_paragraph():
    text = ("EXHIBIT LIST\n\nResponse to RFE — Form I-140 Jane Roe — EB-1A Beneficiary: Ms. Jane Roe | Dated: May 1, 2026\n\n"
            "Exhibit Description\n\n1 Official overview of the Cup, dated July 9, 2026, signed by\n\nThe CEO (IBATAJ). 2 Press article, "
            "\"Big News\" (By Staff). 3 Letter dated May 5, 2026, from A. Smith.\n\n5\n\nWrong number line\n\nPage 2\n\n"
            "4 iResearch listing of publications. 5 Agreement, dated June 11–12, 2025 (30+ students).\n")
    ex = parse_text(text)
    assert [e.id for e in ex.entries] == ["1", "2", "3", "4", "5"]
    assert (ex.surname, ex.given_name, ex.case_type) == ("Roe", "Jane", "EB-1A")
    assert ex.entries[3].title.startswith("iResearch")          # lowercase first letter still starts an entry


NESTED = """EXHIBIT LIST
EXHIBIT 1: STATEMENT OF INTENT.
1. Statement.
2. Diploma, Master's degree 3. Certificates of education
EXHIBIT 2: JUDGE OF THE WORK OF OTHERS; 8 CFR 204.5(h)(3)(iv)
1. Judge for Annual Awards
1) Invitation letter
2) Gratitude letter
2. Reviewer of Articles
1) Invitation to review
EXHIBIT 3: CONTRIBUTIONS;
Experts testimonials:
1. Mr. A, CEO of X;
2. Mr. B, CEO of Y 3. Mr. C, CEO of Z 4) Mr. D, partner;
4. Mr. D again;
5. Course description;
1) Summary
2) Reviews
1. Dashboard of results;
2. Official Certificate on status with translation;
Membership in the Club
1. Statute
2. Letter
EXHIBIT 4: SALARY
1. Statistics. 2. Salary data. 3. Letter from accountant;
"""


def test_nested_exhibit_headings_inline_items_and_restarts():
    ex = parse_text(NESTED)
    ids = [e.id for e in ex.entries]
    assert ids[:5] == ["1", "1.1", "1.2", "1.3", "2"]
    assert {"2.1", "2.1.1", "2.1.2", "2.2", "2.2.1"} <= set(ids)
    assert "2" in ids and next(e for e in ex.entries if e.id == "2").is_heading
    assert next(e for e in ex.entries if e.id == "2").title == "JUDGE OF THE WORK OF OTHERS"
    # unnumbered sub-heading becomes a group, its numbered lines go one level deeper
    assert next(e for e in ex.entries if e.id == "3.1").title == "Experts testimonials:"
    assert "3.1.6" in ids and "3.1.6.1" in ids and "3.1.6.2" in ids
    # numbering restart ("1." after 5.) and duplicate number are reported, not silently accepted
    assert len(ex.warnings) == 2
    # second group
    assert next(e for e in ex.entries if e.id == "3.2").title == "Membership in the Club"
    assert [e.id for e in ex.entries if e.id.startswith("4.")] == ["4.1", "4.2", "4.3"]
    tr = [e for e in ex.entries if e.needs_translation]
    assert [e.id for e in tr] == ["3.1.8"]


def test_pdf_page_header_glued_to_previous_entry_is_removed():
    ex = parse_text("1 First thing, dated May 1, 2026. 2 Second thing in Miami, FL.\n\nPage 2\n\n"
                    "Exhibit Description\n\n3 Third thing. 4 Fourth thing\n")
    assert [e.id for e in ex.entries] == ["1", "2", "3", "4"]
    assert "Description" not in ex.entries[1].title
    # same header glued at the end of the line (as extracted from a real PDF)
    ex = parse_text("1 First thing, dated May 1, 2026. 2 Second thing in Miami, FL. Exhibit Description 3 Third thing.\n")
    assert "Description" not in ex.entries[1].title and len(ex.entries) == 3


def test_reused_lines_become_cross_references(tmp_path):
    import fitz
    from exhibit_builder.assembler import build_package
    from exhibit_builder.matcher import MatchResult
    from exhibit_builder.parser import parse_lines
    lines = ["(I) Evidence of Awards", "(8 C.F.R. § 204.5(h)(3)(i))",
             "• Exhibit 1.1 - First award certificate", "• Exhibit 1.2 - Second award letter",
             "(II) Evidence of Membership", "• Exhibit 2.1 - Membership card",
             "(III) Evidence of Judging", "• Exhibit 3.1 - Judge certificate",
             "• Exhibit 1.2 - Second award letter (reused)",
             "• Exhibit 1.1 - First award certificate", "• Exhibit 2.1 - Membership card",
             "• Exhibit 3.2 - Judging protocol"]
    L = parse_lines(lines)
    refs = [e for e in L.entries if e.refers_to]
    assert [e.refers_to for e in refs] == ["1.2"]
    assert {e.id for e in L.leaves()} == {"1.1", "1.2", "2.1", "3.1", "3.2"}
    assert "Exhibit 1.2 (cross-reference)" == refs[0].label
    assert all(e.refers_to is None for e in L.leaves())
    out = tmp_path / "p.pdf"
    info = build_package(L, MatchResult(), str(out), True)
    d = fitz.open(str(out))
    txt = "\n".join(p.get_text() for p in d).replace("\xa0", " ")
    assert "SEE EXHIBIT 1.2" in txt and "page " in txt


def test_dotted_numbers_are_kept_as_printed():
    """Lists whose lines carry their own numbers (1.2, 1.2.1) must not be renumbered."""
    from exhibit_builder.parser import parse_lines
    lines = ["EXHIBIT 1 - CRITERION (viii): LEADING ROLE", "Acme Corp",
             "1.1  Agreement with Acme", "1.2  Amendment effective April 1",
             "1.2.1  Compensation terms of the amendment", "1.2.2  Second amendment",
             "1.3  Board approval", "EXHIBIT 2 - CRITERION (vi): ARTICLES",
             "2.1  First article", "2.2  Second article"]
    el = parse_lines(lines)
    assert [e.id for e in el.entries] == ["1", "1.1", "1.2", "1.2.1", "1.2.2", "1.3", "2", "2.1", "2.2"]
    assert not [e for e in el.entries if e.id == "1.2"][0].is_heading     # 1.2 is itself a document
    assert [e.level for e in el.entries if e.id == "1.2.1"] == [3]


def test_cached_matching_gives_same_result_and_stays_clean():
    from exhibit_builder.indexer import index_folder
    from exhibit_builder.matcher import match
    from exhibit_builder.pipeline import analyze
    ex = parse_file(DATA / "Exhibit_List.txt")
    docs = index_folder(DATA / "Client_Folder")
    cached = match(ex, docs)
    before = [(a.exhibit_id, a.doc.rel, a.confidence, a.reason) for a in cached.assignments]
    first = next(a for a in cached.assignments if a.confidence != "high")
    ov = {first.doc.rel: {"action": "confirm"}}
    plain, f1 = analyze(ex, docs, overrides=ov)
    fast, f2 = analyze(ex, docs, overrides=ov, matched=cached)
    key = lambda r: sorted((a.exhibit_id, a.doc.rel, a.confidence, a.role) for a in r.assignments)
    assert key(plain) == key(fast) and [f.code for f in f1] == [f.code for f in f2]
    # the person's decision was laid over a copy: the cached automatic result is untouched
    assert before == [(a.exhibit_id, a.doc.rel, a.confidence, a.reason) for a in cached.assignments]


def test_russian_names_folders_and_translation_names():
    from exhibit_builder.matcher import _sections, _stem
    from exhibit_builder.parser import parse_text
    from exhibit_builder.russian import extra_tokens, folder_hints, phon, translit
    assert translit("Розенвальд") == "rozenvald"
    assert phon("Rozenwald") == phon("Rozenvald") and phon("Beliaeva") == phon("Belyaeva")
    assert {"letter", "recommendation"} <= extra_tokens("Рекомендательное письмо от Ивана")
    assert _stem("Статья о Лиле EN.pdf") == _stem("Статья о Лиле.pdf")
    ex = parse_text("EXHIBIT LIST\n\nEXHIBIT 1 - CRITERION (viii): LEADING ROLE\n\n1.1 Letter from the company director\n"
                    "1.2 Salary statement\n1.3 Press article\n1.4 Award certificate\n1.5 Contract with the company\n")
    secs = _sections(ex)
    hints = folder_hints(["Client/8. Лидирующая роль/a.pdf", "Client/На перевод/b.pdf", "Client/Фото/c.pdf"], secs)
    assert hints == {"Client/8. Лидирующая роль/a.pdf": "1"}      # work folders say nothing


def test_final_package_waits_for_a_person_to_confirm_uncertain_files():
    from exhibit_builder.matcher import Assignment, MatchResult
    from exhibit_builder.models import DocInfo
    from exhibit_builder.qc import draft_only, unconfirmed
    d = DocInfo(path=Path("a.pdf"), rel="a.pdf", name="a.pdf")
    res = MatchResult(assignments=[Assignment("1", d, "original", 0.6, "medium", "x")])
    assert unconfirmed(res) == 1 and draft_only([], res)
    res.assignments[0].confidence = "high"                 # a person confirmed it
    assert unconfirmed(res) == 0 and not draft_only([], res)
