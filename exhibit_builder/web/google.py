"""Sign-in with a Google account (OpenID Connect, authorization-code flow with PKCE).

Free: Google charges nothing for sign-in. The firm creates one "OAuth client" in its own Google Cloud
project (see INSTRUCTIONS below) and puts its id and secret into `data/google.json` or into the
environment. Nobody is registered by signing in: only people whom an administrator has already
added (Users screen) can enter, with the same roles and case access as with a password.

The id token is taken straight from Google's token endpoint over TLS (OpenID Connect Core 3.1.3.7 allows
trusting it then); its issuer, audience, expiry, nonce and verified e-mail are still checked.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlencode

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
STATE_SECONDS = 600
INSTRUCTIONS = """\
1. console.cloud.google.com: create a project (free), then 'APIs & Services' > 'OAuth consent screen':
   user type 'Internal' for a Google Workspace firm (only your own people can sign in), otherwise 'External'.
2. 'Credentials' > 'Create credentials' > 'OAuth client ID' > 'Web application'.
   Authorised redirect URI: {redirect}
3. Put the client id and secret into data/google.json:
   {{"client_id": "...apps.googleusercontent.com", "client_secret": "...", "allowed_domain": "yourfirm.com"}}
   (allowed_domain is optional: only addresses of that Google Workspace domain may sign in)."""

_pending: Dict[str, dict] = {}        # state -> {verifier, nonce, until}; one server process keeps them


class GoogleError(Exception):
    """Sign-in with Google failed; the message is safe to show and to write to the log."""


def config(data_dir: Path) -> Optional[dict]:
    """{client_id, client_secret, allowed_domain, base_url} or None when Google sign-in is not set up."""
    cfg = {}
    f = Path(data_dir) / "google.json"
    if f.exists():
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
    cid = os.environ.get("GOOGLE_CLIENT_ID") or cfg.get("client_id")
    secret = os.environ.get("GOOGLE_CLIENT_SECRET") or cfg.get("client_secret")
    if not cid or not secret:
        return None
    base = (os.environ.get("EB_BASE_URL") or cfg.get("base_url") or "http://127.0.0.1:8765").rstrip("/")
    domain = (os.environ.get("GOOGLE_ALLOWED_DOMAIN") or cfg.get("allowed_domain") or "").strip().lower()
    return {"client_id": cid, "client_secret": secret, "allowed_domain": domain, "base_url": base}


def redirect_uri(cfg: dict) -> str:
    return cfg["base_url"] + "/api/auth/google/callback"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def start(cfg: dict) -> tuple:
    """(address to send the browser to, state to keep in a cookie)."""
    now = time.time()
    for k in [k for k, v in _pending.items() if v["until"] < now]:
        _pending.pop(k, None)
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    _pending[state] = {"verifier": verifier, "nonce": nonce, "until": now + STATE_SECONDS}
    q = {"client_id": cfg["client_id"], "redirect_uri": redirect_uri(cfg), "response_type": "code",
         "scope": "openid email profile", "state": state, "nonce": nonce, "prompt": "select_account",
         "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    if cfg["allowed_domain"]:
        q["hd"] = cfg["allowed_domain"]
    return AUTH_URL + "?" + urlencode(q), state


def take_pending(state: str) -> dict:
    p = _pending.pop(state or "", None)
    if not p or p["until"] < time.time():
        raise GoogleError("the sign-in attempt expired or is unknown; start again")
    return p


def token_request(cfg: dict, code: str, verifier: str) -> dict:
    return {"code": code, "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
            "redirect_uri": redirect_uri(cfg), "grant_type": "authorization_code", "code_verifier": verifier}


def exchange(cfg: dict, code: str, verifier: str) -> str:
    """Trades the one-time code for the id token (server to Google, over TLS)."""
    import httpx
    try:
        r = httpx.post(TOKEN_URL, data=token_request(cfg, code, verifier), timeout=15)
    except httpx.HTTPError:
        raise GoogleError("Google could not be reached")
    if r.status_code != 200:
        raise GoogleError("Google refused the sign-in code")
    tok = r.json().get("id_token")
    if not tok:
        raise GoogleError("Google sent no identity")
    return tok


def check_id_token(token: str, cfg: dict, nonce: str, now: Optional[float] = None) -> dict:
    """Claims of the id token when they are right; GoogleError otherwise."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise GoogleError("the identity from Google is unreadable")
    if claims.get("iss") not in ISSUERS:
        raise GoogleError("the identity is not from Google")
    aud = claims.get("aud")
    if aud != cfg["client_id"] and not (isinstance(aud, list) and cfg["client_id"] in aud):
        raise GoogleError("the identity was issued for another application")
    if float(claims.get("exp", 0)) < (now or time.time()):
        raise GoogleError("the identity has expired")
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise GoogleError("the identity does not belong to this sign-in")
    email = str(claims.get("email", "")).strip().lower()
    if not email or claims.get("email_verified") not in (True, "true"):
        raise GoogleError("the Google address is not verified")
    if cfg["allowed_domain"] and str(claims.get("hd", "")).lower() != cfg["allowed_domain"]:
        raise GoogleError("this Google account is not from the firm's domain")
    claims["email"] = email
    return claims
