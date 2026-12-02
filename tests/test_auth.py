import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

DATA = Path(__file__).parent / "data" / "ivanova"
PW = "correct horse battery"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EXHIBIT_DATA", str(tmp_path))
    from exhibit_builder.web import app as web, audit, auth
    web._index_cache.clear()
    web._fails.clear()
    ids = {}
    for key, roles in {"admin": ["admin"], "lawyer": ["lawyer"], "director": ["case_director"],
                       "manager": ["case_manager"], "manager2": ["case_manager"],
                       "translator": ["translator"]}.items():
        ids[key] = auth.create_user(key + "@firm.test", key, PW, roles).id

    def login(key):
        c = TestClient(web.app)
        r = c.post("/api/login", json={"email": key + "@firm.test", "password": PW})
        assert r.status_code == 200, r.text
        return c

    return SimpleEnv(web, auth, audit, ids, login, tmp_path)


class SimpleEnv:
    def __init__(self, web, auth, audit, ids, login, tmp):
        self.web, self.auth, self.audit, self.ids, self.login, self.tmp = web, auth, audit, ids, login, tmp

    def actions(self):
        return [r["action"] for r in self.audit.query(limit=500)][::-1]


def seed_case(c, name="Case"):
    cid = c.post("/api/cases", json={"name": name}).json()["id"]
    with open(DATA / "Exhibit_List.docx", "rb") as f:
        c.post(f"/api/cases/{cid}/list", files={"file": ("Exhibit_List.docx", f)})
    return cid


# ---------- sign-in ----------

def test_everything_requires_sign_in(env):
    anon = TestClient(env.web.app)
    for method, path in (("get", "/api/cases"), ("post", "/api/cases"), ("get", "/api/users"),
                         ("get", "/api/audit"), ("get", "/api/cases/aaaaaaaaaaaa/analysis")):
        r = getattr(anon, method)(path, **({"json": {"name": "x"}} if method == "post" else {}))
        assert r.status_code == 401, path
    assert anon.get("/api/me").json()["user"] is None


def test_wrong_password_is_logged_and_throttled(env):
    c = TestClient(env.web.app)
    for _ in range(5):
        assert c.post("/api/login", json={"email": "admin@firm.test", "password": "nope"}).status_code == 401
    assert c.post("/api/login", json={"email": "admin@firm.test", "password": PW}).status_code == 429
    acts = env.actions()
    assert acts.count("login.failed") == 5 and "login.blocked" in acts


def test_password_is_stored_only_as_hash_and_logout_ends_session(env):
    con = sqlite3.connect(str(env.tmp / "app.db"))
    stored = con.execute("select pw from users where email='admin@firm.test'").fetchone()[0]
    assert stored.startswith("pbkdf2$") and PW not in stored
    c = env.login("admin")
    assert c.get("/api/cases").status_code == 200
    c.post("/api/logout")
    assert c.get("/api/cases").status_code == 401


def test_deactivated_user_is_signed_out_at_once(env):
    c = env.login("manager")
    admin = env.login("admin")
    assert admin.patch(f"/api/users/{env.ids['manager']}", json={"active": False}).status_code == 200
    assert c.get("/api/cases").status_code == 401
    assert TestClient(env.web.app).post("/api/login", json={"email": "manager@firm.test", "password": PW}).status_code == 401


