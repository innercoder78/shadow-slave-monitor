"""Synthetic consecutive pages with the version-one fingerprint frozen before the fix."""
import unittest
from dataclasses import replace
from unittest.mock import call, patch

import requests

from shadow_slave_monitor import parsers
from shadow_slave_monitor.diagnostics import diagnostic_summary
from shadow_slave_monitor.public_scan import Baseline, check_source
from test_targeted_public_source import CONFIG, page, placeholder, response


SAVED = dict(version=1, chapter=3270, url=parsers.rentry_chapter_url(3270),
             anchor_chapter=3268, anchor_type="matched_title", anchor_value="Crossroads",
             digest="78aa8197c20c29ca6b0406a6006ef96896d5baf4cf3e2e5a40081f756d8dfc8f")
ORIGINAL = page(3270, "Scorched Earth").replace("Next chapter", "3271ss")
UPDATED = ORIGINAL.replace(">3271ss<", ">3271 Raiding Party<")
NEXT = page(3271, "Raiding Party").replace("Previous chapter", "3270 Scorched Earth")
EDITED = UPDATED.replace("fresh bread", "warm bread")


class CheckpointNavigationTests(unittest.TestCase):
    def resume(self, prior, candidate=NEXT, saved=SAVED, *, title="Scorched Earth", strict=False):
        baseline = Baseline(3270, title, tuple(saved.items()))
        with patch.object(parsers, "fetch_html", side_effect=[candidate, prior, placeholder(3272)]) as fetch:
            if strict:
                return parsers.check_rentry_emergency(CONFIG, baseline.chapter, title, saved)
            rows = check_source(CONFIG, baseline)
        self.assertEqual(fetch.call_args_list, [call(CONFIG, parsers.rentry_chapter_url(n), allow_redirects=False)
                                               for n in (3271, 3270, 3272)])
        return rows

    def test_version_one_forward_placeholder_becomes_matching_title(self):
        rows = self.resume(ORIGINAL)
        self.assertEqual(rows[0]["chapter"], 3271)
        self.assertEqual(rows[0]["checkpoint"]["anchor_chapter"], 3268)
        self.assertEqual(self.resume(UPDATED), rows)

    def test_reconstruction_requires_exact_prior_fingerprint_and_verified_destination(self):
        for prior in (
            UPDATED.replace("Scorched Earth", "Another Title"),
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
        for prior in (EDITED, UPDATED.replace("Previous chapter", "3269ss")):
            with self.subTest(prior=prior[-140:]), self.assertRaisesRegex(parsers.ParseError, "historical_fingerprint"):
                self.resume(prior, strict=True)
        for saved in (dict(SAVED, digest="0" * 64), dict(SAVED, anchor_value="Other")):
            with self.subTest(saved=saved), self.assertRaisesRegex(parsers.ParseError, "historical_fingerprint"):
                self.resume(UPDATED, saved=saved, strict=True)

    def test_emergency_resume_also_requires_visible_headings(self):
        def hide_heading(html):
            return html.replace("<h2>", '<h2 class="sr-only">')

        for candidate, prior in ((hide_heading(NEXT), UPDATED), (NEXT, hide_heading(UPDATED))):
            with patch.object(parsers, "fetch_html", side_effect=[candidate, prior, placeholder(3272)]), \
                    self.assertRaises(parsers.ParseError):
                parsers.check_rentry_emergency(CONFIG, 3270, None, SAVED)

    def test_strict_titled_link_cannot_change_to_another_title_or_revert(self):
        saved = dict(SAVED, digest="8e31687e6605f56a2497772dfac270e1d61e40f5bcb6b9aca1940460fcf8ea94")
        self.assertEqual(self.resume(UPDATED, saved=saved), self.resume(ORIGINAL))
        with self.assertRaises(parsers.ParseError):
            self.resume(ORIGINAL, saved=saved, strict=True)
        with self.assertRaises(parsers.ParseError):
            self.resume(UPDATED.replace("Raiding Party", "Another"), page(3271, "Another"), saved, strict=True)
        with self.assertRaises(parsers.ParseError):
            self.resume(UPDATED, page(3271, "Another"), saved)

    def test_fresh_recovery_after_body_and_navigation_edits(self):
        with patch.object(parsers, "fetch_html", side_effect=[ORIGINAL, page(3269, "Crossroads"), placeholder(3271)]):
            saved = check_source(CONFIG, Baseline(3269, "Crossroads"))[0]["checkpoint"]
        anchor = (3269, "matched_title", "Crossroads")
        for prior in (EDITED, UPDATED.replace("compass,", "compass;"), UPDATED.replace("harbor", "harbour"),
                      UPDATED.replace("with a purple seal", ""), UPDATED.replace("</h2>", "</h2><p>A new line.</p>")):
            with self.subTest(prior=prior[-140:]):
                parsed = parsers._published_rentry_page(prior, saved["url"], 3270, "Scorched Earth",
                                                        emergency=True, public_scan=True, successor_title="Raiding Party")
                self.assertIsNotNone(parsed.placeholder_digest)
                reconstructed = replace(parsed, content_digest=parsed.placeholder_digest)
                self.assertNotEqual(parsed.checkpoint(anchor)["digest"], saved["digest"])
                self.assertNotEqual(reconstructed.checkpoint(anchor)["digest"], saved["digest"])
                with self.assertRaisesRegex(parsers.ParseError, "historical_fingerprint_mismatch"):
                    self.resume(prior, saved=saved, strict=True)
                with self.assertLogs(level="WARNING") as logs:
                    checkpoint = self.resume(prior, saved=saved)[0]["checkpoint"]
                self.assertIn("Historical fingerprint mismatch", logs.output[0])
                self.assertIn("Fresh continuity verified", logs.output[1])
                successor = parsers._published_rentry_page(NEXT, parsers.rentry_chapter_url(3271), 3271, None,
                                                          emergency=True, public_scan=True)
                self.assertEqual(checkpoint, successor.checkpoint((3270, "matched_title", "Scorched Earth")))

    def test_invalid_checkpoint_never_starts_discovery(self):
        for saved in (dict(SAVED, version=2), dict(SAVED, chapter=3269), dict(SAVED, url=SAVED["url"] + "?bad"),
                      dict(SAVED, digest="short"), dict(SAVED, anchor_chapter=3271), dict(SAVED, extra=True)):
            with self.subTest(saved=saved), patch.object(parsers, "fetch_html") as fetch:
                with self.assertRaisesRegex(parsers.ParseError, "invalid_checkpoint_binding") as caught:
                    check_source(CONFIG, Baseline(3270, "Scorched Earth", tuple(saved.items())))
                self.assertIn("invalid_checkpoint_binding", diagnostic_summary(CONFIG, caught.exception))
                fetch.assert_not_called()

    def test_historical_anchor_cannot_contradict_visible_previous_link(self):
        prior = EDITED.replace("Previous chapter", "3269 Crossroads")
        saved = dict(SAVED, anchor_chapter=3269)
        self.assertEqual(self.resume(prior, saved=saved)[0]["checkpoint"]["anchor_chapter"], 3270)
        with self.assertRaisesRegex(parsers.ParseError, "chapter_heading_conflict"):
            self.resume(prior, saved=dict(saved, anchor_value="Different"))

    def test_hidden_duplicate_cannot_disappear_before_fresh_verification(self):
        hidden = '<p hidden><a href="https://rentry.co/3271ss">3271 Other</a></p></article>'
        with self.assertRaisesRegex(parsers.ParseError, "fresh_continuity_hidden_navigation"):
            self.resume(EDITED.replace("</article>", hidden))
        hidden = '<a style="display:none" href="https://example.org/">3270ss</a></article>'
        with self.assertRaisesRegex(parsers.ParseError, "fresh_continuity_hidden_navigation"):
            self.resume(EDITED, NEXT.replace("</article>", hidden))

    def test_title_evidence_and_independent_label(self):
        for title in (None, "", " ", "Scorched Earth!"):
            with self.subTest(title=title), self.assertRaises(parsers.ParseError):
                self.resume(EDITED, title=title)
        with self.assertRaisesRegex(parsers.ParseError, "fresh_continuity_title_conflict"):
            self.resume(EDITED, page(3271, None))
        prior = page(3270, None, "Shadow Slave")
        with self.assertRaisesRegex(parsers.ParseError, "fresh_continuity_title_conflict"):
            self.resume(prior, title=None)  # The candidate asserts a title for a titleless predecessor.
        with self.assertRaisesRegex(parsers.ParseError, "fresh_continuity_title_conflict"):
            self.resume(prior, page(3271, None))
        row = self.resume(prior, page(3271, None), title=None)[0]
        self.assertIsNone(row["title"])
        self.assertEqual(row["checkpoint"]["anchor_type"], "label")
        row = self.resume(EDITED.replace("3271 Raiding Party", "Next chapter"), page(3271, None))[0]
        self.assertIsNone(row["title"])
        self.assertEqual(row["checkpoint"]["anchor_type"], "matched_title")

    def test_failed_retrieval_and_partial_pages_cannot_start_recovery(self):
        baseline = Baseline(3270, "Scorched Earth", tuple(SAVED.items()))
        unavailable = response(404, url=SAVED["url"]).raise_for_status.side_effect
        for prior in (unavailable, requests.Timeout(), parsers.HttpFetchError("redirect_not_allowed"),
                      page(3270, "Scorched Earth", body=False), placeholder(3270),
                      page(3270, "Scorched Earth", "Another Series"), page(3269, "Scorched Earth"),
                      EDITED.replace("</head>", '<meta property="og:title" content="Contradiction"></head>'),
                      EDITED.replace(SAVED["url"], SAVED["url"] + "/"),
                      EDITED.replace("<article>", '<article><form id="challenge-form"></form>')):
            with self.subTest(prior=str(prior)[:40]), patch.object(parsers, "fetch_html", side_effect=[NEXT, prior]) as fetch:
                with self.assertRaises((parsers.ParseError, requests.RequestException, parsers.HttpFetchError)):
                    check_source(CONFIG, baseline)
                self.assertEqual(fetch.call_count, 2)
        for candidate in ("", page(3271, "Raiding Party", body=False)):
            with patch.object(parsers, "fetch_html", return_value=candidate) as fetch:
                with self.assertRaises(parsers.ParseError):
                    check_source(CONFIG, baseline)
                fetch.assert_called_once()
        with patch.object(parsers, "fetch_html", return_value=placeholder(3271)) as fetch:
            self.assertEqual(check_source(CONFIG, baseline), [])
            fetch.assert_called_once()
