"""The web app — signup, verification, sign-in and the dashboard (slice 2).

Mounted at ``/app`` on its own loopback port behind nginx (``boonyard.com/app/…``).
Stdlib ``http.server`` like the router: the pages are forms over calls that already
exist — ``provisioner.add_user/add_node/add_key/revoke_key/export_node`` — so this
file adds screens, not a second provisioning path. Everything a user writes is
escaped on the way out; every state-changing POST carries the session's CSRF token.

Routes (all under ``/app``):

    GET  /signup              POST /signup            GET /verify?t=…      POST /verify
    GET  /login               POST /login             GET /login/link?t=…  POST /login/link
    POST /logout              GET  /                  (the dashboard)
    POST /nodes               POST /nodes/{slug}/keys POST /keys/{id}/revoke
    GET  /nodes/{slug}/export POST /password
    GET  /founders.json       GET  /privacy           GET /health
    POST /billing/checkout    POST /billing/portal    GET /billing/done?session_id=…
    POST /stripe/webhook      (Stripe's signature is the authentication; no session)

Never logs a URL: verification and sign-in links carry their token in the query
string, so ``log_message`` is a no-op here as in the router, and the nginx location
in front of this port runs with ``access_log off``.

A mailed link only LOOKS when opened; the button on the page it shows is what spends
it (POST). Every form that sends mail to an address typed into it carries a signed
form-time stamp and a honeypot field (the form gate). Both answer the signup bot of
2026-10-07 (umbrella #518): it mailed 150 strangers from this form, and mail scanners
opening those links confirmed seven of them and took seven founder seats.
"""

import hashlib
import hmac
import html
import http.cookies
import json
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qs, quote, urlencode

from . import __version__, provisioner
from .accounts import (
    PASSWORD_MIN,
    PAYMENT_GRACE,
    Account,
    AccountError,
    Accounts,
    SignupCapError,
    TokenError,
    entitlement,
)
from .billing import CYCLES, TRIAL_MIN_LEAD, Billing, BillingError, mirror_entitlement
from .legal import PRIVACY_HTML, TERMS_HTML
from .mailer import MailError, login_mail, verify_mail
from .registry import Registry, RegistryError, SlugError, validate_slug

PREFIX = "/app"
COOKIE = "bnys"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8801
MAX_BODY = 64 * 1024
# A Stripe event carries a whole invoice or subscription; they outgrow a form's limit.
WEBHOOK_MAX_BODY = 512 * 1024
WEBHOOK_PATH = "/stripe/webhook"
MAX_LABEL = 64
FREE_NODE_CAP = 3  # ADR-0007 / arch 07: Free = 3 nodes. Founders are Pro for a year: no cap.
SESSION_MAX_AGE = 30 * 24 * 3600
FORM_MIN_SECONDS = 3  # a person reads and types; a script posts the instant it has the page
FORM_MAX_AGE = 2 * 3600
HONEYPOT = "website"  # hidden from people and from tab order; scripts fill every field

Response = tuple[int, list[tuple[str, str]], bytes]


class _Session(NamedTuple):
    """A signed-in request: the account and its CSRF token."""

    account: Account
    csrf: str


_BROWSER_HEADS = frozenset({"entries", "search", "delete", "profile"})

_FLASH = {
    "node-removed": "Node tombstoned. Its keys are revoked; nothing was destroyed.",
    "entry-written": "Entry written.",
    "retagged": "Tags replaced; the change is in the node's meta_log.",
    "profile-saved": "Profile saved and recorded in the node's meta_log. It applies from the "
    "next call through your connector.",
    "seat-registered": "Seat registered and recorded in the node's meta_log. It applies from "
    "the next call through your connector.",
    "node-created": "Node created. Mint a key to connect a seat to it.",
    "key-revoked": "Key revoked. Any seat using it is now refused.",
    "password-set": "Password saved. You can sign in with it or with an emailed link.",
    "signed-in": "Signed in.",
    "plan-updated": "Thank you. Your plan is updated.",
    "plan-pending": "Stripe has not confirmed the payment yet. This page will show it "
    "when it does, usually within a minute.",
}


@dataclass
class Request:
    """One HTTP request, already split from the transport."""

    method: str
    path: str  # relative to PREFIX; always starts with "/"
    query: dict[str, str]
    headers: Mapping[str, str]
    body: bytes
    ip: str
    cookies: dict[str, str] = field(default_factory=dict)

    @property
    def form(self) -> dict[str, str]:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/x-www-form-urlencoded" or not self.body:
            return {}
        return _first(parse_qs(self.body.decode("utf-8", "replace"), keep_blank_values=True))