def test_cross_site_request_refused(env):
    c = env.login("admin")
    r = c.post("/api/cases", json={"name": "x"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_last_administrator_cannot_be_removed(env):
    admin = env.login("admin")
    r = admin.patch(f"/api/users/{env.ids['admin']}", json={"roles": ["lawyer"]})
    assert r.status_code == 400
    assert admin.patch(f"/api/users/{env.ids['admin']}", json={"active": False}).status_code == 400


def test_weak_password_and_bad_roles_rejected(env):
    admin = env.login("admin")
    base = {"email": "n@firm.test", "name": "N", "roles": ["case_manager"]}
    assert admin.post("/api/users", json=dict(base, password="short")).status_code == 400
    assert admin.post("/api/users", json=dict(base, password=PW, roles=["root"])).status_code == 400
    assert admin.post("/api/users", json=dict(base, password=PW)).status_code == 200
    assert admin.post("/api/users", json=dict(base, password=PW)).status_code == 400   # duplicate


# ---------- roles and case access ----------

def test_role_permissions(env):
    manager, translator, lawyer = env.login("manager"), env.login("translator"), env.login("lawyer")
    assert translator.post("/api/cases", json={"name": "x"}).status_code == 403          # translator cannot create
    cid = seed_case(manager)
    assert manager.get(f"/api/cases/{cid}/analysis").status_code == 200
    assert manager.delete(f"/api/cases/{cid}").status_code == 403                         # only an administrator deletes
    assert manager.get("/api/users").status_code == 403
    assert manager.get("/api/audit").status_code == 403
    assert lawyer.get("/api/audit").status_code == 200
    assert lawyer.get("/api/users").status_code == 403
    assert lawyer.get(f"/api/cases/{cid}/analysis").status_code == 200                    # lawyer sees all cases


def test_cases_are_visible_only_to_assigned_people(env):
    m1, m2, admin, director = env.login("manager"), env.login("manager2"), env.login("admin"), env.login("director")
    cid = seed_case(m1)
    assert [c["id"] for c in m1.get("/api/cases").json()] == [cid]
    assert m2.get("/api/cases").json() == []
    assert m2.get(f"/api/cases/{cid}/analysis").status_code == 404                        # not even confirmed to exist
    assert [c["id"] for c in director.get("/api/cases").json()] == [cid]                  # director: unrestricted cases
    assert admin.post(f"/api/cases/{cid}/access", json={"assigned": [env.ids["manager"], env.ids["manager2"]]}).status_code == 200
    assert m2.get(f"/api/cases/{cid}/analysis").status_code == 200


def test_restricted_case_is_hidden_from_director_but_not_lawyer_or_admin(env):
    m1, director, lawyer, admin = env.login("manager"), env.login("director"), env.login("lawyer"), env.login("admin")
    cid = seed_case(m1)
    assert m1.post(f"/api/cases/{cid}/access", json={"restricted": True}).status_code == 403   # a manager cannot restrict
    assert lawyer.post(f"/api/cases/{cid}/access", json={"restricted": True}).status_code == 200
    assert director.get(f"/api/cases/{cid}/analysis").status_code == 404
    assert director.get("/api/cases").json() == []
    assert lawyer.get(f"/api/cases/{cid}/analysis").status_code == 200
    assert admin.get(f"/api/cases/{cid}/analysis").status_code == 200
    assert m1.get(f"/api/cases/{cid}/analysis").status_code == 200                       # the assigned manager stays


def test_translator_is_read_only_on_assigned_case(env):
    manager, translator, admin = env.login("manager"), env.login("translator"), env.login("admin")
    cid = seed_case(manager)
    admin.post(f"/api/cases/{cid}/access", json={"assigned": [env.ids["manager"], env.ids["translator"]]})
    assert translator.get(f"/api/cases/{cid}/analysis").status_code == 200
    assert translator.post(f"/api/cases/{cid}/build").status_code == 403
    assert translator.post(f"/api/cases/{cid}/override", json={"file": "x", "action": "exclude"}).status_code == 403
    assert translator.get(f"/api/cases/{cid}/package").status_code == 403


def test_only_a_lawyer_role_carries_the_approval_right(env):
    from exhibit_builder.web.auth import PERMS
    assert PERMS["package.approve"] == {"lawyer"}      # not given to admin, director or manager by any combination


# ---------- audit log ----------

def test_actions_are_logged_with_who_what_and_denials(env):
    manager, m2 = env.login("manager"), env.login("manager2")
    cid = seed_case(manager, "Ivanova")
    manager.post(f"/api/cases/{cid}/build")
    m2.get(f"/api/cases/{cid}/analysis")                  # denied
    manager.get(f"/api/cases/{cid}/package")
    acts = env.actions()
    for a in ("login", "case.create", "list.upload", "package.build", "access.denied", "package.download"):
        assert a in acts, a
    rows = env.audit.query(cid)
    build = next(r for r in rows if r["action"] == "package.build")
    assert build["user_email"] == "manager@firm.test" and json.loads(build["detail"])["draft"] is True


def test_audit_chain_is_valid_and_edits_are_refused_and_detected(env):
    manager = env.login("manager")
    seed_case(manager)
    assert env.audit.verify()["ok"]
    con = sqlite3.connect(str(env.tmp / "app.db"))
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("UPDATE audit SET action='nothing' WHERE id=1")                     # trigger refuses
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("DELETE FROM audit WHERE id=1")
    # someone with file access drops the trigger and edits a row: the chain exposes it
    con.execute("DROP TRIGGER audit_no_update")
    con.execute("UPDATE audit SET target='tampered' WHERE id=2")
    con.commit()
    v = env.audit.verify()
    assert not v["ok"] and v["broken_at"] == 2


def test_deleting_a_row_breaks_the_chain(env):
    seed_case(env.login("manager"))
    con = sqlite3.connect(str(env.tmp / "app.db"))
    con.execute("DROP TRIGGER audit_no_delete")
    con.execute("DELETE FROM audit WHERE id=2")
    con.commit()
    assert not env.audit.verify()["ok"]


def test_audit_endpoints_for_lawyer_and_csv_export(env):
    manager, lawyer = env.login("manager"), env.login("lawyer")
    cid = seed_case(manager)
    assert lawyer.get("/api/audit/verify").json()["ok"] is True
    rows = lawyer.get("/api/audit", params={"case_id": cid}).json()
    assert {r["action"] for r in rows} >= {"case.create", "list.upload"}
    csv = lawyer.get("/api/audit/export.csv", params={"case_id": cid})
    assert csv.status_code == 200 and "case.create" in csv.text and "manager@firm.test" in csv.text
    assert "audit.export" in env.actions()           # exporting the log is itself logged
