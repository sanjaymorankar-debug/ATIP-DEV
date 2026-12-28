"""
"Sign in with bkesari": bkesari.com vouches for the person, ATIP opens its own session (28 Dec 2026).

ATIP keeps its own accounts, roles, permissions, MFA and audit. The hub only replaces typing the password:

  1. /login -> "Continue with bkesari.com" -> GET /api/auth/hub -> the hub's /hub/atip.
  2. The hub checks its own session. For a full-access administrator with a confirmed email it answers with a
     redirect back to GET /api/auth/hub?ticket=<payload>.<signature>.
  3. ATIP checks the ticket (below), finds the ATIP account NAMED FOR THAT EMAIL IN ATIP_HUB_LOGINS, applies the same
     checks as a password login (account ACTIVE, MFA code when the account has MFA, membership, tenant), and opens a
     session. No account is ever created, and no role is taken from the hub.

A ticket is JSON {email, iat, exp, jti, next}, base64url, signed with HMAC-SHA256 under ATIP_HUB_SECRET. It lives at
most MAX_AGE seconds and opens one session.

Environment, both on the server only. Without both, the button is hidden and the route answers 404:
  ATIP_HUB_SECRET   32+ characters, the same value as the hub's. Whoever holds it can sign in to ATIP.
  ATIP_HUB_LOGINS   "email=atip username,email=atip username". The email an ATIP account carries is not used: people
                    type that one themselves and nobody confirms it.
  ATIP_HUB_URL      where the hub's page is (default https://bkesari.com/hub/atip)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from html import escape

MAX_AGE = 180
SKEW = 30
_CONTEXT = b"atip-hub-v1\n"


class TicketError(ValueError):
    """The ticket opens nothing; the message is for the person."""


def _secret() -> str:
    s = (os.environ.get("ATIP_HUB_SECRET") or "").strip()
    return s if len(s) >= 32 else ""


def logins() -> dict:
    out = {}
    for pair in (os.environ.get("ATIP_HUB_LOGINS") or "").split(","):
        email, sep, username = pair.partition("=")
        if sep and "@" in email and username.strip():
            out[email.strip().lower()] = username.strip().lower()
    return out


def configured() -> bool:
    return bool(_secret() and logins())


def hub_url() -> str:
    return (os.environ.get("ATIP_HUB_URL") or "https://bkesari.com/hub/atip").strip()


def safe_next(value, root="") -> str:
    """A path inside ATIP, prefix included; ATIP's front page for anything else."""
    v = str(value or "")
    if len(v) <= 500 and re.fullmatch(r"/(?!/)[^\s\\\x00-\x1f\x7f]*", v) and (v == root or v.startswith(root + "/")):
        return v
    return root + "/"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _sign(payload: str, secret: str) -> str:
    return _b64(hmac.new(secret.encode(), _CONTEXT + payload.encode(), hashlib.sha256).digest())


def read_ticket(ticket, now=None) -> dict:
    """The claims of a genuine, current ticket. It is not spent yet: see spend()."""
    bad = TicketError("This sign-in link is not valid. Please try again.")
    secret, parts = _secret(), str(ticket or "").split(".")
    if not secret or len(str(ticket or "")) > 2000 or len(parts) != 2:
        raise bad
    if not hmac.compare_digest(_sign(parts[0], secret).encode(), parts[1].encode()):
        raise bad
    try:
        c = json.loads(base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)))
        iat, exp, jti, email = int(c["iat"]), int(c["exp"]), str(c["jti"]), str(c["email"]).strip().lower()
    except Exception:
        raise bad from None
    now = time.time() if now is None else now
    if not jti or exp - iat > MAX_AGE or iat > now + SKEW:
        raise bad
    if now >= exp:
        raise TicketError("This sign-in link has expired. Please try again.")
    return {"email": email, "jti": jti, "next": c.get("next")}


def spend(claims) -> None:
    """One session per ticket. The count outlives the ticket, so a second use always finds it."""
    from ops.shared_state import store
    if store().incr(f"hubticket:{claims['jti']}", ttl_s=MAX_AGE + 2 * SKEW) != 1:
        raise TicketError("This sign-in link was already used. Please try again.")


def username_for(email) -> str | None:
    return logins().get(str(email or "").lower())


# -- the three small pages ---------------------------------------------------------------------------------------
def _page(title, body, head="") -> str:
    from dashboard.security import dashboard_root_path
    from dashboard.shell import head_tags
    return ("<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' "
            "content='width=device-width,initial-scale=1'><meta name='robots' content='noindex'>"
            f"<title>{escape(title)} · ATIP</title>{head}{head_tags(dashboard_root_path())}"
            "<style>main{max-width:380px;margin:12vh auto 24px;padding:0 16px}.ax-btn{width:100%}</style></head>"
            f"<body class='ax-native'><main><div class='ax-card'><h1>{escape(title)}</h1>{body}</div></main></body></html>")


def done_page(url) -> str:
    # A page, not a redirect: the session cookie is SameSite=Strict, and a redirect that began at Google's sign-in
    # would arrive without it.
    u = escape(url, quote=True)
    return _page("Signed in", f"<p><a href=\"{u}\">Continue to ATIP</a></p>",
                 head=f"<meta http-equiv='refresh' content=\"0;url={u}\">")


def error_page(message, root) -> str:
    return _page("Sign-in did not work", f"<p role='alert'>{escape(message)}</p>"
                                         f"<p><a href=\"{escape(root, quote=True)}/login\">Back to sign in</a></p>")


def mfa_page(ticket, root) -> str:
    # JSON, like every ATIP write: ops/http.py refuses a form post, which is also what another site could send.
    return _page("Enter your MFA code",
                 "<form id='mf'><div class='ax-field'><label for='otp'>MFA code</label><input class='ax-input' id='otp' "
                 "autocomplete='one-time-code' inputmode='numeric' required autofocus></div>"
                 "<button class='ax-btn primary' type='submit'>Sign in</button>"
                 "<p class='ax-err' id='msg' role='alert'></p></form>"
                 f"<script>(function(){{var T={json.dumps(str(ticket)).replace('<', chr(92) + 'u003c')},"
                 f"U={json.dumps(root + '/api/auth/hub')};"
                 "document.getElementById('mf').addEventListener('submit',async function(e){e.preventDefault();"
                 "var m=document.getElementById('msg');m.textContent='';"
                 "try{var r=await fetch(U,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},"
                 "body:JSON.stringify({ticket:T,otp:document.getElementById('otp').value.trim()})}),d=await r.json();"
                 "if(r.ok)location.replace(d.url);else m.textContent=d.error}catch(x){m.textContent='Please try again.'}});"
                 "})()</script>")
