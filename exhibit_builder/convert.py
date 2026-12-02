"""Word (.docx) to PDF.

If LibreOffice is installed it is used (best fidelity). Otherwise a built-in converter renders the
text, headings, bold/italic, lists, tables and pictures of the document. Complex layouts (text boxes,
columns, headers/footers) may look different, so every converted file is reported for a quick look."""
from __future__ import annotations

import html
import shutil
import subprocess
import tempfile
from pathlib import Path

import fitz

CSS = """
body { font-family: sans-serif; font-size: 11pt; }
p { margin: 0 0 6pt 0; }
h1 { font-size: 18pt; } h2 { font-size: 15pt; } h3 { font-size: 13pt; }
table { border-collapse: collapse; width: 100%; margin: 4pt 0; }
td { border: 1px solid #555555; padding: 3pt; vertical-align: top; }
"""


def _soffice():
    return shutil.which("soffice") or shutil.which("libreoffice")


def _with_libreoffice(src: Path, out: Path) -> bool:
    exe = _soffice()
    if not exe:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        try:
            subprocess.run([exe, "--headless", "--convert-to", "pdf", "--outdir", tmp, str(src)],
                           check=True, capture_output=True, timeout=120)
        except Exception:
            return False
        res = Path(tmp) / (src.stem + ".pdf")
        if not res.exists():
            return False
        out.write_bytes(res.read_bytes())
    return True


def _runs_html(par, images, arch) -> str:
    out = []
    for run in par.runs:
        for blip in run._element.xpath(".//a:blip"):
            rid = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
            part = par.part.related_parts.get(rid) if rid else None
            if part is not None:
                name = "img%d.%s" % (len(images), part.partname.ext or "png")
                arch.add(part.blob, name)
                images.append(name)
                out.append('<img src="%s" style="max-width: 450pt;">' % name)
        text = html.escape(run.text).replace("\t", "&nbsp;&nbsp;&nbsp;&nbsp;").replace("\n", "<br>")
        if not text:
            continue
        if run.bold:
            text = "<b>%s</b>" % text
        if run.italic:
            text = "<i>%s</i>" % text
        if run.underline:
            text = "<u>%s</u>" % text
        out.append(text)
    return "".join(out)


def _par_html(par, images, arch) -> str:
    inner = _runs_html(par, images, arch)
    style = (par.style.name or "").lower() if par.style is not None else ""
    if not inner.strip():
        return "<p>&nbsp;</p>" if not any(b in inner for b in ("<img",)) else "<p>%s</p>" % inner
    align = {0: "left", 1: "center", 2: "right", 3: "justify"}.get(par.alignment, "left") \
        if par.alignment is not None else "left"
    if style.startswith("heading") or style == "title":
        tag = "h1" if style in ("title", "heading 1") else "h2" if style == "heading 2" else "h3"
        return '<%s style="text-align:%s">%s</%s>' % (tag, align, inner, tag)
    if "list" in style:
        inner = "&bull; " + inner
    return '<p style="text-align:%s">%s</p>' % (align, inner)


def _table_html(tbl, images, arch) -> str:
    rows = []
    for row in tbl.rows:
        cells, seen = [], set()
        for cell in row.cells:
            if id(cell._tc) in seen:                      # merged cells repeat
                continue
            seen.add(id(cell._tc))
            body = "".join(_par_html(p, images, arch) for p in cell.paragraphs)
            cells.append("<td>%s</td>" % body)
        rows.append("<tr>%s</tr>" % "".join(cells))
    return "<table>%s</table>" % "".join(rows)


