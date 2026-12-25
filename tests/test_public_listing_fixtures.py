"""Focused listing fixtures for currently enabled public sources and disablement."""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from shadow_slave_monitor import parsers, public_scan
from shadow_slave_monitor.config import PUBLIC_SITES
from shadow_slave_monitor.public_evidence import SITES, listing_path, valid_evidence
from shadow_slave_monitor.public_scan import Baseline, check_source


BASE = Baseline(3279, "Baseline")
CHALLENGE = '<title>Just a moment...</title><form id="challenge-form"></form>'
SPACE = SITES["ShadowSlave.Space"]
NET = SITES["FreeWebNovel.net"]
BUDDY = SITES["Novel Buddy"]
READ = SITES["ReadNovelFull"]
FIXTURES = Path(__file__).parent / "fixtures"
BUDDY_TITLES = (FIXTURES / "buddy_titles_listing.html").read_text(encoding="utf-8")
SPACE_HOME = (FIXTURES / "space_homepage_listing.html").read_text(encoding="utf-8")
READ_SIBLING = (FIXTURES / "read_latest_sibling.html").read_text(encoding="utf-8")
NET_LISTING = (FIXTURES / "net_latest_list.html").read_text(encoding="utf-8")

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


class ObservedStructureTests(unittest.TestCase):
    def test_titles_listing_extracts_verified_chapter_and_title(self):
        rows = listing(BUDDY, BUDDY_TITLES, baseline=Baseline(3280, "Life and Death"))
        self.assertEqual((rows[0]["chapter"], rows[0]["title"], rows[0]["url"]), (
            3281, "Marching Legions",
            "https://novelbuddy.me/titles/Ab12Cd34-shadow-slave/Ef56Gh78-chapter-3281-marching-legions",
        ))
        self.assertTrue(all(valid_evidence(row) for row in rows))

    def test_titles_identity_and_old_style_or_noncanonical_paths_fail_closed(self):
        accepted = listing_path(
            "Novel Buddy",
            "https://novelbuddy.me/titles/Ab12Cd34-shadow-slave/Ef56Gh78-chapter-3281-marching-legions",
        )
        self.assertIsNotNone(accepted)
        self.assertEqual((accepted[1], accepted[2]), ("3281", "marching-legions"))
        rejected = (
            "https://novelbuddy.me/shadow-slave/3281-marching-legions",
            "https://novelbuddy.me/chapter-3281-marching-legions",
            "https://evil.example/titles/Ab12Cd34-shadow-slave/Ef56Gh78-chapter-3281-marching-legions",
            "https://novelbuddy.me/titles/Ab12Cd34-other-novel/Ef56Gh78-chapter-3281-marching-legions",
            "https://novelbuddy.me/titles/Ab12Cd34-shadow-slave/chapter-3281-marching-legions",
            "https://novelbuddy.me/titles/Ab12Cd34-shadow-slave/Ef56Gh78-chapter-3281-marching-legions/extra",
            "https://www.example.com/titles/Ab12Cd34-shadow-slave/Ef56Gh78-chapter-3281-marching-legions",
        )
        for url in rejected:
            with self.subTest(url=url):
                self.assertIsNone(listing_path("Novel Buddy", url))
        cases = (
            CHALLENGE,
            BUDDY_TITLES.replace("Chapter 3281 Marching Legions", "Chapter 3282 Marching Legions"),
            BUDDY_TITLES.replace(
                "/titles/Ab12Cd34-shadow-slave/Ef56Gh78-chapter-3281-marching-legions",
                "/shadow-slave/3281-marching-legions",
            ),
            BUDDY_TITLES.replace(
                "https://novelbuddy.me/titles/Ab12Cd34-shadow-slave",
                "https://novelbuddy.me/titles/Ab12Cd34-other-novel",
            ),
            BUDDY_TITLES.replace("Ab12Cd34-shadow-slave/Ef56Gh78", "Zz99Yy88-shadow-slave/Ef56Gh78"),
            BUDDY_TITLES.replace("<h1>Shadow Slave</h1>", "<h1>Another Series</h1>"),
        )
        for html in cases:
            with self.subTest(html=html[:90]), self.assertRaises(parsers.ParseError):
                listing(BUDDY, html, baseline=Baseline(3280, "Life and Death"))

    def test_homepage_cards_extract_verified_chapter_from_numbered_labels(self):
        rows = listing(
            SPACE, SPACE_HOME,
            "<h1>Shadow Slave Chapter 3281 - Chapter 3281 Marching Legions</h1>",
            baseline=Baseline(3280, "Life and Death"),
        )
        self.assertEqual((rows[0]["chapter"], rows[0]["title"], rows[0]["url"]),
                         (3281, "Marching Legions", "https://shadowslave.space/chapters/3281"))
        self.assertTrue(all(valid_evidence(row) for row in rows))

    def test_homepage_challenge_empty_mismatch_and_noncanonical_fail_closed(self):
        cases = (
            CHALLENGE,
            "<section><h2>Latest Chapters</h2><p>No releases</p></section>",
            SPACE_HOME.replace("Chapter 3281", "Chapter 3282"),
            SPACE_HOME.replace("/chapters/3281", "https://evil.example/chapters/3281"),
            SPACE_HOME.replace("/chapters/3281", "/chapter/3281"),
        )
        for html in cases:
            with self.subTest(html=html[:80]), self.assertRaises(parsers.ParseError):
                listing(SPACE, html, "<h1>Shadow Slave Chapter 3281 Marching Legions</h1>",
                        baseline=Baseline(3280, "Life and Death"))

    def test_latest_chapter_marker_and_sibling_link_extract_verified_chapter(self):
        rows = listing(READ, READ_SIBLING, baseline=Baseline(3278, "Grand Finale"))
        self.assertEqual((rows[0]["chapter"], rows[0]["title"], rows[0]["url"]), (
            3279, "Sons of War",
            "https://readnovelfull.com/shadow-slave/chapter-3279-sons-of-war.html",
        ))
        self.assertTrue(valid_evidence(rows[0]))

    def test_latest_chapter_challenge_empty_mismatch_and_noncanonical_fail_closed(self):
        cases = (
            CHALLENGE,
            '<div class="item"><div class="item-title"> Latest chapter</div></div>',
            READ_SIBLING.replace("Chapter 3279 Sons of War", "Chapter 3278 Sons of War"),
            READ_SIBLING.replace(
                "/shadow-slave/chapter-3279-sons-of-war.html",
                "https://evil.example/shadow-slave/chapter-3279-sons-of-war.html",
            ),
            READ_SIBLING.replace(
                "/shadow-slave/chapter-3279-sons-of-war.html",
                "/other/chapter-3279-sons-of-war.html",
            ),
        )
        for html in cases:
            with self.subTest(html=html[:80]), self.assertRaises(parsers.ParseError):
                listing(READ, html, baseline=Baseline(3278, "Grand Finale"))

    def test_latest_chapters_heading_and_sibling_list_extract_verified_chapters(self):
        rows = listing(NET, NET_LISTING, baseline=Baseline(3280, "Life and Death"))
        self.assertEqual([(row["chapter"], row["title"], row["url"]) for row in rows], [
            (3281, "Marching Legions",
             "https://freewebnovel.net/shadow-slave/chapter-3281-marching-legions.html"),
            (3280, "Life and Death",
             "https://freewebnovel.net/shadow-slave/chapter-3280-life-and-death.html"),
        ])
        self.assertTrue(all(valid_evidence(row) for row in rows))
        self.assertNotIn(1, [row["chapter"] for row in rows])

    def test_latest_list_challenge_empty_mismatch_and_noncanonical_fail_closed(self):
        cases = (
            CHALLENGE,
            NET_LISTING.replace(
                '<li><a href="/shadow-slave/chapter-3281-marching-legions.html"><span>Chapter 3281 Marching Legions</span></a></li>',
                "",
            ).replace(
                '<li><a href="/shadow-slave/chapter-3280-life-and-death.html"><span>Chapter 3280 Life and Death</span></a></li>',
                "",
            ).replace(
                '<li><a href="/shadow-slave/chapter-3279-sons-of-war.html"><span>Chapter 3279 Sons of War</span></a></li>',
                "",
            ),
            NET_LISTING.replace("Chapter 3281 Marching Legions", "Chapter 3282 Marching Legions"),
            NET_LISTING.replace("chapter-3281-marching-legions.html", "chapter-3281-other-title.html"),
            NET_LISTING.replace(
                "/shadow-slave/chapter-3281-marching-legions.html",
                "https://evil.example/shadow-slave/chapter-3281-marching-legions.html",
            ),
        )
        for html in cases:
            with self.subTest(html=html[:90]), self.assertRaises(parsers.ParseError):
                listing(NET, html, baseline=Baseline(3280, "Life and Death"))