def _first(qs: dict[str, list[str]]) -> dict[str, str]:
    return {k: v[0] for k, v in qs.items() if v}


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _date(iso: str | None) -> str:
    return (iso or "")[:10]


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
# The look is the landing page's (landing/index.html): ink, one amber lamp, a serif for
# reading and a mono for everything a seat would type. Two rules it has to keep: the
# variable names below are used by inline styles in browser.py, and the stylesheet may
# not contain a square bracket (test_legal reads the WHOLE served page for unfilled
# placeholders), so no attribute selectors.
_CSS = """
:root{--bg:#0b0e13;--panel:#141921;--panel-2:#19202a;--text:#dfe5ec;--muted:#97a3b3;
 --faint:#7a8595;--accent:#e8b44c;--accent-hi:#f4cd7c;--accent-dim:#9c7a35;
 --accent-ink:#1b1304;--border:#252c37;--border-2:#343e4d;--bad:#ec8a92;
 --serif:"Iowan Old Style","Palatino Linotype",Palatino,"Book Antiqua",Georgia,serif;
 --mono:ui-monospace,"Cascadia Code","SF Mono",Menlo,Consolas,monospace}
*{margin:0;padding:0;box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{background:radial-gradient(900px 520px at 88% -8%,rgba(232,180,76,.11),transparent 62%),
 var(--bg);background-repeat:no-repeat;min-height:100vh;color:var(--text);
 font:16.5px/1.6 var(--serif);-webkit-font-smoothing:antialiased}
.top{border-bottom:1px solid var(--border)}
.bar{max-width:760px;margin:0 auto;padding:0 1.25rem;height:3.6rem;display:flex;
 align-items:center;gap:1rem}
.brand{display:inline-flex;align-items:center;gap:.6rem;color:var(--text);
 text-decoration:none;font:600 1.05rem var(--mono);letter-spacing:-.02em}
.brand svg{width:1.6rem;height:1.6rem}
.out{margin-left:auto;font:.78rem var(--mono);color:var(--muted);text-decoration:none}
.out:hover{color:var(--accent)}
main{max-width:760px;margin:0 auto;padding:2.6rem 1.25rem 2rem}
.crumbs{font:.8rem var(--mono);color:var(--faint);margin-bottom:.45rem}
.crumbs a{color:var(--muted)}
h1{font:400 2.15rem/1.12 var(--serif);letter-spacing:-.015em;margin-bottom:1.5rem;
 overflow-wrap:anywhere}
h2{font:600 .85rem var(--mono);color:var(--accent);margin:2.4rem 0 .8rem;
 text-transform:lowercase}
h2::before{content:"## ";color:var(--accent-dim)}
p{margin-bottom:.9rem}.muted{color:var(--muted)}
ul,ol{margin:0 0 .9rem 1.3rem}li{margin-bottom:.4rem}
a{color:var(--accent);text-underline-offset:.18em;text-decoration-thickness:1px}
a:hover{color:var(--accent-hi)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:4px}
code,.key{font-family:var(--mono);font-size:.84em;background:var(--bg);
 border:1px solid var(--border);border-radius:5px;padding:.08em .4em;overflow-wrap:anywhere}
.key{display:block;padding:.8rem 1rem;word-break:break-all;font-size:.95em;margin:.6rem 0 1rem;
 border-color:var(--accent-dim);border-left:3px solid var(--accent);border-radius:0 8px 8px 0;
 background:var(--panel);user-select:all}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:12px;
 padding:1.15rem 1.3rem;margin-bottom:1rem}
.panel > :last-child{margin-bottom:0}
.panel b{font-weight:600}
.entry{border-left:2px solid var(--accent-dim);border-radius:0 12px 12px 0}
.entry .meta{font:.76rem/1.6 var(--mono);color:var(--faint)}
.entry .meta b{color:var(--text)}
.entry .meta code{border:0;background:transparent;padding:0;font-size:1em;color:var(--accent)}
.entry .meta .muted{color:var(--faint)}
label{display:block;font:.78rem var(--mono);color:var(--muted);margin:.9rem 0 .3rem}
form > label:first-child,.panel > label:first-child{margin-top:0}
input,select,textarea{width:100%;padding:.6rem .7rem;background:var(--bg);color:var(--text);
 border:1px solid var(--border-2);border-radius:8px;font:inherit}
input:focus,select:focus,textarea:focus{outline:2px solid var(--accent);outline-offset:0;
 border-color:var(--accent)}
input::placeholder,textarea::placeholder{color:var(--faint)}
button{font:600 .85rem var(--mono);padding:.6rem 1rem;margin-top:.9rem;
 background:var(--accent);color:var(--accent-ink);border:1px solid var(--accent);
 border-radius:8px;cursor:pointer}
button:hover{background:var(--accent-hi);border-color:var(--accent-hi)}
.go{display:inline-block;font:600 .85rem var(--mono);padding:.6rem 1rem;
 background:var(--accent);color:var(--accent-ink);border-radius:8px;text-decoration:none}
.go:hover{background:var(--accent-hi);color:var(--accent-ink)}
button.quiet{background:transparent;color:var(--text);border-color:var(--border-2)}
button.quiet:hover{background:transparent;border-color:var(--accent-dim)}
button.danger{background:transparent;color:var(--bad);border-color:var(--bad);
 margin-top:0;padding:.2rem .55rem;font-size:.74rem;font-weight:400}
button.danger:hover{background:rgba(236,138,146,.12);border-color:var(--bad)}
.err,.ok{font:.85rem/1.5 var(--mono);margin:0 0 1.1rem;padding:.65rem .9rem;
 border-radius:0 8px 8px 0;background:var(--panel)}
.err{color:var(--bad);border-left:3px solid var(--bad)}
.ok{color:var(--accent);border-left:3px solid var(--accent)}
table{width:100%;border-collapse:collapse;font:.78rem/1.5 var(--mono);margin:.6rem 0 .9rem}
th,td{text-align:left;padding:.45rem .5rem .45rem 0;border-bottom:1px solid var(--border);
 vertical-align:top;overflow-wrap:anywhere}
th{color:var(--faint);font-weight:normal}
td code{border:0;background:transparent;padding:0;font-size:1em}
.recipe td:first-child{white-space:nowrap;color:var(--faint);padding-right:1rem;width:1%}
pre{overflow-x:auto}
details{margin-top:.8rem}
summary{cursor:pointer;font:.8rem var(--mono);color:var(--muted)}
summary:hover{color:var(--text)}
details > p:first-of-type,details > table:first-of-type{margin-top:.8rem}
.inline{display:inline}
.hp{position:absolute;left:-10000px;width:1px;height:1px;overflow:hidden}
.tag{display:inline-block;font:.72rem/1.5 var(--mono);color:var(--accent);
 border:1px solid var(--accent-dim);border-radius:5px;padding:0 .45em;text-decoration:none}
a.tag:hover{border-color:var(--accent)}
.seats{list-style:none;display:grid;grid-template-columns:repeat(10,1fr);gap:.35rem;
 margin:.9rem 0;max-width:22rem}
.seats li{aspect-ratio:1;margin:0;border:1px dashed var(--border-2);border-radius:6px}
.seats li.t{background:var(--accent);border:1px solid var(--accent)}
footer{margin-top:3.5rem;padding-top:1.2rem;border-top:1px solid var(--border);
 color:var(--faint);font:.75rem/1.9 var(--mono)}
footer a{color:var(--muted)}
@media (max-width:520px){h1{font-size:1.8rem}.panel{padding:1rem}}
"""

_MARK = (
    '<svg viewBox="0 0 32 32" aria-hidden="true"><rect x="1.5" y="1.5" width="29" height="29" '
    'rx="7.5" fill="#141921" stroke="#343e4d" stroke-width="1.5"/>'
    '<path d="M9 11h14M9 16h14" stroke="#97a3b3" stroke-width="2.4" stroke-linecap="round"/>'
    '<path d="M9 21h8" stroke="#e8b44c" stroke-width="2.4" stroke-linecap="round"/></svg>'
)


def _layout(title: str, body: str, *, nav: str = "", head: str = "") -> bytes:
    """One page: the bar, where you are (``nav``), the title as the heading, the body.

    ``head`` is extra markup for ``<head>`` (the hand-off page's refresh), never user text.

    Example:
        _layout("Sign in", "<p>…</p>", nav="sign in")  # -> b"<!DOCTYPE html>…"
    """
    crumbs = f'<p class="crumbs">{nav}</p>' if nav else ""
    page = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="dark">'
        '<link rel="icon" href="/favicon.svg" type="image/svg+xml">'
        f"{head}<title>{_esc(title)} · Boonyard</title><style>{_CSS}</style></head><body>"
        f'<header class="top"><div class="bar"><a class="brand" href="{PREFIX}/" '
        f'aria-label="Boonyard, your dashboard">{_MARK}boonyard</a>'
        '<a class="out" href="https://boonyard.com/">boonyard.com</a></div></header>'
        f"<main>{crumbs}<h1>{_esc(title)}</h1>{body}"
        '<footer><a href="https://boonyard.com/">boonyard.com</a> · '
        f'<a href="{PREFIX}/privacy">privacy</a> · '
        f'<a href="{PREFIX}/terms">terms</a> · '
        '<a href="https://github.com/Jacoboon/boonyard">source</a> · '
        '<a href="mailto:hello@boonyard.com">hello@boonyard.com</a><br>'
        f"boonyardnn {_esc(__version__)}</footer></main></body></html>"
    )
    return page.encode("utf-8")


