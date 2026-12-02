"""Page preparation before assembly: turned pages, empty pages, photos on Letter, searchable scans."""
import io
from pathlib import Path

import fitz
import pytest

from exhibit_builder import ocr
from exhibit_builder.prepare import add_text_layer, open_prepared


def _shown(page):
    from exhibit_builder.prepare import _shown_direction
    return _shown_direction(page)


def test_sideways_page_is_turned_and_empty_page_removed(tmp_path):
    d = fitz.open()
    p = d.new_page()
    p.insert_text((100, 700), "This certificate confirms the award given in London in 2025 " * 2, fontsize=11, rotate=90)
    d.new_page()                                          # empty page from a scanner
    q = d.new_page()
    q.insert_text((72, 100), "Second page of the letter with enough words to read", fontsize=11)
    f = tmp_path / "scan.pdf"
    d.save(str(f))
    notes = []
    out = open_prepared(str(f), (612, 792), notes, "scan.pdf")
    assert len(out) == 2                                   # the empty page is gone
    assert _shown(out[0]) == (1, 0)                         # text now reads left to right
    assert any("turned upright" in n for n in notes) and any("empty page" in n for n in notes)


def test_a_document_of_only_empty_pages_is_kept(tmp_path):
    d = fitz.open(); d.new_page(); d.new_page()
    f = tmp_path / "blank.pdf"; d.save(str(f))
    assert len(open_prepared(str(f), (612, 792), [], "blank.pdf")) == 2


def test_phone_photo_is_upright_on_a_letter_page(tmp_path):
    from PIL import Image
    im = Image.new("RGB", (4000, 3000), "white")            # stored landscape...
    exif = Image.Exif(); exif[0x0112] = 6                   # ...but the camera says: turn 90 degrees
    f = tmp_path / "IMG_0001.jpg"
    im.save(f, exif=exif)
    out = open_prepared(str(f), (612, 792), [], "IMG_0001.jpg")
    page = out[0]
    assert (page.rect.width, page.rect.height) == (612, 792)   # portrait Letter, because the photo is upright portrait
    img = page.get_images()[0]
    info = out.extract_image(img[0])
    assert max(info["width"], info["height"]) <= 2000          # reduced to print size


@pytest.mark.skipif(not ocr.available(), reason="text recognition is not installed")
def test_scan_gets_searchable_text(tmp_path):
    src = fitz.open()
    p = src.new_page()
    p.insert_text((72, 200), "CERTIFICATE OF ACHIEVEMENT", fontsize=28)
    pix = p.get_pixmap(dpi=150)
    scan = fitz.open()                                       # a scan: a picture of the page, no text
    sp = scan.new_page(width=612, height=792)
    sp.insert_image(sp.rect, stream=pix.tobytes("png"))
    assert not sp.get_text().strip()
    from exhibit_builder.assembler import _font
    assert add_text_layer(sp, _font(), tmp_path, "k")
    assert sp.search_for("CERTIFICATE")                      # the word can be found in the PDF
    assert list(tmp_path.glob("*.boxes.json"))               # kept for the next build
