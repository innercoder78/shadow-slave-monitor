"""Focused listing fixtures for currently enabled public sources and disablement."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from shadow_slave_monitor import parsers, public_scan
from shadow_slave_monitor.config import PUBLIC_SITES
from shadow_slave_monitor.public_evidence import SITES, valid_evidence
from shadow_slave_monitor.public_scan import Baseline, check_source


BASE = Baseline(3279, "Baseline")
CHALLENGE = '<title>Just a moment...</title><form id="challenge-form"></form>'
SPACE = SITES["ShadowSlave.Space"]
NET = SITES["FreeWebNovel.net"]

SPACE_CARD = """
<section>
  <h2>Latest Chapters</h2>
  <a href="/chapters/">View All Chapters</a>
  <a href="/chapters/3280/">
    <span aria-hidden="true">3280</span>
    Shadow Slave Chapter 3280
    <span>New</span>
  </a>
  <a href="/chapters/3279/">3279 Shadow Slave Chapter 3279</a>
</section>
"""

NET_LIST = """
<div class="g-tit"><h2>Latest Chapters</h2></div>
<ul class="ul-list5">
  <li><a href="/shadow-slave/chapter-3281-marching-legions.html">Chapter 3281 Marching Legions</a></li>
  <li><a href="/shadow-slave/chapter-3280-life-and-death.html">Chapter 3280 Life and Death</a></li>
  <li><a href="/shadow-slave/chapter-3279-baseline.html">Chapter 3279 Baseline</a></li>
</ul>
"""


def listing(site, html, *detail, baseline=BASE):
    with patch.object(parsers, "fetch_html", side_effect=[html, *detail]):
        return check_source(site, baseline)


class DisablementTests(unittest.TestCase):
    def test_two_challenge_sources_are_disabled_and_skipped_by_the_public_scan(self):
        disabled = {site.name: site for site in PUBLIC_SITES if site.name in {"FreeWebNovel", "NovelFull"}}
        self.assertEqual({name: site.enabled for name, site in disabled.items()},
                         {"FreeWebNovel": False, "NovelFull": False})
        self.assertNotIn("FreeWebNovel", SITES)
        self.assertNotIn("NovelFull", SITES)
        enabled = tuple(site for site in PUBLIC_SITES if site.enabled)
        self.assertEqual([site.name for site in enabled],
                         ["Telegram", "Novel Buddy", "ShadowSlave.Space",
                          "ReadNovelFull", "FreeWebNovel.net", "Rentry"])
        with patch.object(parsers, "fetch_html") as fetch:
            for site in disabled.values():
                with self.subTest(name=site.name), self.assertRaises(parsers.ParseError):
                    check_source(site, BASE)
            fetch.assert_not_called()
        from shadow_slave_monitor import monitor
        self.assertEqual(tuple(site.name for site in monitor.PUBLIC_SITES if site.enabled),
                         tuple(site.name for site in enabled))
        self.assertTrue({"FreeWebNovel", "NovelFull"}.isdisjoint(site.name for site in enabled))


class SpaceListingTests(unittest.TestCase):
    def test_homepage_cards_extract_verified_numbers_and_enriched_titles(self):
        rows = listing(SPACE, SPACE_CARD, "<h1>Shadow Slave Chapter 3280 - Chapter 3280 Life and Death</h1>")
        self.assertEqual((rows[0]["chapter"], rows[0]["title"], rows[0]["url"]),
                         (3280, "Life and Death", "https://shadowslave.space/chapters/3280/"))
        self.assertTrue(all(valid_evidence(row) for row in rows))

    def test_lagging_parseable_listing_is_accepted(self):
        rows = listing(SPACE, SPACE_CARD, "<h1>Shadow Slave Chapter 3280 Life and Death</h1>",
                       baseline=Baseline(3281, "Marching Legions"))
        self.assertEqual(rows[0]["chapter"], 3280)
        self.assertEqual(rows[0]["title"], "Life and Death")

    def test_challenge_empty_mismatch_and_noncanonical_paths_fail_closed(self):
        cases = (
            CHALLENGE,
            "<section><h2>Latest Chapters</h2><p>No releases</p></section>",
            SPACE_CARD.replace("Chapter 3280", "Chapter 3281"),
            SPACE_CARD.replace("/chapters/3280/", "https://evil.example/chapters/3280/"),
            SPACE_CARD.replace("/chapters/3280/", "/chapters/3280/extra"),
            SPACE_CARD.replace("/chapters/3280/", "/chapter/3280/"),
        )
        for html in cases:
            with self.subTest(html=html[:80]), self.assertRaises(parsers.ParseError):
                listing(SPACE, html, "<h1>Shadow Slave Chapter 3280 Life and Death</h1>")


class NetListingTests(unittest.TestCase):
    def test_sibling_list_extracts_verified_numbers_and_titles(self):
        rows = listing(NET, NET_LIST, baseline=Baseline(3280, "Life and Death"))
        self.assertEqual([(row["chapter"], row["title"], row["url"]) for row in rows], [
            (3281, "Marching Legions",
             "https://freewebnovel.net/shadow-slave/chapter-3281-marching-legions.html"),
            (3280, "Life and Death",
             "https://freewebnovel.net/shadow-slave/chapter-3280-life-and-death.html"),
        ])
        self.assertTrue(all(valid_evidence(row) for row in rows))

    def test_lagging_parseable_listing_is_accepted(self):
        html = NET_LIST.replace(
            '<li><a href="/shadow-slave/chapter-3281-marching-legions.html">Chapter 3281 Marching Legions</a></li>',
            "")
        rows = listing(NET, html, baseline=Baseline(3281, "Marching Legions"))
        self.assertEqual(rows[0]["chapter"], 3280)
        self.assertEqual(rows[0]["title"], "Life and Death")

    def test_challenge_empty_mismatch_slug_and_noncanonical_paths_fail_closed(self):
        cases = (
            CHALLENGE,
            '<div class="g-tit"><h2>Latest Chapters</h2></div><ul class="ul-list5"></ul>',
            NET_LIST.replace("Chapter 3281 Marching Legions", "Chapter 3282 Marching Legions"),
            NET_LIST.replace("chapter-3281-marching-legions.html", "chapter-3281-other-title.html"),
            NET_LIST.replace("/shadow-slave/chapter-3281-marching-legions.html",
                             "https://evil.example/shadow-slave/chapter-3281-marching-legions.html"),
            NET_LIST.replace("/shadow-slave/chapter-3281-marching-legions.html",
                             "/other/chapter-3281-marching-legions.html"),
        )
        for html in cases:
            with self.subTest(html=html[:90]), self.assertRaises(parsers.ParseError):
                listing(NET, html, baseline=Baseline(3280, "Life and Death"))
