"""Billing (ADR-0011), against a fake Stripe: the tier authority, the schema change, the
signature check, Checkout and the portal, the webhook, and the nightly reconciliation.

The fake is a real HTTP server speaking the four endpoints ``billing.py`` calls, in the
shapes Stripe's API reference gave on 2026-12-20 (the period end on the subscription's
items; an invoice's subscription under ``parent.subscription_details``). Nothing here
talks to Stripe.
"""

import contextlib
import hashlib
import hmac
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from boonyardnn import billing as billing_mod
from boonyardnn.accounts import (
    PAYMENT_GRACE,
    Account,
    Accounts,
    effective_tier,
    entitlement,
)
from boonyardnn.billing import (
    Billing,
    BillingConfig,
    BillingError,
    SignatureError,
    StripeClient,
    config_from_env,
    mirror_all,
    read_subscription,
    verify_signature,
)
from boonyardnn.cli import main
from boonyardnn.legal import TERMS_HTML
from boonyardnn.registry import Registry
from boonyardnn.router import tier_now
from boonyardnn.web import COOKIE, FREE_NODE_CAP, WEBHOOK_PATH

from . import test_landing
from .support import ServedWeb, TmpRoot

SECRET = "whsec_test_secret"
T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _account(**over) -> Account:
    base = dict(
        account_id="acct-1",
        email="a@example.test",
        slug="alice",
        plan="free",
        founder_no=None,
        founder_until=None,
        verified_at=T0.isoformat(),
        status="active",
        created_at=T0.isoformat(),
        last_login_at=None,
        has_password=False,
    )
    base.update(over)
    return Account(**base)


def _sign(payload: bytes, *, secret: str = SECRET, at: float | None = None) -> str:
    stamp = int(time.time() if at is None else at)
    mac = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={mac}"


# --------------------------------------------------------------------------
# The one authority
# --------------------------------------------------------------------------
class EntitlementTests(unittest.TestCase):
    def test_owner_is_pro_with_no_end(self):
        ent = entitlement(_account(plan="owner"), T0)
        self.assertEqual((ent.tier, ent.until), ("pro", None))

    def test_free_is_free(self):
        self.assertEqual(entitlement(_account(), T0).tier, "free")
        self.assertIsNone(entitlement(_account(), T0).until)

    def test_a_founder_is_pro_until_the_year_ends_and_free_after(self):
        year_ends = T0 + timedelta(days=100)
        founder = _account(plan="founder", founder_no=3, founder_until=year_ends.isoformat())
        self.assertEqual(entitlement(founder, T0), entitlement(founder, T0))
        self.assertEqual(entitlement(founder, T0).tier, "pro")
        self.assertEqual(entitlement(founder, T0).until, year_ends)
        self.assertEqual(entitlement(founder, year_ends).tier, "free")
        self.assertEqual(effective_tier(founder, year_ends + timedelta(days=1)), "free")

    def test_a_founder_who_subscribes_stays_pro_after_the_year(self):
        year_ends = T0 - timedelta(days=5)
        paid = T0 + timedelta(days=20)
        founder = _account(
            plan="founder",
            founder_no=3,
            founder_until=year_ends.isoformat(),
            stripe_subscription_id="sub_1",
            plan_until=paid.isoformat(),
            plan_renews=True,
        )
        self.assertEqual(entitlement(founder, T0).tier, "pro")
        self.assertEqual(entitlement(founder, T0).until, paid + PAYMENT_GRACE)

    def test_a_renewing_subscription_has_the_grace_and_a_cancelled_one_does_not(self):
        paid = T0 + timedelta(days=10)
        renewing = _account(plan="pro", plan_until=paid.isoformat(), plan_renews=True)
        ending = _account(plan="pro", plan_until=paid.isoformat(), plan_renews=False)
        self.assertEqual(effective_tier(renewing, paid + timedelta(hours=1)), "pro")
        self.assertEqual(effective_tier(renewing, paid + PAYMENT_GRACE), "free")
        self.assertEqual(effective_tier(ending, paid - timedelta(seconds=1)), "pro")
        self.assertEqual(effective_tier(ending, paid), "free")

    def test_the_grace_is_the_one_the_terms_promise(self):
        self.assertEqual(PAYMENT_GRACE, timedelta(days=7))
        # The sentence was reworded on 2026-12-20 (boonyard #210, #211); the 7 days did not move.
        self.assertIn("continue for 7 days while the payment is retried", TERMS_HTML)

    def test_the_router_reads_the_mirror_and_only_compares_a_date(self):
        with TmpRoot() as tmp:
            user = tmp.registry.create_user("alice", "a@example.test")
            self.assertIsNone(user.tier)  # a record from before the mirror carried a tier
            self.assertEqual(tier_now(tmp.registry.set_plan(user, "founder"), T0), "pro")
            until = (T0 + timedelta(days=1)).isoformat()
            user = tmp.registry.set_entitlement(user, "founder", "pro", until)
            self.assertEqual(tier_now(user, T0), "pro")
            self.assertEqual(tier_now(user, T0 + timedelta(days=2)), "free")
            user = tmp.registry.set_entitlement(user, "founder", "free", None)
            self.assertEqual(tier_now(user, T0), "free")  # a founder name is not a tier


# --------------------------------------------------------------------------
# The schema change, on a database that already exists
# --------------------------------------------------------------------------
_OLD_DDL = """
CREATE TABLE account (
    account_id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, slug TEXT NOT NULL UNIQUE,
    password_hash TEXT, verified_at TEXT, plan TEXT NOT NULL DEFAULT 'free',
    founder_no INTEGER UNIQUE, founder_until TEXT, status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL, last_login_at TEXT
);
"""


