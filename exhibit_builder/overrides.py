"""Manual decisions of a person on top of the automatic matching.

overrides = {file_rel: {"action": "assign" | "exclude" | "confirm", "exhibit_id": "...", "role": "..."}}
A person's decision always wins over the rules and the AI.
"""
from __future__ import annotations

from typing import Dict, List

from .matcher import Assignment, Excluded, MatchResult, Unmatched
from .models import DocInfo, ExhibitList

ROLES = ("original", "translation", "certificate")


def apply_overrides(exlist: ExhibitList, docs: List[DocInfo], res: MatchResult,
                    overrides: Dict[str, dict]) -> None:
    by_rel = {d.rel: d for d in docs}
    valid = {e.id for e in exlist.leaves()}
    for rel, o in (overrides or {}).items():
        doc = by_rel.get(rel)
        if doc is None:
            continue
        action = o.get("action")
        if action == "confirm":
            for a in res.assignments:
                if a.doc.rel == rel and a.confidence != "high":
                    a.confidence = "high"
                    a.reason += " (confirmed by a person)"
            continue
        if action not in ("assign", "exclude"):
            continue
        res.assignments = [a for a in res.assignments if a.doc.rel != rel]
        res.unmatched = [u for u in res.unmatched if u.doc.rel != rel]
        res.excluded = [x for x in res.excluded if x.doc.rel != rel]
        if action == "exclude":
            res.excluded.append(Excluded(doc, "MANUAL_EXCLUDED", "excluded by a person"))
        elif o.get("exhibit_id") in valid and not doc.error:
            role = o.get("role") if o.get("role") in ROLES else "original"
            res.assignments.append(Assignment(
                o["exhibit_id"], doc, role, 1.0, "high", "placed by a person"))
        else:
            res.unmatched.append(Unmatched(doc, "manual placement refers to an unknown exhibit"))
