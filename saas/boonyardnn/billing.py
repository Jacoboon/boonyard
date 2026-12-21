"""Billing — Stripe's hosted Checkout and customer portal, and the webhook (ADR-0011).

The card form and the manage/cancel page are Stripe's. This layer never sees a card:
it keeps two Stripe ids and a date per account (``accounts.py``), asks Stripe for a URL
to send the person to, and listens for what happened. Raw HTTPS through ``urllib`` like
the mailer: no SDK, no dependency.

Three rules shape everything here.

* **Stripe is the ledger; we are the mirror** (ADR-0011 §5). No handler trusts the
  payload it was sent for more than ids. Every event ends in :meth:`Billing.sync_subscription`,
  which fetches the subscription and records what Stripe says *now*, so events may
  arrive late, twice or out of order, and reconciliation is the same code path.
* **One place reads Stripe's shape.** :func:`read_subscription` is the only function that
  knows where a period end lives. That moved once already (from the subscription to its
  items, API 2025-03-31), which is the reason it is one function.
* **Off unless configured.** With no ``STRIPE_API_KEY`` there is no :class:`Billing`
  object, the dashboard offers nothing, and the routes answer 404. A sandbox key
  additionally needs ``BOONYARDNN_BILLING_ONLY``: a public server with a test key and
  no allowlist would hand out Pro for a test card.

Configuration (environment; ADR-0011 §8 names the first three)::

    PRO_PRICE_ID_MONTHLY, PRO_PRICE_ID_ANNUAL   the two prices of the Pro product
    FOUNDER_COUPON_ID                           the founders' rate, applied by us at Checkout
    STRIPE_API_KEY                              a restricted key
    STRIPE_WEBHOOK_SECRET                       the endpoint's signing secret (whsec_…)
    BOONYARDNN_BILLING_ONLY                     optional: comma-separated slugs who may buy
    STRIPE_MANAGED_PAYMENTS                     optional: 1 = sell through Stripe Managed
                                                Payments (Stripe is the merchant of record
                                                and owes the sales tax and VAT). Off unless
                                                set. The Pro product needs an eligible tax
                                                code in Stripe first.

Nothing here logs a key, a signature, an email or a payload.
"""

import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .accounts import Account, Accounts, entitlement
from .registry import Registry

STRIPE_API = "https://api.stripe.com"
# Pinned so a response has the shape read_subscription was written against. Read from
# Stripe's API reference on 2026-12-20; raising it is a decision, not a drift.
STRIPE_VERSION = "2026-12-16.endive"
SIGNATURE_TOLERANCE = 300  # seconds; the default of Stripe's own libraries
# Checkout refuses a trial_end less than 48 hours away. An hour of slack for our clock.
TRIAL_MIN_LEAD = timedelta(hours=49)
# ADR-0011 §4: the first notice goes out thirty days before a founder's year ends, and
# that is when the dashboard starts offering the founders' rate.
FOUNDER_OFFER_WINDOW = timedelta(days=30)
CYCLES = ("monthly", "annual")
# A subscription in one of these states is being paid for, or Stripe is still trying.
LIVE_STATUSES = frozenset({"active", "trialing", "past_due"})
HANDLED_EVENTS = frozenset(
    {
        "checkout.session.completed",
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "invoice.paid",
        "invoice.payment_failed",
    }
)
_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,255}$")
# A switch someone misspelt must not silently mean "off" (or "on"): tax is at stake.
_SWITCH_ON = frozenset({"1", "true", "yes", "on"})
_SWITCH_OFF = frozenset({"", "0", "false", "no", "off"})


