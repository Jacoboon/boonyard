"""§4 — the legal pages, served: H2s from the .md, zero '[' in the body, linked from signup."""

import re
import unittest
import urllib.request
from pathlib import Path

from boonyardnn.accounts import Accounts
from boonyardnn.legal import PRIVACY_H2, TERMS_H2
from boonyardnn.legal import PRIVACY_HTML as _PRIVACY
from boonyardnn.legal import TERMS_HTML as _TERMS

from .support import ServedWeb, TmpRoot

DOCS = Path(__file__).resolve().parents[2] / "docs" / "legal"


class LegalTextTests(unittest.TestCase):
    def test_no_bracket_survives_in_either_body(self):
        self.assertNotIn("[", _TERMS)
        self.assertNotIn("[", _PRIVACY)

    def test_h2s_match_the_markdown_source(self):
        for md, h2s, html in (
            ("TERMS_OF_SERVICE_DRAFT.md", TERMS_H2, _TERMS),
            ("PRIVACY_POLICY_DRAFT.md", PRIVACY_H2, _PRIVACY),
        ):
            source = (DOCS / md).read_text(encoding="utf-8")
            in_md = re.findall(r"^## (.+)$", source, flags=re.M)
            self.assertEqual(in_md, h2s, md)
            for h in h2s:
                self.assertIn(f"<h2>{h}</h2>", html, f"{md}: {h}")

    def test_the_resolutions_the_order_named(self):
        TERMS_HTML = " ".join(_TERMS.split())
        PRIVACY_HTML = " ".join(_PRIVACY.split())
        self.assertIn("the limits shown on your dashboard", TERMS_HTML)
        self.assertIn("by email to hello@boonyard.com (a dashboard button is coming)", TERMS_HTML)
        self.assertIn("courts located in Florida.", TERMS_HTML)
        self.assertIn("up to 7 days", PRIVACY_HTML)
        # 2026-09-08: the [TODAY] sentence was retired when Tier 1 went live and the
        # Conductor discharged the fence (umbrella #392). The page had been UNDERSTATING
        # since 17:54 the previous day — the right direction to be wrong in, and still wrong.
        self.assertNotIn("not yet encrypted", PRIVACY_HTML)
        self.assertIn("your node lives on an encrypted volume", PRIVACY_HTML)
        self.assertIn("with a key that is not kept on the server", PRIVACY_HTML)
        # This was the guard against flipping EARLY — the page must never claim encryption
        # it does not have. It is inverted rather than deleted, so the pair still pins the
        # page to exactly one of the two states and never to neither or both.
        self.assertNotIn("is not yet encrypted", PRIVACY_HTML)
        # 2026-12-11: the figure is no longer typed on the page. It is upkeep.py's
        # HEAT_RETENTION_DAYS, the same constant the roll-up timer defaults to
        # (tests/test_upkeep.py pins the pair); 180 was true only while nothing ran it.
        self.assertIn("rolled up to counts after 60 days", PRIVACY_HTML)
        self.assertIn("one hour", PRIVACY_HTML)
        self.assertIn("holding area", PRIVACY_HTML)

    def test_the_payment_wording_says_who_sells_what_tax_is_added_and_what_we_keep(self):
        """2026-12-20, Professor's rulings on boonyard #210: Pro is sold through Stripe
        Managed Payments. The pages must name the seller, say tax is added on top, keep
        the 14-day refund as OUR promise, and list what billing stores."""
        terms = " ".join(_TERMS.split())
        privacy = " ".join(_PRIVACY.split())
        # who sells, and what the statement says (read off a sandbox managed payment)
        self.assertIn("Pro is sold through <b>Link</b>, Stripe's checkout service", terms)
        self.assertIn("Link is the merchant of record", terms)
        self.assertIn("LINK.COM* BOONYARD", terms)
        self.assertNotIn("Payments are handled by Stripe", terms)
        # tax is on top, and said before anyone pays
        self.assertIn("plus sales tax or VAT where it applies to you", terms)
        self.assertIn("Prices are shown before tax", terms)
        # the refund is ours to keep, whatever Link's own policy adds
        self.assertIn("refundable in full, tax included, on request within 14 days", terms)
        self.assertIn("in addition to this promise, never instead of it", terms)
        # a subscriber pays Link, so "paid us" would cap liability at nothing
        self.assertIn("the amount you paid for the Service", terms)
        self.assertNotIn("you paid us", terms)
        # billing exists now, and the heading stopped saying otherwise
        self.assertIn("<h2>6. Payment</h2>", terms)
        self.assertNotIn("applies only once billing exists", terms)
        # his word: the line comes off the served page
        self.assertNotIn("lawyer", terms.lower())
        # the privacy page lists what billing keeps and what Stripe shows us
        self.assertIn("two Stripe ids (your customer and your subscription)", privacy)
        self.assertIn("the id and kind of each payment notice", privacy)
        self.assertIn("the last four digits of the card", privacy)
        self.assertIn("the internet address you paid from", privacy)
        self.assertIn("notices come from Link, not from us", privacy)
        self.assertNotIn("Stripe holds them if you ever pay", privacy)
        # the two things the landing-page tests also rely on are still here
        self.assertIn("$8 a month or $80 a year", terms)
        self.assertIn("half price", terms)

    def test_the_markdown_source_carries_the_same_payment_wording(self):
        """The .md files are the source of truth; the served copy must not drift from them
        on the sentences that changed."""
        terms_md = (DOCS / "TERMS_OF_SERVICE_DRAFT.md").read_text(encoding="utf-8")
        privacy_md = (DOCS / "PRIVACY_POLICY_DRAFT.md").read_text(encoding="utf-8")
        for sentence in (
            "Link is the merchant of record",
            "LINK.COM* BOONYARD",
            "plus sales tax or VAT where it applies to you",
            "refundable in full, tax included, on request within 14 days",
            "the amount you paid for the Service",
        ):
            self.assertIn(sentence, terms_md, sentence)
        for sentence in (
            "two Stripe ids (your customer and your subscription)",
            "the internet address you paid from",
            "notices come from Link, not from us",
        ):
            self.assertIn(sentence, privacy_md, sentence)
        self.assertNotIn("applies only once billing exists", terms_md)
        self.assertNotIn("you paid us", terms_md)


class LegalServedTests(unittest.TestCase):
    def setUp(self):
        self._root = TmpRoot().__enter__()
        self.addCleanup(self._root.__exit__, None, None, None)
        self.web = ServedWeb(self._root.registry, Accounts(self._root.root)).__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)

    def test_terms_and_privacy_are_served_without_brackets(self):
        for path, h2s in (("/terms", TERMS_H2), ("/privacy", PRIVACY_H2)):
            status, headers, body = self.web.get(path)
            self.assertEqual(status, 200, path)
            text = body.decode("utf-8")
            self.assertNotIn("[", text, path)  # the WHOLE served body, stylesheet included
            for h in h2s:
                self.assertIn(f"<h2>{h}</h2>", text, f"{path}: {h}")
            self.assertIn('href="/app/terms">terms</a>', text)

    def test_signup_links_both(self):
        status, _h, body = self.web.get("/signup")
        self.assertEqual(status, 200)
        self.assertIn(
            b'By creating an account you agree to the <a href="/app/terms">Terms</a>', body
        )
        self.assertIn(b'<a href="/app/privacy">Privacy Policy</a>', body)
        self.assertNotIn(b'type="checkbox"', body)

    def test_head_works(self):
        req = urllib.request.Request(self.web.url("/terms"), method="HEAD")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"")