def _builtin(src: Path, out: Path) -> None:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    d = docx.Document(str(src))
    arch, images, parts = fitz.Archive(), [], []
    for child in d.element.body.iterchildren():
        if child.tag.endswith("}p"):
            parts.append(_par_html(Paragraph(child, d), images, arch))
        elif child.tag.endswith("}tbl"):
            parts.append(_table_html(Table(child, d), images, arch))
    sec = d.sections[0]
    w = float(sec.page_width.pt) if sec.page_width else 612
    h = float(sec.page_height.pt) if sec.page_height else 792
    mx = float(sec.left_margin.pt) if sec.left_margin else 72
    my = float(sec.top_margin.pt) if sec.top_margin else 72
    story = fitz.Story("<body>%s</body>" % "".join(parts) or "<body></body>", user_css=CSS, archive=arch)
    writer = fitz.DocumentWriter(str(out))
    page_rect, where = fitz.Rect(0, 0, w, h), fitz.Rect(mx, my, w - mx, h - my)
    more = 1
    while more:
        dev = writer.begin_page(page_rect)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()


def docx_to_pdf(src: Path, out: Path) -> str:
    """Converts a Word file. Returns the method used: 'libreoffice' or 'builtin'."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if _with_libreoffice(src, out):
        return "libreoffice"
    _builtin(src, out)
    return "builtin"


# ---------- phone photos (HEIC) and WEBP -> JPEG ----------

def image_to_jpeg(src: Path, out: Path) -> str:
    """HEIC/HEIF (iPhone) and WEBP are turned into an ordinary JPEG, upright, so they can be read and
    placed in the package like any other photo."""
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    out.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        tmp = out.with_suffix(".tmp")
        im.save(tmp, format="JPEG", quality=90)
    tmp.replace(out)
    return "built-in"


# ---------- PowerPoint (.pptx) -> PDF ----------

def _font_args() -> dict:
    for p in ("/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf"):
        if Path(p).exists():
            return {"fontname": "UF", "fontfile": p}
    return {"fontname": "helv"}


def pptx_to_pdf(src: Path, out: Path) -> str:
    """One page per slide: text boxes, tables and pictures are drawn where they are on the slide.
    Backgrounds, shapes and effects are not reproduced, so a converted deck is flagged for a visual check."""
    exe = _soffice()
    if exe and _with_libreoffice(src, out):
        return "libreoffice"
    from pptx import Presentation
    from pptx.util import Emu
    prs = Presentation(str(src))
    sw, sh = float(prs.slide_width or 9144000), float(prs.slide_height or 6858000)
    scale = 720.0 / sw
    W, H = 720.0, sh * scale
    font = _font_args()
    pdf = fitz.open()

    def rect_of(shape):
        return fitz.Rect(float(shape.left or 0) * scale, float(shape.top or 0) * scale,
                         float((shape.left or 0) + (shape.width or 0)) * scale,
                         float((shape.top or 0) + (shape.height or 0)) * scale)

    def put_text(page, rect, text):
        if not text.strip():
            return
        size = 14.0
        while size >= 5:
            if page.insert_textbox(rect, text, fontsize=size, **font) >= 0:
                return
            size -= 1.5
        page.insert_textbox(rect + (0, 0, 0, 400), text, fontsize=5, **font)   # last resort: let it run on

    def draw(page, shapes):
        for sh_ in shapes:
            try:
                if sh_.shape_type == 6:                       # group
                    draw(page, sh_.shapes)
                elif sh_.shape_type == 13:                    # picture
                    page.insert_image(rect_of(sh_), stream=sh_.image.blob)
                elif sh_.has_text_frame:
                    put_text(page, rect_of(sh_), sh_.text_frame.text)
                elif getattr(sh_, "has_table", False) and sh_.has_table:
                    rows = ["  |  ".join(c.text for c in r.cells) for r in sh_.table.rows]
                    put_text(page, rect_of(sh_), "\n".join(rows))
            except Exception:
                continue                                       # an odd shape must not lose the whole slide

    for slide in prs.slides:
        page = pdf.new_page(width=W, height=H)
        draw(page, slide.shapes)
    if not len(pdf):
        raise ValueError("presentation has no slides")
    out.parent.mkdir(parents=True, exist_ok=True)
    pdf.save(str(out))
    pdf.close()
    return "built-in"
