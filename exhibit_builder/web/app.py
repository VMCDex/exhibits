"""Web app (FastAPI): sign-in, roles, cases, uploads, review of the matching, build, download, audit log.

Not yet in it: Google/Microsoft sign-in, cloud storage, package approval workflow (stage 2).
It listens on this computer only (127.0.0.1); do not expose it to a network before SSO and HTTPS.
"""
from __future__ import annotations

import csv
import getpass
import io
import json
import logging
import os
import dataclasses
import re
import shutil
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

from ..assembler import FirmSettings, _lab, build_package
from ..exhibit_list_docx import write_exhibit_list_docx
from ..indexer import INDEX_VERSION, index_folder
from ..mupdf_lock import LOCK as MUPDF_LOCK
from ..matcher import match
from ..models import DocInfo, ExhibitList
from ..parser import parse_file
from ..pipeline import analyze
from ..qc import draft_only, has_critical, unconfirmed
from .. import approval
from ..report import write_report
from . import audit, auth, google
from .config import data_dir

STATIC = Path(__file__).parent / "static"
MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_ZIP_BYTES = 5 * 1024 ** 3            # a Google Drive download comes in parts of about 2 GB
MAX_UNZIPPED_BYTES = 20 * 1024 ** 3      # what one archive may unpack to (protection from 'zip bombs')
MAX_ZIP_MEMBERS = 20000
LIST_EXT = {".txt", ".docx", ".pdf"}
DOC_EXT = {".pdf", ".docx", ".pptx", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".webp"}   # anything else is refused at upload
SAFE_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".png": "image/png", ".webp": "image/webp", ".tif": "image/tiff", ".tiff": "image/tiff",
              ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
MAX_REQUEST_BYTES = 2 * 1024 ** 3        # one upload request: 2 GB in total
MAX_REQUEST_FILES = 1000
HTTPS = os.environ.get("EB_HTTPS") == "1"   # set to 1 behind HTTPS: cookie becomes Secure, HSTS is sent
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
CASE_ID = re.compile(r"^[0-9a-f]{12}$")
COOKIE = "eb_session"
MAX_FAILS, FAIL_WINDOW = 5, 600

app = FastAPI(title="Exhibit Builder")
_index_cache: Dict[str, tuple] = {}
_fails: Dict[str, List[float]] = {}


# ---------- security plumbing ----------

def _allowed_hosts() -> set:
    """Names under which this application may be reached: this computer, plus names set by the administrator
    (EB_ALLOWED_HOSTS, comma separated) and the host of EB_BASE_URL once there is one."""
    names = {"127.0.0.1", "localhost", "::1"}
    names |= {h.strip().lower() for h in os.environ.get("EB_ALLOWED_HOSTS", "").split(",") if h.strip()}
    base = os.environ.get("EB_BASE_URL")
    if base and urlparse(base).hostname:
        names.add(urlparse(base).hostname.lower())
    return names


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """A page on another site must not be able to act with the user's session (CSRF), and a web page that
    has been made to point at this computer under its own name (DNS rebinding) is refused."""
    host = (urlparse("//" + request.headers.get("host", "")).hostname or "").lower()
    if host not in _allowed_hosts():
        return JSONResponse({"detail": "unexpected host name"}, status_code=400)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("Cache-Control", "no-store")      # client documents must not linger in caches
    if HTTPS:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def ip_of(request: Request) -> str:
    return request.client.host if request.client else ""


def current_user(request: Request) -> Optional[auth.User]:
    return auth.user_from_token(request.cookies.get(COOKIE))


def need_user(request: Request) -> auth.User:
    u = current_user(request)
    if not u:
        raise HTTPException(401, "sign in required")
    return u


def need_perm(request: Request, perm: str) -> auth.User:
    u = need_user(request)
    if not u.can(perm):
        audit.log("access.denied", u, detail={"perm": perm, "path": request.url.path}, ip=ip_of(request))
        raise HTTPException(403, "your role cannot do this")
    return u


# ---------- helpers ----------

def case_path(cid: str) -> Path:
    if not CASE_ID.match(cid):
        raise HTTPException(404, "unknown case")
    p = data_dir() / "cases" / cid
    if not p.is_dir():
        raise HTTPException(404, "unknown case")
    return p


def authorize(request: Request, cid: str, perm: str):
    """Signed-in + may see this case + role allows `perm`. Returns (user, case folder, case meta)."""
    u = need_user(request)
    case = case_path(cid)
    meta = read_json(case / "case.json", {})
    if not auth.can_access(u, cid, bool(meta.get("restricted"))):
        audit.log("access.denied", u, cid, detail={"perm": perm, "why": "no access to case"}, ip=ip_of(request))
        raise HTTPException(404, "unknown case")          # a hidden case must not even be confirmed to exist
    if not u.can(perm):
        audit.log("access.denied", u, cid, detail={"perm": perm}, ip=ip_of(request))
        raise HTTPException(403, "your role cannot do this")
    return u, case, meta


def clean_rel(name: str) -> Path:
    parts = [p for p in re.split(r"[\\/]+", name or "") if p not in ("", ".", "..")]
    if not parts:
        raise HTTPException(400, "bad file name")
    return Path(*[re.sub(r"[\x00-\x1f]", "", p) for p in parts])


def list_file(case: Path) -> Optional[Path]:
    for ext in LIST_EXT:
        f = case / ("exhibit_list" + ext)
        if f.exists():
            return f
    return None


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(p: Path, data) -> None:
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def signature(folder: Path) -> tuple:
    # hidden folders (.converted: our own cache, written while reading) are not part of the case
    return tuple(sorted((str(f.relative_to(folder)), f.stat().st_size, int(f.stat().st_mtime))
                        for f in folder.rglob("*")
                        if f.is_file() and not any(x.startswith(".") for x in f.relative_to(folder).parts)))


