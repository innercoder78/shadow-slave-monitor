"""Offline regression coverage for the observed chapter list and synthetic mutations."""
from dataclasses import replace
import json
import os
from pathlib import Path
import unittest
from unittest.mock import call, patch

import requests
from bs4 import BeautifulSoup

from shadow_slave_monitor import diagnose_runner, monitor, notifications, parsers, state_manager
from shadow_slave_monitor import public_release_evidence as evidence
from shadow_slave_monitor.config import PUBLIC_SITES
from shadow_slave_monitor.diagnostics import HtmlDocument, ResponseMetadata
from shadow_slave_monitor.models import ReadingLink

SITE = next(site for site in PUBLIC_SITES if site.name == "Novel Buddy")
OBSERVED = (Path(__file__).parent / "fixtures/structured_releases.html").read_text(encoding="utf-8")
LATEST = SITE.url + "/chapter-3268-crossroads"


class ObservedListingTests(unittest.TestCase):
    def test_saved_rows_and_comment_sort(self):
        with patch.object(parsers, "fetch_html", return_value=OBSERVED) as fetch:
            report = parsers.check_public_site(SITE)
        fetch.assert_called_once_with(SITE)
        self.assertEqual((report.chapter, report.title, report.url), (3268, "Crossroads", LATEST))

    def test_saved_rows_diagnostic(self):
        result, detail = evidence.evaluate(BeautifulSoup(OBSERVED, "html.parser"), SITE, evidence.Context())
        self.assertIsNone(detail)
        self.assertEqual(result["validated_chapter"], 3268)
        self.assertEqual((result["valid_rows"], result["malformed_rows"]), (3, 1))

    def test_diagnostic_context_and_isolation(self):
        context = {"DIAGNOSTIC_HISTORICAL_CHAPTER": "3267", "DIAGNOSTIC_HISTORICAL_TITLE": "War Zealots",
                   "DIAGNOSTIC_TARGET_CHAPTER": "3268", "DIAGNOSTIC_TARGET_TITLE": "Crossroads"}
        for env, status in (({}, "not_supplied"), (context, "accepted")):
            document = HtmlDocument(OBSERVED, ResponseMetadata(200, SITE.allowed_hosts[0], 1))
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(diagnose_runner.http_client, "fetch_html", return_value=document) as fetch, \
                    patch.object(requests.Session, "request", side_effect=AssertionError), \
                    patch.object(state_manager, "load_state", side_effect=AssertionError), \
                    patch.object(state_manager, "save_state", side_effect=AssertionError), \
                    patch.object(notifications, "send_new_chapter", side_effect=AssertionError):
                result = diagnose_runner.diagnose_public_release()["sources"][0]
            self.assertEqual(fetch.call_args_list, [call(SITE)])
            self.assertEqual((result["context_free"], result["context_aware"], result["validated_chapter"]),
                             ("accepted", status, 3268))
            self.assertEqual((result["numbered_links"], result["visible_release_labels"],
                              result["agreeing_labels"], result["conflicting_labels"]), (4, 4, 3, 1))
            self.assertNotIn("Crossroads", json.dumps(result))
            self.assertNotIn(SITE.url, json.dumps(result))

    def test_latest_does_not_replace_first_new_reading_destination(self):
        with patch.object(parsers, "fetch_html", return_value=OBSERVED):
            report = parsers.check_public_site(SITE, 3268, "Crossroads", 3266, "Four Invasions")
        self.assertEqual(monitor.ordinary_reading_link({"latest_seen": 3266}, report, [report],
                                                       3268, "Crossroads"), (None, False))
        self.assertNotIn(LATEST, notifications.notification_body(3266, report))
        self.assertNotIn("first_chapter_link", notifications.pending_from_report(3266, report))
        first = ReadingLink("Rentry", 3267, "https://rentry.co/3267ss")
        aggregate = replace(report, source=SITE.name + ", Rentry", reading_link=first)
        self.assertIn(first.url, notifications.notification_body(3266, aggregate))
        self.assertNotIn(first.url, notifications.notification_body(3267, aggregate))