class WebApp:
    """Pure request → response; ``make_web_handler`` is the transport.

    Example:
        app = WebApp(Registry(root), Accounts(root), LogMailer(),
                     web_base="http://127.0.0.1:8801", mcp_base="http://127.0.0.1:8800")
        status, headers, body = app.handle(Request("GET", "/signup", {}, {}, b"", "127.0.0.1"))
    """

    def __init__(
        self,
        registry: Registry,
        accounts: Accounts,
        mailer,
        *,
        web_base: str,
        mcp_base: str,
        secure_cookies: bool | None = None,
        form_min_seconds: float = FORM_MIN_SECONDS,
        clock: Callable[[], float] = time.time,
        billing: Billing | None = None,
    ):
        self.registry = registry
        self.accounts = accounts
        self.mailer = mailer
        self.billing = billing  # None = billing is off: nothing is offered, routes 404
        self.web_base = web_base.rstrip("/")
        self.mcp_base = mcp_base.rstrip("/")
        self.secure_cookies = (
            self.web_base.startswith("https://") if secure_cookies is None else secure_cookies
        )
        self.form_min_seconds = form_min_seconds
        self._clock = clock
        # Per process: a restart invalidates open forms, which costs a person one more press.
        self._form_key = secrets.token_bytes(32)
        self._started = time.monotonic()

    # -- dispatch -------------------------------------------------------------
    def handle(self, req: Request) -> Response:
        """Route one request. Unknown paths are 404; wrong methods are 405."""
        parts = [p for p in req.path.split("/") if p]
        get, post = req.method == "GET", req.method == "POST"
        if not parts:
            return self.dashboard(req) if get else self._method_not_allowed("GET")
        head = parts[0]
        if head == "signup" and len(parts) == 1:
            return self.signup_form(req) if get else self.signup(req)
        if head == "verify" and len(parts) == 1:
            return self.verify_form(req) if get else self.verify(req)
        if head == "login":
            if len(parts) == 1:
                return self.login_form(req) if get else self.login(req)
            if len(parts) == 2 and parts[1] == "link":
                return self.login_link_form(req) if get else self.login_link(req)
        if head == "logout" and len(parts) == 1:
            return self.logout(req) if post else self._method_not_allowed("POST")
        if head == "nodes":
            if len(parts) == 1:
                return self.create_node(req) if post else self._method_not_allowed("POST")
            if len(parts) == 2 or parts[2] in _BROWSER_HEADS:
                from .browser import dispatch  # the node browser: read, write, retag, tombstone

                return dispatch(self, req, parts[1], parts[2:])
            if len(parts) == 3 and parts[2] == "keys" and post:
                return self.mint_key(req, parts[1])
            if len(parts) == 3 and parts[2] == "export" and get:
                return self.export(req, parts[1])
        if head == "keys" and len(parts) == 2 and parts[1] == "account" and post:
            return self.mint_account_key(req)
        if head == "keys" and len(parts) == 3 and parts[2] == "revoke" and post:
            return self.revoke_key(req, parts[1])
        if head == "password" and len(parts) == 1:
            return self.set_password(req) if post else self._method_not_allowed("POST")
        if self.billing is not None:
            if head == "billing" and len(parts) == 2:
                if parts[1] == "checkout":
                    return self.billing_checkout(req) if post else self._method_not_allowed("POST")
                if parts[1] == "portal":
                    return self.billing_portal(req) if post else self._method_not_allowed("POST")
                if parts[1] == "done" and get:
                    return self.billing_done(req)
            if req.path.rstrip("/") == WEBHOOK_PATH:
                return self.stripe_webhook(req) if post else self._method_not_allowed("POST")
        if head == "founders.json" and len(parts) == 1 and get:
            return self.founders_json()
        if head == "privacy" and len(parts) == 1 and get:
            return self.privacy()
        if head == "terms" and len(parts) == 1 and get:
            return self.terms()
        if head == "health" and len(parts) == 1 and get:
            return self.health()
        # The app's own catch-all. The site's nginx 404 covers everything OUTSIDE /app;
        # this one covers everything inside it, and should read the same way — say what
        # happened, then offer somewhere to go.
        return self._page(
            "Not found",
            "<p>That page isn't here. Nothing is lost — this is a routing miss.</p>"
            f'<p><a href="{PREFIX}/">Your dashboard</a> · '
            f'<a href="{PREFIX}/login">sign in</a> · '
            '<a href="https://boonyard.com/">the front page</a></p>',
            status=404,
        )

    # -- response helpers -----------------------------------------------------
    @staticmethod
    def _security_headers() -> list[tuple[str, str]]:
        return [
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Frame-Options", "DENY"),
            (
                # img-src 'self' exists for one fetch: the tab icon, /favicon.svg, which
                # nginx serves from landing/. The pages hold no <img>, and nothing a user
                # writes is ever served as an image from this origin.
                "Content-Security-Policy",
                "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            ),
        ]

    def _page(
        self,
        title: str,
        body: str,
        *,
        status: int = 200,
        headers: list[tuple[str, str]] | None = None,
        nav: str = "",
        private: bool = False,
        head: str = "",
    ) -> Response:
        hdrs = [("Content-Type", "text/html; charset=utf-8"), *self._security_headers()]
        hdrs.append(("Cache-Control", "no-store" if private else "no-cache"))
        hdrs.extend(headers or [])
        return status, hdrs, _layout(title, body, nav=nav, head=head)

    def _redirect(self, location: str, *, headers: list[tuple[str, str]] | None = None) -> Response:
        hdrs = [("Location", location), ("Cache-Control", "no-store"), *self._security_headers()]
        hdrs.extend(headers or [])
        return 303, hdrs, b""

    def _json(self, payload: dict, *, cache: str = "no-store") -> Response:
        body = json.dumps(payload).encode("utf-8")
        return 200, [("Content-Type", "application/json"), ("Cache-Control", cache)], body

    def _method_not_allowed(self, allow: str) -> Response:
        status, hdrs, body = self._page("Method not allowed", "<p>Wrong method.</p>", status=405)
        return status, [*hdrs, ("Allow", allow)], body

    def _cookie(self, raw: str | None) -> tuple[str, str]:
        parts = [f"{COOKIE}={raw or ''}", f"Path={PREFIX}", "HttpOnly", "SameSite=Lax"]
        parts.append(f"Max-Age={SESSION_MAX_AGE if raw else 0}")
        if self.secure_cookies:
            parts.append("Secure")
        return "Set-Cookie", "; ".join(parts)

    @staticmethod
    def _flash_text(req: Request) -> str:
        """The one-line notice a redirect asked for (``?m=<code>``), or ""."""
        return _FLASH.get(req.query.get("m", ""), "")

    def _link(self, path: str, token: str) -> str:
        return f"{self.web_base}{PREFIX}{path}?{urlencode({'t': token})}"

    # -- session --------------------------------------------------------------
    def _current(self, req: Request) -> tuple[Account, str] | None:
        return self.accounts.session(req.cookies.get(COOKIE))

    def _require(self, req: Request, *, csrf: bool) -> _Session | Response:
        found = self._current(req)
        if found is None:
            return self._redirect(f"{PREFIX}/login")
        if csrf and req.form.get("csrf", "") != found[1]:
            return self._page(
                "Refused",
                "<p>That form has expired. Go back and try again.</p>",
                status=403,
                private=True,
            )
        return _Session(*found)

    # -- the form gate ------------------------------------------------------------
    def _form_sig(self, purpose: str, issued: int) -> str:
        msg = f"{purpose}:{issued}".encode()
        return hmac.new(self._form_key, msg, hashlib.sha256).hexdigest()[:32]

    def _gate_fields(self, purpose: str) -> str:
        """The hidden form-time stamp and the honeypot, for a form that sends mail."""
        issued = int(self._clock())
        return (
            f'<input type="hidden" name="ft" value="{issued}.{self._form_sig(purpose, issued)}">'
            f'<div class="hp" aria-hidden="true"><label for="{HONEYPOT}">leave this empty'
            f'</label><input id="{HONEYPOT}" name="{HONEYPOT}" type="text" tabindex="-1" '
            'autocomplete="off"></div>'
        )

    def _gate(self, req: Request, purpose: str) -> str | None:
        """None if this POST came from our form, at a person's pace; else why not.

        The reason goes to the journal (never the address or the IP); the person sees
        the form again with what they typed, so a false positive costs one more press.
        A script that posts without loading the form, posts the instant it loads it, or
        fills the field no person can see, never reaches the mailer.

        Example:
            app._gate(req, "signup")  # -> None, or "honeypot" / "missing" / "too-fast" …
        """
        form = req.form
        if form.get(HONEYPOT, ""):
            return "honeypot"
        stamp, _, sig = form.get("ft", "").partition(".")
        if not stamp.isdigit() or not sig:
            return "missing"
        issued = int(stamp)
        if not hmac.compare_digest(sig, self._form_sig(purpose, issued)):
            return "forged"
        age = self._clock() - issued
        if age > FORM_MAX_AGE:
            return "expired"
        if age < self.form_min_seconds:
            return "too-fast"
        return None

    @staticmethod
    def _gate_refused(purpose: str, reason: str) -> None:
        print(f"boonyardnn: {purpose} gate refused: {reason}", file=sys.stderr, flush=True)

    def _rate(self, req: Request, kind: str) -> Response | None:
        if self.accounts.ip_allowed(req.ip, kind):
            return None
        return self._page(
            "Slow down",
            "<p>Too many attempts from your address. Try again in an hour.</p>",
            status=429,
        )

    def _mail(self, req: Request, to: str, kind: str, subject: str, text: str) -> Response | None:
        """Send, or return the page that explains why not (never a stack trace)."""
        claim = self.accounts.mail_allowed(to, kind)
        if not claim:
            return self._page(
                "Slow down",
                "<p>That address has had several emails from us in the last hour. "
                "Check your inbox (and spam) before asking for another.</p>",
                status=429,
            )
        try:
            self.mailer.send(to, subject, text)
        except MailError as exc:
            # ⚠ HAND THE SLOT BACK. The claim is taken before the send so two concurrent
            # requests cannot both pass; if the send then fails, keeping it would spend a
            # real person's quota on our provider's bad minute. Five of those and the only
            # door into the product is shut for an hour, behind a page that blames them.
            self.accounts.mail_undo(claim)
            print(f"boonyardnn: mail failed: {type(exc).__name__}", file=sys.stderr)
            return self._page(
                "Email not sent",
                "<p>We could not send the email just now. Nothing was lost — try "
                "again in a few minutes, or write to "
                '<a href="mailto:hello@boonyard.com">hello@boonyard.com</a>.</p>',
                status=503,
            )
        return None

    # -- public pages ---------------------------------------------------------
    def _founders_panel(self) -> str:
        """The seat board the landing page shows, drawn here without script (the CSP allows none).

        The offer is ADR-0011 §3 and Terms §5, word for word in substance: a year of the
        paid plan's limits, no card, then half price while subscribed.
        """
        f = self.accounts.founders()
        if f["open"] <= 0:
            return (
                '<p><span class="tag">founder seats: all taken</span> '
                f'<span class="muted">The free plan is open: {FREE_NODE_CAP} nodes, and '
                "export is always free.</span></p>"
            )
        board = "".join(
            f'<li{" class=\"t\"" if i < f["taken"] else ""}></li>' for i in range(f["seats"])
        )
        return (
            '<div class="panel">'
            f"<span class=\"tag\">founders: {f['taken']} of {f['seats']} seats taken</span>"
            f'<ol class="seats" aria-hidden="true">{board}</ol>'
            '<p class="muted">The first twenty verified accounts are founders: a year of Pro '
            "free, no card, then half price for as long as you stay. A seat is taken when "
            "you confirm your email.</p></div>"
        )

    def signup_form(
        self,
        req: Request,
        *,
        error: str | None = None,
        values: dict[str, str] | None = None,
        status: int = 200,
    ) -> Response:
        v = values or {}
        body = (
            f"{self._founders_panel()}"
            f"{'<p class=\"err\">' + _esc(error) + '</p>' if error else ''}"
            f"<form method=\"post\" action=\"{PREFIX}/signup\" class=\"panel\">"
            "<label for=\"email\">email</label>"
            f"<input id=\"email\" name=\"email\" type=\"email\" required maxlength=\"254\" "
            f"value=\"{_esc(v.get('email', ''))}\" autocomplete=\"email\">"
            "<label for=\"slug\">username — lowercase letters, digits, hyphens; it becomes part of "
            "your MCP URL</label>"
            f"<input id=\"slug\" name=\"slug\" type=\"text\" required maxlength=\"40\" "
            f"value=\"{_esc(v.get('slug', ''))}\" autocomplete=\"username\" "
            "pattern=\"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?\">"
            f"<label for=\"password\">password — optional (at least {PASSWORD_MIN} characters). "
            "Leave it blank to sign in by emailed link only.</label>"
            '<input id="password" name="password" type="password" '
            'autocomplete="new-password" '
            f"minlength=\"{PASSWORD_MIN}\" maxlength=\"256\">"
            f"{self._gate_fields('signup')}"
            f'<p class="muted">By creating an account you agree to the '
            f'<a href="{PREFIX}/terms">Terms</a> and the '
            f'<a href="{PREFIX}/privacy">Privacy Policy</a>.</p>'
            "<button type=\"submit\">Create account</button>"
            "</form>"
            f"<p class=\"muted\">Already have one? <a href=\"{PREFIX}/login\">Sign in</a>. "
            f"What we store and what we can see: <a href=\"{PREFIX}/privacy\">privacy</a>.</p>"
        )
        return self._page("Sign up", body, status=status, nav="create your account")

    def signup(self, req: Request) -> Response:
        limited = self._rate(req, "signup")
        if limited:
            return limited
        form = req.form
        email, slug = form.get("email", ""), form.get("slug", "").strip()
        password = form.get("password", "") or None
        refused = self._gate(req, "signup")
        if refused:
            self._gate_refused("signup", refused)
            return self.signup_form(
                req,
                error="Please press Create account once more.",
                values={"email": email, "slug": slug},
                status=400,
            )
        try:
            account, kind, token = self.accounts.begin_signup(
                email, slug, password, slug_available=lambda s: self.registry.get_user(s) is None
            )
        except SignupCapError:
            print("boonyardnn: signup daily cap reached", file=sys.stderr, flush=True)
            return self._page(
                "Signups paused for today",
                "<p>We have sent today's share of confirmation emails. The limit keeps "
                "this form from being used to fill strangers' inboxes.</p>"
                "<p>Try again tomorrow, or write to "
                '<a href="mailto:hello@boonyard.com">hello@boonyard.com</a> and we will '
                "let you in.</p>",
                status=503,
                headers=[("Retry-After", "3600")],
            )
        except (AccountError, SlugError) as exc:
            return self.signup_form(
                req, error=str(exc), values={"email": email, "slug": slug}, status=400
            )
        if kind == "verify":
            subject, text = verify_mail(self._link("/verify", token), slug=account.slug)
        else:
            subject, text = login_mail(self._link("/login/link", token))
        failed = self._mail(req, account.email, kind, subject, text)
        if failed:
            self.accounts.discard_token(token)
            return failed
        return self._page(
            "Check your email",
            "<p>If that address is new here, a confirmation link is on its way "
            "(it works for 24 hours). If it already had an account, we sent a "
            "sign-in link instead.</p>"
            '<p class="muted">Nothing arrived? Look in spam, then '
            f'<a href="{PREFIX}/signup">try again</a>.</p>',
            nav="one more step",
        )

    def _bad_link(self, exc: TokenError, retry: str) -> Response:
        return self._page("Link not valid", f'<p class="err">{_esc(exc)}</p>{retry}', status=400)

    def _confirm_page(self, title: str, action: str, token: str, lead: str, button: str):
        """The page a mailed link opens: it spends nothing until the button is pressed."""
        return self._page(
            title,
            f"<p>{lead}</p>"
            f'<form method="post" action="{PREFIX}{action}" class="panel">'
            f'<input type="hidden" name="t" value="{_esc(token)}">'
            f'<button type="submit">{_esc(button)}</button></form>'
            '<p class="muted">One press, so that mail scanners which open every link '
            "cannot act for you.</p>",
            nav="one more step",
            private=True,
        )

    def verify_form(self, req: Request) -> Response:
        token = req.query.get("t", "")
        try:
            account = self.accounts.peek(token, "verify")
        except TokenError as exc:
            return self._bad_link(exc, self._verify_retry)
        return self._confirm_page(
            "Confirm your account",
            "/verify",
            token,
            f"Confirm the account <b>{_esc(account.slug)}</b> for this address.",
            "Confirm my account",
        )

    _verify_retry = (
        f'<p><a href="{PREFIX}/signup">Sign up again</a> or '
        f'<a href="{PREFIX}/login">sign in</a>.</p>'
    )

    def verify(self, req: Request) -> Response:
        try:
            account = self.accounts.verify(req.form.get("t", ""))
        except TokenError as exc:
            return self._bad_link(exc, self._verify_retry)
        if self.registry.get_user(account.slug) is None:
            try:
                provisioner.add_user(self.registry, account.slug, account.email)
                mirror_entitlement(self.registry, account, self.accounts.now())
            except RegistryError as exc:
                print(f"boonyardnn: provisioning failed: {type(exc).__name__}", file=sys.stderr)
                return self._page(
                    "Something went wrong",
                    "<p>Your address is confirmed but your workspace could not be "
                    "created. Write to hello@boonyard.com and we will fix it.</p>",
                    status=500,
                )
        raw, _csrf = self.accounts.open_session(account.account_id)
        return self._redirect(f"{PREFIX}/?m=signed-in", headers=[self._cookie(raw)])

    def login_form(
        self, req: Request, *, error: str | None = None, email: str = "", status: int = 200
    ) -> Response:
        body = (
            f"{'<p class=\"err\">' + _esc(error) + '</p>' if error else ''}"
            f"<form method=\"post\" action=\"{PREFIX}/login\" class=\"panel\">"
            "<label for=\"email\">email</label>"
            f"<input id=\"email\" name=\"email\" type=\"email\" required maxlength=\"254\" "
            f"value=\"{_esc(email)}\" autocomplete=\"email\">"
            "<label for=\"password\">password — if you set one</label>"
            "<input id=\"password\" name=\"password\" type=\"password\" "
            "autocomplete=\"current-password\" maxlength=\"256\">"
            '<button type="submit" name="action" value="password">'
            "Sign in with password</button> "
            "<button type=\"submit\" name=\"action\" value=\"link\" class=\"quiet\">"
            "Email me a sign-in link</button>"
            f"{self._gate_fields('login')}"
            "</form>"
            f"<p class=\"muted\">New here? <a href=\"{PREFIX}/signup\">Create an account</a>.</p>"
        )
        return self._page("Sign in", body, status=status, nav="sign in")

    def login(self, req: Request) -> Response:
        limited = self._rate(req, "login")
        if limited:
            return limited
        form = req.form
        email = form.get("email", "")
        if form.get("action") == "link":
            # Only the button that sends mail is gated; a password sign-in sends none.
            refused = self._gate(req, "login")
            if refused:
                self._gate_refused("login", refused)
                return self.login_form(
                    req, error="Please press the button once more.", email=email, status=400
                )
            found = self.accounts.request_login(email)
            if found is not None:
                account, token = found
                subject, text = login_mail(self._link("/login/link", token))
                failed = self._mail(req, account.email, "login", subject, text)
                if failed:
                    return failed
            return self._page(
                "Check your email",
                "<p>If that address has a confirmed account, a sign-in link is on "
                "its way. It works once and expires in 20 minutes.</p>",
                nav="one more step",
            )
        account = self.accounts.login_with_password(email, form.get("password", ""))
        if account is None:
            return self.login_form(
                req,
                error="Wrong email or password — or no password is set "
                "on that account; use the emailed link instead.",
                email=email,
                status=400,
            )
        raw, _csrf = self.accounts.open_session(account.account_id)
        return self._redirect(f"{PREFIX}/?m=signed-in", headers=[self._cookie(raw)])

    _login_retry = f'<p><a href="{PREFIX}/login">Ask for a new one</a>.</p>'

    def login_link_form(self, req: Request) -> Response:
        token = req.query.get("t", "")
        try:
            account = self.accounts.peek(token, "login")
        except TokenError as exc:
            return self._bad_link(exc, self._login_retry)
        return self._confirm_page(
            "Sign in",
            "/login/link",
            token,
            f"Sign in as <b>{_esc(account.slug)}</b>.",
            "Sign me in",
        )

    def login_link(self, req: Request) -> Response:
        try:
            account = self.accounts.consume_login(req.form.get("t", ""))
        except TokenError as exc:
            return self._bad_link(exc, self._login_retry)
        raw, _csrf = self.accounts.open_session(account.account_id)
        return self._redirect(f"{PREFIX}/?m=signed-in", headers=[self._cookie(raw)])

    def logout(self, req: Request) -> Response:
        found = self._current(req)
        if found is not None and req.form.get("csrf", "") == found[1]:
            self.accounts.close_session(req.cookies.get(COOKIE))
        return self._redirect(f"{PREFIX}/login", headers=[self._cookie(None)])

    def founders_json(self) -> Response:
        return self._json(self.accounts.founders(), cache="public, max-age=60")

    def health(self) -> Response:
        return self._json(
            {
                "status": "ok",
                "version": __version__,
                "uptime_s": int(time.monotonic() - self._started),
                "accounts": len(self.accounts.list_accounts()),
                "founders": self.accounts.founders(),
            }
        )

    def privacy(self) -> Response:
        """The Privacy Policy — ``docs/legal/PRIVACY_POLICY_DRAFT.md``, served (order §4)."""
        return self._page("Privacy Policy", PRIVACY_HTML, nav="what we store, and who can see it")

    def terms(self) -> Response:
        """The Terms of Service — ``docs/legal/TERMS_OF_SERVICE_DRAFT.md``, served (order §4)."""
        return self._page("Terms of Service", TERMS_HTML, nav="the deal, in plain English")

    # -- the dashboard --------------------------------------------------------
    def _plan_line(self, account: Account) -> str:
        """One line: what this account is, and what it gets today (accounts.entitlement)."""
        if account.plan == "owner":
            return '<span class="tag">owner</span>'
        now = self.accounts.now()
        tier = entitlement(account, now).tier
        founder = account.founder_no is not None
        tag = f"founder #{account.founder_no}" if founder else ("pro" if tier == "pro" else "free")
        line = f'<span class="tag">{_esc(tag)}</span> '
        if account.stripe_subscription_id and account.plan_until:
            ends = datetime.fromisoformat(account.plan_until)
            day = _esc(_date(account.plan_until))
            if not account.plan_renews:
                return line + f"Pro until {day}. It will not renew."
            if now >= ends:
                until = _esc(_date((ends + PAYMENT_GRACE).isoformat()))
                return line + (
                    "the renewal payment has not gone through. Pro limits continue "
                    f"until {until} while Stripe retries."
                )
            return line + f"Pro, paid through {day}; it renews then."
        if founder and tier == "pro":
            return line + (
                f"free until {_esc(_date(account.founder_until))} — thank you for being early."
            )
        if founder:
            return line + (
                f"your free year ended {_esc(_date(account.founder_until))}. You are on the "
                f"free plan's limits: up to {FREE_NODE_CAP} nodes."
            )
        return line + f"up to {FREE_NODE_CAP} nodes."

    def _node_cap(self, account: Account) -> int | None:
        tier = entitlement(account, self.accounts.now()).tier
        return FREE_NODE_CAP if tier == "free" else None

    def _billing_panel(self, account: Account, csrf: str) -> str:
        """What can be bought or managed, or "" when billing is off for this account.

        No price is printed here. The landing page and the Terms state it, and Stripe's
        page shows it before anyone pays; a third copy is a third thing to drift.
        """
        if self.billing is None:
            return ""
        offer = self.billing.offer(account)
        if offer is None:
            return ""
        token = f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
        if offer == "manage":
            return (
                '<div class="panel"><b>billing</b>'
                '<p style="margin-top:.4rem">Your card, your invoices and cancelling are on '
                "Stripe's page. Cancelling takes effect at the end of the period you paid "
                "for.</p>"
                f'<form method="post" action="{PREFIX}/billing/portal">{token}'
                '<button type="submit" class="quiet">Manage billing</button></form></div>'
            )
        buttons = (
            f'<form method="post" action="{PREFIX}/billing/checkout">{token}'
            '<button type="submit" name="cycle" value="monthly">Billed monthly</button> '
            '<button type="submit" name="cycle" value="annual" class="quiet">'
            "Billed yearly</button></form>"
            '<p class="muted" style="margin-top:.8rem">You pay on a checkout page run by '
            "Link, Stripe's checkout service, which is the seller of record and adds any "
            "sales tax or VAT before you pay; we never see your card. Cancel any time: it "
            "takes effect at the end of the period you paid for. The first charge is "
            "refundable in full for 14 days.</p>"
        )
        if offer == "founder":
            year_ends = datetime.fromisoformat(account.founder_until)
            if year_ends - self.accounts.now() >= TRIAL_MIN_LEAD:
                lead = (
                    f"Your free year ends {_esc(_date(account.founder_until))}. Subscribe "
                    "now and you are not charged until that day; from then on it is half "
                    "price for as long as you stay."
                )
            else:
                lead = (
                    "The founders' rate is half price on Pro for as long as you stay "
                    "subscribed. Your founder number stays either way."
                )
            return (
                '<div class="panel"><b>keep Pro, at the founders\' rate</b>'
                f'<p style="margin-top:.4rem">{lead}</p>{buttons}</div>'
            )
        return (
            '<div class="panel"><b>Pro</b>'
            '<p style="margin-top:.4rem">More nodes, more entries, higher limits. Never a '
            "tool the free plan lacks.</p>"
            f"{buttons}</div>"
        )

    def _connect_recipe(
        self, url: str, *, header_only: bool = False, key: str | None = None
    ) -> str:
        """The four things a connector dialog asks for, in the order it asks for them.

        This is the single most load-bearing text in the product: a stranger who cannot
        complete this has bought nothing. It is one helper so the account door and the
        per-node door can never drift apart.
        """
        bearer = (
            f"Authorization: Bearer {_esc(key)}"
            if key
            else "Authorization: Bearer &lt;your key&gt;"
        )
        rows = (
            f"<tr><td>URL</td><td><code>{_esc(url)}</code></td></tr>"
            "<tr><td>Transport</td><td>Streamable HTTP</td></tr>"
            "<tr><td>Authentication</td><td>none</td></tr>"
            f"<tr><td>Request header</td><td><code>{bearer}</code></td></tr>"
        )
        note = (
            '<p class="muted">Header auth only at this door — the key never goes in the URL.</p>'
            if header_only
            else '<p class="muted">No header field in your client? Put the key in the URL\'s '
            f"last segment instead — <code>{_esc(url)}/&lt;your key&gt;</code> — remembering "
            "that proxies and logs can read a URL. Use the header where you can.</p>"
        )
        return f'<table class="recipe">{rows}</table>{note}'

    def _keys_table(self, account: Account, node, csrf: str, keys=None) -> str:
        user = self.registry.get_user(account.slug)
        if keys is None:
            keys = self.registry.list_keys(user, node)
        if not keys:
            return '<p class="muted">No keys yet.</p>'
        rows = []
        for k in keys:
            status = "revoked" if k.revoked_at else "active"
            action = ""
            if not k.revoked_at:
                action = (
                    f'<form method="post" action="{PREFIX}/keys/{_esc(k.key_id)}/revoke" '
                    f'class="inline"><input type="hidden" name="csrf" value="{_esc(csrf)}">'
                    '<button type="submit" class="danger">revoke</button></form>'
                )
            rows.append(
                f"<tr><td>{_esc(k.label or '-')}</td><td>{status}</td>"
                f"<td>{_esc(_date(k.created_at))}</td><td>{_esc(_date(k.last_used_at))}</td>"
                f"<td>{action}</td></tr>"
            )
        return (
            "<table><tr><th>label</th><th>status</th><th>created</th>"
            "<th>last used</th><th></th></tr>" + "".join(rows) + "</table>"
        )

    def _account_panel(self, account: Account, csrf: str, n_nodes: int) -> str:
        """THE ACCOUNT DOOR — one connector for every node, present and future (ADR-0014).

        ⚠ This panel did not exist until 2026-09-08, and its absence was the launch
        blocker every judge ranked first. The landing page sold "one MCP URL and one key
        for the whole account"; the dashboard offered only per-node URLs and per-node
        keys, and the router's own error message told a user who improvised to "mint an
        account key" — a button nowhere in the product. ``provisioner.add_account_key``
        had exactly one caller, the operator CLI.
        """
        user = self.registry.get_user(account.slug)
        keys = self.registry.list_account_keys(user) if user else []
        live = [k for k in keys if not k.revoked_at]
        url = provisioner.account_key_url(self.mcp_base, account.slug)
        lead = (
            "One connector for the whole account. Set it up once and every node below is "
            "on the other side of it — including nodes you make next month."
            if live
            else "Nothing is connected yet. Mint one key here, paste it into your client "
            "once, and every node is reachable — including nodes you make next month."
        )
        return (
            '<div class="panel"><b>connector</b>'
            f'<p style="margin-top:.4rem">{lead}</p>'
            f"{self._connect_recipe(url, header_only=True)}"
            '<p class="muted">Reads span every node. Writes name theirs: '
            '<code>log_entry(…, node="my-project")</code>. Call <code>list_nodes</code> '
            "for the slugs.</p>"
            f"{self._keys_table(account, None, csrf, keys=keys)}"
            f'<form method="post" action="{PREFIX}/keys/account">'
            f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
            "<label>new account key — which seat will hold it</label>"
            f'<input type="text" name="label" maxlength="{MAX_LABEL}" placeholder="laptop">'
            '<button type="submit">Mint an account key</button></form>'
            '<p class="muted">An account key opens every node you own, now and later. '
            "Revoking it closes all of them at once — the point when a laptop goes missing, "
            "the risk when several seats share one. Mint one per seat.</p>"
            "</div>"
        )

    def _node_panel(self, account: Account, node, csrf: str) -> str:
        url = f"{self.mcp_base}/{account.slug}/{node.slug}"
        user = self.registry.get_user(account.slug)
        n_keys = len(self.registry.list_keys(user, node)) if user else 0
        return (
            f'<div class="panel"><b><code>{_esc(node.slug)}</code></b> '
            f'<span class="muted">created {_esc(_date(node.created_at))}</span>'
            f' · <a href="{PREFIX}/nodes/{_esc(node.slug)}">open</a>'
            f' · <a href="{PREFIX}/nodes/{_esc(node.slug)}/profile">seats &amp; profile</a>'
            f' · <a href="{PREFIX}/nodes/{_esc(node.slug)}/export">export (.zip)</a>'
            # The per-node door is the NARROW tool now, not the default. Folded away so
            # the account door above is what a new user reaches for, but kept one click
            # from the surface because sharing one project is a real need (ADR-0014 §2).
            f"<details><summary>a key for this node alone ({n_keys})</summary>"
            '<p class="muted">The narrow tool — when a seat should see one project and '
            "nothing else. Most people want the account connector above instead.</p>"
            f"{self._connect_recipe(url)}"
            f"{self._keys_table(account, node, csrf)}"
            f'<form method="post" action="{PREFIX}/nodes/{_esc(node.slug)}/keys">'
            f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
            "<label>new key label (which seat will hold it)</label>"
            f'<input type="text" name="label" maxlength="{MAX_LABEL}" '
            'placeholder="one-project seat">'
            '<button type="submit" class="quiet">Mint a node key</button>'
            "</form></details></div>"
        )

    def _dashboard_body(
        self, account: Account, csrf: str, *, flash: str = "", error: str | None = None
    ) -> str:
        user = self.registry.get_user(account.slug)
        nodes = self.registry.list_nodes(user) if user else []
        cap = self._node_cap(account)
        at_cap = cap is not None and len(nodes) >= cap
        panels = "".join(self._node_panel(account, n, csrf) for n in nodes) or (
            '<p class="muted">No nodes yet. A node is one journal — one project\'s memory. '
            "Create one, mint a key, paste both into a connector.</p>"
        )
        billing_panel = self._billing_panel(account, csrf)
        create = (
            '<p class="muted">The free plan holds three nodes. Export one to make room'
            + (", or move to Pro above.</p>" if billing_panel else ", or wait for paid plans.</p>")
            if at_cap
            else f'<form method="post" action="{PREFIX}/nodes" class="panel">'
            f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
            '<label for="node">node name — lowercase letters, digits, hyphens</label>'
            '<input id="node" name="slug" type="text" required maxlength="40" '
            'pattern="[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?" placeholder="my-project">'
            '<button type="submit">Create node</button></form>'
        )
        password = (
            f"<form method=\"post\" action=\"{PREFIX}/password\" class=\"panel\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{_esc(csrf)}\">"
            f"<label>{'change' if account.has_password else 'set a'} password (at least "
            f"{PASSWORD_MIN} characters) — optional; emailed links always work</label>"
            f'<input type="password" name="password" minlength="{PASSWORD_MIN}" '
            'maxlength="256" '
            "autocomplete=\"new-password\" required>"
            "<button type=\"submit\" class=\"quiet\">Save password</button></form>"
        )
        return (
            f"{'<p class=\"ok\">' + _esc(flash) + '</p>' if flash else ''}"
            f"{'<p class=\"err\">' + _esc(error) + '</p>' if error else ''}"
            f"<div class=\"panel\"><code>{_esc(account.slug)}</code> · {_esc(account.email)}<br>"
            f"{self._plan_line(account)}</div>"
            + billing_panel
            # The connector comes FIRST: it is what the landing page promised and what a
            # new account needs before anything below is reachable from a seat.
            + self._account_panel(account, csrf, len(nodes))
            + "<h2>nodes</h2>"
            + panels
            + create
            + "<h2>account</h2>"
            + password
            + f'<form method="post" action="{PREFIX}/logout">'
            f'<input type="hidden" name="csrf" value="{_esc(csrf)}">'
            '<button type="submit" class="quiet">Sign out</button></form>'
        )

    def dashboard(self, req: Request, *, error: str | None = None, status: int = 200) -> Response:
        found = self._require(req, csrf=False)
        if not isinstance(found, _Session):
            return found
        account, csrf = found
        flash = _FLASH.get(req.query.get("m", ""), "")
        return self._page(
            "Dashboard",
            self._dashboard_body(account, csrf, flash=flash, error=error),
            status=status,
            nav="your nodes and keys",
            private=True,
        )

    def create_node(self, req: Request) -> Response:
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        slug = req.form.get("slug", "").strip()
        user = self.registry.get_user(account.slug)
        cap = self._node_cap(account)
        if cap is not None and len(self.registry.list_nodes(user)) >= cap:
            return self.dashboard(req, error=f"The free plan holds {cap} nodes.", status=400)
        try:
            validate_slug(slug, kind="node name")
            provisioner.add_node(self.registry, account.slug, slug)
        except (SlugError, RegistryError) as exc:
            return self.dashboard(req, error=str(exc), status=400)
        return self._redirect(f"{PREFIX}/?m=node-created")

    def mint_key(self, req: Request, node_slug: str) -> Response:
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, csrf = found
        user = self.registry.get_user(account.slug)
        node = self.registry.get_node(user, node_slug) if user else None
        if node is None:
            return self._page("Not found", "<p>No such node.</p>", status=404, private=True)
        label = req.form.get("label", "").strip()[:MAX_LABEL] or None
        raw, _key = provisioner.add_key(self.registry, account.slug, node_slug, label=label)
        urls = provisioner.key_urls(self.mcp_base, account.slug, node_slug, raw)
        body = (
            f"<p class=\"ok\">New key for <code>{_esc(node_slug)}</code>"
            f"{' — ' + _esc(label) if label else ''}. Shown once; copy it now.</p>"
            f"<span class=\"key\">{_esc(raw)}</span>"
            "<h2>connect a seat</h2>"
            f"<div class=\"panel\"><p>URL: <code>{_esc(urls['header'])}</code></p>"
            "<p>Request header: <code>Authorization: Bearer &lt;the key above&gt;</code></p>"
            "<p class=\"muted\">In the Claude connector dialog: transport Streamable HTTP, "
            "authentication none, one request header as above. Clients without a header field "
            "can use the key as the last path segment instead: "
            f"<code>{_esc(urls['header'])}/&lt;key&gt;"
            "</code> — mind that intermediaries may log that form.</p></div>"
            f"<p><a href=\"{PREFIX}/\">Back to the dashboard</a></p>"
        )
        return self._page("Your new key", body, nav="copy it now — it is not stored", private=True)

    def mint_account_key(self, req: Request) -> Response:
        """Mint one key that reaches every node this account owns (ADR-0014 §2).

        Shown once, like a node key, and with the same recipe — but the URL is the
        account door and the key is already substituted into the Bearer line, because
        the screen a user copies from should not make them assemble anything.
        """
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        label = req.form.get("label", "").strip()[:MAX_LABEL] or None
        raw, _key = provisioner.add_account_key(self.registry, account.slug, label=label)
        url = provisioner.account_key_url(self.mcp_base, account.slug)
        body = (
            f'<p class="ok">New account key{" — " + _esc(label) if label else ""}. '
            "Shown once, and never again: copy it now.</p>"
            f'<span class="key">{_esc(raw)}</span>'
            "<h2>connect a seat</h2>"
            f'<div class="panel">{self._connect_recipe(url, header_only=True, key=raw)}'
            '<p class="muted">Every node you own is on the other side of this, including '
            "nodes you make later. Reads span them all; writes name theirs — "
            '<code>log_entry(…, node="my-project")</code>.</p></div>'
            f'<p><a href="{PREFIX}/">Back to the dashboard</a></p>'
        )
        return self._page(
            "Your new account key", body, nav="copy it now — it is not stored", private=True
        )

    def _owns_key(self, account: Account, key_id: str):
        """The account's key with this id, node-scoped OR account-scoped, or None.

        ⚠ ACCOUNT KEYS WERE INVISIBLE HERE (2026-09-08). This iterated
        ``list_keys(user, node)`` only, which filters on scope ``node:{node_id}``; an
        account key carries ``user:{user_id}`` and matched nothing. So the most powerful
        credential the product issues — every node, present and future, read and write —
        would have had no revoke path in the UI at all. Revocation is the half of a
        credential that matters when a laptop goes missing.
        """
        user = self.registry.get_user(account.slug)
        if user is None:
            return None
        for k in self.registry.list_account_keys(user):
            if k.key_id == key_id:
                return k
        for node in self.registry.list_nodes(user):
            for k in self.registry.list_keys(user, node):
                if k.key_id == key_id:
                    return k
        return None

    def revoke_key(self, req: Request, key_id: str) -> Response:
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        if self._owns_key(account, key_id) is None:
            return self._page("Not found", "<p>No such key.</p>", status=404, private=True)
        provisioner.revoke_key(self.registry, key_id)
        return self._redirect(f"{PREFIX}/?m=key-revoked")

    def export(self, req: Request, node_slug: str) -> Response:
        found = self._require(req, csrf=False)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        user = self.registry.get_user(account.slug)
        if user is None or self.registry.get_node(user, node_slug) is None:
            return self._page("Not found", "<p>No such node.</p>", status=404, private=True)
        path = provisioner.export_node(self.registry, account.slug, node_slug)
        data = path.read_bytes()
        filename = f"boonyard-{account.slug}-{node_slug}-{path.stem.split('_', 1)[-1]}.zip"
        return (
            200,
            [
                ("Content-Type", "application/zip"),
                ("Content-Disposition", f'attachment; filename="{quote(filename)}"'),
                ("Cache-Control", "no-store"),
                *self._security_headers(),
            ],
            data,
        )

    def set_password(self, req: Request) -> Response:
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        try:
            self.accounts.set_password(account.account_id, req.form.get("password", ""))
        except AccountError as exc:
            return self.dashboard(req, error=str(exc), status=400)
        return self._redirect(f"{PREFIX}/?m=password-set")

    # -- billing (ADR-0011) -----------------------------------------------------
    def _handoff(self, url: str, label: str) -> Response:
        """Send the browser to Stripe from a page, not a redirect.

        A 303 after a form POST is governed by the policy's ``form-action 'self'``, and
        Chrome refuses it for another site. So the answer is a page that forwards itself
        and carries the link for anyone it does not: the policy stays exactly as pinned.
        """
        return self._page(
            "On to Stripe",
            "<p>Stripe handles the payment on its own page. We never see your card.</p>"
            f'<p><a class="go" href="{_esc(url)}">{_esc(label)}</a></p>'
            '<p class="muted">Not moving? Press the button.</p>',
            head=f'<meta http-equiv="refresh" content="0;url={_esc(url)}">',
            nav="one more step",
            private=True,
        )

    def _billing_failed(self, exc: BillingError) -> Response:
        print(f"boonyardnn: billing failed: {exc}", file=sys.stderr, flush=True)
        return self._page(
            "Billing is not answering",
            "<p>We could not reach Stripe just now. Nothing was charged and nothing "
            "changed. Try again in a few minutes, or write to "
            '<a href="mailto:hello@boonyard.com">hello@boonyard.com</a>.</p>'
            f'<p><a href="{PREFIX}/">Back to the dashboard</a></p>',
            status=503,
            private=True,
        )

    def billing_checkout(self, req: Request) -> Response:
        """Start a Checkout session for Pro and hand the browser to Stripe."""
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        if self.billing.offer(account) not in ("upgrade", "founder"):
            return self._page("Not found", "<p>Nothing to buy here.</p>", status=404, private=True)
        cycle = req.form.get("cycle", "")
        if cycle not in CYCLES:
            return self._page(
                "Refused", "<p>Choose monthly or yearly.</p>", status=400, private=True
            )
        try:
            url = self.billing.start_checkout(account, cycle)
        except BillingError as exc:
            return self._billing_failed(exc)
        return self._handoff(url, "Continue to checkout")

    def billing_portal(self, req: Request) -> Response:
        """Open Stripe's customer portal: card, invoices, cancellation."""
        found = self._require(req, csrf=True)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        if not self.billing.available_to(account) or not account.stripe_customer_id:
            return self._page("Not found", "<p>No billing to manage.</p>", status=404, private=True)
        try:
            url = self.billing.open_portal(account)
        except BillingError as exc:
            return self._billing_failed(exc)
        return self._handoff(url, "Continue to billing")

    def billing_done(self, req: Request) -> Response:
        """Back from Checkout: record the result now instead of waiting for the webhook."""
        found = self._require(req, csrf=False)
        if not isinstance(found, _Session):
            return found
        account, _csrf = found
        try:
            updated = self.billing.finish_checkout(account, req.query.get("session_id", ""))
        except BillingError as exc:
            # The webhook will still land; this page only could not confirm it early.
            print(f"boonyardnn: checkout return not confirmed: {exc}", file=sys.stderr, flush=True)
            return self._redirect(f"{PREFIX}/?m=plan-pending")
        done = bool(updated.stripe_subscription_id)
        return self._redirect(f"{PREFIX}/?m={'plan-updated' if done else 'plan-pending'}")

    def stripe_webhook(self, req: Request) -> Response:
        """Stripe's deliveries. The signature over the raw body is the only credential."""
        status, word = self.billing.handle_event(
            req.body, req.headers.get("Stripe-Signature"), now=self._clock()
        )
        # One word per delivery: the event type, or why it was refused. Never the body.
        print(f"boonyardnn: stripe webhook {status} {word}", file=sys.stderr, flush=True)
        body = json.dumps({"received": status == 200}).encode("utf-8")
        return status, [("Content-Type", "application/json"), ("Cache-Control", "no-store")], body


# --------------------------------------------------------------------------
# HTTP transport
# --------------------------------------------------------------------------
def make_web_handler(app: WebApp):
    """A ``BaseHTTPRequestHandler`` bound to one app. Never logs the URL."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # the URL may carry a one-time token — never log it
            pass

        def _client_ip(self) -> str:
            forwarded = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For")
            if forwarded:
                return forwarded.split(",")[0].strip()[:64]
            return self.client_address[0]

        @staticmethod
        def _body_limit(rel: str) -> int:
            return WEBHOOK_MAX_BODY if rel.rstrip("/") == WEBHOOK_PATH else MAX_BODY

        def _request(self, method: str) -> Request | None:
            full = self.path
            path, _, query = full.partition("?")
            if path == PREFIX:
                rel = "/"
            elif path.startswith(PREFIX + "/"):
                rel = path[len(PREFIX) :]
            else:
                return None
            length = int(self.headers.get("Content-Length") or 0)
            if length > self._body_limit(rel):
                return Request(method, rel, {}, self.headers, b"", self._client_ip())
            body = self.rfile.read(length) if length else b""
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie") or "")
            except http.cookies.CookieError:
                jar = http.cookies.SimpleCookie()
            cookies = {k: m.value for k, m in jar.items()}
            return Request(
                method,
                rel,
                _first(parse_qs(query, keep_blank_values=True)),
                self.headers,
                body,
                self._client_ip(),
                cookies,
            )

        def _send(
            self, status: int, headers: list[tuple[str, str]], body: bytes, *, head: bool = False
        ) -> None:
            self.send_response(status)
            has_len = False
            for name, value in headers:
                self.send_header(name, value)
                has_len = has_len or name.lower() == "content-length"
            if not has_len:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body and not head:
                self.wfile.write(body)

        def _serve(self, method: str, *, head: bool = False) -> None:
            req = self._request(method)
            if req is None:
                self._send(404, [("Content-Type", "text/plain")], b"not found\n", head=head)
                return
            sent = int(self.headers.get("Content-Length") or 0)
            if req.method == "POST" and sent > self._body_limit(req.path):
                self._send(413, [("Content-Type", "text/plain")], b"too large\n")
                return
            try:
                status, headers, body = app.handle(req)
            except Exception as exc:  # noqa: BLE001 — type name only; no path, no token
                print(f"boonyardnn: internal error: {type(exc).__name__}", file=sys.stderr)
                status, headers, body = app._page(
                    "Something went wrong", "<p>Internal error. Nothing was lost.</p>", status=500
                )
            self._send(status, headers, body, head=head)

        def do_GET(self):
            self._serve("GET")

        def do_HEAD(self):  # the headers a GET would send, no body (monitors, curl -I)
            self._serve("GET", head=True)

        def do_POST(self):
            self._serve("POST")

    return _Handler


def make_web_httpd(app: WebApp, host: str = DEFAULT_HOST, port: int = DEFAULT_WEB_PORT):
    """Build (but don't start) the threaded server. Port 0 = ephemeral (tests)."""
    return ThreadingHTTPServer((host, port), make_web_handler(app))


def serve_web(app: WebApp, *, host: str = DEFAULT_HOST, port: int = DEFAULT_WEB_PORT) -> None:
    """Run the web app forever on ``host:port`` (blocks). Ctrl-C to stop."""
    httpd = make_web_httpd(app, host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()
    finally:
        httpd.server_close()
