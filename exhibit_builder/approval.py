"""A lawyer's approval of the arrangement of a package (which files, in which exhibit, in which order).

The approval belongs to one exact arrangement: change a placement, an order or the Exhibit List
afterwards and the approval no longer counts (the lawyer must look again)."""
from __future__ import annotations

import hashlib
from typing import Optional


def fingerprint(exlist, res) -> str:
    h = hashlib.sha256()
    for e in exlist.entries:
        h.update(("E|%s\n" % e.id).encode())
        for a in res.for_exhibit(e.id):
            h.update(("F|%s|%s|%s|%s\n" % (e.id, a.role, a.doc.rel, a.doc.file_hash)).encode())
    return h.hexdigest()


def state(record: Optional[dict], fp: str) -> dict:
    """What the page shows: approved now / approved earlier but changed since / never approved."""
    if not record:
        return {"approved": False, "stale": False}
    ok = record.get("fingerprint") == fp
    return {"approved": ok, "stale": not ok, "by": record.get("by_name") or record.get("by"),
            "at": record.get("at")}
