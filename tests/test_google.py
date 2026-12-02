"""Sign-in with Google, tested against a stand-in for Google (no network, no real account)."""
import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

CID = "1234567890-test.apps.googleusercontent.com"


def jwt(claims):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return b({"alg": "RS256"}) + "." + b(claims) + ".sig"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EXHIBIT_DATA", str(tmp_path))
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("GOOGLE_ALLOWED_DOMAIN", raising=False)
    from exhibit_builder.web import app as web, auth, google
    web._fails.clear()
    google._pending.clear()
    auth.create_user("anna@firm.test", "Anna", "correct horse battery", ["lawyer"])
    return web, auth, google, tmp_path


def configure(tmp_path, **extra):
    (tmp_path / "google.json").write_text(json.dumps({"client_id": CID, "client_secret": "s3cret", **extra}))


def good_claims(nonce_, **kw):
    c = {"iss": "https://accounts.google.com", "aud": CID, "exp": time.time() + 3000, "nonce": nonce_,
         "email": "Anna@Firm.test", "email_verified": True, "hd": "firm.test"}
    c.update(kw)
    return c


def begin(client):
    r = client.get("/api/auth/google/start", follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    return q, q["state"][0]


def test_button_only_when_google_is_set_up(env):
    web, auth, google, tmp = env
    c = TestClient(web.app)
    assert c.get("/api/me").json()["google"] is False
    assert c.get("/api/auth/google/start", follow_redirects=False).status_code == 404
    configure(tmp)
    assert c.get("/api/me").json()["google"] is True


def test_start_sends_pkce_state_and_nonce_and_never_the_secret(env):
    web, auth, google, tmp = env
    configure(tmp, allowed_domain="firm.test")
    c = TestClient(web.app)
    r = c.get("/api/auth/google/start", follow_redirects=False)
    loc = r.headers["location"]
    q = parse_qs(urlparse(loc).query)
    assert loc.startswith("https://accounts.google.com/") and "s3cret" not in loc
    assert q["client_id"] == [CID] and q["code_challenge_method"] == ["S256"] and q["hd"] == ["firm.test"]
    assert q["redirect_uri"] == ["http://127.0.0.1:8765/api/auth/google/callback"]
    assert q["state"][0] in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]


def test_an_added_person_signs_in_and_gets_a_session(env, monkeypatch):
    web, auth, google, tmp = env
    configure(tmp)
    c = TestClient(web.app)
    q, state = begin(c)
    nonce = google._pending[state]["nonce"]
    monkeypatch.setattr(google, "exchange", lambda cfg, code, verifier: jwt(good_claims(nonce)))
    r = c.get("/api/auth/google/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    me = c.get("/api/me").json()["user"]
    assert me["email"] == "anna@firm.test" and me["roles"] == ["lawyer"]      # same roles as with a password
    log = c.get("/api/audit").json()
    assert any(x["action"] == "login" and x["detail"].get("via") == "google" for x in log)


def test_nobody_is_registered_by_signing_in(env, monkeypatch):
    web, auth, google, tmp = env
    configure(tmp)
    c = TestClient(web.app)
    q, state = begin(c)
    nonce = google._pending[state]["nonce"]
    monkeypatch.setattr(google, "exchange", lambda *a: jwt(good_claims(nonce, email="stranger@gmail.com")))
    r = c.get("/api/auth/google/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert r.headers["location"] == "/?login_error=not_registered"
    assert c.get("/api/me").json()["user"] is None


def test_a_switched_off_person_cannot_enter(env, monkeypatch):
    web, auth, google, tmp = env
    configure(tmp)
    auth.update_user(auth.active_user_by_email("anna@firm.test").id, active=False)
    c = TestClient(web.app)
    q, state = begin(c)
    nonce = google._pending[state]["nonce"]
    monkeypatch.setattr(google, "exchange", lambda *a: jwt(good_claims(nonce)))
    r = c.get("/api/auth/google/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert "not_registered" in r.headers["location"] and c.get("/api/me").json()["user"] is None


def test_answer_must_come_back_to_the_browser_that_started_and_only_once(env, monkeypatch):
    web, auth, google, tmp = env
    configure(tmp)
    c = TestClient(web.app)
    q, state = begin(c)
    nonce = google._pending[state]["nonce"]
    monkeypatch.setattr(google, "exchange", lambda *a: jwt(good_claims(nonce)))
    other = TestClient(web.app)                              # a link planted in somebody else's browser
    r = other.get("/api/auth/google/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert r.headers["location"] == "/?login_error=google" and other.get("/api/me").json()["user"] is None
    ok = c.get("/api/auth/google/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert ok.headers["location"] == "/"
    c2 = TestClient(web.app)
    c2.cookies.set("eb_oidc", state, path="/api/auth/google")
    again = c2.get("/api/auth/google/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert again.headers["location"] == "/?login_error=google"       # the same answer cannot be used twice


@pytest.mark.parametrize("change,why", [
    ({"aud": "someone-else"}, "another application"),
    ({"iss": "https://evil.example"}, "not from Google"),
    ({"exp": 1}, "expired"),
    ({"nonce": "wrong"}, "does not belong"),
    ({"email_verified": False}, "not verified"),
    ({"hd": "other.com"}, "domain"),
])
def test_id_token_checks(env, change, why):
    web, auth, google, tmp = env
    cfg = {"client_id": CID, "client_secret": "x", "allowed_domain": "firm.test", "base_url": "http://x"}
    assert google.check_id_token(jwt(good_claims("n")), cfg, "n")["email"] == "anna@firm.test"
    with pytest.raises(google.GoogleError, match=why):
        google.check_id_token(jwt(good_claims("n", **change)), cfg, "n")
