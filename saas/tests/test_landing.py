"""The front door (``landing/``): what it loads, what it links, and what it promises.

The landing page is static and served by nginx, so nothing in the app can catch it
lying. These tests can. Three things are pinned:

* **It loads nothing from anyone else.** The page says "no tracking" above the fold; a
  webfont, an analytics tag or a CDN script would make that false the moment it shipped.
* **Every link and file it names exists**: an in-page anchor with no target, a favicon
  or a share card that 404s.
* **The offer it states is the offer the app enforces**: the free-plan caps, the number
  of founder seats, and the prices and notice period the Terms give.

Example:
    python -m unittest saas.tests.test_landing   # from the repo root, or via discover
"""

import re
import struct
import unittest
from html.parser import HTMLParser
from pathlib import Path

from boonyardnn.accounts import DEFAULT_FOUNDER_SEATS
from boonyardnn.legal import TERMS_HTML
from boonyardnn.router import FREE_ENTRY_CAP
from boonyardnn.web import FREE_NODE_CAP

from .test_web import WebTestCase

LANDING = Path(__file__).resolve().parents[2] / "landing"
PAGES = ("index.html", "404.html", "50x.html")
SITE = "https://boonyard.com"

#: Elements whose ``src``/``href`` the browser fetches by itself, without a click.
_FETCHED = {
    "script": "src",
    "img": "src",
    "iframe": "src",
    "source": "src",
    "video": "src",
    "audio": "src",
    "embed": "src",
    "object": "data",
    "link": "href",
}
#: ``<link rel>`` values that are a pointer, not a fetch.
_INERT_RELS = {"canonical"}


