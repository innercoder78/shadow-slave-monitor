"""Offline visibility checks for public consecutive-page discovery."""
import json
import unittest
from unittest.mock import call, patch

from shadow_slave_monitor import parsers, public_scan
from shadow_slave_monitor.public_evidence import SITES
from test_targeted_public_source import PARAGRAPHS, page, placeholder


SITE = SITES["Rentry"]
BASELINES = (
    public_scan.Baseline(3225, "Baseline"),
    public_scan.Baseline(3225, "Baseline", pending_first=3225),
)
FIRST = page(3226, "First", "Shadow Slave")
PRIOR = page(3225, "Baseline", "Shadow Slave")
UNLABELED = page(3226, "First")


class PublicVisibilityTests(unittest.TestCase):
    def scan(self, baseline, *pages):
        with patch.object(parsers, "fetch_html", side_effect=pages) as self.fetch:
            return public_scan.check_source(SITE, baseline)

    def requested(self, *numbers):
        self.assertEqual(self.fetch.call_args_list, [
            call(SITE, parsers.rentry_chapter_url(n), allow_redirects=False) for n in numbers
        ])

    def test_candidate_requires_visible_heading_and_identity_in_both_states(self):
        for attr in ('style="opacity:0"', 'style="visibility: collapse !important"', "inert",
                     'class="d-none"', 'aria-hidden=" TrUe "'):
            for tag in ("<h2>", "<p>Novel:", "<article>"):
                html = FIRST.replace(tag, tag.replace(">", f" {attr}>"))
                for baseline in BASELINES:
                    with self.subTest(attr=attr, tag=tag, pending=baseline.pending_first):
                        with self.assertRaises(parsers.ParseError):
                            self.scan(baseline, html, placeholder(3227))
                        self.requested(3226)

    def test_hidden_prose_cannot_complete_an_insufficient_visible_body(self):
        for count in (0, 2):
            html = FIRST
            for text in PARAGRAPHS[count:]:
                html = html.replace(text, f'<span style="opacity: 0.0 !important">{text}</span>')
            for baseline in BASELINES:
                with self.subTest(visible=count, pending=baseline.pending_first):
                    with self.assertRaises(parsers.ParseError):
                        self.scan(baseline, html, placeholder(3227))
                    self.requested(3226)

    def test_hidden_successor_stops_at_independently_verified_prefix(self):
        for baseline in BASELINES:
            with self.subTest(pending=baseline.pending_first):
                later = page(3227, "Later").replace("<h2>", '<h2 class="visually-hidden">')
                rows = self.scan(baseline, FIRST, later, placeholder(3228))
                self.assertEqual([r["chapter"] for r in rows], [3226])
                self.requested(3226, 3227)

    def test_hidden_predecessor_cannot_anchor_or_dispute(self):
        for previous in (
            PRIOR.replace("<h2>", '<h2 aria-hidden=" TRUE ">'),
            PRIOR.replace("<p>Novel:", "<p inert>Novel:"),
            PRIOR.replace(PARAGRAPHS[0], f'<span class="sr-only">{PARAGRAPHS[0]}</span>')
                 .replace(PARAGRAPHS[1], f'<span class="invisible">{PARAGRAPHS[1]}</span>'),
            PRIOR.replace("Baseline", "Disputed").replace("<article>", '<article style="opacity:0">'),
        ):
            for baseline in BASELINES:
                with self.subTest(pending=baseline.pending_first, previous=previous[:180]):
                    with self.assertRaises(parsers.ParseError):
                        self.scan(baseline, UNLABELED, previous, placeholder(3227))
                    self.requested(3226, 3225)

    def test_both_directions_require_visible_navigation_including_standalone_anchors(self):
        for baseline in BASELINES:
            for backwards in (True, False):
                number, label = (3225, "Previous chapter") if backwards else (3226, "Next chapter")
                expected_requests = (3226,) if backwards else (3226, 3225)
                href = parsers.rentry_chapter_url(number)
                original = f'<p><a href="{href}">{label}</a></p>'
                for replacement in (
                    f'<a inert href="{href}">{label}</a>',
                    f'<div style="visibility:collapse"><a href="{href}">{label}</a></div>',
                    f'<a href="{href}"><span aria-hidden=" True ">{label}</span></a>',
                    f'<a href="{href}"><span hidden>{label}</span></a>',
                ):
                    with self.subTest(pending=baseline.pending_first, replacement=replacement):
                        candidate = UNLABELED.replace(original, replacement)
                        previous = PRIOR.replace(original, replacement)
                        with self.assertRaises(parsers.ParseError):
                            self.scan(baseline, candidate, previous, placeholder(3227))
                        self.requested(*expected_requests)

    def test_visible_pages_keep_existing_checkpoint_and_request_budget(self):
        with patch.object(parsers, "fetch_html", side_effect=[FIRST, placeholder(3227)]):
            legacy = parsers.check_rentry_emergency(SITE, 3225, "Baseline")[0].checkpoint
        saved = json.loads(json.dumps(legacy))
        for baseline in BASELINES:
            with self.subTest(pending=baseline.pending_first):
                self.assertEqual(self.scan(baseline, FIRST, placeholder(3227))[0]["checkpoint"], saved)
                self.requested(3226, 3227)
                resumed = public_scan.Baseline(3226, "First", tuple(saved.items()), baseline.pending_first)
                result = self.scan(resumed, page(3227, "Later"), FIRST, placeholder(3228))
                self.requested(3227, 3226, 3228)
                rows = result["evidence"] if baseline.pending_first else result
                self.assertEqual([r["chapter"] for r in rows], [3227])
                self.assertEqual(rows[0]["checkpoint"]["anchor_chapter"], 3226)
                edited = FIRST.replace("fresh bread", "warm bread")
                result = self.scan(resumed, page(3227, "Later"), edited, placeholder(3228))
                self.requested(3227, 3226, 3228)
                rows = result["evidence"] if baseline.pending_first else result
                self.assertEqual(rows[0]["checkpoint"]["anchor_type"], "label")
                self.assertEqual(rows[0]["checkpoint"]["anchor_chapter"], 3226)
                with self.assertRaises(parsers.ParseError):
                    self.scan(resumed, page(3227, "Later"), edited.replace("<h2>", "<h2 inert>"))
                self.requested(3227, 3226)

    def test_legacy_target_and_emergency_checks_keep_their_existing_contract(self):
        html = FIRST.replace("<h2>", '<h2 style="opacity:0">')
        with patch.object(parsers, "fetch_html", side_effect=[html, html, placeholder(3227)]):
            target = parsers.check_public_site(SITE, 3226, "First")
            reports = parsers.check_rentry_emergency(SITE, 3225, "Baseline")
        self.assertEqual(target.chapter, 3226)
        self.assertEqual([r.chapter for r in reports], [3226])
