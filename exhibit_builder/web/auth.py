"""Users, passwords, sessions, roles and case access.

Sign-in is by e-mail and password for now (stored only as a salted PBKDF2-SHA256 hash). Google and
Microsoft sign-in are added later behind the same session layer; roles and access rules below
do not change when they arrive.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import List, Optional

from .db import connect

ROLES = ("admin", "lawyer", "case_director", "case_manager", "translator")
ROLE_TITLES = {"admin": "Administrator", "lawyer": "Lawyer", "case_director": "Case director",
               "case_manager": "Case manager / paralegal", "translator": "Translator"}

WORKERS = {"admin", "lawyer", "case_director", "case_manager"}
PERMS = {
    "case.create": WORKERS,
    "case.work": WORKERS,                    # upload, place files, build
    "package.download": WORKERS,
    "case.view": set(ROLES),
    "case.assign": {"admin", "case_director"},
    "case.restrict": {"admin", "lawyer"},
    "case.delete": {"admin"},
    "user.manage": {"admin"},
    "audit.view": {"admin", "lawyer"},
    "package.approve": {"lawyer"},           # reserved for stage 2; never given by combining other roles
}
SEE_ALL = {"admin", "lawyer"}

SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 12


@dataclass
class User:
    id: int
    email: str
    name: str
    roles: List[str]
    active: bool = True

    def can(self, perm: str) -> bool:
        return bool(PERMS.get(perm, set()) & set(self.roles))

    def public(self) -> dict:
        return {"id": self.id, "email": self.email, "name": self.name, "roles": self.roles,
                "active": self.active, "perms": sorted(p for p in PERMS if self.can(p))}


# ---------- passwords ----------

def _iterations() -> int:
    return int(os.environ.get("EB_PBKDF2_ITERATIONS", "600000"))     # OWASP guidance for PBKDF2-SHA256


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n = _iterations()
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, n, dklen=32)
    return "pbkdf2$%d$%s$%s" % (n, salt.hex(), h.hex())


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(n), dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, TypeError):
        return False


def check_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError("password must be at least %d characters" % MIN_PASSWORD)


# ---------- users ----------

def _user(row) -> User:
    return User(row["id"], row["email"], row["name"], json.loads(row["roles"]), bool(row["active"]))


def check_roles(roles) -> List[str]:
    roles = [r for r in dict.fromkeys(roles or []) if r in ROLES]
    if not roles:
        raise ValueError("choose at least one valid role")
    return roles


def create_user(email: str, name: str, password: str, roles) -> User:
    email = email.strip().lower()
    if "@" not in email or len(email) > 200:
        raise ValueError("invalid e-mail")
    check_password_strength(password)
    roles = check_roles(roles)
    with connect() as con:
        try:
            cur = con.execute("INSERT INTO users(email,name,pw,roles,created) VALUES(?,?,?,?,?)",
                              (email, name.strip()[:120] or email, hash_password(password),
                               json.dumps(roles), int(time.time())))
        except Exception as exc:
            if "UNIQUE" in str(exc):
                raise ValueError("a user with this e-mail already exists")
            raise
        return get_user(cur.lastrowid)


def get_user(uid: int) -> Optional[User]:
    with connect() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return _user(row) if row else None


def list_users() -> List[User]:
    with connect() as con:
        return [_user(r) for r in con.execute("SELECT * FROM users ORDER BY name")]


def has_users() -> bool:
    with connect() as con:
        return con.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def update_user(uid: int, name=None, roles=None, active=None, password=None) -> User:
    with connect() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            raise LookupError("no such user")
        new_roles = check_roles(roles) if roles is not None else json.loads(row["roles"])
        new_active = int(bool(active)) if active is not None else row["active"]
        # the last active administrator must stay an administrator
        if ("admin" in json.loads(row["roles"]) and row["active"]) and \
                not ("admin" in new_roles and new_active):
            others = con.execute(
                "SELECT COUNT(*) c FROM users WHERE active=1 AND id<>? AND roles LIKE '%\"admin\"%'",
                (uid,)).fetchone()["c"]
            if others == 0:
                raise ValueError("there must be at least one active administrator")
        pw = row["pw"]
        if password is not None:
            check_password_strength(password)
            pw = hash_password(password)
        con.execute("UPDATE users SET name=?, roles=?, active=?, pw=? WHERE id=?",
                    ((name or row["name"]).strip()[:120], json.dumps(new_roles), new_active, pw, uid))
        if password is not None or not new_active:
            con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))   # sign the person out everywhere
    return get_user(uid)


def active_user_by_email(email: str) -> Optional[User]:
    """A person an administrator has added and not switched off; used by the sign-in with Google."""
    with connect() as con:
        row = con.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    return _user(row) if row and row["active"] else None


def authenticate(email: str, password: str) -> Optional[User]:
    with connect() as con:
        row = con.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    # always spend the hashing time, so that response time does not reveal which e-mails exist
    ok = verify_password(password, row["pw"] if row else hash_password("x" * 12))
    if row and ok and row["active"]:
        return _user(row)
    return None


# ---------- sessions ----------

def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user: User) -> str:
    token = secrets.token_urlsafe(32)
    with connect() as con:
        con.execute("DELETE FROM sessions WHERE expires<?", (int(time.time()),))
        con.execute("INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)",
                    (_th(token), user.id, int(time.time()) + SESSION_SECONDS))
    return token


def user_from_token(token: Optional[str]) -> Optional[User]:
    if not token:
        return None
    with connect() as con:
        row = con.execute("SELECT user_id FROM sessions WHERE token_hash=? AND expires>?",
                          (_th(token), int(time.time()))).fetchone()
    if not row:
        return None
    u = get_user(row["user_id"])
    return u if u and u.active else None


def end_session(token: Optional[str]) -> None:
    if token:
        with connect() as con:
            con.execute("DELETE FROM sessions WHERE token_hash=?", (_th(token),))


# ---------- case access ----------

def assigned_ids(case_id: str) -> List[int]:
    with connect() as con:
        return [r["user_id"] for r in con.execute("SELECT user_id FROM assignments WHERE case_id=?", (case_id,))]


def set_assigned(case_id: str, user_ids) -> None:
    with connect() as con:
        con.execute("DELETE FROM assignments WHERE case_id=?", (case_id,))
        for uid in dict.fromkeys(int(u) for u in user_ids):
            con.execute("INSERT INTO assignments(case_id,user_id) VALUES(?,?)", (case_id, uid))


def can_access(user: User, case_id: str, restricted: bool) -> bool:
    """Who may see a case at all (see data model, rule 8).

    Administrator and lawyer: every case. Case director: every case that is not restricted,
    plus assigned ones. Everyone else: only assigned cases. A restricted case is hidden
    from all except administrator, lawyer and assigned people."""
    roles = set(user.roles)
    if roles & SEE_ALL:
        return True
    if user.id in assigned_ids(case_id):
        return True
    return "case_director" in roles and not restricted
