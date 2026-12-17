"""Sign in with ChatGPT: run Sine on the user's ChatGPT plan.

OpenAI's official flow for open-source apps (https://developers.openai.com/siwc/token-sharing-open-source):
the first sign-in registers Sine as the user's own agent (client_id=dynamic_agent_client) and returns an issued
client ID that later sign-ins reuse. Tokens live in %APPDATA%/sine/chatgpt.json; requests go to the public
Responses API with the access token.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import jwt

from . import config
from .loopback import Loopback, pkce, random_token

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
REVOKE_URL = f"{ISSUER}/api/accounts/oauth/revoke"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
CALLBACK_PATH = "/auth/callback"
CALLBACK_PORTS = (1455, 1457, 0)  # only the port may vary between sign-ins
USAGE_URL = "https://chatgpt.com/settings/usage"
CRED_PATH = config.CONFIG_DIR / "chatgpt.json"
REFRESH_MARGIN = 300  # refresh this many seconds before the access token expires
DEAD_REFRESH = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
                "refresh_token_invalidated", "refresh_token_reused"}

_lock = threading.RLock()  # one refresh / write at a time: refresh tokens rotate
_jwks = jwt.PyJWKClient(JWKS_URL, cache_keys=True)


class SignInError(Exception):
    pass


class NotSignedIn(Exception):
    pass


# ------------------------------------------------------------------ storage
def _load() -> dict:
    try:
        data = json.loads(CRED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("accounts", {})
    if "host_id" not in data:  # stable per install, chosen before the first sign-in
        data["host_id"] = f"urn:uuid:{uuid.uuid4()}"
        _save(data)
    return data


def _save(data: dict) -> None:
    CRED_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CRED_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, CRED_PATH)


def account() -> dict | None:
    """The active account's record (without guaranteeing its tokens are still valid)."""
    with _lock:
        data = _load()
        return data["accounts"].get(data.get("active", ""))


def signed_in() -> bool:
    rec = account()
    return bool(rec and rec.get("refresh_token") and PLAN_SCOPE in rec.get("scopes", []))


