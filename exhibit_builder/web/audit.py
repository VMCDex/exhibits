"""Append-only, tamper-evident action log.

Every row stores the hash of the previous row, so changing, deleting or inserting a row
anywhere breaks the chain and verify() reports the first broken row. SQLite triggers also
refuse UPDATE and DELETE. For real immutability in production the chain head should also be
exported to write-once storage (for example S3 Object Lock); that belongs to deployment.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Optional

from .db import connect

GENESIS = "0" * 64


def _digest(prev: str, ts: int, user_id, email: str, action: str, case_id: str,
            target: str, detail: str, ip: str) -> str:
    body = json.dumps([prev, ts, user_id, email, action, case_id, target, detail, ip],
                      ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def log(action: str, user=None, case_id: str = "", target: str = "", detail: Optional[dict] = None,
        ip: str = "", email: str = "") -> None:
    uid = user.id if user else None
    who = user.email if user else email
    detail_s = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)
    ts = int(time.time())
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = row["hash"] if row else GENESIS
            h = _digest(prev, ts, uid, who, action, case_id, target, detail_s, ip)
            con.execute(
                "INSERT INTO audit(ts,user_id,user_email,action,case_id,target,detail,ip,prev,hash)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ts, uid, who, action, case_id, target, detail_s, ip, prev, h))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise


def verify() -> dict:
    """Recomputes the whole chain. Returns {"ok": bool, "rows": n, "broken_at": id|None}."""
    prev, n = GENESIS, 0
    with connect() as con:
        for r in con.execute("SELECT * FROM audit ORDER BY id"):
            n += 1
            expect = _digest(prev, r["ts"], r["user_id"], r["user_email"], r["action"], r["case_id"],
                             r["target"], r["detail"], r["ip"])
            if r["prev"] != prev or r["hash"] != expect:
                return {"ok": False, "rows": n, "broken_at": r["id"], "head": prev}
            prev = r["hash"]
    return {"ok": True, "rows": n, "broken_at": None, "head": prev}


def query(case_id: str = "", limit: int = 200, before: int = 0) -> list:
    sql, args = "SELECT * FROM audit WHERE 1=1", []
    if case_id:
        sql += " AND case_id=?"
        args.append(case_id)
    if before:
        sql += " AND id<?"
        args.append(before)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(limit, 2000)))
    with connect() as con:
        return [dict(r) for r in con.execute(sql, args)]
