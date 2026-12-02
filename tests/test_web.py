import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

DATA = Path(__file__).parent / "data" / "ivanova"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EXHIBIT_DATA", str(tmp_path))
    from exhibit_builder.web import app as web, auth
    web._index_cache.clear()
    web._fails.clear()
    auth.create_user("admin@firm.test", "Admin", "correct horse battery", ["admin"])
    c = TestClient(web.app)
    assert c.post("/api/login", json={"email": "admin@firm.test", "password": "correct horse battery"}).status_code == 200
    return c


def make_case(c):
    cid = c.post("/api/cases", json={"name": "Ivanova, Anna O-1B"}).json()["id"]
    with open(DATA / "Exhibit_List.docx", "rb") as f:
        assert c.post(f"/api/cases/{cid}/list", files={"file": ("Exhibit_List.docx", f)}).status_code == 200
    files = [("files", ("Client_Folder/" + p.name, p.read_bytes(), "application/pdf"))
             for p in sorted((DATA / "Client_Folder").glob("*.pdf"))]
    assert c.post(f"/api/cases/{cid}/docs", files=files).json()["saved"] == 9
    return cid


def test_upload_and_analysis_shows_planted_errors(client):
    cid = make_case(client)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert a["summary"]["exhibits"] == 6 and a["summary"]["missing"] == 1
    assert not a["summary"]["final_possible"]
    codes = {f["code"] for f in a["findings"]}
    assert {"MISSING_DOCUMENT", "DUPLICATE_FILE", "FOREIGN_NAME", "CERTIFICATE_MISSING", "TRANSLATION_MISSING"} <= codes
    ex2 = next(e for e in a["exhibits"] if e["id"] == "2")
    assert [f["file"].split("/")[-1] for f in ex2["files"]] == ["IMG_4421.pdf", "IMG_4421_EN.pdf"]


def test_person_overrides_win_and_are_stored(client):
    cid = make_case(client)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    ex4 = next(e for e in a["exhibits"] if e["id"] == "4")
    ru = next(f["file"] for f in ex4["files"] if f["confidence"] != "high")
    client.post(f"/api/cases/{cid}/override", json={"file": ru, "action": "confirm"})
    a = client.get(f"/api/cases/{cid}/analysis").json()
    ex4 = next(e for e in a["exhibits"] if e["id"] == "4")
    assert all(f["confidence"] == "high" for f in ex4["files"])
    assert ex4["status"] == "problem" and ex4["issues"]        # confirmed, but translation/certificate still missing
    # move the foreign passport into Exhibit 1 on purpose: a person's decision is honoured
    foreign = next(x["file"] for x in a["excluded"] if x["code"] == "FOREIGN_NAME")
    client.post(f"/api/cases/{cid}/override", json={"file": foreign, "action": "assign", "exhibit_id": "1"})
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert foreign in [f["file"] for f in next(e for e in a["exhibits"] if e["id"] == "1")["files"]]
    client.post(f"/api/cases/{cid}/override", json={"file": foreign, "action": "reset"})
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert any(x["file"] == foreign for x in a["excluded"])


def test_build_draft_and_download(client):
    cid = make_case(client)
    r = client.post(f"/api/cases/{cid}/build").json()
    assert r["draft"] and r["file"].endswith("_DRAFT.pdf")
    pdf = client.get(f"/api/cases/{cid}/package")
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    import fitz
    for lang, title in (("ru", "Отчёт проверки пакета"), ("en", "Package QC report")):
        r = client.get(f"/api/cases/{cid}/report?lang={lang}")
        assert r.headers["content-type"] == "application/pdf"
        assert title in fitz.open(stream=r.content, filetype="pdf")[0].get_text().replace("\xa0", " ")


