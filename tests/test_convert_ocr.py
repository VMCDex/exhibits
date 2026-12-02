import docx
import fitz
import pytest

from exhibit_builder import ocr
from exhibit_builder.indexer import index_folder

ARIAL = "/System/Library/Fonts/Supplemental/Arial.ttf"
needs_ocr = pytest.mark.skipif(not ocr.available(), reason="OCR model not available")


def _scan_png(path, lines):
    d = fitz.open()
    p = d.new_page()
    for i, t in enumerate(lines):
        p.insert_text((72, 100 + 40 * i), t, fontsize=18, fontname="F", fontfile=ARIAL)
    p.get_pixmap(dpi=150).save(str(path))
    return d


def test_word_is_converted_and_read(tmp_path):
    d = docx.Document()
    d.add_heading("Agreement No. 15", 1)
    d.add_paragraph("Contract between Romashka LLC and Anna Ivanova. Договор заключён.")
    d.save(tmp_path / "contract.docx")
    docs = index_folder(tmp_path)
    assert len(docs) == 1 and not docs[0].error
    x = docs[0]
    assert x.converted_from == "Word" and x.pages >= 1 and x.has_text
    assert "Romashka" in x.text and "Договор" in x.text
    assert x.rel == "contract.docx" and x.path.suffix == ".pdf"
    assert x.kind == "contract"


@needs_ocr
def test_photo_is_recognized_in_russian_and_english(tmp_path):
    _scan_png(tmp_path / "IMG_1.png", ["Свидетельство о рождении Иванова Анна 1990",
                                        "Certificate of Birth Anna Ivanova"])
    x = index_folder(tmp_path)[0]
    assert x.ocr and x.has_text
    assert "Иванова" in x.text and "Ivanova" in x.text


@needs_ocr
def test_scanned_pdf_is_recognized(tmp_path):
    src = _scan_png(tmp_path / "t.png", ["Passport of Anna Ivanova issued 2015"])
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_image(page.rect, filename=str(tmp_path / "t.png"))
    pdf.save(tmp_path / "scan.pdf")
    (tmp_path / "t.png").unlink()
    x = index_folder(tmp_path)[0]
    assert x.ocr and "Passport" in x.text and x.kind == "passport"


def test_heic_webp_and_pptx_are_read(tmp_path):
    """iPhone photos, WEBP images and PowerPoint decks are converted and then read like other files."""
    import pillow_heif
    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches
    from exhibit_builder.indexer import index_file

    pillow_heif.register_heif_opener()
    im = Image.new("RGB", (400, 300), (200, 30, 30))
    im.save(tmp_path / "photo.heic")
    im.save(tmp_path / "web.webp")
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2))
    box.text_frame.text = "Product launch results for the exhibition season"
    prs.save(tmp_path / "deck.pptx")

    for name, kind in (("photo.heic", "Photo"), ("web.webp", "Photo"), ("deck.pptx", "PowerPoint")):
        d = index_file(tmp_path / name, tmp_path)
        assert not d.error, d.error
        assert d.converted_from == kind and d.pages == 1
        assert d.path.suffix in (".jpg", ".pdf") and d.path.exists()
    assert "launch" in index_file(tmp_path / "deck.pptx", tmp_path).text.lower()
