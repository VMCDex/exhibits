# Exhibit Builder

A local web application that assembles **exhibit packages for U.S. immigration petitions** (O-1, EB-1, EB-2 NIW and similar) from a client's raw document folder.

Paralegals usually spend days renaming, translating, ordering and stamping hundreds of files by hand. Exhibit Builder takes the firm's Exhibit List and a folder (or ZIP) of client documents, matches every file to its exhibit, flags what is missing or suspicious, and produces a court-ready PDF package with a table of contents, dividers, stamps and bookmarks.

![Case view: exhibits, matched documents with confidence and reasons, document preview](docs/screenshots/case.png)

![Checks: missing documents, translations without certificates, duplicates, other people's IDs](docs/screenshots/checks.png)

![Assembled package: table of contents, exhibit divider, stamped page](docs/screenshots/package.png)

*Screenshots use the fictional demo case in `tests/data/ivanova` (all names and documents are made up).*

## Features

**Document intake**
- Reads PDF, Word (DOC/DOCX), PowerPoint, images (JPG/PNG/HEIC) and ZIP archives
- Offline OCR for scans and phone photos (RapidOCR / ONNX Runtime), with a per-file cache
- Exhibit List import from `.txt`, `.docx` or `.pdf`

**Matching and quality control**
- Rule-based matching of files to exhibits with a confidence level (high / medium / low)
- Russian-language documents: transliteration of names and a document-type dictionary, original/translation/certificate pairing
- Checks for missing exhibits, duplicates, other people's documents, translations without a translator's certificate
- Manual override of any placement and drag-and-drop ordering of files inside an exhibit
- Optional AI pass (Claude API) for files the rules cannot place, off by default

**Package assembly**
- PDF with table of contents, exhibit dividers, page stamps and bookmarks, with automatic verification of the numbering
- RFE mode (`Exhibit RFE-1`, `RFE-2` …) for responses to a Request for Evidence
- Splitting into parts under a size limit (never inside an exhibit) for USCIS upload limits
- Exhibit List export to Word with page and part numbers
- QC report as PDF (English / Russian) with a pre-filing checklist
- Live progress with an estimated time to finish; the build runs in a separate process and retries once if it crashes

**Access and audit**
- Users and roles (administrator, lawyer, case director, case manager / paralegal, translator); a package becomes final only after a lawyer approves it, and the approval is invalidated by any later change
- Tamper-evident audit log (hash chain) with CSV export
- Security hardening: PBKDF2 password hashing, hashed session tokens, strict cookies, same-origin and Host checks, CSP headers, login lockout, path-traversal protection, upload and ZIP-bomb limits

## Tech stack

Python · FastAPI · Uvicorn · SQLite · PyMuPDF · python-docx · python-pptx · RapidOCR / ONNX Runtime · Pillow · vanilla JavaScript (single-page UI, RU/EN) · pytest

## Getting started

Requires Python 3.11+ (3.9 works but some dependencies are no longer patched for it).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# create the first administrator, then start the server
python -m exhibit_builder.web.app create-admin admin@example.com
python -m exhibit_builder.web.app
```

Open http://127.0.0.1:8765. The server listens on localhost only; documents never leave the machine unless the optional AI pass is enabled.

### Command line

```bash
python -m exhibit_builder build --docs ./client_docs --list ./exhibit_list.docx --out ./result
# options: --rfe, --max-mb 20, --participant "Surname, Given", --ai
```

## Tests

```bash
python -m pytest -q
```

95 tests cover parsing, matching, QC rules, PDF assembly and splitting, numbering verification, the web API, roles and approval, and security checks.

## Project structure

```
exhibit_builder/
  parser.py        Exhibit List parsing
  indexer.py       reading documents, OCR, metadata
  matcher.py       file-to-exhibit matching
  qc.py            quality-control checks
  assembler.py     PDF package assembly and splitting
  report.py        QC report (PDF)
  web/             FastAPI app, auth, audit log, single-page UI
tests/
```

## Status

Working demo covering intake, matching, QC, RFE responses and package assembly. Planned next: document storage automation and a messenger assistant for clients.