def test_path_traversal_and_bad_input_rejected(client):
    cid = client.post("/api/cases", json={"name": "x"}).json()["id"]
    r = client.post(f"/api/cases/{cid}/docs", files=[("files", ("../../evil.pdf", b"%PDF-1.4", "application/pdf"))])
    assert r.status_code == 200
    from exhibit_builder.web import app as web
    case = web.data_dir() / "cases" / cid
    assert (case / "docs" / "evil.pdf").exists() and not (case.parent / "evil.pdf").exists()
    assert client.post(f"/api/cases/{cid}/list", files={"file": ("x.exe", b"MZ")}).status_code == 400
    assert client.get("/api/cases/../analysis").status_code in (404, 405)
    assert client.get("/api/cases/zzzzzzzzzzzz/analysis").status_code == 404
    assert client.get(f"/api/cases/{cid}/file", params={"path": "../case.json"}).status_code == 404


# ---------- hardening ----------

def test_only_document_formats_are_accepted_and_served_safely(client):
    cid = client.post("/api/cases", json={"name": "x"}).json()["id"]
    r = client.post(f"/api/cases/{cid}/docs", files=[
        ("files", ("evil.html", b"<script>alert(1)</script>", "text/html")),
        ("files", ("run.exe", b"MZ", "application/octet-stream")),
        ("files", ("ok.pdf", b"%PDF-1.4", "application/pdf"))]).json()
    assert r["saved"] == 1 and sorted(r["skipped"]) == ["evil.html", "run.exe"]
    from exhibit_builder.web import app as web
    assert not (web.data_dir() / "cases" / cid / "docs" / "evil.html").exists()
    f = client.get(f"/api/cases/{cid}/file", params={"path": "ok.pdf"})
    assert f.status_code == 200 and f.headers["content-type"] == "application/pdf"
    assert "sandbox" in f.headers["content-security-policy"]


def test_security_headers_present(client):
    h = client.get("/").headers
    assert "default-src 'self'" in h["content-security-policy"]
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
    assert h["cache-control"] == "no-store"


def test_audit_csv_cannot_run_formulas_in_a_spreadsheet(client):
    import csv, io
    # a failed sign-in with a hostile "e-mail" lands in the log as the user name
    client.post("/api/logout")
    client.post("/api/login", json={"email": "=HYPERLINK(\"http://evil\")", "password": "x"})
    client.post("/api/login", json={"email": "admin@firm.test", "password": "correct horse battery"})
    rows = list(csv.reader(io.StringIO(client.get("/api/audit/export.csv").text)))
    assert any("hyperlink" in c for r in rows for c in r)            # it is in the export...
    for r in rows:
        for c in r:
            assert not c[:1] in ("=", "+", "@"), c                    # ...but never at the start of a cell


def test_slow_reading_is_done_in_background_with_progress(client, monkeypatch):
    import time
    from exhibit_builder.web import app as web
    cid = make_case(client)
    web._index_cache.clear(); web._jobs.clear()
    real = web.index_folder
    monkeypatch.setattr(web, "WAIT_SECONDS", 0.05)

    def slow(folder, progress=None, **kw):
        time.sleep(0.6)
        return real(folder, progress=progress)

    monkeypatch.setattr(web, "index_folder", slow)
    first = client.get(f"/api/cases/{cid}/analysis").json()
    assert "indexing" in first and "summary" not in first
    assert client.post(f"/api/cases/{cid}/build").status_code == 409
    for _ in range(40):
        time.sleep(0.2)
        a = client.get(f"/api/cases/{cid}/analysis").json()
        if "summary" in a:
            break
    assert a["summary"]["exhibits"] == 6


def test_cache_files_do_not_restart_reading(tmp_path):
    """Files our own reader writes into .converted must not change the folder signature."""
    from exhibit_builder.web.app import signature
    (tmp_path / "a.pdf").write_bytes(b"x")
    before = signature(tmp_path)
    (tmp_path / ".converted").mkdir()
    (tmp_path / ".converted" / "abc.ocr.txt").write_text("text")
    assert signature(tmp_path) == before


