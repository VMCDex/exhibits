"""Analysis shared by the command line and the web app."""
from __future__ import annotations

import dataclasses
from typing import List, Optional, Tuple

from .matcher import MatchResult, match
from .models import DocInfo, ExhibitList
from .overrides import apply_overrides
from .qc import Finding, run_qc


def copy_result(res: MatchResult) -> MatchResult:
    """Own copy of a matching result, so that a person's decisions can be laid over a cached one."""
    return MatchResult([dataclasses.replace(a) for a in res.assignments],
                       [dataclasses.replace(x) for x in res.excluded],
                       [dataclasses.replace(u) for u in res.unmatched])


def analyze(exlist: ExhibitList, docs: List[DocInfo], participants=(), ai: bool = False,
            ai_client=None, overrides: Optional[dict] = None,
            matched: Optional[MatchResult] = None, order: Optional[dict] = None) -> Tuple[MatchResult, List[Finding]]:
    """`matched` is an earlier result of the automatic matching for the same list and files:
    matching is the slow part and does not depend on a person's decisions."""
    extra = [p.split(",")[0].strip() for p in participants]
    res = copy_result(matched) if matched is not None else match(exlist, docs, extra)
    note = ""
    if ai:
        from .ai_matcher import AIUnavailable, apply_ai
        try:
            n = apply_ai(exlist, res, ai_client)
            note = "AI placed %d file(s); each needs a person's confirmation" % n
        except AIUnavailable as exc:
            note = str(exc)
    if overrides:
        apply_overrides(exlist, docs, res, overrides)
    res.order = dict(order or {})
    findings = run_qc(exlist, docs, res)
    if note:
        findings.append(Finding("AI_STEP", "info", note))
    return res, findings