# ------------------------------------------------------------------ token endpoint
def _form_post(url: str, fields: dict) -> dict:
    req = urllib.request.Request(url, urllib.parse.urlencode(fields).encode(),
                                 {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
        except ValueError:
            err = {}
        if isinstance(err.get("error"), dict):  # {"error": {"code": ..., "message": ...}}
            err = {"error": err["error"].get("code"), "error_description": err["error"].get("message")}
        err.setdefault("error", f"http_{e.code}")
        err["status"] = e.code
        return err


def _store_tokens(rec: dict, tok: dict) -> None:
    rec["access_token"] = tok["access_token"]
    rec["expires_at"] = time.time() + int(tok.get("expires_in", 3600))
    if tok.get("refresh_token"):
        rec["refresh_token"] = tok["refresh_token"]
    if tok.get("scope"):
        rec["scopes"] = tok["scope"].split()
    if tok.get("id_token"):
        rec["id_token"] = tok["id_token"]
    rec["saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _verify_id_token(id_token: str, client_id: str, nonce: str) -> dict:
    key = _jwks.get_signing_key_from_jwt(id_token)
    claims = jwt.decode(id_token, key.key, algorithms=["RS256"], audience=client_id, issuer=ISSUER)
    if claims.get("nonce") != nonce:
        raise SignInError("ChatGPT sign-in failed a security check (nonce). Try again.")
    return claims


# ------------------------------------------------------------------ sign in / out
def sign_in(open_url, alive, new_account: bool = False, timeout: float = 600) -> dict:
    """Blocking browser sign-in. Returns the active account's record; raises SignInError."""
    with _lock:
        data = _load()
        old = None if new_account else data["accounts"].get(data.get("active", ""))
    verifier, challenge = pkce()
    state, nonce = random_token(), random_token()
    loop = Loopback(CALLBACK_PATH, CALLBACK_PORTS, "127.0.0.1")
    params = {
        "response_type": "code", "redirect_uri": loop.uri, "scope": SCOPES, "resource": RESOURCE,
        "state": state, "nonce": nonce, "code_challenge_method": "S256", "code_challenge": challenge,
        "ext_agent_host_id": data["host_id"],
    }
    if old:  # same account again: reuse its registration
        params["client_id"] = old["client_id"]
        if old.get("id_token"):
            params["id_token_hint"] = old["id_token"]
        if old.get("email"):
            params["login_hint"] = old["email"]
        if PLAN_SCOPE not in old.get("scopes", []):
            params["prompt"] = "consent"  # they declined plan use last time; ask again
    else:
        params["client_id"] = "dynamic_agent_client"
        params["agent_name_hint"] = "Sine"
    outcome: dict = {}

    def handle(q: dict) -> str | None:
        if q.get("state") != state:
            return None  # not our callback
        if q.get("iss") and q["iss"] != ISSUER:
            outcome["error"] = "ChatGPT sign-in came back from an unexpected issuer."
        elif q.get("error"):
            outcome["error"] = ("You cancelled the ChatGPT sign-in." if q["error"] == "access_denied"
                                else f"ChatGPT sign-in failed: {q.get('error_description') or q['error']}")
        elif old and q.get("client_id") and q["client_id"] != old["client_id"]:
            outcome["error"] = "ChatGPT returned a different app registration. Try again."
        elif not old and not q.get("client_id"):
            outcome["error"] = "ChatGPT didn't finish registering Sine. Try again."
        elif not q.get("code"):
            outcome["error"] = "ChatGPT sign-in returned no code. Try again."
        else:
            try:
                outcome["record"] = _finish(q["code"], q.get("client_id") or old["client_id"], verifier, nonce,
                                            loop.uri, old)
            except SignInError as e:
                outcome["error"] = str(e)
            except Exception as e:  # network / JWKS / token-endpoint trouble
                outcome["error"] = f"Couldn't finish signing in to ChatGPT: {e}"
        return outcome.get("error") or "Sine is connected to your ChatGPT plan."

    open_url(AUTHORIZE_URL + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote))
    loop.run(handle, alive, timeout)
    if "record" in outcome:
        return outcome["record"]
    if "error" in outcome:
        raise SignInError(outcome["error"])
    raise SignInError("ChatGPT sign-in timed out. Try again." if alive() else "Sign-in cancelled.")


def _finish(code: str, client_id: str, verifier: str, nonce: str, redirect_uri: str, old: dict | None) -> dict:
    tok = _form_post(TOKEN_URL, {
        "grant_type": "authorization_code", "client_id": client_id, "code": code, "code_verifier": verifier,
        "redirect_uri": redirect_uri, "resource": RESOURCE,
    })
    if "access_token" not in tok:
        raise SignInError(f"ChatGPT sign-in failed: {tok.get('error_description') or tok.get('error')}")
    claims = _verify_id_token(tok["id_token"], client_id, nonce)
    if old and claims["sub"] != old["subject"]:
        raise SignInError(f"That's a different ChatGPT account than {old.get('email') or 'the saved one'}. "
                          "Use “another account” to add it.")
    with _lock:
        data = _load()
        rec = data["accounts"].get(claims["sub"], {})
        rec.update(subject=claims["sub"], email=claims.get("email", ""), client_id=client_id)
        _store_tokens(rec, tok)
        data["accounts"][claims["sub"]] = rec
        data["active"] = claims["sub"]
        _save(data)
    if PLAN_SCOPE not in rec.get("scopes", []):
        raise SignInError("You signed in but didn't let Sine use your ChatGPT plan. "
                          "Click Continue with ChatGPT again and allow it.")
    return rec


def sign_out() -> bool:
    """Revoke the active session and forget its tokens (the registration is kept). True if revocation confirmed."""
    with _lock:
        data = _load()
        rec = data["accounts"].get(data.get("active", ""))
        if not rec:
            return True
        confirmed = True
        if rec.get("refresh_token"):
            res = _form_post(REVOKE_URL, {"token": rec["refresh_token"], "token_type_hint": "refresh_token",
                                          "client_id": rec["client_id"]})
            confirmed = "error" not in res
        for k in ("access_token", "refresh_token", "id_token", "expires_at"):
            rec.pop(k, None)
        _save(data)
        return confirmed


def access_token() -> str:
    """A fresh access token for the active account, refreshing it if it's about to expire."""
    with _lock:
        data = _load()
        rec = data["accounts"].get(data.get("active", ""))
        if not rec or not rec.get("refresh_token"):
            raise NotSignedIn("Not signed in to ChatGPT. Right-click Sine → Settings → Continue with ChatGPT.")
        if PLAN_SCOPE not in rec.get("scopes", []):
            raise NotSignedIn("Sine isn't allowed to use your ChatGPT plan yet. "
                              "Right-click Sine → Settings → Continue with ChatGPT and allow it.")
        if rec.get("access_token") and rec.get("expires_at", 0) - REFRESH_MARGIN > time.time():
            return rec["access_token"]
        tok = _form_post(TOKEN_URL, {"grant_type": "refresh_token", "client_id": rec["client_id"],
                                     "refresh_token": rec["refresh_token"], "resource": RESOURCE})
        if "access_token" not in tok:
            err = tok.get("error", "")
            if err in DEAD_REFRESH or tok.get("status") in (400, 401):
                for k in ("access_token", "refresh_token", "expires_at"):
                    rec.pop(k, None)
                _save(data)
                raise NotSignedIn("Your ChatGPT sign-in expired. Right-click Sine → Settings → Continue with ChatGPT.")
            raise ConnectionError(f"Couldn't refresh the ChatGPT sign-in ({err}). Try again in a bit.")
        _store_tokens(rec, tok)
        _save(data)
        return rec["access_token"]
