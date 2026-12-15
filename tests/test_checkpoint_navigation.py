"""Synthetic consecutive pages with the version-one fingerprint frozen before the fix."""
import unittest
from unittest.mock import patch

from shadow_slave_monitor import parsers
from shadow_slave_monitor.public_scan import Baseline, check_source
from test_targeted_public_source import CONFIG, page, placeholder


SAVED = dict(version=1, chapter=3270, url=parsers.rentry_chapter_url(3270),
             anchor_chapter=3268, anchor_type="matched_title", anchor_value="Crossroads",
             digest="78aa8197c20c29ca6b0406a6006ef96896d5baf4cf3e2e5a40081f756d8dfc8f")
ORIGINAL = page(3270, "Scorched Earth").replace("Next chapter", "3271ss")
UPDATED = ORIGINAL.replace(">3271ss<", ">3271 Raiding Party<")
NEXT = page(3271, "Raiding Party").replace("Previous chapter", "3270 Scorched Earth")


class CheckpointNavigationTests(unittest.TestCase):
    def resume(self, prior, candidate=NEXT, saved=SAVED):
        baseline = Baseline(3270, "Scorched Earth", tuple(saved.items()))
        with patch.object(parsers, "fetch_html", side_effect=[candidate, prior, placeholder(3272)]) as fetch:
            rows = check_source(CONFIG, baseline)
        self.assertEqual(fetch.call_count, 3)
        return rows

    def test_version_one_forward_placeholder_becomes_matching_title(self):
        rows = self.resume(ORIGINAL)
        self.assertEqual(rows[0]["chapter"], 3271)
        self.assertEqual(rows[0]["checkpoint"]["anchor_chapter"], 3268)
        self.assertEqual(self.resume(UPDATED), rows)

    def test_reconstruction_requires_exact_prior_fingerprint_and_verified_destination(self):
        for prior in (
            UPDATED.replace("fresh bread", "warm bread"),
            UPDATED.replace("Scorched Earth", "Another Title"),
            UPDATED.replace("Previous chapter", "3269ss"),
            UPDATED.replace("3271 Raiding Party", "3271 Wrong Title"),
            UPDATED.replace("3271 Raiding Party", "3272 Raiding Party"),
            UPDATED.replace("3271 Raiding Party", "Raiding Party"),
            UPDATED.replace("3271 Raiding Party", "Previous chapter"),
            UPDATED.replace("/3271ss", "/3271ss?next=1"),
            UPDATED.replace("/3271ss", "/3269ss"),
            UPDATED.replace('/3271ss"', '/3271ss" inert'),
            UPDATED.replace("3271 Raiding Party", "<span hidden>3271 Raiding Party</span>"),
            UPDATED.replace("</div></article>", '<a href="https://rentry.co/3271ss">3271ss</a></div></article>'),
            placeholder(3270),
        ):
            with self.subTest(prior=prior[-140:]), self.assertRaises(parsers.ParseError):
                self.resume(prior)
        for candidate in (page(3271, None), page(3271, "Wrong"), page(3272, "Raiding Party"),
                          NEXT.replace("3270 Scorched Earth", "3270 Different"),
                          NEXT.replace("3270 Scorched Earth", "3270ss").replace("/3270ss", "/3272ss"),
                          NEXT.replace('/3270ss"', '/3270ss" hidden')):
            with self.subTest(candidate=candidate[:350]), self.assertRaises(parsers.ParseError):
                self.resume(UPDATED, candidate)
        for saved in (dict(SAVED, digest="0" * 64), dict(SAVED, anchor_value="Other"), dict(SAVED, version=2)):
            with self.subTest(saved=saved), self.assertRaises(parsers.ParseError):
                self.resume(UPDATED, saved=saved)

    def test_emergency_resume_also_requires_visible_headings(self):
        def hide_heading(html):
            return html.replace("<h2>", '<h2 class="sr-only">')

        for candidate, prior in ((hide_heading(NEXT), UPDATED), (NEXT, hide_heading(UPDATED))):
            with patch.object(parsers, "fetch_html", side_effect=[candidate, prior, placeholder(3272)]), \
                    self.assertRaises(parsers.ParseError):
                parsers.check_rentry_emergency(CONFIG, 3270, None, SAVED)

    def test_titled_link_cannot_change_to_another_title_or_revert(self):
        saved = dict(SAVED, digest="8e31687e6605f56a2497772dfac270e1d61e40f5bcb6b9aca1940460fcf8ea94")
        self.assertEqual(self.resume(UPDATED, saved=saved), self.resume(ORIGINAL))
        with self.assertRaises(parsers.ParseError):
            self.resume(ORIGINAL, saved=saved)
        with self.assertRaises(parsers.ParseError):
            self.resume(UPDATED.replace("Raiding Party", "Another"), page(3271, "Another"), saved)
        with self.assertRaises(parsers.ParseError):
            self.resume(UPDATED, page(3271, "Another"), saved)