def test_preview_shows_a_page_as_picture_only(client):
    cid = make_case(client)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    f = next(x["file"] for e in a["exhibits"] for x in e["files"])
    r = client.get(f"/api/cases/{cid}/preview", params={"path": f, "page": 1, "w": 500})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get(f"/api/cases/{cid}/preview", params={"path": f, "page": 99}).status_code == 404
    assert client.get(f"/api/cases/{cid}/preview", params={"path": "../../app.db"}).status_code == 404
    client.post("/api/logout")
    assert client.get(f"/api/cases/{cid}/preview", params={"path": f}).status_code == 401


def test_one_decision_for_many_files_is_stored_and_logged(client):
    cid = make_case(client)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    files = [x["file"] for x in a["excluded"]][:2]
    assert len(files) == 2
    r = client.post(f"/api/cases/{cid}/override-many", json={"files": files, "action": "assign", "exhibit_id": "6", "role": "original"})
    assert r.status_code == 200 and r.json()["count"] == 2
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert sorted(f["file"] for f in next(e for e in a["exhibits"] if e["id"] == "6")["files"]) == sorted(files)
    assert client.post(f"/api/cases/{cid}/override-many", json={"files": [], "action": "assign"}).status_code == 400
    assert client.post(f"/api/cases/{cid}/override-many", json={"files": files, "action": "nonsense"}).status_code == 400
    log = client.get("/api/audit?limit=20").json()
    assert any(r["action"] == "placement.assign" and r["target"] == "2 files" for r in log)


def test_reading_survives_a_restart_and_a_decision_does_not_rematch(client, monkeypatch):
    from exhibit_builder.web import app as web
    cid = make_case(client)
    client.get(f"/api/cases/{cid}/analysis")
    assert (web.case_path(cid) / web.INDEX_FILE).exists()
    web._index_cache.clear()                                   # as after a restart
    calls = []
    real_index, real_match = web.index_folder, web.match
    monkeypatch.setattr(web, "index_folder", lambda *a, **k: calls.append("index") or real_index(*a, **k))
    monkeypatch.setattr(web, "match", lambda *a, **k: calls.append("match") or real_match(*a, **k))
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert calls == ["match"]                                  # saved reading used; matching redone once
    file = a["exhibits"][1]["files"][0]["file"]
    client.post(f"/api/cases/{cid}/override", json={"file": file, "action": "confirm"})
    client.get(f"/api/cases/{cid}/analysis")
    assert calls == ["match"]                                  # a person's decision does not rerun the matching


def test_folder_before_list_shows_progress_not_an_error(client, monkeypatch):
    import threading
    from exhibit_builder.web import app as web
    gate = threading.Event()
    real = web.index_folder
    monkeypatch.setattr(web, "index_folder", lambda *a, **k: (gate.wait(5), real(*a, **k))[1])
    monkeypatch.setattr(web, "WAIT_SECONDS", 0.05)
    cid = client.post("/api/cases", json={"name": "slow"}).json()["id"]
    files = [("files", ("F/" + p.name, p.read_bytes(), "application/pdf")) for p in sorted((DATA / "Client_Folder").glob("*.pdf"))]
    client.post(f"/api/cases/{cid}/docs", files=files)
    r = client.get(f"/api/cases/{cid}/analysis")          # no Exhibit List yet, folder still being read
    assert r.status_code == 200 and "indexing" in r.json()
    gate.set()


