"""Publication disputes from parser input through isolated workers and retries."""
import copy
import json
import unittest
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from shadow_slave_monitor import monitor, notifications, parsers, public_scan
from shadow_slave_monitor.models import ChapterReport, Health, RunResult
from shadow_slave_monitor.public_evidence import SITES
from shadow_slave_monitor.state_manager import validate_state
from disabled_source_support import enable_retained_sources
from test_emergency_fallback import START, initialized, message
from test_public_monitoring import BASE, listing
from test_public_revision import anchor
from test_state_writer import state_writer
from test_structured_releases import OBSERVED
from test_targeted_public_source import page, placeholder


def fixture_check(html, site, baseline):
    # The child gets the actual parser, with only the HTTP transport replaced.
    with patch.object(parsers, "fetch_html", return_value=html):
        return public_scan.check_source(site, baseline)


def collect_fixture(source, html, baseline=BASE):
    return public_scan.collect([SITES[source]], baseline, check=partial(fixture_check, html))


def conflicting_posts(chapter=3226):
    first = message(chapter, "Lantern")
    second = message(chapter, "Other").replace(f"fastes/{chapter}", "fastes/98765")
    return first + second


def structured(*claims):
    rows = "".join(
        f'<li><a data-chapter-row="true" href="/shadow-slave/chapter-{n}-{title.lower()}">'
        f'<span>{n}</span><span data-chapter-name="true">Chapter {n} {title}</span></a></li>'
        for n, title in claims
    )
    return OBSERVED.partition("<ul>")[0] + "<ul>" + rows + "</ul></div></section>"