class Indexing(Exception):
    """The documents of this case are still being read; the page shows progress and asks again."""

    def __init__(self, job: dict):
        self.job = job


_jobs: Dict[str, dict] = {}
_jobs_lock = threading.Lock()
WAIT_SECONDS = 3


INDEX_FILE = "index.json"     # what was read from the folder (plain data: it is never executed when loaded)


def _doc_to_json(d: DocInfo) -> dict:
    x = dataclasses.asdict(d)
    x["path"] = str(d.path)
    for k in ("tokens", "xtokens"):
        x[k] = sorted(getattr(d, k))
    x["dates"] = sorted([list(t) for t in d.dates])
    return x


def _doc_from_json(x: dict) -> DocInfo:
    x = dict(x)
    x["path"] = Path(x["path"])
    for k in ("tokens", "xtokens"):
        x[k] = set(x[k])
    x["dates"] = {tuple(t) for t in x["dates"]}
    return DocInfo(**x)


def _norm_sig(sig) -> str:
    return json.dumps(sig, default=str, sort_keys=True)


def _save_index(case: Path, sig: tuple, docs: List[DocInfo]) -> None:
    try:
        tmp = case / (INDEX_FILE + ".tmp")
        tmp.write_text(json.dumps({"version": INDEX_VERSION, "sig": _norm_sig(sig),
                                   "docs": [_doc_to_json(d) for d in docs]}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(case / INDEX_FILE)
        (case / "index.pkl").unlink(missing_ok=True)      # the old cache format is never read again
    except Exception:
        pass                                    # a cache that cannot be saved only costs time later


def _load_index(case: Path, sig: tuple):
    try:
        f = case / INDEX_FILE
        if not f.exists():
            return None
        data = json.loads(f.read_text(encoding="utf-8"))
        if data.get("version") != INDEX_VERSION or data.get("sig") != _norm_sig(sig):
            return None
        docs = [_doc_from_json(x) for x in data["docs"]]
        if all(d.error or Path(d.path).exists() for d in docs):
            return docs
    except Exception:
        pass
    return None


def _read_folder(cid: str, folder: Path, sig: tuple, job: dict) -> None:
    try:
        docs = index_folder(folder, progress=lambda d, t: job.update(done=d, total=t))
        _index_cache[cid] = (sig, docs)
        _save_index(folder.parent, sig, docs)
    except Exception as exc:                       # a broken folder must not kill the server
        job["error"] = str(exc)
    finally:
        job["finished"] = True


def docs_of(cid: str, case: Path) -> List[DocInfo]:
    """Reads the case folder in the background (scans take minutes). Small folders finish at once."""
    folder = case / "docs"
    folder.mkdir(exist_ok=True)
    sig = signature(folder)
    cached = _index_cache.get(cid)
    if cached and cached[0] == sig:
        return cached[1]
    saved = _load_index(case, sig)          # after a restart: nothing changed, nothing to read again
    if saved is not None:
        _index_cache[cid] = (sig, saved)
        return saved
    with _jobs_lock:
        job = _jobs.get(cid)
        running = job is not None and not job["finished"]
        # never start a second reader while one is running: two readers halve the speed of each
        if not running and (not job or job["sig"] != sig or job.get("error")):
            job = {"sig": sig, "done": 0, "total": 0, "finished": False, "error": None}
            job["thread"] = threading.Thread(target=_read_folder, args=(cid, folder, sig, job), daemon=True)
            _jobs[cid] = job
            job["thread"].start()
    job["thread"].join(timeout=WAIT_SECONDS)                  # quick folders: answer immediately
    cached = _index_cache.get(cid)
    if cached and cached[0] == sig:
        return cached[1]
    if job.get("error"):
        raise HTTPException(500, "could not read the documents: " + job["error"])
    raise Indexing(job)


_match_cache: Dict[str, tuple] = {}      # cid -> (docs object, list file stamp, automatic matching)
_parsed_lists: Dict[str, tuple] = {}     # cid -> (list file stamp, parsed list)


def run_case(cid: str, case: Path):
    lf = list_file(case)
    if lf is None:
        return None, None, None, None
    st = lf.stat()
    stamp = (str(lf), st.st_mtime_ns, st.st_size)
    cached_list = _parsed_lists.get(cid)
    if cached_list and cached_list[0] == stamp:
        exlist = cached_list[1]
    else:
        with MUPDF_LOCK:                       # a list given as PDF is read with the PDF library
            exlist = parse_file(lf)
        _parsed_lists[cid] = (stamp, exlist)
    docs = docs_of(cid, case)
    overrides = read_json(case / "overrides.json", {})
    # the automatic matching takes seconds and ignores a person's decisions: keep it, lay decisions over it
    cm = _match_cache.get(cid)
    matched = cm[2] if cm and cm[0] is docs and cm[1] == stamp else None
    if matched is None:
        matched = match(exlist, docs)
        _match_cache[cid] = (docs, stamp, matched)
    res, findings = analyze(exlist, docs, overrides=overrides, matched=matched,
                            order=read_json(case / "order.json", {}))
    return exlist, docs, res, findings


def view(exlist: ExhibitList, docs: List[DocInfo], res, findings, case_meta: dict) -> dict:
    exhibits = []
    to_confirm = 0
    for e in exlist.entries:
        files = []
        for a in res.for_exhibit(e.id):
            files.append({"file": a.doc.rel, "role": a.role, "confidence": a.confidence,
                          "reason": a.reason, "pages": a.doc.pages})
            if a.confidence != "high":
                to_confirm += 1
        status = "heading"
        issues = [f.message.split(": ", 1)[-1] for f in findings
                  if f.exhibit_id == e.id and f.severity == "critical" and f.code != "MISSING_DOCUMENT"]
        if e.refers_to:
            status = "reference"
        elif not e.is_heading:
            if files:
                status = "confirm" if any(f["confidence"] != "high" for f in files) else "ok"
                if issues:
                    status = "problem"
            else:
                status = "previous" if e.previously_submitted else "missing"
        exhibits.append({"issues": issues, "id": e.id, "title": e.title, "level": e.level,
                         "heading": e.is_heading, "label": e.label,
                         "needs_translation": e.needs_translation,
                         "previously_submitted": e.previously_submitted,
                         "files": files, "status": status})
    return {
        "case": case_meta,
        "header": exlist.header,
        "exhibits": exhibits,
        "leaves": [{"id": e.id, "title": e.title} for e in exlist.leaves()],
        "unplaced": [{"file": u.doc.rel, "reason": u.reason, "pages": u.doc.pages,
                      "suggestion": u.low_confidence} for u in res.unmatched],
        "excluded": [{"file": x.doc.rel, "code": x.code, "reason": x.reason} for x in res.excluded],
        "findings": [f.__dict__ for f in findings],
        "list_warnings": exlist.warnings,
        "summary": {
            "exhibits": len(exlist.leaves()),
            "files": len(docs),
            "placed": len({a.doc.rel for a in res.assignments}),
            "to_confirm": to_confirm,
            "unplaced": len(res.unmatched),
            "missing": len([x for x in exhibits if x["status"] == "missing"]),
            "critical": len([f for f in findings if f.severity == "critical"]),
            "final_possible": not draft_only(findings, res),
            "unconfirmed": unconfirmed(res),
        },
    }


# ---------- sign-in ----------

class Login(BaseModel):
    email: str
    password: str


def _throttled(email: str) -> bool:
    now = time.time()
    recent = [t for t in _fails.get(email, []) if now - t < FAIL_WINDOW]
    _fails[email] = recent
    return len(recent) >= MAX_FAILS


@app.get("/api/me")
def me(request: Request):
    u = current_user(request)
    return {"user": u.public() if u else None, "setup_needed": not auth.has_users(),
            "roles": auth.ROLE_TITLES, "google": google.config(data_dir()) is not None}


OIDC_COOKIE = "eb_oidc"


def _login_page(error: str = "") -> Response:
    from fastapi.responses import RedirectResponse
    r = RedirectResponse("/" + ("?login_error=" + error if error else ""), status_code=303)
    r.delete_cookie(OIDC_COOKIE, path="/api/auth/google")
    return r


@app.get("/api/auth/google/start")
def google_start(request: Request):
    from fastapi.responses import RedirectResponse
    cfg = google.config(data_dir())
    if not cfg:
        raise HTTPException(404, "sign-in with Google is not set up")
    url, state = google.start(cfg)
    r = RedirectResponse(url, status_code=303)
    # Lax, not Strict: Google sends the browser back with a top-level navigation from another site
    r.set_cookie(OIDC_COOKIE, state, httponly=True, secure=HTTPS, samesite="lax",
                 max_age=google.STATE_SECONDS, path="/api/auth/google")
    return r


@app.get("/api/auth/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    from fastapi.responses import RedirectResponse
    cfg = google.config(data_dir())
    if not cfg:
        raise HTTPException(404, "sign-in with Google is not set up")
    ip = ip_of(request)
    try:
        # the answer must come back in the browser that started the sign-in (not a link planted by someone else)
        if error or not code or not state or request.cookies.get(OIDC_COOKIE) != state:
            raise google.GoogleError("the sign-in was cancelled or did not start here")
        pending = google.take_pending(state)
        claims = google.check_id_token(google.exchange(cfg, code, pending["verifier"]), cfg, pending["nonce"])
    except google.GoogleError as exc:
        audit.log("login.failed", email="(google)", ip=ip, detail={"why": str(exc)})
        return _login_page("google")
    u = auth.active_user_by_email(claims["email"])
    if not u:           # nobody is registered by signing in: an administrator adds people first
        audit.log("login.failed", email=claims["email"], ip=ip, detail={"why": "google: not an added user"})
        return _login_page("not_registered")
    token = auth.create_session(u)
    r = RedirectResponse("/", status_code=303)
    r.set_cookie(COOKIE, token, httponly=True, secure=HTTPS, samesite="strict",
                 max_age=auth.SESSION_SECONDS, path="/")
    r.delete_cookie(OIDC_COOKIE, path="/api/auth/google")
    audit.log("login", u, ip=ip, detail={"via": "google"})
    return r


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    email = body.email.strip().lower()
    if _throttled(email):
        audit.log("login.blocked", email=email, ip=ip_of(request))
        raise HTTPException(429, "too many failed attempts; try again in 10 minutes")
    u = auth.authenticate(email, body.password)
    if not u:
        _fails.setdefault(email, []).append(time.time())
        audit.log("login.failed", email=email, ip=ip_of(request))
        raise HTTPException(401, "wrong e-mail or password")
    _fails.pop(email, None)
    token = auth.create_session(u)
    response.set_cookie(COOKIE, token, httponly=True, secure=HTTPS, samesite="strict",
                        max_age=auth.SESSION_SECONDS, path="/")
    audit.log("login", u, ip=ip_of(request))
    return {"user": u.public()}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    u = current_user(request)
    auth.end_session(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path="/")
    if u:
        audit.log("logout", u, ip=ip_of(request))
    return {"ok": True}


class PasswordChange(BaseModel):
    current: str
    new: str


@app.post("/api/me/password")
def change_password(body: PasswordChange, request: Request):
    u = need_user(request)
    if not auth.authenticate(u.email, body.current):
        raise HTTPException(400, "current password is wrong")
    try:
        auth.update_user(u.id, password=body.new)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log("password.change", u, ip=ip_of(request))
    return {"ok": True}


# ---------- users ----------

class NewUser(BaseModel):
    email: str
    name: str
    password: str
    roles: List[str]


class UserPatch(BaseModel):
    name: Optional[str] = None
    roles: Optional[List[str]] = None
    active: Optional[bool] = None
    password: Optional[str] = None


@app.get("/api/users")
def users(request: Request):
    need_perm(request, "user.manage")
    return [u.public() for u in auth.list_users()]


@app.post("/api/users")
def new_user(body: NewUser, request: Request):
    admin = need_perm(request, "user.manage")
    try:
        u = auth.create_user(body.email, body.name, body.password, body.roles)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log("user.create", admin, target=u.email, detail={"roles": u.roles}, ip=ip_of(request))
    return u.public()


@app.patch("/api/users/{uid}")
def patch_user(uid: int, body: UserPatch, request: Request):
    admin = need_perm(request, "user.manage")
    before = auth.get_user(uid)
    if not before:
        raise HTTPException(404, "no such user")
    try:
        u = auth.update_user(uid, body.name, body.roles, body.active, body.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    changed = {}
    if body.roles is not None and u.roles != before.roles:
        changed["roles"] = {"from": before.roles, "to": u.roles}
    if body.active is not None and u.active != before.active:
        changed["active"] = u.active
    if body.password is not None:
        changed["password"] = "reset"
    if body.name is not None and u.name != before.name:
        changed["name"] = u.name
    audit.log("user.update", admin, target=u.email, detail=changed, ip=ip_of(request))
    return u.public()


@app.get("/api/directory")
def directory(request: Request):
    need_perm(request, "case.assign")
    return [{"id": u.id, "name": u.name, "roles": u.roles} for u in auth.list_users() if u.active]


# ---------- cases ----------

class NewCase(BaseModel):
    name: str
    rfe: bool = False             # a response to a Request for Evidence: its own numbering (Exhibit RFE-1)


@app.get("/api/cases")
def cases(request: Request):
    u = need_user(request)
    out = []
    for p in sorted((data_dir() / "cases").iterdir(), key=lambda x: -x.stat().st_mtime):
        meta = read_json(p / "case.json", None)
        if meta and auth.can_access(u, meta["id"], bool(meta.get("restricted"))):
            out.append(meta)
    return out


@app.post("/api/cases")
def create_case(body: NewCase, request: Request):
    u = need_perm(request, "case.create")
    name = body.name.strip()[:120]
    if not name:
        raise HTTPException(400, "case name is required")
    cid = uuid.uuid4().hex[:12]
    p = data_dir() / "cases" / cid
    (p / "docs").mkdir(parents=True)
    meta = {"id": cid, "name": name, "created": int(time.time()), "restricted": False, "rfe": bool(body.rfe)}
    write_json(p / "case.json", meta)
    auth.set_assigned(cid, [u.id])
    audit.log("case.create", u, cid, target=name, ip=ip_of(request))
    return meta


@app.delete("/api/cases/{cid}")
def delete_case(cid: str, request: Request):
    u, case, meta = authorize(request, cid, "case.delete")
    shutil.rmtree(case)
    _index_cache.pop(cid, None)
    _match_cache.pop(cid, None)
    _parsed_lists.pop(cid, None)
    audit.log("case.delete", u, cid, target=meta.get("name", ""), ip=ip_of(request))
    return {"ok": True}


class AccessBody(BaseModel):
    restricted: Optional[bool] = None
    assigned: Optional[List[int]] = None


@app.get("/api/cases/{cid}/access")
def get_access(cid: str, request: Request):
    u = need_user(request)
    case = case_path(cid)
    meta = read_json(case / "case.json", {})
    if not auth.can_access(u, cid, bool(meta.get("restricted"))):
        raise HTTPException(404, "unknown case")
    if not (u.can("case.assign") or u.can("case.restrict")):
        raise HTTPException(403, "your role cannot do this")
    return {"restricted": bool(meta.get("restricted")), "assigned": auth.assigned_ids(cid),
            "can_assign": u.can("case.assign"), "can_restrict": u.can("case.restrict")}


@app.post("/api/cases/{cid}/access")
def set_access(cid: str, body: AccessBody, request: Request):
    u = need_user(request)
    case = case_path(cid)
    meta = read_json(case / "case.json", {})
    if not auth.can_access(u, cid, bool(meta.get("restricted"))):
        raise HTTPException(404, "unknown case")
    if body.restricted is not None:
        if not u.can("case.restrict"):
            audit.log("access.denied", u, cid, detail={"perm": "case.restrict"}, ip=ip_of(request))
            raise HTTPException(403, "only an administrator or a lawyer can restrict a case")
        if bool(meta.get("restricted")) != body.restricted:
            meta["restricted"] = body.restricted
            write_json(case / "case.json", meta)
            audit.log("case.restrict", u, cid, detail={"restricted": body.restricted}, ip=ip_of(request))
    if body.assigned is not None:
        if not u.can("case.assign"):
            audit.log("access.denied", u, cid, detail={"perm": "case.assign"}, ip=ip_of(request))
            raise HTTPException(403, "only an administrator or a case director can assign people")
        old = auth.assigned_ids(cid)
        valid = {x.id for x in auth.list_users() if x.active}
        auth.set_assigned(cid, [i for i in body.assigned if i in valid])
        audit.log("case.assign", u, cid, detail={"from": sorted(old), "to": sorted(auth.assigned_ids(cid))},
                  ip=ip_of(request))
    return {"ok": True}


async def _save(upload: UploadFile, dest: Path, limit: int = MAX_FILE_BYTES) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with open(dest, "wb") as out:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                out.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(413, "file is larger than %d MB" % (limit // 2**20))
            out.write(chunk)
    return size


def _zip_name(info: zipfile.ZipInfo) -> str:
    """Archives made on Windows or older Macs store Cyrillic names without the UTF-8 mark."""
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("utf-8")
        except UnicodeError:
            pass
    return name


def unpack_zip(zpath: Path, root: Path):
    """Unpacks the documents of an archive into the case folder, keeping its folders.
    Only document types are taken; paths cannot leave the case folder; sizes are checked while
    unpacking (the sizes written in an archive can lie). Returns (saved, skipped)."""
    saved, skipped, total = [], [], 0
    try:
        z = zipfile.ZipFile(zpath)
    except zipfile.BadZipFile:
        raise HTTPException(400, "the archive is damaged or is not a ZIP file")
    with z:
        infos = z.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            raise HTTPException(413, "the archive holds more than %d files" % MAX_ZIP_MEMBERS)
        for info in infos:
            if info.is_dir():
                continue
            name = _zip_name(info)
            parts = [x for x in re.split(r"[\\/]+", name) if x]
            if not parts or any(x.startswith(".") or x == "__MACOSX" for x in parts):
                continue                                   # system files of macOS and hidden files
            try:
                rel = clean_rel(name)
            except HTTPException:
                skipped.append(name)
                continue
            if rel.suffix.lower() not in DOC_EXT:
                skipped.append(str(rel))
                continue
            dest = (root / rel).resolve()
            if root not in dest.parents:
                skipped.append(str(rel))
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            size, ok = 0, True
            try:
                with z.open(info) as src, open(tmp, "wb") as out:
                    while chunk := src.read(1024 * 1024):
                        size += len(chunk)
                        total += len(chunk)
                        if total > MAX_UNZIPPED_BYTES:
                            raise HTTPException(413, "the archive unpacks to more than %d GB"
                                                % (MAX_UNZIPPED_BYTES // 2**30))
                        if size > MAX_FILE_BYTES:
                            ok = False
                            break
                        out.write(chunk)
            except HTTPException:
                tmp.unlink(missing_ok=True)
                raise
            except (RuntimeError, zipfile.BadZipFile, OSError):   # password-protected or damaged member
                ok = False
            if ok:
                tmp.replace(dest)
                saved.append(str(rel))
            else:
                tmp.unlink(missing_ok=True)
                skipped.append(str(rel))
    return saved, skipped


@app.post("/api/cases/{cid}/list")
async def upload_list(cid: str, request: Request, file: UploadFile = File(...)):
    u, case, _ = authorize(request, cid, "case.work")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in LIST_EXT:
        raise HTTPException(400, "Exhibit List must be .txt, .docx or .pdf")
    for old in LIST_EXT:
        (case / ("exhibit_list" + old)).unlink(missing_ok=True)
    await _save(file, case / ("exhibit_list" + ext))
    audit.log("list.upload", u, cid, target=Path(file.filename or "").name, ip=ip_of(request))
    return {"ok": True}


@app.post("/api/cases/{cid}/docs")
async def upload_docs(cid: str, request: Request, files: List[UploadFile] = File(...)):
    u, case, _ = authorize(request, cid, "case.work")
    if len(files) > MAX_REQUEST_FILES:
        raise HTTPException(413, "too many files in one request (max %d)" % MAX_REQUEST_FILES)
    root = (case / "docs").resolve()
    saved, skipped, total = [], [], 0
    for f in files:
        rel = clean_rel(f.filename)
        if rel.name.startswith("."):
            continue
        if rel.suffix.lower() == ".zip":
            tmp_dir = case / "incoming"
            tmp_zip = tmp_dir / (uuid.uuid4().hex + ".zip")
            try:
                await _save(f, tmp_zip, MAX_ZIP_BYTES)     # the request limit counts the unpacked files instead
                got, bad = await run_in_threadpool(unpack_zip, tmp_zip, root)
            finally:
                tmp_zip.unlink(missing_ok=True)
            saved += got
            skipped += bad
            continue
        if rel.suffix.lower() not in DOC_EXT:
            skipped.append(str(rel))
            continue
        dest = (root / rel).resolve()
        if root not in dest.parents:
            raise HTTPException(400, "bad file name")
        total += await _save(f, dest)
        if total > MAX_REQUEST_BYTES:
            raise HTTPException(413, "too much data in one request (max %d GB)" % (MAX_REQUEST_BYTES // 2**30))
        saved.append(str(rel))
    _index_cache.pop(cid, None)
    audit.log("docs.upload", u, cid, target="%d file(s)" % len(saved),
              detail={"files": saved[:100], "more": max(0, len(saved) - 100), "refused": skipped[:20]},
              ip=ip_of(request))
    return {"saved": len(saved), "skipped": skipped[:50]}


# ---------- review ----------

@app.get("/api/cases/{cid}/analysis")
def analysis(cid: str, request: Request):
    u, case, meta = authorize(request, cid, "case.view")
    meta = dict(meta, can_work=u.can("case.work"), can_download=u.can("package.download"),
                can_assign=u.can("case.assign"), can_restrict=u.can("case.restrict"),
                can_delete=u.can("case.delete"))
    try:
        exlist, docs, res, findings = run_case(cid, case)
    except Indexing as wait:
        return {"case": meta, "indexing": {"done": wait.job["done"], "total": wait.job["total"]}}
    audit.log("case.open", u, cid, ip=ip_of(request))
    if exlist is not None:
        out = view(exlist, docs, res, findings, meta)
        out["approval"] = dict(approval.state(read_json(case / "approval.json", None), approval.fingerprint(exlist, res)),
                               can_approve=u.can("package.approve"))
        return out
    if exlist is None:
        try:
            n = len(docs_of(cid, case))
        except Indexing as wait:               # folder uploaded first, list not yet: show the reading progress
            return {"case": meta, "indexing": {"done": wait.job["done"], "total": wait.job["total"]}}
        return {"case": meta, "need_list": True, "files": n}


class Override(BaseModel):
    file: str
    action: str
    exhibit_id: Optional[str] = None
    role: Optional[str] = None


@app.post("/api/cases/{cid}/override")
def override(cid: str, body: Override, request: Request):
    u, case, _ = authorize(request, cid, "case.work")
    if body.action not in ("assign", "exclude", "confirm", "reset"):
        raise HTTPException(400, "unknown action")
    ov = read_json(case / "overrides.json", {})
    if body.action == "reset":
        ov.pop(body.file, None)
    else:
        ov[body.file] = {"action": body.action, "exhibit_id": body.exhibit_id, "role": body.role,
                         "at": int(time.time()), "by": u.email}
    write_json(case / "overrides.json", ov)
    audit.log("placement." + body.action, u, cid, target=body.file,
              detail={"exhibit_id": body.exhibit_id, "role": body.role}, ip=ip_of(request))
    return {"ok": True}


class Order(BaseModel):
    exhibit_id: str
    files: List[str]


@app.post("/api/cases/{cid}/order")
def set_order(cid: str, body: Order, request: Request):
    """The order of the files inside one exhibit, set by dragging (kinds stay: original, translation, certificate)."""
    u, case, _ = authorize(request, cid, "case.work")
    if not body.files or len(body.files) > 500:
        raise HTTPException(400, "between 1 and 500 files are expected")
    order = read_json(case / "order.json", {})
    order[body.exhibit_id] = body.files
    write_json(case / "order.json", order)
    audit.log("placement.reorder", u, cid, target=body.exhibit_id,
              detail={"files": body.files[:100], "more": max(0, len(body.files) - 100)}, ip=ip_of(request))
    return {"ok": True}


@app.post("/api/cases/{cid}/approve")
def approve(cid: str, request: Request):
    """A lawyer approves the arrangement as it is now; anything changed later withdraws the approval."""
    u, case, _ = authorize(request, cid, "package.approve")
    try:
        exlist, docs, res, findings = run_case(cid, case)
    except Indexing:
        raise HTTPException(409, "the documents are still being read; try again in a moment")
    if exlist is None:
        raise HTTPException(400, "upload the Exhibit List first")
    if draft_only(findings, res):
        raise HTTPException(409, "critical problems or unconfirmed files remain; resolve them before approving")
    write_json(case / "approval.json", {"fingerprint": approval.fingerprint(exlist, res), "by": u.email,
                                        "by_name": u.name, "at": int(time.time())})
    audit.log("package.approve", u, cid, ip=ip_of(request))
    return {"ok": True}


@app.delete("/api/cases/{cid}/approve")
def withdraw_approval(cid: str, request: Request):
    u, case, _ = authorize(request, cid, "package.approve")
    (case / "approval.json").unlink(missing_ok=True)
    audit.log("package.approve.withdraw", u, cid, ip=ip_of(request))
    return {"ok": True}


class OverrideMany(BaseModel):
    files: List[str]
    action: str
    exhibit_id: Optional[str] = None
    role: Optional[str] = None


@app.post("/api/cases/{cid}/override-many")
def override_many(cid: str, body: OverrideMany, request: Request):
    """The same decision for several files at once (a ticked group of the not-placed list)."""
    u, case, _ = authorize(request, cid, "case.work")
    if body.action not in ("assign", "exclude", "confirm", "reset"):
        raise HTTPException(400, "unknown action")
    if not body.files or len(body.files) > 1000:
        raise HTTPException(400, "between 1 and 1000 files are expected")
    ov = read_json(case / "overrides.json", {})
    now = int(time.time())
    for f in body.files:
        if body.action == "reset":
            ov.pop(f, None)
        else:
            ov[f] = {"action": body.action, "exhibit_id": body.exhibit_id, "role": body.role, "at": now, "by": u.email}
    write_json(case / "overrides.json", ov)
    audit.log("placement." + body.action, u, cid, target="%d files" % len(body.files),
              detail={"exhibit_id": body.exhibit_id, "role": body.role, "files": body.files[:100],
                      "more": max(0, len(body.files) - 100)}, ip=ip_of(request))
    return {"ok": True, "count": len(body.files)}


# ---------- build and download ----------

def _build_worker(conn, exlist, res, out_path, draft, settings):
    try:
        last = [0.0]

        def report(done, total):
            now = time.time()
            if now - last[0] >= 0.5 or done >= total:
                last[0] = now
                conn.send(("progress", (done, total)))
        conn.send(("ok", build_package(exlist, res, out_path, draft, settings, progress=report)))
    except BaseException as exc:                       # reported to the page, never kills the server
        conn.send(("error", "%s: %s" % (type(exc).__name__, exc)))
    finally:
        conn.close()


_build_progress: dict = {}          # case id -> {started, done, total}; shown by the page while it builds


def _build_once(exlist, res, out_path, draft, settings, cid):
    """One attempt in its own process. Returns (status, value); status "died" when the process crashed."""
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_build_worker, args=(child, exlist, res, out_path, draft, settings), daemon=True)
    proc.start()
    child.close()
    if cid:
        _build_progress[cid] = {"started": time.time(), "done": 0, "total": 0}
    try:
        while True:
            status, value = parent.recv()
            if status != "progress":
                break
            if cid:
                pr = _build_progress[cid]
                pr.update(done=value[0], total=value[1])
                if value[0] >= value[1] and "added" not in pr:
                    pr["added"] = time.time()
    except EOFError:                                    # the process died without an answer
        proc.join()
        return "died", proc.exitcode
    proc.join()
    return status, value


def run_build_in_process(exlist, res, out_path, draft, settings, cid=None):
    """The package is built in its own process: a long job that uses the PDF library cannot disturb
    the page pictures the server makes meanwhile, and a crash in it does not take the server down.
    The PDF library very rarely crashes on a damaged client file (seen once in many builds of the same
    case, not repeatable): a crashed attempt is repeated once."""
    try:
        for attempt in (1, 2):
            status, value = _build_once(exlist, res, out_path, draft, settings, cid)
            if status != "died":
                break
        if status in ("died", "error"):
            ref = uuid.uuid4().hex[:8]                  # the detail stays in the server log, the page gets a reference
            logging.getLogger("uvicorn.error").error("build failed [%s]: %s", ref,
                                                     "process stopped twice, code %s" % value if status == "died" else value)
            raise HTTPException(500, "the package could not be assembled (reference %s; details are in the server log)" % ref)
        return value
    finally:
        _build_progress.pop(cid, None)


@app.post("/api/cases/{cid}/build")
def build(cid: str, request: Request, searchable: bool = False, max_mb: float = 0):
    u, case, meta = authorize(request, cid, "case.work")
    try:
        exlist, docs, res, findings = run_case(cid, case)
    except Indexing:
        raise HTTPException(409, "the documents are still being read; try again in a moment")
    if exlist is None:
        raise HTTPException(400, "upload the Exhibit List first")
    out = case / "out"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    approved = approval.state(read_json(case / "approval.json", None), approval.fingerprint(exlist, res))["approved"]
    draft = draft_only(findings, res) or not approved
    rfe = bool(meta.get("rfe"))
    base = "RFE_Package" if rfe else "Exhibit_Package"
    name = base + ("_DRAFT.pdf" if draft else ".pdf")
    who = " ".join(w.capitalize() for w in ("%s %s" % (exlist.given_name, exlist.surname)).split())
    kind = "RFE Response" if rfe else "%s Petition" % exlist.case_type
    footer = ("%s - %s" % (kind, who)).strip(" -") if who else ("" if rfe else "")
    max_bytes = int(min(max(max_mb, 0), 5000) * 1048576)
    settings = FirmSettings(case_line=exlist.header, divider_footer=footer, searchable=searchable,
                            ocr_cache=str(case / "docs" / ".converted"),
                            label_prefix="RFE-" if rfe else "", max_bytes=max_bytes)
    info = run_build_in_process(exlist, res, str(out / name), draft, settings, cid)
    write_report(out, exlist, res, findings, info, approved=approved, max_bytes=max_bytes)
    write_exhibit_list_docx(out / "Exhibit_List.docx", exlist, info, {e.id: _lab(e, settings) for e in exlist.entries})
    parts = [{"file": Path(p["path"]).name, "first_page": p["first_page"], "last_page": p["last_page"],
              "size": p["size"]} for p in info.parts]
    write_json(out / "build.json", {"draft": draft, "pages": info.total_pages, "parts": parts})
    audit.log("package.build", u, cid, target=name,
              detail={"draft": draft, "pages": info.total_pages, "searchable": searchable, "parts": len(parts),
                      "rfe": rfe, "critical": len([f for f in findings if f.severity == "critical"])}, ip=ip_of(request))
    return {"draft": draft, "pages": info.total_pages, "file": parts[0]["file"], "size": sum(p["size"] for p in parts),
            "parts": parts, "oversized": info.oversized, "numbering_errors": info.numbering_errors,
            "notes": len(info.notes), "searchable_pages": info.searchable_pages}


@app.get("/api/cases/{cid}/build-progress")
def build_progress(cid: str, request: Request):
    authorize(request, cid, "case.work")
    p = _build_progress.get(cid)
    if not p:
        return {"running": False}
    now = time.time()
    elapsed = now - p["started"]
    SAVE = 2.1                       # the final save took about twice as long as adding the documents (measured)
    if "added" in p:
        add_t = p["added"] - p["started"]
        est = SAVE * add_t
        f = min(0.99, (now - p["added"]) / est) if est else 0.99
        return {"running": True, "percent": int(33 + 67 * f), "elapsed": int(elapsed),
                "eta": int(max(5, est - (now - p["added"])))}
    f = p["done"] / p["total"] if p["total"] else 0
    if f < 0.05:
        return {"running": True, "percent": int(33 * f), "elapsed": int(elapsed), "eta": None}
    add_total = elapsed / f
    return {"running": True, "percent": int(33 * f), "elapsed": int(elapsed),
            "eta": int(add_total * (1 + SAVE) - elapsed)}


@app.get("/api/cases/{cid}/package")
def package(cid: str, request: Request, part: int = 1):
    u, case, _ = authorize(request, cid, "package.download")
    out = case / "out"
    info = read_json(out / "build.json", {})
    parts = info.get("parts") or []
    if parts and 1 <= part <= len(parts) and (out / parts[part - 1]["file"]).exists():
        name = parts[part - 1]["file"]
        audit.log("package.download", u, cid, target=name, ip=ip_of(request))
        return FileResponse(out / name, media_type="application/pdf", filename=name)
    raise HTTPException(404, "package has not been built yet")


@app.get("/api/cases/{cid}/exhibit-list")
def exhibit_list_docx(cid: str, request: Request):
    """The Exhibit List with the page numbers of the last build, as a Word file."""
    u, case, _ = authorize(request, cid, "package.download")
    f = case / "out" / "Exhibit_List.docx"
    if not f.exists():
        raise HTTPException(404, "package has not been built yet")
    audit.log("exhibitlist.download", u, cid, ip=ip_of(request))
    return FileResponse(f, filename="Exhibit_List.docx",
                        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


@app.get("/api/cases/{cid}/report")
def report(cid: str, request: Request, lang: str = "ru"):
    u, case, _ = authorize(request, cid, "package.download")
    lang = "en" if lang == "en" else "ru"
    f = case / "out" / ("QC_Report_%s.pdf" % lang)
    if not f.exists():
        raise HTTPException(404, "package has not been built yet")
    audit.log("report.download", u, cid, ip=ip_of(request))
    return FileResponse(f, media_type="application/pdf", filename=f.name)


@app.get("/api/cases/{cid}/file")
def source_file(cid: str, path: str, request: Request):
    u, case, _ = authorize(request, cid, "package.download")
    root = (case / "docs").resolve()
    f = (root / clean_rel(path)).resolve()
    if root not in f.parents or not f.is_file():
        raise HTTPException(404, "no such file")
    ctype = SAFE_TYPES.get(f.suffix.lower())
    if ctype is None:
        raise HTTPException(404, "no such file")
    audit.log("file.view", u, cid, target=str(clean_rel(path)), ip=ip_of(request))
    # fixed content type, and a sandbox: even a disguised page cannot run scripts in this application
    return FileResponse(f, media_type=ctype, headers={"Content-Security-Policy": "sandbox; default-src 'none'"})


@app.get("/api/cases/{cid}/preview")
def preview(cid: str, path: str, request: Request, page: int = 1, w: int = 900):
    """One page of a document as a picture. Works for PDF, Word, slides and photos alike, and nothing
    but a PNG ever reaches the browser (the original file is never served for viewing)."""
    import fitz
    u, case, _ = authorize(request, cid, "package.download")
    rel = str(clean_rel(path))
    cached = _index_cache.get(cid)
    doc = next((d for d in (cached[1] if cached else []) if d.rel == rel), None)
    if doc is None:
        raise HTTPException(404, "the documents are still being read")
    root = (case / "docs").resolve()
    f = Path(doc.path).resolve()
    if root not in f.parents or not f.is_file():
        raise HTTPException(404, "no such file")
    w = max(200, min(int(w), 1600))
    try:
        with MUPDF_LOCK, fitz.open(str(f)) as d:
            if page < 1 or page > len(d):
                raise HTTPException(404, "no such page")
            pg = d[page - 1]
            zoom = w / max(pg.rect.width, 1.0)
            png = pg.get_pixmap(matrix=fitz.Matrix(zoom, zoom)).tobytes("png")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(404, "cannot show this file")
    if page == 1:
        audit.log("file.view", u, cid, target=rel, ip=ip_of(request))
    return Response(png, media_type="image/png")


# ---------- audit log ----------

@app.get("/api/audit")
def audit_list(request: Request, case_id: str = "", limit: int = 200, before: int = 0):
    need_perm(request, "audit.view")
    rows = audit.query(case_id, limit, before)
    for r in rows:
        r["detail"] = json.loads(r["detail"] or "{}")
    return rows


@app.get("/api/audit/verify")
def audit_verify(request: Request):
    u = need_perm(request, "audit.view")
    result = audit.verify()
    audit.log("audit.verify", u, detail={"ok": result["ok"], "rows": result["rows"]}, ip=ip_of(request))
    return result


@app.get("/api/audit/export.csv")
def audit_export(request: Request, case_id: str = ""):
    u = need_perm(request, "audit.view")
    rows = audit.query(case_id, 2000)
    buf = io.StringIO()
    w = csv.writer(buf)
    def safe(v):
        v = "" if v is None else str(v)
        return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v   # a spreadsheet must not run it

    w.writerow(["id", "time_utc", "user", "action", "case_id", "target", "detail", "ip", "hash"])
    for r in reversed(rows):
        w.writerow([r["id"], time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["ts"])), safe(r["user_email"]),
                    r["action"], r["case_id"], safe(r["target"]), safe(r["detail"]), r["ip"], r["hash"]])
    audit.log("audit.export", u, case_id, detail={"rows": len(rows)}, ip=ip_of(request))
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=audit_log.csv"})


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


# ---------- start ----------

def create_admin_cli(email: str) -> None:
    """First administrator is created in the terminal so that no password ever travels through chat or the web."""
    if auth.has_users():
        print("Users already exist. Add more people from the Users page.")
        return
    name = input("Full name: ").strip() or email
    pw = getpass.getpass("Password (min %d characters): " % auth.MIN_PASSWORD)
    if pw != getpass.getpass("Repeat password: "):
        print("Passwords do not match.")
        return
    try:
        u = auth.create_user(email, name, pw, ["admin"])
    except ValueError as exc:
        print("Error:", exc)
        return
    audit.log("user.create", None, target=u.email, detail={"roles": u.roles, "via": "terminal"}, email="terminal")
    print("Administrator created:", u.email)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "create-admin":
        return create_admin_cli(sys.argv[2])
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8765")))


if __name__ == "__main__":
    main()