class BillingError(RuntimeError):
    """Billing could not do what was asked: Stripe refused, the network failed, or the
    request made no sense (an unknown billing cycle, an account with no customer).

    When Stripe itself refused, ``status`` is its HTTP status, ``code`` its error code
    and ``param`` the request parameter it objected to; otherwise all three are None.

    Example:
        BillingError("Stripe answered 404 (resource_missing)", status=404,
                     code="resource_missing").code  # -> "resource_missing"
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        param: str | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.param = param


class SignatureError(BillingError):
    """A webhook whose ``Stripe-Signature`` does not verify, or is too old."""


@dataclass(frozen=True)
class BillingConfig:
    """Everything billing needs to know that is not code (ADR-0011 §8).

    Example:
        BillingConfig("rk_test_…", "whsec_…", "price_m", "price_y", "FOUNDER50")
    """

    api_key: str
    webhook_secret: str
    price_monthly: str
    price_annual: str
    founder_coupon: str | None = None
    only: frozenset[str] | None = None  # slugs who may buy; None = everyone
    api_base: str = STRIPE_API
    api_version: str = STRIPE_VERSION
    # Stripe Managed Payments: Stripe sells as merchant of record. One parameter on the
    # Checkout session; subscriptions made without it cannot be converted afterwards.
    managed_payments: bool = False

    def price_for(self, cycle: str) -> str:
        """The price id for ``"monthly"`` or ``"annual"``; anything else is refused."""
        if cycle == "monthly":
            return self.price_monthly
        if cycle == "annual":
            return self.price_annual
        raise BillingError(f"unknown billing cycle {cycle!r}")

    @property
    def sandbox(self) -> bool:
        """True for a test-mode / sandbox key (``sk_test_…``, ``rk_test_…``)."""
        return "_test_" in self.api_key


def config_from_env(env=None) -> BillingConfig | None:
    """The configuration, or None when billing is off (no ``STRIPE_API_KEY``).

    A half-configured server is an error, not "off": a key with no prices would show
    an Upgrade button that fails for the first person who presses it.

    Example:
        config_from_env({})  # -> None
    """
    env = os.environ if env is None else env
    key = (env.get("STRIPE_API_KEY") or "").strip()
    if not key:
        return None
    need = {
        "STRIPE_WEBHOOK_SECRET": (env.get("STRIPE_WEBHOOK_SECRET") or "").strip(),
        "PRO_PRICE_ID_MONTHLY": (env.get("PRO_PRICE_ID_MONTHLY") or "").strip(),
        "PRO_PRICE_ID_ANNUAL": (env.get("PRO_PRICE_ID_ANNUAL") or "").strip(),
    }
    missing = sorted(name for name, value in need.items() if not value)
    if missing:
        raise BillingError(f"STRIPE_API_KEY is set but {', '.join(missing)} is not")
    only_raw = (env.get("BOONYARDNN_BILLING_ONLY") or "").strip()
    only = frozenset(s.strip() for s in only_raw.split(",") if s.strip()) or None
    managed_raw = (env.get("STRIPE_MANAGED_PAYMENTS") or "").strip().lower()
    if managed_raw not in _SWITCH_ON | _SWITCH_OFF:
        raise BillingError("STRIPE_MANAGED_PAYMENTS must be 1 or 0 (or true/false, yes/no)")
    config = BillingConfig(
        api_key=key,
        webhook_secret=need["STRIPE_WEBHOOK_SECRET"],
        price_monthly=need["PRO_PRICE_ID_MONTHLY"],
        price_annual=need["PRO_PRICE_ID_ANNUAL"],
        founder_coupon=(env.get("FOUNDER_COUPON_ID") or "").strip() or None,
        only=only,
        api_base=(env.get("STRIPE_API_BASE") or STRIPE_API).rstrip("/"),
        api_version=(env.get("STRIPE_API_VERSION") or STRIPE_VERSION).strip(),
        managed_payments=managed_raw in _SWITCH_ON,
    )
    if config.sandbox and config.only is None:
        raise BillingError(
            "a sandbox Stripe key needs BOONYARDNN_BILLING_ONLY=<slug,slug>: without it "
            "anyone could buy Pro on this server with a test card"
        )
    return config


# --------------------------------------------------------------------------
# The wire
# --------------------------------------------------------------------------
class StripeClient:
    """Stripe's REST API, the four calls billing makes. Raises :class:`BillingError`.

    Example:
        StripeClient("rk_test_…").get("/v1/subscriptions/sub_123")["status"]
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = STRIPE_API,
        version: str = STRIPE_VERSION,
        opener=urllib.request.urlopen,
        timeout: float = 15.0,
    ):
        if not api_key:
            raise BillingError("Stripe needs an api key")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.version = version
        self._opener = opener
        self.timeout = timeout

    def _call(self, method: str, path: str, params: dict[str, str] | None) -> dict:
        url = f"{self.base_url}{path}"
        data = None
        if params and method == "GET":
            url = f"{url}?{urllib.parse.urlencode(params)}"
        elif params:
            data = urllib.parse.urlencode(params).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Stripe-Version": self.version,
                "User-Agent": "boonyardnn",
            },
        )
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            # Stripe's own error code or type is safe to repeat and enough to act on; its
            # message can carry ids and is left in Stripe's request log, where it belongs.
            code = param = None
            try:
                detail = json.loads(err.read().decode("utf-8")).get("error") or {}
                what = detail.get("code") or detail.get("type") or "error"
                code = detail.get("code") if isinstance(detail.get("code"), str) else None
                param = detail.get("param") if isinstance(detail.get("param"), str) else None
            except Exception:  # noqa: BLE001 — an unreadable error body is still an error
                what = "error"
            raise BillingError(
                f"Stripe answered {err.code} ({what})", status=err.code, code=code, param=param
            ) from None
        except Exception as err:  # noqa: BLE001 — the mailer's lesson: timeouts are not URLError
            raise BillingError(f"Stripe unreachable: {type(err).__name__}") from None

    def get(self, path: str, params: dict[str, str] | None = None) -> dict:
        """``GET path``. Returns the decoded JSON object."""
        return self._call("GET", path, params)

    def post(self, path: str, params: dict[str, str]) -> dict:
        """``POST path`` with form-encoded ``params``. Returns the decoded JSON object."""
        return self._call("POST", path, params)

    def live_subscriptions(self) -> list[dict]:
        """Every subscription Stripe has that is not canceled, across all pages.

        Example:
            [s["id"] for s in client.live_subscriptions()]
        """
        found: list[dict] = []
        params = {"limit": "100"}
        while True:
            page = self.get("/v1/subscriptions", params)
            rows = page.get("data") or []
            found.extend(rows)
            if not page.get("has_more") or not rows:
                return found
            params = {"limit": "100", "starting_after": str(rows[-1].get("id"))}


