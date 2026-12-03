"""Quality-control checks. Any 'critical' finding blocks the final package (DRAFT only)."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import List

from .matcher import MatchResult
from .models import DocInfo, ExhibitList

CRITICAL, WARNING, INFO = "critical", "warning", "info"


@dataclass
class Finding:
    code: str
    severity: str
    message: str
    exhibit_id: str = ""
    file: str = ""


def run_qc(exlist: ExhibitList, docs: List[DocInfo], res: MatchResult) -> List[Finding]:
    out: List[Finding] = []

    for w in exlist.warnings:
        out.append(Finding("LIST_NUMBERING", WARNING, w))

    for eid, n in Counter(e.id for e in exlist.entries).items():
        if n > 1:
            out.append(Finding("DUPLICATE_EXHIBIT_ID", CRITICAL,
                               "Exhibit number %s appears %d times in the Exhibit List" % (eid, n), eid))

    for e in exlist.leaves():
        assigned = res.for_exhibit(e.id)
        roles = res.roles(e.id)
        if not assigned:
            if e.previously_submitted:
                out.append(Finding("PREVIOUSLY_SUBMITTED", INFO,
                                   "%s: previously submitted as Exhibit %s; document not needed"
                                   % (e.label, e.previously_submitted), e.id))
            else:
                out.append(Finding("MISSING_DOCUMENT", CRITICAL,
                                   "%s (%s): no document found in the client folder" % (e.label, e.title), e.id))
            continue
        for a in assigned:
            if a.confidence != "high":
                out.append(Finding("LOW_CONFIDENCE", WARNING,
                                   "%s: %s matched with %s confidence (%s). Confirm manually."
                                   % (e.label, a.doc.name, a.confidence, a.reason), e.id, a.doc.rel))
        foreign = any(a.doc.lang == "ru" for a in assigned if a.role == "original")
        if (e.needs_translation or foreign) and "translation" not in roles:
            out.append(Finding("TRANSLATION_MISSING", CRITICAL,
                               "%s: %s has no English translation"
                               % (e.label, "foreign-language document" if foreign else "document"), e.id))
        # a translation is only valid with the translator's certificate
        if (e.needs_certificate or e.needs_translation or foreign or "translation" in roles) \
                and "certificate" not in roles:
            out.append(Finding("CERTIFICATE_MISSING", CRITICAL,
                               "%s: no translator's certificate" % e.label, e.id))

    for ex in res.excluded:
        sev = WARNING
        msg = {
            "DUPLICATE_FILE": "%s is a duplicate (%s); excluded from the package",
            "FOREIGN_NAME": "%s was excluded: %s",
            "UNSUPPORTED_FORMAT": "%s cannot be processed: %s",
            "MANUAL_EXCLUDED": "%s was left out of the package: %s",
            "PRIOR_PACKAGE": "%s was not placed: %s",
        }[ex.code] % (ex.doc.rel, ex.reason)
        if ex.code == "MANUAL_EXCLUDED":
            sev = INFO
        out.append(Finding(ex.code, sev, msg, "", ex.doc.rel))
    for u in res.unmatched:
        out.append(Finding("LOW_CONFIDENCE" if u.low_confidence else "UNMATCHED_FILE", WARNING,
                           "%s: %s" % (u.doc.rel, u.reason), "", u.doc.rel))
    for d in docs:
        if not d.error and not d.has_text:
            out.append(Finding("NEEDS_OCR", WARNING,
                               "%s has no text layer (scan/photo) and could not be recognized; place it by hand" % d.rel,
                               "", d.rel))
    for d in docs:
        if d.ocr:
            out.append(Finding("OCR_USED", INFO,
                               "%s: text recognized automatically from a scan/photo; "
                               "names and dates may contain errors" % d.rel, "", d.rel))
        if d.converted_from:
            out.append(Finding("CONVERTED", INFO,
                               "%s: converted from %s; check that the layout looks right" %
                               (d.rel, d.converted_from), "", d.rel))
    order = {CRITICAL: 0, WARNING: 1, INFO: 2}
    def natural(x: str):
        return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", x)]

    return sorted(out, key=lambda f: (order[f.severity], f.code, natural(f.exhibit_id)))


def has_critical(findings: List[Finding]) -> bool:
    return any(f.severity == CRITICAL for f in findings)


def unconfirmed(res: MatchResult) -> int:
    """Files placed with medium or low confidence that no person has confirmed yet."""
    return len([a for a in res.assignments if a.confidence != "high"])


def draft_only(findings: List[Finding], res: MatchResult) -> bool:
    """The final package needs no critical problem and every uncertain placement confirmed by a person."""
    return has_critical(findings) or unconfirmed(res) > 0