class DisputeTests(unittest.TestCase):
    def setUp(self):
        enable_retained_sources(self)
        self.state = initialized()
        self.state["latest_webnovel"] = 3226
        self.state["pending_notification"] = notifications.pending_from_report(
            3225, ChapterReport("NovelFull", 3226, "Lantern", SITES["NovelFull"].url))
        self.send = self.enterContext(patch.object(monitor, "send_new_chapter"))
        self.enterContext(patch.object(monitor, "pending_due", return_value=True))

    def tick(self, minute, results=None):
        outcome = RunResult()
        with patch.object(monitor, "utc_now", return_value=START + timedelta(minutes=minute)), \
                patch.object(public_scan, "collect", return_value=results) as collect:
            monitor.run_public_cycle(self.state, outcome)
        if results is None:
            collect.assert_not_called()
        self.state = validate_state(json.loads(json.dumps(self.state)))
        return outcome.status

    def test_conflicting_posts_hold_pending_across_retries_until_compatible_scan(self):
        before = copy.deepcopy(self.state)
        results = collect_fixture("Telegram", conflicting_posts(), public_scan.Baseline.from_state(self.state))
        self.assertEqual(self.tick(0, results), Health.FAILED)
        self.send.assert_not_called()
        pending = self.state["pending_notification"]
        self.assertEqual(pending, dict(before["pending_notification"], conflicted_chapters=[3226]))
        self.assertTrue(state_writer.preserves_pending_history(before, self.state))
        held = copy.deepcopy(self.state)
        self.tick(5)
        self.tick(20, {})
        self.tick(25)
        self.send.assert_not_called()
        self.assertEqual(self.state["pending_notification"], pending)
        rows = fixture_check(message(3226, "Lantern"), SITES["Telegram"], public_scan.Baseline.from_state(self.state))
        self.tick(40, {"Telegram": rows})
        self.send.assert_called_once()
        self.assertTrue(state_writer.preserves_pending_history(held, self.state))
        self.assertEqual(self.state["latest_seen"], 3226)
        self.assertIsNone(self.state["pending_notification"])

    def test_structured_dispute_survives_worker_and_matching_peer(self):
        html = structured((3226, "Lantern"), (3226, "Other"), (3225, "Baseline"))
        results = collect_fixture("Novel Buddy", html, public_scan.Baseline.from_state(self.state))
        results["FreeWebNovel"] = [listing(name="FreeWebNovel")]
        self.tick(0, results)
        self.send.assert_not_called()
        self.assertEqual(self.state["pending_notification"]["conflicted_chapters"], [3226])

    def test_disputed_higher_cannot_win_via_peer_or_erase_lower(self):
        for name, html in (
            ("Telegram", conflicting_posts(3227) + message(3226, "Lantern")),
            ("Novel Buddy", structured((3227, "Lantern"), (3227, "Other"), (3226, "Lower"))),
            ("FreeWebNovel.net",
             '<a href="/shadow-slave/chapter-3227-lantern.html">Chapter 3227 Lantern</a>'
             '<a href="/shadow-slave/chapter-3227-other.html">Chapter 3227 Other</a>'
             '<a href="/shadow-slave/chapter-3226-lower.html">Chapter 3226 Lower</a>'),
        ):
            with self.subTest(source=name):
                results = collect_fixture(name, html)
                results["FreeWebNovel"] = [listing(3227, "Other", "FreeWebNovel")]
                outcome = RunResult()
                rows = public_scan.select([SITES[name], SITES["FreeWebNovel"]], BASE, results, outcome)
                self.assertEqual([(r["source"], r["chapter"]) for r in rows], [(name, 3226)])
                self.assertEqual(outcome.status, Health.DEGRADED)

    def test_explicit_verified_predecessor_can_dispute_pending_but_cannot_advance_chain(self):
        def scan(title):
            with patch.object(parsers, "fetch_html", side_effect=[
                page(3227, "Later"), page(3226, title, "Shadow Slave"), placeholder(3228),
            ]):
                return public_scan.check_source(SITES["Rentry"], public_scan.Baseline.from_state(self.state))

        self.tick(0, {"Rentry": scan("Different")})
        self.send.assert_not_called()
        self.assertEqual(self.state["pending_notification"]["conflicted_chapters"], [3226])
        self.assertIsNone(self.state["public_checkpoint"])
        self.tick(20, {"Rentry": scan("Lantern")})
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertEqual([r["chapter"] for r in self.state["public_provenance"]["evidence"]], [3227])

    def test_malformed_or_unanchored_predecessor_does_not_create_dispute(self):
        for previous in (page(3226, "Other"), page(3226, "Other", "Shadow Slave", body=False),
                         page(3226, "Other", "Shadow Slave").replace("<h2>", "<h2 hidden>")):
            with self.subTest(previous=previous[:50]), patch.object(
                    parsers, "fetch_html", side_effect=[page(3227, "Later"), previous]):
                with self.assertRaises(parsers.ParseError):
                    public_scan.check_source(SITES["Rentry"], public_scan.Baseline.from_state(self.state))

    def test_dispute_only_worker_cannot_authorize_or_count_as_unchanged(self):
        html = ('<a href="/shadow-slave/chapter-3226-other.html">Chapter 3226 Other</a>'
                '<a href="/shadow-slave/chapter-3226-lantern.html">Chapter 3226 Lantern</a>')
        results = collect_fixture("FreeWebNovel.net", html)
        self.assertEqual(results["FreeWebNovel.net"]["evidence"], [])
        self.assertEqual(len(results["FreeWebNovel.net"]["disputes"]), 1)
        outcome = RunResult()
        self.assertEqual(public_scan.select([SITES["FreeWebNovel.net"]], BASE, results, outcome), [])
        self.assertEqual(outcome.status, Health.FAILED)

    def test_invalid_dispute_pairs_cannot_veto_or_hold(self):
        first = listing(name="Telegram")
        other = listing(3226, "Other", "Telegram")
        pairs = [
            [first], [first, None], [first, listing(3227, "Other", "Telegram")],
            [first, listing(3226, "Other", "FreeWebNovel")], [first, dict(other, url="https://evil.invalid")],
            [first, dict(other, title="LANTERN!")], [first, dict(other, chapter=True)],
            [first, dict(other, title=None)], [first, dict(other, url=other["url"] + "#")],
        ]
        results = {"Telegram": {"evidence": [], "disputes": pairs}, "FreeWebNovel": [listing(name="FreeWebNovel")]}
        rows = public_scan.select([SITES["Telegram"], SITES["FreeWebNovel"]], BASE, results, RunResult())
        self.assertEqual(rows, [listing(name="FreeWebNovel")])
        self.tick(0, results)
        self.send.assert_called_once()

    def test_unsafe_hidden_unrelated_and_malformed_claims_are_not_disputes(self):
        good = message(3226, "Lantern")
        other = message(3226, "Other", link=False)
        for bad in (other.replace("https://t.me/", "https://evil.invalid/"),
                    other.replace("fastes/3226", "fastes/3226?other"),
                    other.replace("data-post=", "hidden data-post="),
                    other.replace("data-post=", 'style="display:none" data-post='),
                    other.replace("data-post=", 'role="navigation" data-post='),
                    other.replace('data-post="shadow_slave_fastes', 'data-post="other_channel'),
                    other.replace("3226 Other.docx", '<span hidden>3226 Other.docx</span>'),
                    other.replace("3226 Other.docx", "3226 Other.docx.exe")):
            with self.subTest(bad=bad):
                rows = fixture_check(good + bad, SITES["Telegram"], public_scan.Baseline.from_state(self.state))
                self.assertIsInstance(rows, list)
                self.assertEqual([row["title"] for row in rows], ["Lantern"])
        self.tick(0, {"Telegram": rows})
        self.send.assert_called_once()

    def test_structural_and_visibility_failures_never_manufacture_disputes(self):
        html = structured((3226, "Lantern"), (3226, "Other"), (3225, "Baseline"))
        for invalid in (html.replace("Shadow Slave", "Other Book"),
                        html.replace('true">Newest', 'false">Newest'),
                        html.replace("3226-other", "3226-other?unsafe"),
                        html.replace("3226-other", "3226-wrong"),
                        html.replace('href="/shadow-slave/chapter-3226-other', 'role="button" href="/shadow-slave/chapter-3226-other'),
                        html.replace('>Chapter 3226 Other', ' hidden>Chapter 3226 Other'),
                        html.replace('>Chapter 3226 Other', '>Chapter 3227 Other')):
            with self.subTest(invalid=invalid[-180:]):
                try:
                    rows = fixture_check(invalid, SITES["Novel Buddy"], public_scan.Baseline.from_state(self.state))
                except parsers.ParseError:
                    continue
                self.assertIsInstance(rows, list)
                self.assertNotIn("Other", [r["title"] for r in rows])

    def test_network_failure_is_not_a_dispute(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "result"
            with patch.object(parsers, "fetch_html", side_effect=TimeoutError):
                public_scan._worker(public_scan.check_source, SITES["Telegram"],
                                    public_scan.Baseline.from_state(self.state), path)
            self.assertFalse(path.exists())
        self.tick(0, {})
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_seen"], 3226)

    def test_legacy_emergency_and_authoritative_parsers_remain_strict(self):
        with patch.object(parsers, "fetch_html", return_value=conflicting_posts()):
            with self.assertRaisesRegex(parsers.ParseError, "chapter_candidates_ambiguous"):
                parsers.check_telegram_emergency_reports(SITES["Telegram"], BASE.chapter)
        html = structured((3227, "Lantern"), (3227, "Other"), (3226, "Lower"))
        with patch.object(parsers, "fetch_html", return_value=html), self.assertRaises(parsers.ParseError):
            parsers.check_public_site(SITES["Novel Buddy"], 3227, "Lantern")

    def test_earlier_dispute_survives_extension_and_invalid_recovery_claim(self):
        baseline = public_scan.Baseline.from_state(self.state)
        html = conflicting_posts() + message(3227, "Later")
        result = fixture_check(html, SITES["Telegram"], baseline)
        self.assertEqual([r["chapter"] for r in result["evidence"]], [3227])
        self.tick(0, {"Telegram": result})
        self.send.assert_not_called()
        held = copy.deepcopy(self.state)
        pending = held["pending_notification"]
        self.assertEqual(pending["conflicted_chapters"], [3226])
        self.assertEqual(pending["latest_pending_chapter"], 3227)
        self.assertEqual([r["chapter"] for r in pending["public_provenance"]["evidence"]], [3227])
        invalid = copy.deepcopy(held)
        invalid["pending_notification"].pop("conflicted_chapters")
        self.assertFalse(state_writer.preserves_pending_history(held, invalid))
        self.assertFalse(state_writer.monitor_artifact_superseded(held, invalid))
        self.tick(5)
        malformed = {"evidence": [], "disputes": [[listing(name="Telegram"), None]]}
        self.tick(20, {"Telegram": malformed, "FreeWebNovel": [listing(3227, "Later", "FreeWebNovel")]})
        self.send.assert_not_called()
        self.tick(40, {"FreeWebNovel": [listing(3226, "LANTERN!", "FreeWebNovel")]})
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_seen"], 3227)
        body = notifications.notification_body(*self.send.call_args.args[1:])
        self.assertIn("NovelFull (3226)", body)
        self.assertIn("Telegram (3227)", body)
        self.assertNotIn("Other", body)

    def test_nonadjacent_structured_conflict_and_unrelated_rows(self):
        html = structured((3228, "Last"), (3227, "Later"), (3226, "Lower"), (3227, "Other"), (3227, "Later"))
        source = SITES["Novel Buddy"]
        result = fixture_check(html, source, BASE)
        self.assertEqual([r["chapter"] for r in result["evidence"]], [3228, 3226])
        self.assertEqual([r["chapter"] for r in result["disputes"][0]], [3227, 3227])
        self.assertFalse(any(r["chapter"] == 3227 for r in public_scan.select(
            [source], BASE, {source.name: result}, RunResult())))

    def test_harmless_title_formatting_in_independent_posts(self):
        html = message(3226, "Lantern", link=False) + message(3226, "LANTERN!", link=False)
        rows = fixture_check(html, SITES["Telegram"], public_scan.Baseline.from_state(self.state))
        self.assertEqual(len(rows), 1)
        self.tick(0, {"Telegram": rows})
        self.send.assert_called_once()