class SyntheticListingTests(unittest.TestCase):
    def check(self, html, expected=None, context=evidence.Context()):
        soup = BeautifulSoup(html, "html.parser")
        reports = parsers.parse_novel_buddy_candidates(soup, SITE.url, context.target, context.target_title,
                                                       context.historical, context.historical_title)
        self.assertEqual([r.chapter for r in reports], [expected] if expected else [])
        result, detail = evidence.evaluate(soup, SITE, context)
        self.assertIsNone(detail)
        self.assertEqual(result["validated_chapter"], expected)
        return result

    def test_conflicting_newest_or_target_claims(self):
        for original, replacement in (
            (">3258<", ">3268<"), ("Chapter 3358", "Chapter 3268"),
            ("chapter-3358-", "chapter-3268-"), ("council-of-spirits", "crossroads"),
            ("Council of Spirits", "Crossroads"), ("chapter-3358-", "chapter-3268-unsafe?"),
            ("3267", "3268"), ("War Zealots", "Crossroads"),
        ):
            with self.subTest(replacement=replacement):
                self.check(OBSERVED.replace(original, replacement))
        for number in (3258, 3358):
            self.check(OBSERVED, context=evidence.Context(number - 1, "Prior", number, "Council of Spirits"))
        for context in (evidence.Context(3267, "War Zealots", 3268, "Another Title"),
                        evidence.Context(3268, "Wrong"), evidence.Context(3266, "Four Invasions", 3267, "Wrong")):
            with self.subTest(context=context):
                result = self.check(OBSERVED, context=context)
                self.assertEqual((result["context_free"], result["context_aware"]), ("accepted", "rejected"))

    def test_late_conflict_without_a_name_attribute_still_blocks_selection(self):
        # Synthetic rows put a contradictory label past the legacy 12-link limit.
        rows = "".join(f'<li><a data-chapter-row="true" href="/shadow-slave/chapter-{n}-entry-{n}">'
                       f'<span>{n}</span><span data-chapter-name="true">Chapter {n} Entry {n}</span></a></li>'
                       for n in range(3257, 3241, -1))
        html = OBSERVED.replace("</ul>", rows + "</ul>")
        result = self.check(html, 3268)
        self.assertEqual((result["valid_rows"], result["malformed_rows"]), (19, 1))
        self.check(html.replace('data-chapter-name="true">Chapter 3242 Entry 3242',
                                '>Chapter 3268 Other'))

    def test_malformed_older_row_is_local_unless_it_claims_the_target(self):
        html = OBSERVED.replace("chapter-3267-", "chapter-3267-invalid-")
        self.assertEqual(self.check(html, 3268)["malformed_rows"], 2)
        self.check(html, context=evidence.Context(3266, "Four Invasions", 3267, "War Zealots"))
        html = OBSERVED.replace("1 day ago", "December 10, 2026").replace(">152<", ">9999<")
        self.check(html.replace('aria-label="Save chapter">', '>Chapter 9999'), 3268)

    def test_malformed_first_never_promotes_second_or_uses_global_link(self):
        fallback = '<a href="/shadow-slave/chapter-3300-unsafe">Chapter 3300 Unsafe</a>'
        for original, replacement in (
            ('data-chapter-row="true"', ''), ('data-chapter-row="true"', 'data-chapter-row="false"'),
            ('data-chapter-name="true"', ''), ('data-chapter-name="true"', 'data-chapter-name="1"'),
            ('href=', 'data-other='), ('<span>3268</span>', ''), ('>3268<', '>3267<'),
            ('>3268<', '>03268<'), ('Chapter 3268', 'Chapter 3267'), ('Chapter 3268', 'Ch. 3268'),
            ('Chapter 3268 Crossroads', 'Crossroads'), ('Chapter 3268 Crossroads', 'Chapter 3268'),
            ('Chapter 3268 Crossroads', '<span data-chapter-name="true">Chapter 3268 Crossroads</span>'),
            ('crossroads', 'not-crossroads'), ('3268', '10001'),
        ):
            with self.subTest(original=original, replacement=replacement):
                self.check(OBSERVED.replace(original, replacement, 1) + fallback)

    def test_scope_and_active_order(self):
        for original, replacement in (
            ('aria-pressed="true">Newest', 'aria-pressed="false">Newest'),
            ('aria-pressed="false">Oldest', 'aria-pressed="true">Oldest'),
            ('aria-pressed="true"', 'aria-pressed="false"'), ('aria-pressed="true">Newest', '>Newest'),
            ('role="group"', 'role="tablist"'), ('aria-label="Sort order"', ''),
            ('<span>Chapters</span>', '<span>Comments</span>'), ('<h1>Shadow Slave</h1>', ''),
            ('Shadow Slave', 'Other Book'), ('3266', '3269'), ('3266', '3267'),
        ):
            with self.subTest(original=original, replacement=replacement):
                self.check(OBSERVED.replace(original, replacement))
        oldest = OBSERVED.replace('true">Newest', 'false">Newest').replace('false">Oldest', 'true">Oldest')
        self.check(oldest)
        self.check(OBSERVED.replace('aria-pressed="false"', 'aria-pressed="true"', 1))
        self.check(OBSERVED.replace('<li>', '<div>', 1).replace('</li>', '</div>', 1))
        section = OBSERVED[OBSERVED.index("<section>"):OBSERVED.index("</section>") + 10]
        self.check(OBSERVED + section)
        self.check(OBSERVED + '<div hidden>' + section + '</div>', 3268)
        ul = OBSERVED[OBSERVED.index("<ul>"):OBSERVED.index("</ul>") + 5]
        self.check(OBSERVED.replace(ul, ul + ul))
        self.check(OBSERVED + '<aside><a href="/shadow-slave/chapter-9999-extra">Chapter 9999 Extra</a></aside>', 3268)

    def test_hidden_rows_and_fields(self):
        for attr in ('hidden', 'aria-hidden=" TRUE "', 'style="display:none!important"',
                     'style="opacity:0"', 'style="visibility:collapse"'):
            with self.subTest(attr=attr):
                for tag in ('<h1>', '<section>', '<span>3268', '<span data-chapter-name', '<button'):
                    hidden = tag.replace(">", f" {attr}>", 1) if ">" in tag else f"{tag} {attr}"
                    self.check(OBSERVED.replace(tag, hidden, 1))
                self.check(OBSERVED.replace("Crossroads", f"<span {attr}>Crossroads</span>"))
                html = OBSERVED.replace("3267", "9999").replace(
                    'href="/shadow-slave/chapter-9999', f'{attr} href="/shadow-slave/chapter-9999')
                self.assertEqual(self.check(html, 3268)["valid_rows"], 2)

    def test_only_listing_declarations_allow_observed_tracking(self):
        tracking = "?utm_source=chatgpt.com"
        for declaration in ('<link rel="canonical" href="{}">', '<meta property="og:url" content="{}">'):
            self.check(declaration.format(SITE.url + tracking) + OBSERVED, 3268)
            for url in (SITE.url + "?other=1", SITE.url + tracking + "&next=1", SITE.url + "#a",
                        "https://evil.example/shadow-slave", "/other"):
                self.check(declaration.format(url) + OBSERVED)
        self.check('<base href="/other">' + OBSERVED)
        report = parsers.ChapterReport(SITE.name, 3268, "Crossroads", SITE.url + "/chapter-crossroads")
        detail = f'<link rel="canonical" href="{report.url}{tracking}"><h1>Shadow Slave - Chapter Crossroads</h1>'
        self.assertFalse(evidence.confirm_detail(detail, SITE, report))
        path = "/shadow-slave/chapter-3268-crossroads"
        for unsafe in (path + tracking, path + "?", path + "#", path + "/", path.replace("3268", "03268"),
                       path.replace("shadow-slave", "other"), "/other/.." + path, "//evil.example" + path,
                       "https://evil.example" + path, "https://user@novelbuddy.me" + path,
                       "http://novelbuddy.me" + path, path.replace("-", "%2D")):
            with self.subTest(unsafe=unsafe):
                self.check(OBSERVED.replace(path, unsafe))