class SchemaTests(unittest.TestCase):
    def test_an_existing_users_db_gains_the_columns_and_keeps_its_rows(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "system").mkdir()
            conn = sqlite3.connect(root / "system" / "users.db")
            conn.executescript(_OLD_DDL)
            conn.execute(
                "INSERT INTO account (account_id, email, slug, plan, founder_no, founder_until, "
                "verified_at, created_at) VALUES ('a1','m@example.test','mike','founder',1,"
                "'2027-09-07T03:30:00+00:00','2026-09-07T03:30:00+00:00',"
                "'2026-09-07T03:30:00+00:00')"
            )
            conn.commit()
            conn.close()
            for _ in range(2):  # the second start must be a no-op, not a duplicate-column error
                acc = Accounts(root)
                mike = acc.get_by_slug("mike")
                self.assertEqual((mike.plan, mike.founder_no), ("founder", 1))
                self.assertIsNone(mike.stripe_customer_id)
                self.assertIsNone(mike.plan_until)
                self.assertFalse(mike.plan_renews)
            self.assertTrue(acc.claim_stripe_event("evt_1", "invoice.paid"))

    def test_apply_subscription_moves_free_and_pro_and_never_touches_identity(self):
        with TmpRoot() as tmp:
            acc = Accounts(tmp.root, founder_seats=1)
            end = T0 + timedelta(days=30)

            def signup(slug):
                account, _kind, token = acc.begin_signup(f"{slug}@example.test", slug)
                return acc.verify(token)

            founder, free = signup("first"), signup("second")
            self.assertEqual((founder.plan, free.plan), ("founder", "free"))
            for who in (founder, free):
                acc.apply_subscription(
                    who.account_id,
                    customer_id="cus_" + who.slug,
                    subscription_id="sub_" + who.slug,
                    plan_until=end,
                    renews=True,
                )
            self.assertEqual(acc.get_by_slug("first").plan, "founder")
            self.assertEqual(acc.get_by_slug("second").plan, "pro")
            self.assertEqual(acc.get_by_stripe_customer("cus_second").slug, "second")
            self.assertEqual([a.slug for a in acc.list_subscribed()], ["first", "second"])
            for who in (founder, free):
                acc.apply_subscription(
                    who.account_id,
                    customer_id=None,
                    subscription_id=None,
                    plan_until=T0,
                    renews=True,  # ignored: nothing renews without a subscription
                )
            ended = acc.get_by_slug("second")
            self.assertEqual((ended.plan, ended.plan_renews), ("free", False))
            self.assertEqual(ended.stripe_customer_id, "cus_second")  # kept for next time
            self.assertEqual(acc.get_by_slug("first").plan, "founder")
            self.assertEqual(acc.list_subscribed(), [])

    def test_an_event_is_claimed_once_and_can_be_handed_back(self):
        with TmpRoot() as tmp:
            acc = Accounts(tmp.root)
            self.assertTrue(acc.claim_stripe_event("evt_9", "invoice.paid"))
            self.assertFalse(acc.claim_stripe_event("evt_9", "invoice.paid"))
            acc.release_stripe_event("evt_9")
            self.assertTrue(acc.claim_stripe_event("evt_9", "invoice.paid"))


# --------------------------------------------------------------------------
# The signature
# --------------------------------------------------------------------------
class SignatureTests(unittest.TestCase):
    BODY = b'{"id":"evt_1","type":"invoice.paid"}'

    def _check(self, header, *, body=None, secret=SECRET, now=1_800_000_000.0):
        verify_signature(
            self.BODY if body is None else body, header, secret, now=now, tolerance=300
        )

    def test_a_good_signature_passes(self):
        self._check(_sign(self.BODY, at=1_800_000_000))

    def test_a_changed_body_a_wrong_secret_and_an_old_stamp_all_fail(self):
        good = _sign(self.BODY, at=1_800_000_000)
        with self.assertRaises(SignatureError):
            self._check(good, body=self.BODY + b" ")
        with self.assertRaises(SignatureError):
            self._check(good, secret="whsec_other")
        with self.assertRaises(SignatureError):
            self._check(good, now=1_800_000_000 + 301)

    def test_any_one_of_several_v1_entries_may_match_and_v0_never_does(self):
        good = _sign(self.BODY, at=1_800_000_000)
        stamp, mac = good.split(",")
        self._check(f"{stamp},v1={'0' * 64},{mac},v0=ignored,extra=1")
        with self.assertRaises(SignatureError):
            self._check(f"{stamp},v0={mac.split('=')[1]}")

    def test_a_missing_or_malformed_header_fails(self):
        for header in (None, "", "v1=abc", "t=notanumber,v1=abc", "t=1800000000"):
            with self.subTest(header=header), self.assertRaises(SignatureError):
                self._check(header)


# --------------------------------------------------------------------------
# Stripe's shape, read in one place
# --------------------------------------------------------------------------
def _sub(sub_id="sub_1", *, status="active", end=None, customer="cus_1", account=None, **over):
    end = int((end or T0 + timedelta(days=30)).timestamp())
    obj = {
        "id": sub_id,
        "object": "subscription",
        "status": status,
        "customer": customer,
        "cancel_at_period_end": False,
        "cancel_at": None,
        "canceled_at": None,
        "ended_at": None,
        "metadata": {"account_id": account} if account else {},
        "items": {"object": "list", "data": [{"id": "si_1", "current_period_end": end}]},
    }
    obj.update(over)
    return obj


class ReadSubscriptionTests(unittest.TestCase):
    def test_the_period_end_is_read_from_the_items(self):
        state = read_subscription(_sub(account="acct-1"))
        self.assertTrue(state.live and state.renews)
        self.assertEqual(state.end, T0 + timedelta(days=30))
        self.assertEqual((state.customer_id, state.account_id), ("cus_1", "acct-1"))

    def test_the_older_top_level_field_still_works(self):
        end = int((T0 + timedelta(days=9)).timestamp())
        state = read_subscription(_sub(items={"data": []}, current_period_end=end))
        self.assertEqual(state.end, T0 + timedelta(days=9))

    def test_set_to_cancel_does_not_renew_and_ends_on_the_day(self):
        state = read_subscription(_sub(cancel_at_period_end=True))
        self.assertTrue(state.live)
        self.assertFalse(state.renews)
        self.assertEqual(state.end, T0 + timedelta(days=30))
        early = int((T0 + timedelta(days=3)).timestamp())
        self.assertEqual(read_subscription(_sub(cancel_at=early)).end, T0 + timedelta(days=3))

    def test_statuses(self):
        for status in ("active", "trialing", "past_due"):
            self.assertTrue(read_subscription(_sub(status=status)).live, status)
        for status in ("canceled", "unpaid", "incomplete", "incomplete_expired", "paused"):
            state = read_subscription(_sub(status=status))
            self.assertFalse(state.live or state.renews, status)

    def test_a_cancelled_one_ends_when_stripe_says_it_ended(self):
        ended = int((T0 - timedelta(days=1)).timestamp())
        state = read_subscription(_sub(status="canceled", ended_at=ended))
        self.assertEqual(state.end, T0 - timedelta(days=1))

    def test_an_expanded_customer_is_reduced_to_its_id(self):
        self.assertEqual(read_subscription(_sub(customer={"id": "cus_9"})).customer_id, "cus_9")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
