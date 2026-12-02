from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .assembler import FirmSettings, _lab, build_package
from .exhibit_list_docx import write_exhibit_list_docx
from .indexer import index_folder
from .pipeline import analyze
from .parser import parse_file
from .qc import draft_only, has_critical, run_qc
from .report import write_report


def run(docs_dir, list_file, out_dir, participants=(), ai=False, ai_client=None, rfe=False, max_mb=0):
    """Full pipeline. Returns (exlist, result, findings, build_info)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    exlist = parse_file(list_file)
    docs = index_folder(docs_dir)
    res, findings = analyze(exlist, docs, participants, ai, ai_client)
    draft = draft_only(findings, res)
    name = "Exhibit_Package_DRAFT.pdf" if draft else "Exhibit_Package.pdf"
    who = (" ".join(w.capitalize() for w in ("%s %s" % (exlist.given_name, exlist.surname)).split()))
    kind = "RFE Response" if rfe else "%s Petition" % exlist.case_type
    footer = ("%s - %s" % (kind, who)).strip(" -") if who else ""
    settings = FirmSettings(case_line=exlist.header, divider_footer=footer,
                            label_prefix="RFE-" if rfe else "", max_bytes=int(max_mb * 1048576))
    info = build_package(exlist, res, str(out / name), draft, settings)
    write_report(out, exlist, res, findings, info, max_bytes=settings.max_bytes)
    write_exhibit_list_docx(out / "Exhibit_List.docx", exlist, info, {e.id: _lab(e, settings) for e in exlist.entries})
    return exlist, res, findings, info


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="exhibit_builder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="assemble the exhibit package")
    b.add_argument("--docs", required=True, help="folder with the client's documents")
    b.add_argument("--list", required=True, help="Exhibit List (.txt, .docx or .pdf)")
    b.add_argument("--out", required=True, help="folder for the result")
    b.add_argument("--participant", action="append", default=[],
                   help='additional case participant, "Surname, Given" (repeatable)')
    b.add_argument("--ai", action="store_true",
                   help="let Claude place files the rules could not place. Sends text excerpts "
                        "of those files to the AI provider: use only with the lawyer's written approval")
    b.add_argument("--rfe", action="store_true", help="a response to a Request for Evidence: numbering Exhibit RFE-1, RFE-2…")
    b.add_argument("--max-mb", type=float, default=0, help="cut the package into parts of at most this size (MB), never inside an exhibit")
    args = ap.parse_args(argv)
    exlist, res, findings, info = run(args.docs, args.list, args.out, args.participant, ai=args.ai,
                                      rfe=args.rfe, max_mb=args.max_mb)
    print("Exhibits: %d, pages: %d -> %s" % (len(exlist.entries), info.total_pages, info.path))
    for f in findings:
        print("[%s] %s: %s" % (f.severity.upper(), f.code, f.message))
    if info.draft:
        print("\nDRAFT built: fix the CRITICAL problems to get the final package.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