def test_zip_from_google_drive_is_unpacked_safely(client):
    import zipfile as zf
    cid = client.post("/api/cases", json={"name": "zip"}).json()["id"]
    pdf = (DATA / "Client_Folder" / "IMG_4421.pdf").read_bytes()
    buf = io.BytesIO()
    with zf.ZipFile(buf, "w") as z:
        z.writestr("[EB-1] Клиент/1. Награды/Диплом.pdf", pdf)          # Cyrillic folders as Drive makes them
        z.writestr("[EB-1] Клиент/2. Статьи/article.pdf", pdf)
        z.writestr("__MACOSX/[EB-1] Клиент/._Диплом.pdf", b"junk")
        z.writestr("[EB-1] Клиент/.DS_Store", b"junk")
        z.writestr("[EB-1] Клиент/run.exe", b"MZ")
        z.writestr("../../escape.pdf", pdf)                                  # cannot leave the case folder
    r = client.post(f"/api/cases/{cid}/docs", files=[("files", ("drive.zip", buf.getvalue(), "application/zip"))])
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["saved"] == 2 and any(x.endswith("run.exe") for x in j["skipped"])   # '../' entries are dropped
    from exhibit_builder.web import app as web
    docs = web.case_path(cid) / "docs"
    found = sorted(str(p.relative_to(docs)) for p in docs.rglob("*") if p.is_file())
    assert found == ["[EB-1] Клиент/1. Награды/Диплом.pdf", "[EB-1] Клиент/2. Статьи/article.pdf"]
    assert not (web.case_path(cid).parent / "escape.pdf").exists() and not list((web.case_path(cid) / "incoming").glob("*"))
    bad = client.post(f"/api/cases/{cid}/docs", files=[("files", ("broken.zip", b"not a zip", "application/zip"))])
    assert bad.status_code == 400


def test_building_while_the_browser_asks_for_page_pictures_does_not_kill_the_server(client):
    """The browser fetches page pictures while a package is being built. The PDF library may not be used by
    two threads at once (the server crashed with a segmentation fault); the build runs in its own process."""
    from concurrent.futures import ThreadPoolExecutor
    cid = make_case(client)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    files = [f["file"] for e in a["exhibits"] for f in e["files"]]
    assert files

    def look(i):
        r = client.get(f"/api/cases/{cid}/preview", params={"path": files[i % len(files)], "page": 1, "w": 600})
        return r.status_code

    with ThreadPoolExecutor(8) as pool:
        build = pool.submit(lambda: client.post(f"/api/cases/{cid}/build"))
        codes = [f.result() for f in [pool.submit(look, i) for i in range(60)]]
        r = build.result()
    assert r.status_code == 200 and r.json()["pages"] > 0
    assert set(codes) == {200}
    assert client.get("/api/me").status_code == 200                  # the server is still alive


def test_build_progress_is_reported(tmp_path):
    """The assembler reports progress that starts at zero with a positive total, so the page can show time left."""
    from exhibit_builder.assembler import build_package
    from exhibit_builder.models import ExhibitList
    from exhibit_builder.matcher import MatchResult
    seen = []
    build_package(ExhibitList(entries=[]), MatchResult(), str(tmp_path / "o.pdf"), True,
                  progress=lambda d, t: seen.append((d, t)))
    assert seen and seen[0][0] == 0 and seen[0][1] > 0


def test_manual_order_inside_an_exhibit_is_kept_and_logged(client):
    cid = make_case(client)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    foreign = next(x["file"] for x in a["excluded"] if x["code"] == "FOREIGN_NAME")
    client.post(f"/api/cases/{cid}/override", json={"file": foreign, "action": "assign", "exhibit_id": "1"})
    names = lambda: [f["file"] for f in next(e for e in client.get(f"/api/cases/{cid}/analysis").json()["exhibits"] if e["id"] == "1")["files"]]
    first = names()
    assert len(first) >= 2
    r = client.post(f"/api/cases/{cid}/order", json={"exhibit_id": "1", "files": list(reversed(first))})
    assert r.status_code == 200
    assert names() == list(reversed(first))                     # same kind of file: the person's order wins
    client.post(f"/api/cases/{cid}/order", json={"exhibit_id": "1", "files": first})
    assert names() == first


def test_translation_stays_after_its_original_whatever_the_order(client):
    cid = make_case(client)
    ex2 = next(e for e in client.get(f"/api/cases/{cid}/analysis").json()["exhibits"] if e["id"] == "2")
    files = [f["file"] for f in ex2["files"]]
    client.post(f"/api/cases/{cid}/order", json={"exhibit_id": "2", "files": list(reversed(files))})
    ex2 = next(e for e in client.get(f"/api/cases/{cid}/analysis").json()["exhibits"] if e["id"] == "2")
    assert [f["role"] for f in ex2["files"]] == ["original", "translation"]