class ConfigTests(unittest.TestCase):
    FULL = {
        "STRIPE_API_KEY": "rk_live_abc",
        "STRIPE_WEBHOOK_SECRET": "whsec_x",
        "PRO_PRICE_ID_MONTHLY": "price_m",
        "PRO_PRICE_ID_ANNUAL": "price_y",
        "FOUNDER_COUPON_ID": "FOUNDER50",
    }

    def test_no_key_means_off(self):
        self.assertIsNone(config_from_env({}))
        self.assertIsNone(config_from_env({"PRO_PRICE_ID_MONTHLY": "price_m"}))

    def test_a_half_configured_server_is_an_error_that_names_what_is_missing(self):
        env = dict(self.FULL)
        del env["PRO_PRICE_ID_ANNUAL"], env["STRIPE_WEBHOOK_SECRET"]
        with self.assertRaises(BillingError) as caught:
            config_from_env(env)
        self.assertIn("PRO_PRICE_ID_ANNUAL, STRIPE_WEBHOOK_SECRET", str(caught.exception))

    def test_a_sandbox_key_needs_an_allowlist_and_a_live_key_does_not(self):
        live = config_from_env(self.FULL)
        self.assertFalse(live.sandbox)
        self.assertIsNone(live.only)
        self.assertEqual(live.founder_coupon, "FOUNDER50")
        sandbox = dict(self.FULL, STRIPE_API_KEY="rk_test_abc")
        with self.assertRaises(BillingError) as caught:
            config_from_env(sandbox)
        self.assertIn("BOONYARDNN_BILLING_ONLY", str(caught.exception))
        allowed = config_from_env(dict(sandbox, BOONYARDNN_BILLING_ONLY="jacoboon, mike-jones"))
        self.assertTrue(allowed.sandbox)
        self.assertEqual(allowed.only, frozenset({"jacoboon", "mike-jones"}))

    def test_managed_payments_is_off_unless_set_and_a_misspelt_switch_is_an_error(self):
        self.assertFalse(config_from_env(self.FULL).managed_payments)
        for word in ("1", "true", "YES", " on "):
            cfg = config_from_env(dict(self.FULL, STRIPE_MANAGED_PAYMENTS=word))
            self.assertTrue(cfg.managed_payments, word)
        for word in ("0", "false", "No", "off", ""):
            cfg = config_from_env(dict(self.FULL, STRIPE_MANAGED_PAYMENTS=word))
            self.assertFalse(cfg.managed_payments, word)
        with self.assertRaises(BillingError) as caught:
            config_from_env(dict(self.FULL, STRIPE_MANAGED_PAYMENTS="maybe"))
        self.assertIn("STRIPE_MANAGED_PAYMENTS", str(caught.exception))

    def test_only_two_cycles_exist(self):
        cfg = config_from_env(self.FULL)
        self.assertEqual(
            (cfg.price_for("monthly"), cfg.price_for("annual")), ("price_m", "price_y")
        )
        with self.assertRaises(BillingError):
            cfg.price_for("weekly")


