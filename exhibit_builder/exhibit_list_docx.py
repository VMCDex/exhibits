"""The updated Exhibit List as a Word file, with the page of every exhibit in the finished package
(for pasting into the memo). In English: it goes into the petition."""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.shared import Pt


def write_exhibit_list_docx(path: Path, exlist, info, labels: dict) -> None:
    doc = Document()
    doc.styles["Normal"].font.name = "Times New Roman"
    doc.styles["Normal"].font.size = Pt(11)
    doc.add_heading(exlist.header or "EXHIBIT LIST", level=1)
    parts = info.parts if len(info.parts) > 1 else []
    start = dict(info.starts)
    table = doc.add_table(rows=1, cols=4 if parts else 3)
    table.style = "Table Grid"
    head = ["Exhibit", "Description", "Page"] + (["File"] if parts else [])
    for cell, text in zip(table.rows[0].cells, head):
        cell.text = text
        for run in cell.paragraphs[0].runs:
            run.bold = True
    for e in exlist.entries:
        page = start.get(e.id)
        row = table.add_row().cells
        row[0].text = ("    " * (e.level - 1)) + labels.get(e.id, e.label).replace("Exhibit ", "", 1)
        row[1].text = e.title
        row[2].text = str(page) if page else ""
        if e.is_heading:
            for c in row[:2]:
                for run in c.paragraphs[0].runs:
                    run.bold = True
        if parts and page:
            n = next((i for i, p in enumerate(parts, 1) if p["first_page"] <= page <= p["last_page"]), "")
            row[3].text = "Part %s of %d" % (n, len(parts))
    if parts:
        doc.add_paragraph("")
        doc.add_paragraph("Page numbers run through the whole package. The package is delivered in %d parts:"
                          % len(parts))
        for i, p in enumerate(parts, 1):
            doc.add_paragraph("Part %d: pages %d–%d, %.1f MB" % (i, p["first_page"], p["last_page"], p["size"] / 1048576),
                              style="List Bullet")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