def test_only_a_lawyer_approves_and_only_when_nothing_is_open(client):
    from exhibit_builder.web import auth
    cid = make_case(client)
    assert client.post(f"/api/cases/{cid}/approve").status_code == 403           # an administrator cannot
    assert client.get(f"/api/cases/{cid}/analysis").json()["approval"]["can_approve"] is False
    auth.create_user("lawyer@firm.test", "Lawyer", "correct horse battery 2", ["lawyer"])
    client.post("/api/logout")
    assert client.post("/api/login", json={"email": "lawyer@firm.test", "password": "correct horse battery 2"}).status_code == 200
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert a["approval"]["can_approve"] and not a["approval"]["approved"]
    assert client.post(f"/api/cases/{cid}/approve").status_code == 409          # critical problems remain


def test_approval_is_withdrawn_by_any_later_change():
    from exhibit_builder import approval
    rec = {"fingerprint": "abc", "by": "l@firm.test", "by_name": "Lawyer", "at": 1}
    assert approval.state(rec, "abc")["approved"] is True
    s = approval.state(rec, "other")
    assert s["approved"] is False and s["stale"] is True
    assert approval.state(None, "abc") == {"approved": False, "stale": False}


def test_clean_case_needs_a_lawyer_for_the_final_package(client):
    """Nothing open: still a DRAFT until a lawyer approves; any later change takes the approval back."""
    import fitz
    from exhibit_builder.web import auth

    def pdf(text, pages=1):
        d = fitz.open()
        for i in range(pages):
            d.new_page().insert_text((72, 72), text + ("" if pages == 1 else " p%d" % (i + 1)))
        return d.tobytes()
    cid = client.post("/api/cases", json={"name": "Clean case"}).json()["id"]
    lst = ("EXHIBIT LIST — Ivanova, Anna — O-1B\n\nExhibit 1 Passport of the beneficiary\n"
           "Exhibit 2 Letter of recommendation from John Carter\n").encode()
    assert client.post(f"/api/cases/{cid}/list", files={"file": ("list.txt", lst)}).status_code == 200
    files = [("files", ("docs/a1.pdf", pdf("PASSPORT Surname: IVANOVA Given names: ANNA"), "application/pdf")),
             ("files", ("docs/zz.pdf", pdf("LETTER OF RECOMMENDATION Written by John Carter About Anna Ivanova", 3), "application/pdf"))]
    client.post(f"/api/cases/{cid}/docs", files=files)
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert a["summary"]["final_possible"]
    assert client.post(f"/api/cases/{cid}/build").json()["draft"] is True            # not approved yet
    auth.create_user("lawyer@firm.test", "Lawyer", "correct horse battery 2", ["lawyer"])
    client.post("/api/logout")
    client.post("/api/login", json={"email": "lawyer@firm.test", "password": "correct horse battery 2"})
    assert client.post(f"/api/cases/{cid}/approve").status_code == 200
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert a["approval"]["approved"] and a["approval"]["by"] == "Lawyer"
    r = client.post(f"/api/cases/{cid}/build").json()
    assert r["draft"] is False and r["file"] == "Exhibit_Package.pdf"
    # a change after approval (a file left out) withdraws it
    f = a["exhibits"][0]["files"][0]["file"]
    client.post(f"/api/cases/{cid}/override", json={"file": f, "action": "exclude"})
    a = client.get(f"/api/cases/{cid}/analysis").json()
    assert a["approval"]["approved"] is False and a["approval"]["stale"] is True
    assert client.post(f"/api/cases/{cid}/build").json()["draft"] is True
    # the withdrawal is a separate act of the lawyer
    client.post(f"/api/cases/{cid}/override", json={"file": f, "action": "reset"})
    assert client.get(f"/api/cases/{cid}/analysis").json()["approval"]["approved"] is True   # same arrangement again
    assert client.delete(f"/api/cases/{cid}/approve").status_code == 200
    assert client.get(f"/api/cases/{cid}/analysis").json()["approval"]["approved"] is False