# --------------------------------------------------------------------------
# A fake Stripe
# --------------------------------------------------------------------------
class FakeStripe:
    """The four endpoints billing calls, on an ephemeral port. Records every request."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.headers: list[dict] = []
        self.sessions: dict[str, dict] = {}
        self.subscriptions: dict[str, dict] = {}
        self.down = False
        self.gone_customers: set[str] = set()  # ids Stripe "no longer has"
        self.gone_prices: set[str] = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _route(self, method):
                path, _, query = self.path.partition("?")
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode() if length else query
                params = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
                fake.calls.append((method, path, params))
                fake.headers.append(dict(self.headers))
                if fake.down:
                    return self._answer(500, {"error": {"type": "api_error"}})
                status, payload = fake.respond(method, path, params)
                self._answer(status, payload)

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def respond(self, method, path, params):
        missing = (404, {"error": {"type": "invalid_request_error", "code": "resource_missing"}})
        if (method, path) == ("POST", "/v1/checkout/sessions"):
            # Stripe's own shape for an id it does not have: 400, and the parameter named.
            for param, gone in (
                ("customer", self.gone_customers),
                ("line_items[0][price]", self.gone_prices),
            ):
                if params.get(param) in gone:
                    return 400, {
                        "error": {
                            "type": "invalid_request_error",
                            "code": "resource_missing",
                            "param": param,
                            "message": f"No such {param}: '{params[param]}'",
                        }
                    }
            sid = f"cs_test_{len(self.sessions) + 1}"
            self.sessions[sid] = {
                "id": sid,
                "object": "checkout.session",
                "mode": params.get("mode"),
                "status": "open",
                "url": f"https://checkout.stripe.test/c/{sid}",
                "client_reference_id": params.get("client_reference_id"),
                "customer": params.get("customer"),
                "subscription": None,
                "_params": params,
            }
            return 200, self.sessions[sid]
        if method == "GET" and path.startswith("/v1/checkout/sessions/"):
            found = self.sessions.get(path.rsplit("/", 1)[1])
            return (200, found) if found else missing
        if (method, path) == ("POST", "/v1/billing_portal/sessions"):
            return 200, {
                "id": "bps_1",
                "url": f"https://billing.stripe.test/p/{params['customer']}",
            }
        if (method, path) == ("GET", "/v1/subscriptions"):
            live = [s for s in self.subscriptions.values() if s["status"] != "canceled"]
            limit = int(params.get("limit", "10"))
            after = params.get("starting_after")
            if after:
                ids = [s["id"] for s in live]
                live = live[ids.index(after) + 1 :]
            return 200, {
                "object": "list",
                "url": "/v1/subscriptions",
                "data": live[:limit],
                "has_more": len(live) > limit,
            }
        if method == "GET" and path.startswith("/v1/subscriptions/"):
            found = self.subscriptions.get(path.rsplit("/", 1)[1])
            return (200, found) if found else missing
        return missing

    # -- what a person does on Stripe's side ------------------------------------
    def pay(self, session_id, *, sub_id="sub_1", customer="cus_1", end=None, status="active"):
        """The customer completed Checkout: a subscription now exists."""
        session = self.sessions[session_id]
        account = session["_params"].get("subscription_data[metadata][account_id]")
        self.subscriptions[sub_id] = _sub(
            sub_id, status=status, end=end, customer=customer, account=account
        )
        session.update(status="complete", subscription=sub_id, customer=customer)
        return self.subscriptions[sub_id]

    def calls_to(self, method, prefix):
        return [c for c in self.calls if c[0] == method and c[1].startswith(prefix)]


def _event(event_type, obj, event_id="evt_1"):
    payload = json.dumps(
        {"id": event_id, "object": "event", "type": event_type, "data": {"object": obj}}
    ).encode()
    return payload, {"Stripe-Signature": _sign(payload), "Content-Type": "application/json"}


class BillingCase(unittest.TestCase):
    """A served web app with billing wired to a fake Stripe, and a clock that can move."""

    seats = 0  # everyone who signs up is Free unless a test wants founders

    def setUp(self):
        self._root = TmpRoot().__enter__()
        self.addCleanup(self._root.__exit__, None, None, None)
        self.now = T0
        self.reg = self._root.registry
        self.acc = Accounts(self._root.root, clock=lambda: self.now, founder_seats=self.seats)
        self.web = ServedWeb(self.reg, self.acc).__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.stripe = FakeStripe()
        self.addCleanup(self.stripe.close)
        self.config = BillingConfig(
            api_key="rk_test_x",
            webhook_secret=SECRET,
            price_monthly="price_m",
            price_annual="price_y",
            founder_coupon="FOUNDER50",
            api_base=self.stripe.base,
        )
        self.billing = Billing(
            self.acc,
            self.reg,
            StripeClient(self.config.api_key, base_url=self.stripe.base),
            self.config,
            web_base=self.web.app.web_base,
        )
        self.web.app.billing = self.billing

    def join(self, slug="alice"):
        """Sign up, verify, and return the account (signed in)."""
        self.web.cookies.clear()
        status, _h, _b = self.web.submit(
            "/signup", {"email": f"{slug}@example.test", "slug": slug, "password": ""}
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.web.press(self.web.last_link())[0], 303)
        return self.acc.get_by_slug(slug)

    def sign_in(self, slug):
        """A fresh session for ``slug`` (the clock may have moved past the old one)."""
        raw, _csrf = self.acc.open_session(self.acc.get_by_slug(slug).account_id)
        self.web.cookies.clear()
        self.web.cookies[COOKIE] = raw

    def dashboard(self) -> str:
        status, _h, body = self.web.get("/")
        self.assertEqual(status, 200)
        return body.decode()

    def checkout(self, cycle="monthly"):
        return self.web.post("/billing/checkout", {"csrf": self.web.csrf(), "cycle": cycle})

    def hook(self, event_type, obj, event_id="evt_1"):
        payload, headers = _event(event_type, obj, event_id)
        req_headers = {"Stripe-Signature": headers["Stripe-Signature"]}
        return self.web.post_raw(WEBHOOK_PATH, payload, req_headers)

    def tier(self, slug="alice") -> str:
        return tier_now(self.reg.get_user(slug), self.now)


class OffTests(BillingCase):
    def test_with_billing_off_nothing_is_offered_and_the_routes_do_not_exist(self):
        self.web.app.billing = None
        self.join()
        page = self.dashboard()
        self.assertNotIn("/billing/", page)
        self.assertIn("up to 3 nodes", page)
        self.assertEqual(self.checkout()[0], 404)
        self.assertEqual(self.web.post("/billing/portal", {"csrf": self.web.csrf()})[0], 404)
        self.assertEqual(self.hook("invoice.paid", {"id": "in_1"})[0], 404)
        self.assertEqual(self.stripe.calls, [])

    def test_an_allowlist_hides_billing_from_everyone_else(self):
        self.billing.config = BillingConfig(**{**self.config.__dict__, "only": frozenset({"bob"})})
        self.join("alice")
        self.assertNotIn("/billing/", self.dashboard())
        self.assertEqual(self.checkout()[0], 404)
        self.join("bob")
        self.assertIn("/billing/checkout", self.dashboard())


class CheckoutTests(BillingCase):
    def test_checkout_needs_the_session_s_csrf_token(self):
        self.join()
        status, _h, _b = self.web.post("/billing/checkout", {"csrf": "wrong", "cycle": "monthly"})
        self.assertEqual(status, 403)
        self.assertEqual(self.stripe.calls, [])

    def test_an_unknown_cycle_is_refused_before_stripe_is_asked(self):
        self.join()
        self.assertEqual(self.checkout("weekly")[0], 400)
        self.assertEqual(self.stripe.calls, [])

    def test_a_free_account_is_sent_to_stripe_with_the_right_session(self):
        account = self.join()
        page = self.dashboard()
        self.assertIn("Billed monthly", page)
        self.assertIn("Billed yearly", page)
        self.assertNotIn("$", page)  # no third copy of the price to drift
        status, headers, body = self.checkout("annual")
        self.assertEqual(status, 200)
        # A page that forwards, not a redirect: the pinned policy is untouched.
        self.assertEqual(headers["Content-Security-Policy"], test_landing.TabIconTests.CSP)
        self.assertIn(
            b'<meta http-equiv="refresh" content="0;url=https://checkout.stripe.test/c/cs_test_1">',
            body,
        )
        self.assertIn(b'href="https://checkout.stripe.test/c/cs_test_1"', body)
        ((_method, _path, sent),) = self.stripe.calls
        self.assertEqual(sent["mode"], "subscription")
        self.assertEqual(sent["line_items[0][price]"], "price_y")
        self.assertEqual(sent["line_items[0][quantity]"], "1")
        self.assertEqual(sent["client_reference_id"], account.account_id)
        self.assertEqual(sent["subscription_data[metadata][account_id]"], account.account_id)
        self.assertEqual(sent["customer_email"], "alice@example.test")
        self.assertNotIn("customer", sent)
        self.assertNotIn("discounts[0][coupon]", sent)
        self.assertNotIn("subscription_data[trial_end]", sent)
        self.assertNotIn("managed_payments[enabled]", sent)  # off unless configured
        self.assertTrue(
            sent["success_url"].endswith("/app/billing/done?session_id={CHECKOUT_SESSION_ID}")
        )
        self.assertTrue(sent["cancel_url"].endswith("/app/"))
        seen = self.stripe.headers[0]
        self.assertEqual(seen["Authorization"], "Bearer rk_test_x")
        self.assertEqual(seen["Stripe-Version"], billing_mod.STRIPE_VERSION)

    # What Stripe's own setup page lists under "Remove from code" for Managed Payments
    # (read 2026-12-20), as form-key prefixes. Billing sends none of them today; this
    # keeps it that way.
    NOT_WITH_MANAGED_PAYMENTS = (
        "automatic_tax",
        "tax_id_collection",
        "adaptive_pricing",
        "payment_method_",
        "saved_payment_method_options",
        "customer_update",
        "shipping_",
        "custom_text",
        "invoice_creation",
        "subscription_data[default_tax_rates]",
        "subscription_data[application_fee_percent]",
        "subscription_data[on_behalf_of]",
        "subscription_data[transfer_data]",
        "subscription_data[invoice_settings]",
    )

    def managed(self):
        self.billing.config = BillingConfig(**{**self.config.__dict__, "managed_payments": True})

    def test_managed_payments_adds_one_parameter_and_changes_nothing_else(self):
        self.join()
        self.assertEqual(self.checkout()[0], 200)
        self.managed()
        self.assertEqual(self.checkout()[0], 200)
        plain, managed = (sent for _m, _p, sent in self.stripe.calls)
        self.assertEqual(managed["managed_payments[enabled]"], "true")
        self.assertEqual(
            {k: v for k, v in managed.items() if k != "managed_payments[enabled]"}, plain
        )
        for prefix in self.NOT_WITH_MANAGED_PAYMENTS:
            self.assertFalse([k for k in managed if k.startswith(prefix)], prefix)

    def test_a_managed_checkout_survives_a_customer_stripe_no_longer_has(self):
        account = self.join()
        self.acc.set_stripe_customer(account.account_id, "cus_old")
        self.stripe.gone_customers.add("cus_old")
        self.managed()
        self.assertEqual(self.checkout()[0], 200)
        first, second = (sent for _m, _p, sent in self.stripe.calls)
        self.assertEqual(first["managed_payments[enabled]"], "true")
        self.assertEqual(second["managed_payments[enabled]"], "true")
        self.assertEqual(second["customer_email"], "alice@example.test")

    def test_when_stripe_is_down_the_page_says_so_and_nothing_changes(self):
        self.join()
        self.stripe.down = True
        with contextlib.redirect_stderr(io.StringIO()):
            status, _h, body = self.checkout()
        self.assertEqual(status, 503)
        self.assertIn(b"Nothing was charged", body)
        self.assertEqual(self.acc.get_by_slug("alice").plan, "free")

    def test_a_refusal_from_stripe_carries_its_status_code_and_parameter(self):
        client = StripeClient("rk_test_x", base_url=self.stripe.base)
        with self.assertRaises(BillingError) as missing:
            client.get("/v1/subscriptions/sub_nope")
        self.assertEqual(str(missing.exception), "Stripe answered 404 (resource_missing)")
        self.assertEqual(
            (missing.exception.status, missing.exception.code, missing.exception.param),
            (404, "resource_missing", None),
        )
        self.stripe.gone_customers.add("cus_old")
        with self.assertRaises(BillingError) as gone:
            client.post("/v1/checkout/sessions", {"customer": "cus_old"})
        self.assertEqual(
            (gone.exception.status, gone.exception.code, gone.exception.param),
            (400, "resource_missing", "customer"),
        )
        self.assertNotIn("cus_old", str(gone.exception))  # ids stay in Stripe's log
        plain = BillingError("an unknown billing cycle")
        self.assertEqual((plain.status, plain.code, plain.param), (None, None, None))

    def test_a_customer_stripe_no_longer_has_starts_again_by_email(self):
        account = self.join()
        self.acc.set_stripe_customer(account.account_id, "cus_old")
        self.stripe.gone_customers.add("cus_old")
        status, _h, body = self.checkout()
        self.assertEqual(status, 200)
        self.assertIn(b"https://checkout.stripe.test/c/cs_test_1", body)
        first, second = (sent for _m, _p, sent in self.stripe.calls)
        self.assertEqual(first["customer"], "cus_old")
        self.assertNotIn("customer_email", first)
        self.assertNotIn("customer", second)
        self.assertEqual(second["customer_email"], "alice@example.test")
        # everything else about the session is the same request
        for key in ("mode", "line_items[0][price]", "client_reference_id", "success_url"):
            self.assertEqual(first[key], second[key])
        # nothing is forgotten until someone actually pays
        self.assertEqual(self.acc.get(account.account_id).stripe_customer_id, "cus_old")
        self.stripe.pay("cs_test_1", customer="cus_new", end=T0 + timedelta(days=30))
        self.web.get("/billing/done?session_id=cs_test_1")
        after = self.acc.get(account.account_id)
        self.assertEqual((after.plan, after.stripe_customer_id), ("pro", "cus_new"))

    def test_a_customer_stripe_still_has_is_reused_in_one_call(self):
        account = self.join()
        self.acc.set_stripe_customer(account.account_id, "cus_kept")
        self.assertEqual(self.checkout()[0], 200)
        ((_m, _p, sent),) = self.stripe.calls
        self.assertEqual(sent["customer"], "cus_kept")
        self.assertNotIn("customer_email", sent)

    def test_a_missing_price_is_still_a_failure_and_is_not_retried(self):
        account = self.join()
        self.acc.set_stripe_customer(account.account_id, "cus_kept")
        self.stripe.gone_prices.add("price_m")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            status, _h, body = self.checkout()
        self.assertEqual(status, 503)
        self.assertIn(b"Nothing was charged", body)
        self.assertEqual(len(self.stripe.calls), 1)
        self.assertIn("Stripe answered 400 (resource_missing)", said.getvalue())

    def test_when_the_second_try_fails_too_the_page_says_so(self):
        account = self.join()
        self.acc.set_stripe_customer(account.account_id, "cus_old")
        self.stripe.gone_customers.add("cus_old")
        self.stripe.gone_prices.add("price_m")  # checked after the customer
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.checkout()[0], 503)
        self.assertEqual(len(self.stripe.calls), 2)
        self.assertEqual(self.acc.get(account.account_id).plan, "free")

    def test_coming_back_from_checkout_records_the_plan_at_once(self):
        account = self.join()
        self.checkout()
        self.stripe.pay("cs_test_1", end=T0 + timedelta(days=30))
        status, headers, _b = self.web.get("/billing/done?session_id=cs_test_1")
        self.assertEqual((status, headers["Location"]), (303, "/app/?m=plan-updated"))
        after = self.acc.get(account.account_id)
        self.assertEqual((after.plan, after.stripe_customer_id), ("pro", "cus_1"))
        self.assertEqual((after.stripe_subscription_id, after.plan_renews), ("sub_1", True))
        self.assertEqual(self.tier(), "pro")
        page = self.dashboard()
        self.assertIn("Pro, paid through 2027-01-19; it renews then.", page)
        self.assertIn("Manage billing", page)
        self.assertNotIn("/billing/checkout", page)
        # the next checkout would reuse the customer, but there is nothing to buy now
        self.assertEqual(self.checkout()[0], 404)

    def test_a_return_that_is_not_ours_or_not_paid_changes_nothing(self):
        self.join("alice")
        self.checkout()
        self.stripe.pay("cs_test_1")
        self.join("mallory")
        with contextlib.redirect_stderr(io.StringIO()):
            for session in ("cs_test_1", "../v1/subscriptions/sub_1", "cs_nope", ""):
                status, headers, _b = self.web.get(
                    "/billing/done?" + urllib.parse.urlencode({"session_id": session})
                )
                self.assertEqual((status, headers["Location"]), (303, "/app/?m=plan-pending"))
        self.assertEqual(self.acc.get_by_slug("mallory").plan, "free")
        self.assertIsNone(self.acc.get_by_slug("mallory").stripe_customer_id)
        self.sign_in("alice")
        self.checkout("annual")  # alice opened a second session and has not paid it
        self.assertEqual(
            self.web.get("/billing/done?session_id=cs_test_2")[1]["Location"],
            "/app/?m=plan-pending",
        )
        self.assertEqual(self.acc.get_by_slug("alice").plan, "free")

    def test_the_portal_needs_a_customer_and_hands_off_like_checkout(self):
        self.join()
        self.assertEqual(self.web.post("/billing/portal", {"csrf": self.web.csrf()})[0], 404)
        self.checkout()
        self.stripe.pay("cs_test_1")
        self.web.get("/billing/done?session_id=cs_test_1")
        status, _h, body = self.web.post("/billing/portal", {"csrf": self.web.csrf()})
        self.assertEqual(status, 200)
        self.assertIn(b"https://billing.stripe.test/p/cus_1", body)
        sent = self.stripe.calls_to("POST", "/v1/billing_portal/sessions")[0][2]
        self.assertTrue(sent["return_url"].endswith("/app/"))


class FounderTests(BillingCase):
    seats = 1

    def test_a_founder_is_offered_nothing_until_thirty_days_before_the_year_ends(self):
        founder = self.join()
        self.assertEqual(founder.plan, "founder")
        self.assertNotIn("/billing/", self.dashboard())
        self.assertEqual(self.checkout()[0], 404)
        self.now = T0 + timedelta(days=365 - 30)
        self.sign_in("alice")
        page = self.dashboard()
        self.assertIn("keep Pro, at the founders&#x27; rate", page.replace("'", "&#x27;"))
        self.assertIn("you are not charged until that day", page)

    def test_a_founder_s_checkout_carries_the_coupon_and_waits_for_the_year_to_end(self):
        founder = self.join()
        self.now = T0 + timedelta(days=350)
        self.sign_in("alice")
        self.assertEqual(self.checkout()[0], 200)
        sent = self.stripe.calls[0][2]
        self.assertEqual(sent["discounts[0][coupon]"], "FOUNDER50")
        year_ends = datetime.fromisoformat(founder.founder_until)
        self.assertEqual(sent["subscription_data[trial_end]"], str(int(year_ends.timestamp())))

    def test_a_founder_s_managed_checkout_still_carries_the_coupon_and_the_wait(self):
        founder = self.join()
        self.now = T0 + timedelta(days=350)
        self.sign_in("alice")
        self.billing.config = BillingConfig(**{**self.config.__dict__, "managed_payments": True})
        self.assertEqual(self.checkout()[0], 200)
        sent = self.stripe.calls[0][2]
        self.assertEqual(sent["managed_payments[enabled]"], "true")
        self.assertEqual(sent["discounts[0][coupon]"], "FOUNDER50")
        year_ends = datetime.fromisoformat(founder.founder_until)
        self.assertEqual(sent["subscription_data[trial_end]"], str(int(year_ends.timestamp())))

    def test_after_the_year_a_founder_is_on_free_limits_and_pays_from_today(self):
        founder = self.join()
        self.assertEqual(self.tier(), "pro")
        for n in range(FREE_NODE_CAP + 1):  # a founder may hold more than three
            self.web.post("/nodes", {"csrf": self.web.csrf(), "slug": f"n{n}"})
        self.assertEqual(len(self.reg.list_nodes(self.reg.get_user("alice"))), FREE_NODE_CAP + 1)
        self.now = T0 + timedelta(days=366)
        self.sign_in("alice")
        # The router needs no refresh to know: the mirror carried the date.
        self.assertEqual(self.tier(), "free")
        page = self.dashboard()
        self.assertIn("founder #1", page)
        self.assertIn("your free year ended", page)
        status, _h, body = self.web.post("/nodes", {"csrf": self.web.csrf(), "slug": "one-more"})
        self.assertEqual(status, 400)
        self.assertIn(b"The free plan holds 3 nodes.", body)
        self.assertEqual(self.checkout()[0], 200)
        sent = self.stripe.calls[0][2]
        self.assertEqual(sent["discounts[0][coupon]"], "FOUNDER50")
        self.assertNotIn("subscription_data[trial_end]", sent)
        self.stripe.pay("cs_test_1", end=self.now + timedelta(days=30))
        self.web.get("/billing/done?session_id=cs_test_1")
        after = self.acc.get(founder.account_id)
        self.assertEqual((after.plan, after.founder_no), ("founder", 1))  # still a founder
        self.assertEqual(self.tier(), "pro")


class WebhookTests(BillingCase):
    def paid_up(self, slug="alice", *, session="cs_test_1", sub="sub_1", customer="cus_1"):
        account = self.join(slug)
        self.checkout()
        self.stripe.pay(session, sub_id=sub, customer=customer, end=T0 + timedelta(days=30))
        return account

    def completed(self, session="cs_test_1"):
        return {k: v for k, v in self.stripe.sessions[session].items() if not k.startswith("_")}

    def test_checkout_completed_makes_the_account_pro(self):
        account = self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()) as journal:
            status, _h, body = self.hook("checkout.session.completed", self.completed())
        self.assertEqual((status, json.loads(body)), (200, {"received": True}))
        self.assertIn("stripe webhook 200 checkout.session.completed", journal.getvalue())
        after = self.acc.get(account.account_id)
        self.assertEqual((after.plan, after.stripe_subscription_id), ("pro", "sub_1"))
        self.assertEqual(self.tier(), "pro")

    def test_a_redelivery_is_acknowledged_and_does_no_work(self):
        self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()) as journal:
            self.assertEqual(self.hook("checkout.session.completed", self.completed())[0], 200)
            fetched = len(self.stripe.calls_to("GET", "/v1/subscriptions/"))
            self.assertEqual(self.hook("checkout.session.completed", self.completed())[0], 200)
        self.assertEqual(len(self.stripe.calls_to("GET", "/v1/subscriptions/")), fetched)
        self.assertIn("200 duplicate", journal.getvalue())

    def test_a_delivery_that_is_not_stripe_s_is_refused_and_changes_nothing(self):
        account = self.paid_up()
        payload, _headers = _event("checkout.session.completed", self.completed())
        with contextlib.redirect_stderr(io.StringIO()):
            for signature in (None, _sign(payload, secret="whsec_wrong"), _sign(payload + b"x")):
                headers = {"Stripe-Signature": signature} if signature else {}
                status, _h, body = self.web.post_raw(WEBHOOK_PATH, payload, headers)
                self.assertEqual((status, json.loads(body)), (400, {"received": False}))
            bad_json = b"not json"
            self.assertEqual(
                self.web.post_raw(WEBHOOK_PATH, bad_json, {"Stripe-Signature": _sign(bad_json)})[0],
                400,
            )
        self.assertEqual(self.acc.get(account.account_id).plan, "free")
        self.assertEqual(self.stripe.calls_to("GET", "/v1/subscriptions/"), [])

    def test_an_event_we_do_not_handle_is_acknowledged_and_not_recorded(self):
        self.join()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.hook("charge.refunded", {"id": "ch_1"}, "evt_x")[0], 200)
        self.assertTrue(self.acc.claim_stripe_event("evt_x", "charge.refunded"))

    def test_when_the_work_fails_stripe_is_told_to_send_it_again(self):
        account = self.paid_up()
        self.stripe.down = True
        with contextlib.redirect_stderr(io.StringIO()) as journal:
            self.assertEqual(self.hook("checkout.session.completed", self.completed())[0], 500)
            self.assertIn("500 failed:BillingError", journal.getvalue())
            self.assertEqual(self.acc.get(account.account_id).plan, "free")
            self.stripe.down = False
            self.assertEqual(self.hook("checkout.session.completed", self.completed())[0], 200)
        self.assertEqual(self.acc.get(account.account_id).plan, "pro")

    def test_a_renewal_extends_the_paid_period(self):
        account = self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()):
            self.hook("checkout.session.completed", self.completed())
            renewed = T0 + timedelta(days=60)
            self.stripe.subscriptions["sub_1"] = _sub(end=renewed, account=account.account_id)
            invoice = {
                "id": "in_2",
                "object": "invoice",
                "customer": "cus_1",
                "parent": {
                    "type": "subscription_details",
                    "subscription_details": {"subscription": "sub_1"},
                },
            }
            self.assertEqual(self.hook("invoice.paid", invoice, "evt_2")[0], 200)
        self.assertEqual(self.acc.get(account.account_id).plan_until, renewed.isoformat())

    def test_an_invoice_in_the_older_shape_or_with_only_a_customer_still_finds_its_account(self):
        account = self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()):
            self.hook("checkout.session.completed", self.completed())
            for n, invoice in enumerate(
                (
                    {"id": "in_a", "customer": "cus_1", "subscription": "sub_1"},
                    {"id": "in_b", "customer": "cus_1"},
                )
            ):
                end = T0 + timedelta(days=90 + n)
                self.stripe.subscriptions["sub_1"] = _sub(end=end, account=account.account_id)
                self.assertEqual(self.hook("invoice.paid", invoice, f"evt_i{n}")[0], 200)
                self.assertEqual(self.acc.get(account.account_id).plan_until, end.isoformat())

    def test_a_failed_renewal_keeps_pro_for_the_grace_and_no_longer(self):
        account = self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()):
            self.hook("checkout.session.completed", self.completed())
            self.stripe.subscriptions["sub_1"]["status"] = "past_due"
            self.assertEqual(
                self.hook("invoice.payment_failed", {"id": "in_3", "customer": "cus_1"}, "evt_3")[
                    0
                ],
                200,
            )
        period_end = T0 + timedelta(days=30)
        self.now = period_end + timedelta(days=1)
        self.sign_in("alice")
        self.assertEqual(self.tier(), "pro")
        self.assertIn("the renewal payment has not gone through", self.dashboard())
        self.assertIn("until 2027-01-26 while Stripe retries", self.dashboard())
        self.now = period_end + PAYMENT_GRACE
        self.assertEqual(self.tier(), "free")  # nobody had to tell the router
        self.assertEqual(effective_tier(self.acc.get(account.account_id), self.now), "free")

    def test_cancelling_keeps_pro_to_the_end_of_the_period_and_not_a_day_more(self):
        account = self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()):
            self.hook("checkout.session.completed", self.completed())
            self.stripe.subscriptions["sub_1"]["cancel_at_period_end"] = True
            self.hook("customer.subscription.updated", self.stripe.subscriptions["sub_1"], "evt_4")
        self.assertIn("Pro until 2027-01-19. It will not renew.", self.dashboard())
        self.assertEqual(self.tier(), "pro")
        self.now = T0 + timedelta(days=30)
        self.assertEqual(self.tier(), "free")
        with contextlib.redirect_stderr(io.StringIO()):
            ended = dict(self.stripe.subscriptions["sub_1"], status="canceled")
            ended["ended_at"] = int(self.now.timestamp())
            self.stripe.subscriptions["sub_1"] = ended
            self.hook("customer.subscription.deleted", ended, "evt_5")
        after = self.acc.get(account.account_id)
        self.assertEqual((after.plan, after.stripe_subscription_id), ("free", None))
        self.assertEqual(after.stripe_customer_id, "cus_1")
        self.sign_in("alice")
        self.assertIn("/billing/checkout", self.dashboard())  # they may come back

    def test_an_old_subscription_ending_does_not_end_a_newer_one(self):
        account = self.paid_up()
        with contextlib.redirect_stderr(io.StringIO()):
            self.hook("checkout.session.completed", self.completed())
            old = _sub("sub_0", status="canceled", account=account.account_id)
            old["ended_at"] = int(T0.timestamp())
            self.stripe.subscriptions["sub_0"] = old
            self.assertEqual(self.hook("customer.subscription.deleted", old, "evt_6")[0], 200)
        after = self.acc.get(account.account_id)
        self.assertEqual((after.plan, after.stripe_subscription_id), ("pro", "sub_1"))

    def test_a_subscription_that_belongs_to_nobody_here_is_ignored(self):
        self.join()
        stranger = _sub("sub_9", customer="cus_9")
        self.stripe.subscriptions["sub_9"] = stranger
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.hook("customer.subscription.updated", stranger, "evt_7")[0], 200)
        self.assertEqual(self.acc.get_by_slug("alice").plan, "free")

    def test_a_live_subscription_we_cannot_read_is_never_granted(self):
        account = self.paid_up()
        self.stripe.subscriptions["sub_1"]["items"] = {"data": []}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.hook("checkout.session.completed", self.completed())[0], 500)
        self.assertEqual(self.acc.get(account.account_id).plan, "free")

    def test_an_event_larger_than_a_form_is_still_accepted(self):
        self.paid_up()
        big = dict(self.completed(), padding="x" * (100 * 1024))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.hook("checkout.session.completed", big)[0], 200)
        self.assertEqual(self.acc.get_by_slug("alice").plan, "pro")
        # ...and that allowance is the webhook's alone
        self.assertEqual(self.web.post_raw("/login", b"x" * (100 * 1024), {})[0], 413)


class ReconcileTests(BillingCase):
    def subscribed(self, slug, n):
        account = self.join(slug)
        self.checkout()
        self.stripe.pay(
            f"cs_test_{n}", sub_id=f"sub_{n}", customer=f"cus_{n}", end=T0 + timedelta(days=30)
        )
        self.web.get(f"/billing/done?session_id=cs_test_{n}")
        return account

    def test_local_state_is_corrected_toward_stripe(self):
        alice = self.subscribed("alice", 1)
        bob = self.subscribed("bob", 2)
        carol = self.join("carol")  # paid, but we never heard: no return, no webhook
        self.checkout()
        self.stripe.pay("cs_test_3", sub_id="sub_3", customer="cus_3")
        self.stripe.subscriptions["sub_x"] = _sub("sub_x", customer="cus_x")  # made by hand
        gone = dict(self.stripe.subscriptions["sub_1"], status="canceled")
        gone["ended_at"] = int(T0.timestamp())
        self.stripe.subscriptions["sub_1"] = gone  # cancelled, and that event was lost too
        report = self.billing.reconcile()
        self.assertEqual(sorted(report["changed"]), ["alice", "carol"])
        self.assertEqual((report["unknown"], report["errors"]), (1, []))
        self.assertEqual(report["mirrored"], 3)
        self.assertEqual(self.acc.get(alice.account_id).plan, "free")
        self.assertEqual(self.acc.get(bob.account_id).plan, "pro")
        self.assertEqual(self.acc.get(carol.account_id).stripe_subscription_id, "sub_3")
        self.assertEqual([self.tier(s) for s in ("alice", "bob", "carol")], ["free", "pro", "pro"])
        self.assertEqual(self.billing.reconcile()["changed"], [])  # and it settles

    def test_every_page_of_subscriptions_is_read(self):
        for n in range(1, 6):
            self.stripe.subscriptions[f"sub_p{n}"] = _sub(f"sub_p{n}", customer=f"cus_p{n}")
        original = self.stripe.respond

        def two_at_a_time(method, path, params):
            return original(
                method, path, dict(params, limit="2") if path == "/v1/subscriptions" else params
            )

        self.stripe.respond = two_at_a_time
        self.assertEqual(len(self.billing.client.live_subscriptions()), 5)
        self.assertEqual(len(self.stripe.calls_to("GET", "/v1/subscriptions")), 3)

    def test_stripe_being_down_is_reported_and_the_tiers_are_still_mirrored(self):
        self.subscribed("alice", 1)
        self.stripe.down = True
        report = self.billing.reconcile()
        self.assertEqual(len(report["errors"]), 2)
        self.assertEqual((report["changed"], report["mirrored"]), ([], 1))
        self.assertEqual(self.acc.get_by_slug("alice").plan, "pro")  # not ended on a guess

    def test_mirror_all_gives_old_registry_records_a_tier(self):
        self.join("alice")
        user = self.reg.get_user("alice")
        meta = self.reg._read_meta(user.user_id)
        del meta["tier"], meta["tier_until"]  # a record from before this change
        self.reg._write_meta(user.user_id, meta)
        self.assertIsNone(self.reg.get_user("alice").tier)
        self.assertEqual(mirror_all(self.reg, self.acc), 1)
        self.assertEqual(self.reg.get_user("alice").tier, "free")


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_status_mirror_and_reconcile_with_billing_off(self):
        with TmpRoot() as tmp:
            acc = Accounts(tmp.root, founder_seats=1)
            account, _kind, token = acc.begin_signup("a@example.test", "alice")
            acc.verify(token)
            Registry(tmp.root).create_user("alice", "a@example.test")
            root = str(tmp.root)
            code, out, _err = self.run_cli("--root", root, "billing", "status")
            self.assertEqual(code, 0)
            self.assertIn("billing: off", out)
            code, out, _err = self.run_cli("--root", root, "billing", "mirror")
            self.assertEqual(
                (code, out.strip()),
                (0, "mirrored the current tier of 1 accounts into the registry"),
            )
            user = Registry(tmp.root).get_user("alice")
            self.assertEqual((user.plan, user.tier), ("founder", "pro"))
            self.assertIsNotNone(user.tier_until)
            code, out, _err = self.run_cli("--root", root, "billing", "reconcile")
            self.assertEqual(code, 0)
            self.assertIn("billing is off", out)

    def test_a_bad_configuration_turns_billing_off_and_never_stops_the_app(self):
        """The web app must come up without billing rather than not come up at all."""
        from boonyardnn.cli import _billing_or_off

        with TmpRoot() as tmp:
            acc, reg = Accounts(tmp.root), Registry(tmp.root)
            self.assertEqual(_billing_or_off(acc, reg, {}), (None, "off"))
            half = {"STRIPE_API_KEY": "sk_test_x", "STRIPE_WEBHOOK_SECRET": "whsec_x"}
            journal = io.StringIO()
            with contextlib.redirect_stderr(journal):
                billing, word = _billing_or_off(acc, reg, half)
            self.assertIsNone(billing)
            self.assertEqual(word, "OFF (misconfigured)")
            self.assertIn("PRO_PRICE_ID_ANNUAL, PRO_PRICE_ID_MONTHLY", journal.getvalue())
            self.assertNotIn("sk_test_x", journal.getvalue())  # the key is never printed
            full = dict(
                half,
                PRO_PRICE_ID_MONTHLY="price_m",
                PRO_PRICE_ID_ANNUAL="price_y",
                BOONYARDNN_BILLING_ONLY="tester",
            )
            billing, word = _billing_or_off(acc, reg, full)
            self.assertIsNotNone(billing)
            self.assertEqual(word, "sandbox (open to tester)")
            # `billing status` says in words who the seller is, so nobody has to guess
            root = str(tmp.root)
            code, out, _err = self.run_cli_env(full, "--root", root, "billing", "status")
            self.assertEqual(code, 0)
            self.assertIn("managed payments off: we are the seller", out)
            managed = dict(full, STRIPE_MANAGED_PAYMENTS="1")
            code, out, _err = self.run_cli_env(managed, "--root", root, "billing", "status")
            self.assertEqual(code, 0)
            self.assertIn("managed payments ON: Stripe sells as merchant of record", out)
            wrong = dict(full, STRIPE_MANAGED_PAYMENTS="maybe")
            code, _out, err = self.run_cli_env(wrong, "--root", root, "billing", "status")
            self.assertEqual(code, 2)
            self.assertIn("STRIPE_MANAGED_PAYMENTS", err)
            # ...while the command a deploy runs first treats the same mistake as an error
            code, _out, err = self.run_cli_env(half, "--root", str(tmp.root), "billing", "status")
            self.assertEqual(code, 2)
            self.assertIn("is not", err)

    def run_cli_env(self, env, *argv):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, env, clear=False):
            return self.run_cli(*argv)


if __name__ == "__main__":
    unittest.main()
