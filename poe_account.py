"""
poe_account.py - Official Path of Exile account connection (OAuth 2.1 + PKCE).

What the official API supports today (verified against
https://www.pathofexile.com/developer/docs, December 2026):

* Desktop apps must be registered by GGG as a **public client** and use the
  Authorization Code grant with PKCE and a local loopback redirect such as
  ``http://127.0.0.1:<port>/callback``.  Access tokens last 10 hours,
  refresh tokens 7 days.  Passwords are never seen by the app: the user signs
  in on pathofexile.com in their own browser.
* GGG's developer page currently says: "We are currently unable to process
  new applications."  Without a client id issued by GGG nobody can sign in,
  so the client id (and its registered redirect URI) is a setting.  The app
  explains this instead of faking a connection.
* PoE2-capable account endpoints: ``GET /profile`` (account:profile),
  ``GET /account/leagues/poe2`` (account:leagues), ``GET /character/poe2``
  (account:characters).
* ``GET /stash/<realm>/<league>`` (account:stashes) is documented as
  **PoE1 only**.  The stash client below implements the documented request
  and response format, but it is switched off for PoE2 and only requested
  when the user explicitly enables it after GGG adds PoE2 support.  Until
  then the Currency Stash Tab is imported from a screenshot (stash_scanner).

Tokens are encrypted with Windows DPAPI (secure_store) and kept in the local
database; they are never logged, shown or sent anywhere except
pathofexile.com.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import logging
import secrets
import socket
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from typing import Callable, Optional

import requests

import secure_store
from official_market import USER_AGENT

AUTHORIZE_URL = "https://www.pathofexile.com/oauth/authorize"
TOKEN_URL = "https://www.pathofexile.com/oauth/token"
API_BASE = "https://api.pathofexile.com"
MANAGE_APPS_URL = "https://www.pathofexile.com/my-account/applications"
DEVELOPER_DOCS_URL = "https://www.pathofexile.com/developer/docs"
DEFAULT_REDIRECT = "http://127.0.0.1:8765/callback"
BASE_SCOPES = ("account:profile", "account:leagues")
STASH_SCOPE = "account:stashes"
REALM = "poe2"
CURRENCY_TAB_TYPES = ("CurrencyStash",)
REFRESH_MARGIN_S = 120
LOGIN_TIMEOUT_S = 300

log = logging.getLogger("poe_account")


class AuthError(Exception):
    """Sign-in failed or was cancelled."""


class NotConfigured(AuthError):
    """No GGG-issued client id is configured."""


class TokenExpired(AuthError):
    """Access and refresh tokens are no longer valid: the user must reconnect."""


class NotSupported(Exception):
    """The official API does not offer this for Path of Exile 2."""


class ApiRateLimited(Exception):
    def __init__(self, wait: float):
        super().__init__(f"pathofexile.com rate limit: retry in {wait:.0f}s")
        self.wait = wait


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str = ""
    scope: str = ""
    access_expires_at: float = 0.0
    refresh_expires_at: float = 0.0
    username: str = ""
    sub: str = ""

    @classmethod
    def from_response(cls, d: dict, prev: Optional["TokenSet"] = None) -> "TokenSet":
        now = time.time()
        expires_in = float(d.get("expires_in") or 36000)
        refresh = d.get("refresh_token") or (prev.refresh_token if prev else "")
        # A refreshed token keeps the original refresh expiry (documented).
        if prev and prev.refresh_expires_at:
            r_exp = prev.refresh_expires_at
        else:
            r_exp = now + 7 * 86400 if refresh else 0.0
        return cls(
            access_token=d["access_token"],
            refresh_token=refresh,
            scope=d.get("scope") or (prev.scope if prev else ""),
            access_expires_at=now + expires_in,
            refresh_expires_at=r_exp,
            username=d.get("username") or (prev.username if prev else ""),
            sub=d.get("sub") or (prev.sub if prev else ""),
        )

    def to_json(self) -> bytes:
        return json.dumps(self.__dict__).encode("utf-8")

    @classmethod
    def from_json(cls, b: bytes) -> "TokenSet":
        return cls(**json.loads(b.decode("utf-8")))

    @property
    def access_valid(self) -> bool:
        return bool(self.access_token) and time.time() < self.access_expires_at - REFRESH_MARGIN_S

    @property
    def refresh_valid(self) -> bool:
        return bool(self.refresh_token) and (not self.refresh_expires_at or time.time() < self.refresh_expires_at)


@dataclass
class AccountConfig:
    client_id: str = ""
    redirect_uri: str = DEFAULT_REDIRECT
    enable_poe2_stash_api: bool = False   # only once GGG documents PoE2 stash support

    @property
    def scopes(self) -> tuple:
        return BASE_SCOPES + ((STASH_SCOPE,) if self.enable_poe2_stash_api else ())


def _pkce_pair() -> tuple:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: dict = {}
    expected_path = "/callback"

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != self.expected_path:
            self.send_response(404)
            self.end_headers()
            return
        q = dict(urllib.parse.parse_qsl(parsed.query))
        type(self).result.update(q)
        ok = "code" in q
        body = ("<h2>Path of Exile account connected.</h2><p>You can close this tab and return to the app.</p>"
                if ok else f"<h2>Sign-in was not completed.</h2><p>{q.get('error_description') or q.get('error', '')}</p>")
        data = f"<html><body style='font-family:sans-serif;background:#0e0c0a;color:#e8dcc2'>{body}</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(data.encode("utf-8"))

    def log_message(self, *args):  # keep codes out of logs
        return


class PoEAccount:
    """Connection state + authenticated API calls.  Thread-safe."""

    def __init__(self, db, config: AccountConfig, session=None):
        self.db = db
        self.config = config
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self._lock = threading.RLock()
        self._tokens: Optional[TokenSet] = None
        self.account: Optional[dict] = None
        self._blocked_until = 0.0
        self._load()

    # -- persistence --------------------------------------------------------------
    def _load(self) -> None:
        try:
            acc = self.db.active_account()
            if not acc:
                return
            row = self.db.load_token_blob(acc["id"])
            if not row:
                return
            self._tokens = TokenSet.from_json(secure_store.unprotect(bytes(row["token_blob"]), row["protection"]))
            self.account = acc
        except Exception as exc:
            log.warning("Stored account could not be loaded: %s", exc)
            self._tokens = None

    def _save(self) -> None:
        if not (self._tokens and self.account):
            return
        blob, prot = secure_store.protect(self._tokens.to_json())
        self.db.save_token_blob(self.account["id"], blob, prot,
                                self._tokens.access_expires_at, self._tokens.refresh_expires_at)

    # -- status ---------------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool((self.config.client_id or "").strip())

    def status(self) -> dict:
        with self._lock:
            if not self.account or not self._tokens:
                return {"state": "disconnected", "text": "Not connected"}
            if self._tokens.access_valid:
                return {"state": "connected", "text": f"Connected as {self.account['account_name']}",
                        "account": self.account["account_name"]}
            if self._tokens.refresh_valid:
                return {"state": "connected", "text": f"Connected as {self.account['account_name']} (token will refresh)",
                        "account": self.account["account_name"]}
            return {"state": "expired", "text": "Session expired - reconnect", "account": self.account["account_name"]}

    # -- sign-in ------------------------------------------------------------------------
    def connect(self, open_browser: Callable[[str], object] = webbrowser.open,
                timeout_s: float = LOGIN_TIMEOUT_S) -> dict:
        """Run the browser sign-in.  Blocks (call from a worker thread)."""
        if not self.configured:
            raise NotConfigured(
                "No Path of Exile client id is set. GGG issues these to registered apps; their developer page "
                "currently says it cannot process new applications.")
        redirect = urllib.parse.urlparse(self.config.redirect_uri)
        if redirect.scheme != "http" or redirect.hostname not in ("127.0.0.1", "localhost") or not redirect.port:
            raise AuthError("The redirect URI must be a local address such as http://127.0.0.1:8765/callback")
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)

        handler = type("Handler", (_CallbackHandler,), {"result": {}, "expected_path": redirect.path or "/"})
        try:
            server = http.server.HTTPServer((redirect.hostname, redirect.port), handler)
        except OSError as exc:
            raise AuthError(f"Port {redirect.port} is busy ({exc}). Close the other program and try again.")
        server.timeout = 1.0
        params = {
            "client_id": self.config.client_id.strip(),
            "response_type": "code",
            "scope": " ".join(self.config.scopes),
            "state": state,
            "redirect_uri": self.config.redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        open_browser(f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}")
        deadline = time.time() + timeout_s
        try:
            while time.time() < deadline and not handler.result:
                server.handle_request()
        finally:
            server.server_close()
        res = handler.result
        if not res:
            raise AuthError("Sign-in timed out. Press Connect to try again.")
        if res.get("error"):
            raise AuthError(f"Sign-in refused: {res.get('error_description') or res['error']}")
        if not secrets.compare_digest(res.get("state", ""), state):
            raise AuthError("Sign-in response did not match this request (state mismatch); ignored for safety.")
        # Codes expire after 30 seconds: exchange immediately.
        data = self._token_request({
            "client_id": self.config.client_id.strip(),
            "grant_type": "authorization_code",
            "code": res.get("code", ""),
            "redirect_uri": self.config.redirect_uri,
            "scope": " ".join(self.config.scopes),
            "code_verifier": verifier,
        })
        tokens = TokenSet.from_response(data)
        with self._lock:
            self._tokens = tokens
            profile = self._api_get("/profile")
            name = profile.get("name") or tokens.username or "PoE account"
            acc_id = self.db.upsert_account(name, REALM, profile.get("uuid") or tokens.sub, tokens.scope)
            self.account = {"id": acc_id, "account_name": name, "realm": REALM}
            self._save()
        return self.status()

    def disconnect(self) -> None:
        """Forget tokens locally.  Revoking at GGG is done on their applications page."""
        with self._lock:
            if self.account:
                self.db.delete_tokens(self.account["id"])
            self._tokens = None
            self.account = None

    # -- tokens ---------------------------------------------------------------------------
    def _token_request(self, form: dict) -> dict:
        try:
            r = self.session.post(TOKEN_URL, data=form, timeout=20)
        except requests.RequestException as exc:
            raise AuthError(f"Could not reach pathofexile.com: {exc}")
        if r.status_code in (400, 401):
            try:
                err = r.json()
            except ValueError:
                err = {}
            if err.get("error") == "invalid_grant":
                raise TokenExpired("Your Path of Exile sign-in has expired. Reconnect your account.")
            raise AuthError(f"Sign-in failed: {err.get('error_description') or err.get('error') or r.status_code}")
        r.raise_for_status()
        data = r.json()
        if "access_token" not in data:
            raise AuthError("pathofexile.com returned no access token")
        return data

    def _ensure_token(self) -> str:
        with self._lock:
            t = self._tokens
            if not t:
                raise TokenExpired("Not connected")
            if t.access_valid:
                return t.access_token
            if not t.refresh_valid:
                if self.account:
                    self.db.set_account_status(self.account["id"], "expired")
                raise TokenExpired("Your Path of Exile sign-in has expired. Reconnect your account.")
            data = self._token_request({
                "client_id": self.config.client_id.strip(),
                "grant_type": "refresh_token",
                "refresh_token": t.refresh_token,
            })
            self._tokens = TokenSet.from_response(data, prev=t)
            self._save()
            return self._tokens.access_token

    # -- API --------------------------------------------------------------------------------
    def _api_get(self, path: str) -> dict:
        if time.time() < self._blocked_until:
            raise ApiRateLimited(self._blocked_until - time.time())
        token = self._tokens.access_token if self._tokens else ""
        if not (self._tokens and self._tokens.access_valid):
            token = self._ensure_token()
        r = self.session.get(f"{API_BASE}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=20)
        if r.status_code == 429:
            wait = float(r.headers.get("Retry-After") or 60)
            self._blocked_until = time.time() + wait
            raise ApiRateLimited(wait)
        if r.status_code == 401:
            # one refresh attempt, then give up cleanly
            with self._lock:
                if self._tokens:
                    self._tokens.access_expires_at = 0
            token = self._ensure_token()
            r = self.session.get(f"{API_BASE}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=20)
            if r.status_code == 401:
                raise TokenExpired("pathofexile.com rejected the sign-in. Reconnect your account.")
        if r.status_code == 403:
            raise NotSupported("Your sign-in does not include permission for this data.")
        r.raise_for_status()
        return r.json()

    def leagues(self) -> list:
        """PoE2 leagues the account plays in (account:leagues)."""
        data = self._api_get(f"/account/leagues/{REALM}")
        return [lg.get("id") for lg in data.get("leagues", []) if lg.get("id")]

    # -- stash (PoE1-only today) -------------------------------------------------------------
    def stash_supported(self) -> bool:
        return bool(self.config.enable_poe2_stash_api) and STASH_SCOPE in (self._tokens.scope if self._tokens else "")

    def find_currency_tab(self, league: str) -> dict:
        """Locate the Currency Stash Tab automatically (documented list-stashes call)."""
        if not self.stash_supported():
            raise NotSupported(
                "GGG's stash API is documented as Path of Exile 1 only, so the Currency Stash Tab can't be read "
                "from your account yet. Paste a screenshot of the tab instead.")
        data = self._api_get(f"/stash/{REALM}/{urllib.parse.quote(league)}")
        for tab in data.get("stashes", []):
            if tab.get("type") in CURRENCY_TAB_TYPES:
                return tab
        raise NotSupported("No Currency Stash Tab was found in this league.")

    def fetch_currency_tab(self, league: str, tab: Optional[dict] = None) -> dict:
        tab = tab or self.find_currency_tab(league)
        data = self._api_get(f"/stash/{REALM}/{urllib.parse.quote(league)}/{urllib.parse.quote(tab['id'])}")
        return data.get("stash") or data


def stash_items_to_holdings(stash: dict, names_to_ids: dict) -> tuple:
    """Map a documented stash response to ({currency_id: qty}, {id: metadata}, unknown_names)."""
    holdings: dict = {}
    meta: dict = {}
    unknown = []
    items = list(stash.get("items") or [])
    for child in stash.get("children") or []:
        items += child.get("items") or []
    for it in items:
        name = it.get("typeLine") or it.get("baseType") or it.get("name") or ""
        cid = names_to_ids.get(name.casefold())
        qty = int(it.get("stackSize") or 1)
        if not cid:
            unknown.append(name)
            continue
        holdings[cid] = holdings.get(cid, 0) + qty
        meta[cid] = {"stack_size": it.get("stackSize"), "max_stack_size": it.get("maxStackSize"),
                     "icon": it.get("icon"), "item_id": it.get("id"), "name": name}
    return holdings, meta, unknown


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False