def verify_signature(
    payload: bytes, header: str | None, secret: str, *, now: float, tolerance: int
) -> None:
    """Check a webhook's ``Stripe-Signature``; raise :class:`SignatureError` if it fails.

    The signed string is the header's ``t`` value, a dot, and the RAW request body; the
    signature is its HMAC-SHA256 under the endpoint's secret, hex, in a ``v1`` entry.
    There may be several ``v1`` entries while a secret is rolled; any one may match.
    Unknown entries are ignored. A timestamp older than ``tolerance`` is a replay.

    Example:
        verify_signature(body, headers["Stripe-Signature"], "whsec_…",
                         now=time.time(), tolerance=300)
    """
    timestamp = None
    candidates: list[str] = []
    for part in (header or "").split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            timestamp = value
        elif name == "v1":
            candidates.append(value)
    if not timestamp or not timestamp.isdigit() or not candidates:
        raise SignatureError("malformed signature header")
    if abs(now - int(timestamp)) > tolerance:
        raise SignatureError("signature timestamp outside tolerance")
    expected = hmac.new(
        secret.encode("utf-8"), timestamp.encode("ascii") + b"." + payload, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        raise SignatureError("signature does not match")


# --------------------------------------------------------------------------
# Stripe's shape, read in one place
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SubscriptionState:
    """What a Stripe subscription means for an account, with Stripe's shape left behind."""

    subscription_id: str
    customer_id: str | None
    status: str
    live: bool  # paid for, or Stripe is still trying
    renews: bool  # Stripe will charge again at ``end``
    end: datetime | None  # paid through (live), or when it ended (not live)
    account_id: str | None  # the metadata we set at Checkout


def _ts(value) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return datetime.fromtimestamp(int(value), UTC)


def read_subscription(sub: dict) -> SubscriptionState:
    """Turn a Subscription object into a :class:`SubscriptionState`.

    The only function that knows Stripe's field names. The period end is read from the
    subscription's items (where it has lived since API 2025-03-31) and, failing that,
    from the subscription itself (where it lived before).

    Example:
        read_subscription(client.get("/v1/subscriptions/sub_1")).live  # -> True
    """
    status = str(sub.get("status") or "")
    live = status in LIVE_STATUSES
    items = (sub.get("items") or {}).get("data") or []
    item_ends = [_ts(i.get("current_period_end")) for i in items if isinstance(i, dict)]
    item_ends = [e for e in item_ends if e is not None]
    period_end = max(item_ends) if item_ends else _ts(sub.get("current_period_end"))
    cancel_at = _ts(sub.get("cancel_at"))
    canceling = bool(sub.get("cancel_at_period_end")) or cancel_at is not None
    if live:
        end = (cancel_at or period_end) if canceling else period_end
    else:
        end = _ts(sub.get("ended_at")) or _ts(sub.get("canceled_at"))
    customer = sub.get("customer")
    if isinstance(customer, dict):
        customer = customer.get("id")
    metadata = sub.get("metadata") or {}
    return SubscriptionState(
        subscription_id=str(sub.get("id") or ""),
        customer_id=str(customer) if customer else None,
        status=status,
        live=live,
        renews=live and not canceling,
        end=end,
        account_id=str(metadata.get("account_id")) if metadata.get("account_id") else None,
    )


def _invoice_subscription(invoice: dict) -> str | None:
    """The subscription an invoice belongs to: its 2025+ home, then its older one."""
    parent = invoice.get("parent") or {}
    details = parent.get("subscription_details") or {}
    found = details.get("subscription") or invoice.get("subscription")
    if isinstance(found, dict):
        found = found.get("id")
    return str(found) if found else None


def _customer_unknown(exc: BillingError) -> bool:
    """Whether Stripe refused a request because it has no such customer.

    Only that. A missing price or coupon is a misconfiguration and must stay a failure.
    """
    return exc.code == "resource_missing" and exc.param == "customer"


def mirror_entitlement(registry: Registry, account: Account, now: datetime) -> None:
    """Write what ``account`` gets right now into the registry, for the router to read.

    Needs no Stripe: it is also what makes a founder's year END for the router, so it
    runs at verification, after every billing change, and for every account in the
    nightly reconciliation. An account with no registry user yet is skipped.

    Example:
        mirror_entitlement(reg, account, acc.now())
    """
    user = registry.get_user(account.slug)
    if user is None:
        return
    ent = entitlement(account, now)
    until = ent.until.astimezone(UTC).isoformat(timespec="seconds") if ent.until else None
    registry.set_entitlement(user, account.plan, ent.tier, until)


def mirror_all(registry: Registry, accounts: Accounts) -> int:
    """Refresh the registry mirror for every account. Returns how many were written.

    Example:
        mirror_all(reg, acc)  # -> 9
    """
    now = accounts.now()
    done = 0
    for account in accounts.list_accounts():
        if registry.get_user(account.slug) is not None:
            mirror_entitlement(registry, account, now)
            done += 1
    return done


# --------------------------------------------------------------------------
# The service
# --------------------------------------------------------------------------
class Billing:
    """Checkout, the portal, the webhook and reconciliation, for one data root.

    Example:
        billing = Billing(accounts, registry, StripeClient(cfg.api_key), cfg,
                          web_base="https://boonyard.com")
        url = billing.start_checkout(account, "monthly")   # send the browser there
    """

    def __init__(
        self,
        accounts: Accounts,
        registry: Registry,
        client: StripeClient,
        config: BillingConfig,
        *,
        web_base: str,
    ):
        self.accounts = accounts
        self.registry = registry
        self.client = client
        self.config = config
        self.web_base = web_base.rstrip("/")

    # -- what to offer ----------------------------------------------------------
    def available_to(self, account: Account) -> bool:
        """False when an allowlist is set and this account is not on it."""
        return self.config.only is None or account.slug in self.config.only

    def offer(self, account: Account) -> str | None:
        """What the dashboard should offer this account: ``"upgrade"``, ``"founder"``,
        ``"manage"`` or None.

        A founder is offered the founders' rate from thirty days before the free year
        ends (ADR-0011 §4), not before: there is nothing to sell someone who has it free.

        Example:
            billing.offer(free_account)  # -> "upgrade"
        """
        if not self.available_to(account) or account.plan == "owner":
            return None
        if account.stripe_subscription_id:
            return "manage"
        now = self.accounts.now()
        if account.plan == "founder" and account.founder_until:
            opens = datetime.fromisoformat(account.founder_until) - FOUNDER_OFFER_WINDOW
            return "founder" if now >= opens else None
        return "upgrade"

    # -- sending the browser to Stripe ------------------------------------------
    def start_checkout(self, account: Account, cycle: str) -> str:
        """Create a Checkout session for Pro and return its URL.

        A founder gets the founders' coupon, attached here and never typed. A founder
        whose free year is still running is not charged until it ends: the subscription
        starts as a trial that runs to ``founder_until``.

        Example:
            billing.start_checkout(account, "annual")  # -> "https://checkout.stripe.com/…"
        """
        if not self.available_to(account):
            raise BillingError("billing is not open to this account yet")
        if account.stripe_subscription_id:
            raise BillingError("this account already has a subscription; manage it instead")
        params = {
            "mode": "subscription",
            "line_items[0][price]": self.config.price_for(cycle),
            "line_items[0][quantity]": "1",
            "success_url": f"{self.web_base}/app/billing/done?session_id={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{self.web_base}/app/",
            "client_reference_id": account.account_id,
            "subscription_data[metadata][account_id]": account.account_id,
        }
        if self.config.managed_payments:
            # Stripe sells this one as merchant of record: it works out, collects and
            # owes the tax. Nothing else in this request changes; none of the parameters
            # Stripe forbids alongside it (automatic_tax, payment_method_types, …) is here.
            params["managed_payments[enabled]"] = "true"
        if account.stripe_customer_id:
            params["customer"] = account.stripe_customer_id
        else:
            params["customer_email"] = account.email
        if account.founder_no is not None and self.config.founder_coupon:
            params["discounts[0][coupon]"] = self.config.founder_coupon
        if account.plan == "founder" and account.founder_until:
            year_ends = datetime.fromisoformat(account.founder_until)
            if year_ends - self.accounts.now() >= TRIAL_MIN_LEAD:
                params["subscription_data[trial_end]"] = str(int(year_ends.timestamp()))
        try:
            session = self.client.post("/v1/checkout/sessions", params)
        except BillingError as exc:
            if "customer" not in params or not _customer_unknown(exc):
                raise
            # Stripe no longer has the customer we remembered: it was deleted there, or
            # made under another key. Start again by email. Nothing is forgotten here;
            # whoever pays becomes the account's customer when the checkout completes.
            del params["customer"]
            params["customer_email"] = account.email
            session = self.client.post("/v1/checkout/sessions", params)
        url = session.get("url")
        if not url:
            raise BillingError("Stripe returned a checkout session with no url")
        return str(url)

    def open_portal(self, account: Account) -> str:
        """Create a customer-portal session and return its URL (cancel, card, invoices).

        Example:
            billing.open_portal(account)  # -> "https://billing.stripe.com/…"
        """
        if not account.stripe_customer_id:
            raise BillingError("this account has no billing history to manage")
        url = self.client.post(
            "/v1/billing_portal/sessions",
            {"customer": account.stripe_customer_id, "return_url": f"{self.web_base}/app/"},
        ).get("url")
        if not url:
            raise BillingError("Stripe returned a portal session with no url")
        return str(url)

    def finish_checkout(self, account: Account, session_id: str) -> Account:
        """The browser came back from Checkout: record the result without waiting for
        the webhook. Refuses a session that was not started for this account.

        Example:
            billing.finish_checkout(account, "cs_test_…").plan  # -> "pro"
        """
        if not _ID_RE.match(session_id or ""):
            raise BillingError("that is not a checkout session id")
        session = self.client.get(f"/v1/checkout/sessions/{session_id}")
        if session.get("client_reference_id") != account.account_id:
            raise BillingError("that checkout session belongs to another account")
        subscription = session.get("subscription")
        if isinstance(subscription, dict):
            subscription = subscription.get("id")
        if session.get("status") != "complete" or not subscription:
            return account
        self._remember_customer(account, session.get("customer"))
        return self.sync_subscription(str(subscription), account=account) or account

    def _remember_customer(self, account: Account, customer) -> None:
        if isinstance(customer, dict):
            customer = customer.get("id")
        if customer and customer != account.stripe_customer_id:
            self.accounts.set_stripe_customer(account.account_id, str(customer))

    # -- Stripe -> us -------------------------------------------------------------
    def sync_subscription(
        self, subscription_id: str, *, account: Account | None = None
    ) -> Account | None:
        """Fetch a subscription and record what Stripe says about it now.

        Returns the updated account, or None when the subscription belongs to nobody
        here (one made by hand in Stripe's dashboard, say).

        Example:
            billing.sync_subscription("sub_123")
        """
        if not _ID_RE.match(subscription_id or ""):
            raise BillingError("that is not a subscription id")
        return self._apply(
            read_subscription(self.client.get(f"/v1/subscriptions/{subscription_id}")), account
        )

    def _apply(self, state: SubscriptionState, account: Account | None) -> Account | None:
        target = account
        if target is None and state.account_id:
            target = self.accounts.get(state.account_id)
        if target is None and state.customer_id:
            target = self.accounts.get_by_stripe_customer(state.customer_id)
        if target is None:
            return None
        current = self.accounts.get(target.account_id)
        if current is None:
            return None
        now = self.accounts.now()
        if state.live:
            if state.end is None:
                # Never grant on a shape we could not read: the handler fails loudly,
                # Stripe retries, and the log names the subscription's status.
                raise BillingError(f"a {state.status} subscription with no period end")
            updated = self.accounts.apply_subscription(
                current.account_id,
                customer_id=state.customer_id,
                subscription_id=state.subscription_id,
                plan_until=state.end,
                renews=state.renews,
            )
        elif current.stripe_subscription_id not in (None, state.subscription_id):
            # An old subscription ending while a newer one is live: not ours to act on.
            return current
        elif current.stripe_subscription_id is None:
            # Never became live (an abandoned or failed first payment). Nothing to end.
            if state.customer_id and state.customer_id != current.stripe_customer_id:
                self.accounts.set_stripe_customer(current.account_id, state.customer_id)
            return self.accounts.get(current.account_id)
        else:
            ended = state.end if state.end is not None and state.end < now else now
            updated = self.accounts.apply_subscription(
                current.account_id,
                customer_id=state.customer_id,
                subscription_id=None,
                plan_until=ended,
                renews=False,
            )
        mirror_entitlement(self.registry, updated, now)
        return updated

    def handle_event(self, payload: bytes, signature: str | None, *, now: float) -> tuple[int, str]:
        """One webhook delivery. Returns ``(http status, a word for the journal)``.

        200 for handled, ignored and redelivered events alike (Stripe needs a 2xx to stop
        retrying); 400 for a signature or body that is not Stripe's; 500 when the work
        failed, so that Stripe delivers it again.

        Example:
            billing.handle_event(body, headers.get("Stripe-Signature"), now=time.time())
        """
        try:
            verify_signature(
                payload,
                signature,
                self.config.webhook_secret,
                now=now,
                tolerance=SIGNATURE_TOLERANCE,
            )
        except SignatureError:
            return 400, "bad-signature"
        try:
            event = json.loads(payload)
            event_id, event_type = str(event["id"]), str(event["type"])
            obj = event["data"]["object"]
        except (ValueError, KeyError, TypeError):
            return 400, "bad-payload"
        if event_type not in HANDLED_EVENTS or not isinstance(obj, dict):
            return 200, "ignored"
        if not self.accounts.claim_stripe_event(event_id, event_type):
            return 200, "duplicate"
        try:
            self._dispatch(event_type, obj)
        except Exception as exc:  # noqa: BLE001 — hand the claim back; Stripe will retry
            self.accounts.release_stripe_event(event_id)
            return 500, f"failed:{type(exc).__name__}"
        return 200, event_type

    def _dispatch(self, event_type: str, obj: dict) -> None:
        if event_type == "checkout.session.completed":
            if obj.get("mode") != "subscription" or not obj.get("subscription"):
                return
            account = self.accounts.get(str(obj.get("client_reference_id") or ""))
            if account is not None:
                self._remember_customer(account, obj.get("customer"))
            self.sync_subscription(str(obj["subscription"]), account=account)
        elif event_type.startswith("customer.subscription."):
            self.sync_subscription(str(obj.get("id") or ""))
        else:  # invoice.paid, invoice.payment_failed
            subscription = _invoice_subscription(obj)
            if subscription is None:
                customer = obj.get("customer")
                known = self.accounts.get_by_stripe_customer(str(customer)) if customer else None
                subscription = known.stripe_subscription_id if known else None
            if subscription:
                self.sync_subscription(subscription)

    # -- the nightly ----------------------------------------------------------------
    def reconcile(self) -> dict:
        """Compare every subscription we hold and every one Stripe holds; correct toward
        Stripe; then refresh every account's mirrored tier (ADR-0011 §5).

        Returns ``{"checked", "changed": [slug…], "unknown", "errors": [str…], "mirrored"}``.
        ``unknown`` counts Stripe subscriptions that belong to no account here.

        Example:
            billing.reconcile()["changed"]  # -> ["alice"]
        """
        report: dict = {"checked": 0, "changed": [], "unknown": 0, "errors": [], "mirrored": 0}
        seen: set[str] = set()

        def before_after(account: Account, fn) -> None:
            was = (account.stripe_subscription_id, account.plan_until, account.plan_renews)
            updated = fn()
            if updated is None:
                report["unknown"] += 1
                return
            now_is = (updated.stripe_subscription_id, updated.plan_until, updated.plan_renews)
            if now_is != was and updated.slug not in report["changed"]:
                report["changed"].append(updated.slug)

        for account in self.accounts.list_subscribed():
            sub_id = account.stripe_subscription_id
            seen.add(sub_id)
            report["checked"] += 1
            try:
                before_after(account, lambda a=account, s=sub_id: self.sync_subscription(s))
            except BillingError as exc:
                report["errors"].append(f"{account.slug}: {exc}")
        try:
            remote = self.client.live_subscriptions()
        except BillingError as exc:
            report["errors"].append(f"listing subscriptions: {exc}")
            remote = []
        for sub in remote:
            state = read_subscription(sub)
            if state.subscription_id in seen:
                continue
            report["checked"] += 1
            owner = None
            if state.account_id:
                owner = self.accounts.get(state.account_id)
            if owner is None and state.customer_id:
                owner = self.accounts.get_by_stripe_customer(state.customer_id)
            if owner is None:
                report["unknown"] += 1
                continue
            try:
                before_after(owner, lambda st=state, o=owner: self._apply(st, o))
            except BillingError as exc:
                report["errors"].append(f"{owner.slug}: {exc}")
        report["mirrored"] = mirror_all(self.registry, self.accounts)
        return report


def billing_from_env(
    accounts: Accounts, registry: Registry, *, web_base: str, env=None
) -> Billing | None:
    """A :class:`Billing` for this process, or None when billing is off.

    Example:
        billing_from_env(acc, reg, web_base="https://boonyard.com")  # -> None (no key)
    """
    config = config_from_env(env)
    if config is None:
        return None
    client = StripeClient(config.api_key, base_url=config.api_base, version=config.api_version)
    return Billing(accounts, registry, client, config, web_base=web_base)