class _Page(HTMLParser):
    """Collect what a page fetches, where it links, its ids, its metas and its CSS."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.fetched: list[str] = []
        self.anchors: list[str] = []
        self.ids: set[str] = set()
        self.meta: dict[str, str] = {}
        self.css: list[str] = []
        self.text: list[str] = []
        self._in_style = False
        self._skip = False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.ids.add(a["id"])
        if a.get("style"):
            self.css.append(a["style"])
        if tag == "style":
            self._in_style = True
        if tag == "script":
            self._skip = True
        if tag == "a" and a.get("href"):
            self.anchors.append(a["href"])
        if tag == "meta" and (a.get("property") or a.get("name")):
            self.meta[a.get("property") or a["name"]] = a.get("content", "")
        attr = _FETCHED.get(tag)
        if attr and a.get(attr):
            if tag == "link" and set((a.get("rel") or "").split()) <= _INERT_RELS:
                return
            self.fetched.append(a[attr])

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False
        if tag == "script":
            self._skip = False

    def handle_data(self, data):
        if self._in_style:
            self.css.append(data)
        elif not self._skip:
            self.text.append(data)

    @property
    def prose(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.text))


def _page(name: str) -> _Page:
    return _Page((LANDING / name).read_text(encoding="utf-8"))


def _same_origin(url: str) -> bool:
    return url.startswith("/") and not url.startswith("//")


class LoadsNothingFromAnyoneElseTests(unittest.TestCase):
    def test_every_fetch_is_same_origin(self):
        for name in PAGES:
            with self.subTest(page=name):
                page = _page(name)
                foreign = [u for u in page.fetched if not _same_origin(u)]
                self.assertEqual(foreign, [], f"{name} fetches from elsewhere")

    def test_the_stylesheets_import_nothing_and_fetch_nothing(self):
        for name in PAGES:
            with self.subTest(page=name):
                css = "\n".join(_page(name).css)
                self.assertNotIn("@import", css)
                self.assertNotIn("@font-face", css)
                self.assertEqual(re.findall(r"url\(", css), [], f"{name} has a CSS url()")

    def test_the_script_talks_only_to_this_site(self):
        """One same-origin read, the founders counter. No absolute URL in any script."""
        source = (LANDING / "index.html").read_text(encoding="utf-8")
        scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", source, flags=re.S)
        self.assertEqual(len(scripts), 1)
        self.assertEqual(re.findall(r"https?://", scripts[0]), [])
        self.assertEqual(re.findall(r'fetch\("([^"]+)"', scripts[0]), ["/app/founders.json"])
        for banned in ("document.cookie", "localStorage", "sessionStorage", "sendBeacon"):
            self.assertNotIn(banned, scripts[0])

    def test_the_guard_can_see_a_foreign_fetch(self):
        """The parser above must actually catch what it is there to catch."""
        bad = _Page(
            '<link rel="stylesheet" href="https://fonts.example/css">'
            '<script src="//cdn.example/a.js"></script><img src="/ok.png">'
            '<link rel="canonical" href="https://boonyard.com/">'
        )
        self.assertEqual(
            [u for u in bad.fetched if not _same_origin(u)],
            ["https://fonts.example/css", "//cdn.example/a.js"],
        )


class EveryLinkLandsTests(unittest.TestCase):
    def test_in_page_anchors_have_targets(self):
        for name in PAGES:
            with self.subTest(page=name):
                page = _page(name)
                missing = [h for h in page.anchors if h.startswith("#") and h[1:] not in page.ids]
                self.assertEqual(missing, [])

    def test_local_files_the_pages_name_exist(self):
        """Anything under / that is not the app must be a file nginx can serve."""
        for name in PAGES:
            with self.subTest(page=name):
                page = _page(name)
                local = [
                    u
                    for u in [*page.fetched, *page.anchors]
                    if _same_origin(u) and u != "/" and not u.startswith("/app/")
                ]
                for url in local:
                    self.assertTrue((LANDING / url.lstrip("/")).is_file(), f"{name}: {url}")

    def test_the_share_card_is_the_size_its_tags_say(self):
        """Discord, Slack and X unfurl a link from these tags; a missing or mis-sized
        picture is a broken first impression nobody on our side would ever see."""
        meta = _page("index.html").meta
        self.assertTrue(meta["og:image"].startswith(SITE + "/"))
        png = (LANDING / meta["og:image"][len(SITE) + 1 :]).read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack(">II", png[16:24])
        self.assertEqual(
            (str(width), str(height)), (meta["og:image:width"], meta["og:image:height"])
        )
        self.assertEqual((width, height), (1200, 630))
        self.assertEqual(meta["twitter:card"], "summary_large_image")
        for key in ("og:title", "og:description", "og:image:alt", "description"):
            self.assertTrue(meta.get(key), key)
        self.assertEqual(meta["og:url"], SITE + "/")


class TheOfferIsTheOneTheAppEnforcesTests(unittest.TestCase):
    def setUp(self):
        self.page = _page("index.html")
        self.prose = self.page.prose

    def test_free_plan_caps_match_the_code(self):
        self.assertIn(f"{FREE_NODE_CAP} nodes, {FREE_ENTRY_CAP:,} entries each", self.prose)
        self.assertEqual(FREE_NODE_CAP, 3)
        self.assertIn("A free account holds three.", self.prose)

    def test_the_seat_board_has_one_peg_per_founder_seat(self):
        source = (LANDING / "index.html").read_text(encoding="utf-8")
        board = re.search(r'<ol class="seats"[^>]*>(.*?)</ol>', source, flags=re.S).group(1)
        self.assertEqual(len(re.findall(r"<li>", board)), DEFAULT_FOUNDER_SEATS)
        self.assertEqual(DEFAULT_FOUNDER_SEATS, 20)
        self.assertIn("first twenty verified accounts", self.prose)

    def test_prices_and_notice_are_the_ones_in_the_terms(self):
        self.assertIn("$8 a month or $80 a year", TERMS_HTML)
        self.assertIn("$8 / month", self.prose)
        self.assertIn("$80 / year", self.prose)
        self.assertIn("at least 30 days' notice", TERMS_HTML)
        self.assertIn("at least 30 days' notice", self.prose)
        self.assertIn("half price", TERMS_HTML)
        self.assertIn("Half price after that", self.prose)

    def test_pro_is_on_sale_and_the_page_says_how_paying_works(self):
        """Billing opened to everyone on 2026-12-20 (boonyard #213). Until then this test
        held the page to "Not on sale yet."; now it holds the page to what paying is.

        Every claim about paying is one the Terms make too: the seller, the statement
        text, that tax is added, and the 14-day refund.
        """
        self.assertNotIn("Not on sale yet.", self.prose)
        self.assertIn("Cancel any time.", self.prose)
        self.assertIn("Prices are before tax; the checkout shows the total.", self.prose)
        self.assertIn("How does paying work?", self.prose)
        self.assertIn("Link is the seller of record", self.prose)
        terms = " ".join(TERMS_HTML.split())
        self.assertIn("Link is the merchant of record", terms)
        self.assertIn("LINK.COM* BOONYARD", self.prose)
        self.assertIn("LINK.COM* BOONYARD", terms)
        self.assertIn("refundable in full for 14 days", self.prose)
        self.assertIn("on request within 14 days", terms)
        self.assertIn("We never see your card.", self.prose)
        self.assertIn("We never see or store your card.", terms)


class SignupSeatBoardTests(WebTestCase):
    """The signup page draws the landing page's seat board, without script."""

    def _board(self) -> tuple[int, int]:
        status, _headers, body = self.web.get("/signup")
        self.assertEqual(status, 200)
        board = re.search(rb'<ol class="seats"[^>]*>(.*?)</ol>', body, flags=re.S)
        self.assertIsNotNone(board, "no seat board on the signup page")
        return len(re.findall(rb"<li", board.group(1))), len(
            re.findall(rb'<li class="t">', board.group(1))
        )

    def test_the_board_shows_seats_and_fills_as_they_are_taken(self):
        self.assertEqual(self._board(), (2, 0))
        self.signed_in_user()
        self.assertEqual(self._board(), (2, 1))
        _status, _headers, body = self.web.get("/signup")
        self.assertIn(b"1 of 2 seats taken", body)

    def test_a_full_house_says_so_and_draws_no_board(self):
        self.signed_in_user()
        self.web.cookies.clear()
        self.signed_in_user(email="bob@example.test", slug="bob")
        _status, _headers, body = self.web.get("/signup")
        self.assertIn(b"founder seats: all taken", body)
        self.assertNotIn(b'class="seats"', body)
        self.assertIn(b"The free plan is open", body)


class TabIconTests(WebTestCase):
    """The app's tab icon, and the one directive that lets a browser fetch it.

    The app's policy was ``default-src 'none'``, which also blocks a favicon. Professor
    left the call to the seat (boonyard #186) and the seat allowed same-origin images
    and nothing wider. The whole header is pinned so the next loosening is a decision
    somebody has to make in a test, not a string somebody edits.
    """

    CSP = (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )

    def test_the_policy_is_exactly_this(self):
        for path in ("/signup", "/login", "/privacy", "/terms", "/no-such-page"):
            with self.subTest(path=path):
                _status, headers, _body = self.web.get(path)
                self.assertEqual(headers["Content-Security-Policy"], self.CSP)

    def test_every_page_names_the_icon_and_the_icon_exists(self):
        _status, _headers, body = self.web.get("/signup")
        self.assertIn(b'<link rel="icon" href="/favicon.svg" type="image/svg+xml">', body)
        self.assertTrue((LANDING / "favicon.svg").is_file())

    def test_the_pages_still_hold_no_image_of_their_own(self):
        """``img-src 'self'`` is for the icon. An <img> in the app would be a new use."""
        self.signed_in_user()
        for path in ("/", "/signup", "/privacy"):
            with self.subTest(path=path):
                _status, _headers, body = self.web.get(path)
                self.assertNotIn(b"<img", body)


if __name__ == "__main__":
    unittest.main()