def test_rfe_case_builds_with_rfe_numbers_and_gives_word_list(client):
    import fitz
    cid = client.post("/api/cases", json={"name": "RFE response", "rfe": True}).json()["id"]
    with open(DATA / "Exhibit_List.docx", "rb") as f:
        client.post(f"/api/cases/{cid}/list", files={"file": ("Exhibit_List.docx", f)})
    files = [("files", ("Client_Folder/" + p.name, p.read_bytes(), "application/pdf"))
             for p in sorted((DATA / "Client_Folder").glob("*.pdf"))]
    client.post(f"/api/cases/{cid}/docs", files=files)
    assert client.get(f"/api/cases/{cid}/analysis").json()["case"]["rfe"] is True
    r = client.post(f"/api/cases/{cid}/build").json()
    assert r["file"].startswith("RFE_Package") and len(r["parts"]) == 1
    pdf = fitz.open(stream=client.get(f"/api/cases/{cid}/package").content, filetype="pdf")
    text = " ".join(p.get_text().replace("\xa0", " ").replace("\xad", "-") for p in pdf)
    assert "Exhibit RFE-1" in text and "Exhibit 1 " not in text
    d = client.get(f"/api/cases/{cid}/exhibit-list")
    assert d.status_code == 200 and d.content[:2] == b"PK"                       # a .docx is a zip
    assert client.get(f"/api/cases/{cid}/package?part=9").status_code == 404


def test_build_in_parts_over_the_web(client):
    cid = make_case(client)
    r = client.post(f"/api/cases/{cid}/build?max_mb=0.0001").json()           # a limit nothing can meet
    assert len(r["parts"]) >= 2 and r["oversized"]
    assert client.get(f"/api/cases/{cid}/package?part=2").status_code == 200


def test_a_crashed_build_process_is_repeated_once(monkeypatch):
    from exhibit_builder.web import app as web
    calls = []

    def fake(*a):
        calls.append(1)
        return ("died", -11) if len(calls) == 1 else ("ok", "RESULT")
    monkeypatch.setattr(web, "_build_once", fake)
    assert web.run_build_in_process(None, None, "x", True, None, "c") == "RESULT" and len(calls) == 2
    calls.clear()
    monkeypatch.setattr(web, "_build_once", lambda *a: ("died", -11))
    import pytest
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        web.run_build_in_process(None, None, "x", True, None, "c")


def test_requests_for_a_foreign_host_name_are_refused(client):
    assert client.get("/api/me", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/api/me", headers={"host": "evil.example:8765"}).status_code == 400
    for ok in ("127.0.0.1:8765", "localhost:8765", "testserver"):
        assert client.get("/api/me", headers={"host": ok}).status_code == 200


def test_old_pickle_cache_is_never_loaded_and_is_removed(client):
    """A planted index.pkl must not run: the cache is JSON now."""
    import pickle
    from exhibit_builder.web import app as web
    cid = make_case(client)
    case = web.case_path(cid)
    marker = case / "planted_ran"

    class Evil:
        def __reduce__(self):
            return (marker.write_text, ("code ran",))
    (case / "index.pkl").write_bytes(pickle.dumps(Evil()))
    web._index_cache.clear()
    client.get(f"/api/cases/{cid}/analysis")                   # reads the folder, saves the JSON cache
    import time
    time.sleep(1)
    client.get(f"/api/cases/{cid}/analysis")
    assert not marker.exists()
    assert (case / web.INDEX_FILE).exists() and not (case / "index.pkl").exists()


def test_a_failed_build_shows_a_reference_not_the_internal_error(monkeypatch):
    from fastapi import HTTPException
    from exhibit_builder.web import app as web
    monkeypatch.setattr(web, "_build_once", lambda *a: ("error", "FileNotFoundError: /Users/someone/secret/path.pdf"))
    with __import__("pytest").raises(HTTPException) as e:
        web.run_build_in_process(None, None, "x", True, None, "c")
    assert "reference" in e.value.detail and "/Users/someone" not in e.value.detail
