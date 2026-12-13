"""Offline two-source integration using published-page shapes with invented prose."""
import copy
import json
import unittest
from unittest.mock import call, patch

import requests

from shadow_slave_monitor import monitor, parsers
from shadow_slave_monitor.config import MAX_CHAPTER, WEBNOVEL_SOURCE
from shadow_slave_monitor.diagnostics import HtmlDocument, ResponseMetadata
from shadow_slave_monitor.models import ChapterReport, Health, RunResult
from shadow_slave_monitor.notifications import NotificationDeliveryError, notification_body, pending_from_report
from shadow_slave_monitor.state_manager import StateError, validate_state
from test_emergency_fallback import SOURCE, active, message
from test_state_writer import state_writer
from test_targeted_public_source import CONFIG, page, placeholder, response


class BoundedDiscoveryTests(unittest.TestCase):
    def scan(self, pages, title="Baseline", baseline=3225):
        with patch.object(parsers, "fetch_html", side_effect=pages) as self.fetch:
            return parsers.check_rentry_emergency(CONFIG, baseline, title)

    def requested(self, *numbers):
        self.assertEqual(self.fetch.call_args_list, [
            call(CONFIG, parsers.rentry_chapter_url(n), allow_redirects=False) for n in numbers
        ])

    def test_four_new_candidates_one_independent_predecessor(self):
        pages = [page(3226, "First"), page(3225, "Baseline"), page(3227, None),
                 page(3228, "Third"), page(3229, "Fourth")]
        reports = self.scan(pages)
        self.assertEqual([r.chapter for r in reports], [3226, 3227, 3228, 3229])
        self.assertIsNone(reports[1].title)
        self.requested(3226, 3225, 3227, 3228, 3229)

    def test_labelled_page_or_predecessor_requires_no_stored_title(self):
        explicit = page(3226, None, "Shadow Slave")
        self.assertEqual(self.scan([explicit, placeholder(3227)], None)[0].chapter, 3226)
        self.requested(3226, 3227)
        reports = self.scan([page(3226, "First"), page(3225, None, "Shadow Slave"), placeholder(3227)], None)
        self.assertEqual(reports[0].chapter, 3226)
        self.requested(3226, 3225, 3227)

    def test_first_gap_or_failure_stops_at_verified_prefix(self):
        for stop in (placeholder(3227), "<html></html>", requests.Timeout(), page(3228),
                     page(3227, "Wrong Series", "Another Novel")):
            with self.subTest(stop=type(stop)):
                reports = self.scan([page(3226, "First", "Shadow Slave"), stop])
                self.assertEqual([r.chapter for r in reports], [3226])
                self.requested(3226, 3227)

    def test_independent_identity_and_reciprocal_links_required(self):
        candidate = page(3226, "Candidate")
        cases = [
            (candidate, page(3225, "Candidate"), None),
            (candidate, page(3225, None), "Baseline"),
            (candidate, page(3225, "Wrong"), "Baseline"),
            (candidate, page(3225, "Baseline", "Other Novel"), "Baseline"),
            (candidate, page(3225, "Baseline").replace('href="https://rentry.co/3226ss"', 'href="https://rentry.co/3224ss"'), "Baseline"),
            (candidate, placeholder(3225), "Baseline"),
            (candidate, response(404, url="https://rentry.co/3225ss").raise_for_status.side_effect, "Baseline"),
        ]
        for current, previous, title in cases:
            with self.subTest(title=title), self.assertRaises((parsers.ParseError, requests.HTTPError)):
                self.scan([current, previous], title)
            self.requested(3226, 3225)
        for bad in (candidate.replace("3225ss", "3227ss"), candidate.replace("3225ss", "evil?private"),
                    candidate.replace(">Previous chapter<", ">9999ss<"),
                    candidate.replace(">Previous chapter<", ">Next chapter<"),
                    candidate.replace("<title>3226", "<title>3227"),
                    candidate.replace("</head>", '<meta property="og:title" content="Other"></head>'),
                    candidate.replace("</head>", '<meta property="og:url" content="https://evil.example/"></head>'),
                    page(3227), page(3226, "Candidate", "Other"),
                    candidate.replace("<article>", "<article><input type=password>"),
                    '<title>Just a moment...</title><form id="challenge-form"></form>' + candidate):
            with self.assertRaises(parsers.ParseError):
                self.scan([bad])
            self.requested(3226)

    def test_http_boundary_and_clean_unavailability(self):
        url = parsers.rentry_chapter_url(3226)
        for status, location, clean in ((404, url, True), (404, url + "/", False),
                                       (403, url, False), (429, url, False), (503, url, False),
                                       (302, url, False)):
            with self.subTest(status=status, location=location), patch("time.sleep"), patch(
                "requests.Session.get", return_value=response(status, url=location),
            ) as get:
                if clean:
                    self.assertEqual(parsers.check_rentry_emergency(CONFIG, 3225, "Baseline"), [])
                else:
                    with self.assertRaises((requests.HTTPError, parsers.HttpFetchError)):
                        parsers.check_rentry_emergency(CONFIG, 3225, "Baseline")
                self.assertTrue(all(c.args == (url,) and not c.kwargs["allow_redirects"] for c in get.call_args_list))
        self.assertEqual(self.scan([placeholder(3226)]), [])
        self.requested(3226)
        for value in (0, True, "3225", MAX_CHAPTER, MAX_CHAPTER + 1):
            with self.assertRaises(parsers.ParseError):
                self.scan([], baseline=value)
            self.requested()
        self.assertEqual(self.scan([page(MAX_CHAPTER, "Last", "Shadow Slave")], baseline=MAX_CHAPTER - 1)[0].chapter,
                         MAX_CHAPTER)
        self.requested(MAX_CHAPTER)


class TwoSourceDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.state = active()
        self.send = self.enterContext(patch.object(monitor, "send_new_chapter"))
        self.telegram = message(3225, "Baseline")
        self.pages = {}
        def fetch(site, url=None, **kwargs):
            if site == SOURCE:
                return self.telegram
            self.assertEqual(site, CONFIG)
            number = int(url.removeprefix(CONFIG.url).removesuffix("ss"))
            return self.pages.get(number, placeholder(number))
        self.enterContext(patch.object(parsers, "fetch_html", side_effect=fetch))

    def cycle(self):
        result = RunResult()
        monitor.run_emergency_checks(self.state, result)
        self.assertEqual(self.state, validate_state(json.loads(json.dumps(self.state))))
        return result.status

    def test_titleless_tie_resumes_after_reload(self):
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
        self.telegram = message(3226, "First")
        self.cycle()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.state["latest_url"], SOURCE.url)
        self.state = validate_state(json.loads(json.dumps(self.state)))
        evidence = copy.deepcopy(self.state["emergency_provenance"])
        self.pages[3227] = page(3227, None)
        self.cycle()
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertEqual(evidence["source"], "Telegram")
        self.assertEqual(evidence["checkpoint"]["chapter"], 3226)
        self.assertEqual(self.send.call_count, 2)

    def test_pending_tie_keeps_checkpoint_through_retry_or_advancement(self):
        for retry_first in (True, False):
            with self.subTest(retry_first=retry_first):
                self.state = active()
                self.send.reset_mock()
                self.send.side_effect = NotificationDeliveryError("http_error", 503)
                self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
                self.telegram = message(3226, "First")
                self.cycle()
                self.assertEqual(self.state["latest_seen"], 3225)
                self.assertIsNone(self.state["emergency_provenance"])
                self.state = validate_state(json.loads(json.dumps(self.state)))
                first = copy.deepcopy(self.state["pending_notification"])
                evidence = first["emergency_provenance"]
                self.assertEqual(evidence["source"], "Telegram")
                self.assertEqual(evidence["checkpoint"]["chapter"], 3226)
                self.send.side_effect = None
                if retry_first:
                    with patch.object(monitor, "pending_due", return_value=True):
                        monitor.try_deliver_pending(self.state, RunResult())
                    self.assertEqual(self.state["emergency_provenance"], evidence)
                    self.state = validate_state(json.loads(json.dumps(self.state)))
                self.pages[3227] = page(3227, None)
                self.cycle()
                if not retry_first:
                    pending = self.state["pending_notification"]
                    for key in ("first_pending_chapter", "next_retry_at", "attempt_count", "first_failure_at"):
                        self.assertEqual(pending[key], first[key])
                    self.assertEqual(pending["emergency_provenance"]["checkpoint"]["chapter"], 3227)
                    self.assertEqual(self.send.call_count, 1)
                    with patch.object(monitor, "pending_due", return_value=True):
                        monitor.try_deliver_pending(self.state, RunResult())
                self.assertEqual(self.state["latest_seen"], 3227)
                self.assertEqual(self.state["latest_webnovel"], 3225)

    def test_current_channel_baseline_conflict_blocks_chain(self):
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, "First")}
        self.cycle()
        delivered = copy.deepcopy(self.state["emergency_provenance"])
        self.telegram = message(3226, "Contradiction")
        self.pages[3227] = page(3227, None)
        self.cycle()
        self.assertEqual(self.state["latest_seen"], 3226)
        self.assertEqual(self.state["emergency_provenance"], delivered)
        self.assertEqual(self.send.call_count, 1)
        self.telegram += message(3227, "Second")
        self.cycle()
        self.assertEqual(self.state["emergency_provenance"]["source"], "Telegram")
        self.assertNotIn("checkpoint", self.state["emergency_provenance"])

    def test_channel_tie_checkpoint_validation_and_stale_artifacts(self):
        for pending in (False, True):
            self.state = active()
            self.send.side_effect = NotificationDeliveryError("http_error", 503) if pending else None
            self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
            self.telegram = message(3226, "First")
            self.cycle()
            for key, value in (("chapter", 3227), ("url", SOURCE.url), ("version", 2)):
                bad = copy.deepcopy(self.state)
                (bad["pending_notification"] or bad)["emergency_provenance"]["checkpoint"][key] = value
                with self.assertRaises(StateError):
                    validate_state(bad)
            stale = copy.deepcopy(self.state)
            del (stale["pending_notification"] or stale)["emergency_provenance"]["checkpoint"]
            self.assertEqual(validate_state(validate_state(stale)), stale)
            self.assertFalse(state_writer.monitor_artifact_superseded(self.state, stale))

    def test_overtaking_cannot_move_tied_checkpoint_across_gap(self):
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
        self.telegram = message(3226, "First")
        self.cycle()
        self.telegram = message(3228, "Third")
        self.pages[3227] = page(3227, None)
        self.cycle()
        self.assertEqual(self.state["latest_seen"], 3228)
        self.assertNotIn("checkpoint", self.state["emergency_provenance"])
        self.pages.update({3228: page(3228, None), 3229: page(3229, None)})
        self.state = validate_state(json.loads(json.dumps(self.state)))
        self.cycle()
        self.assertEqual(self.state["latest_seen"], 3228)

    def test_consecutive_titleless_deliveries_across_restarts(self):
        self.pages = {3225: page(3225, "Baseline")}
        for number in range(3226, 3233):
            self.pages[number] = page(number, None)
            self.cycle()
            self.assertEqual(self.state["latest_seen"], number)
            self.assertIsNone(self.state["latest_title"])
            self.state = validate_state(json.loads(json.dumps(self.state)))
        self.assertEqual(self.send.call_count, 7)
        self.assertEqual(self.state["latest_webnovel"], 3225)

    def test_changed_predecessor_or_checkpoint_cannot_extend_chain(self):
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
        self.cycle()
        saved = copy.deepcopy(self.state)
        self.pages[3227] = page(3227, None)
        for change in ("content", "title", "label", "digest", "anchor_value", "missing"):
            with self.subTest(change=change):
                self.state = validate_state(json.loads(json.dumps(saved)))
                self.pages[3226] = page(3226, None)
                evidence = self.state["emergency_provenance"]
                if change == "content":
                    self.pages[3226] = self.pages[3226].replace("fresh bread", "warm bread")
                elif change == "title":
                    self.pages[3226] = page(3226, "Replacement")
                elif change == "label":
                    self.pages[3226] = page(3226, None, "Other")
                elif change == "missing":
                    del evidence["checkpoint"]
                else:
                    evidence["checkpoint"][change] = "0" * 64
                before = copy.deepcopy(evidence)
                self.cycle()
                self.assertEqual(self.state["emergency_provenance"], before)
                self.assertEqual(self.state["latest_seen"], 3226)
        self.assertEqual(self.send.call_count, 1)

    def test_checkpoint_schema_and_stale_artifacts(self):
        for pending in (False, True):
            self.state = active()
            self.send.side_effect = NotificationDeliveryError("http_error", 503) if pending else None
            self.pages = {3226: page(3226, None, "Shadow Slave")}
            self.cycle()
            def record(state):
                return (state["pending_notification"] or state)["emergency_provenance"]
            for key, value in (("version", True), ("chapter", 3227), ("anchor_chapter", 3227),
                               ("anchor_type", "unknown"), ("anchor_value", ""), ("url", CONFIG.url),
                               ("digest", "bad")):
                bad = copy.deepcopy(self.state)
                record(bad)["checkpoint"][key] = value
                with self.assertRaises(StateError):
                    validate_state(bad)
            stale = copy.deepcopy(self.state)
            record(stale)["checkpoint"]["digest"] = "0" * 64
            self.assertFalse(state_writer.monitor_artifact_superseded(self.state, stale))
            old = copy.deepcopy(self.state)
            del record(old)["checkpoint"]
            self.assertEqual(validate_state(validate_state(old)), old)

    def test_checkpoint_pending_advancement_then_retry(self):
        self.send.side_effect = NotificationDeliveryError("http_error", 503)
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
        self.cycle()
        first = copy.deepcopy(self.state["pending_notification"])
        self.state = validate_state(json.loads(json.dumps(self.state)))
        self.pages[3227] = page(3227, None)
        self.cycle()
        pending = self.state["pending_notification"]
        for key in ("first_pending_chapter", "first_failure_at", "next_retry_at", "attempt_count"):
            self.assertEqual(pending[key], first[key])
        self.assertEqual(self.state["latest_seen"], 3225)
        self.assertIsNone(self.state["emergency_provenance"])
        evidence = pending["emergency_provenance"]
        self.assertEqual(evidence["checkpoint"]["chapter"], 3227)
        self.assertEqual(pending["first_chapter_link"], first["first_chapter_link"])
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            monitor.try_deliver_pending(self.state, RunResult())
        self.assertEqual(self.state["emergency_provenance"], evidence)
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertTrue(notification_body(*self.send.call_args.args[1:]).endswith("Rentry [https://rentry.co/3226ss]"))

    def test_resumed_scan_bound_and_telegram_conflict(self):
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None)}
        self.cycle()
        self.pages.update({n: page(n, "Candidate") for n in range(3227, 3232)})
        with patch.object(parsers, "fetch_html", wraps=parsers.fetch_html) as fetch:
            self.telegram = message(3228, "Conflicting")
            self.cycle()
        self.assertEqual([c.args[1] for c in fetch.call_args_list if c.args[0] == CONFIG],
                         [parsers.rentry_chapter_url(n) for n in (3227, 3226, 3228, 3229, 3230)])
        evidence = self.state["emergency_provenance"]
        self.assertEqual(evidence["source"], "Telegram")
        self.assertNotIn("checkpoint", evidence)
        self.cycle()
        self.assertEqual(self.state["latest_seen"], 3228)

    def test_no_advance_and_independent_selection(self):
        self.assertEqual(self.cycle(), Health.DEGRADED)
        self.send.assert_not_called()
        self.telegram = "<html></html>"
        self.assertEqual(self.cycle(), Health.DEGRADED)
        self.pages = {3226: page(3226, "First"), 3225: page(3225, "Baseline")}
        self.assertEqual(self.cycle(), Health.DEGRADED)
        self.assertEqual(self.state["latest_seen"], 3226)
        report = self.send.call_args.args[-1]
        self.assertIn("Rentry [https://rentry.co/3226ss]", notification_body(3225, report))
        self.assertEqual(self.state["emergency_provenance"]["evidence_url"], "https://rentry.co/3226ss")
        self.pages[3227] = page(3227, "Second")
        self.assertEqual(self.cycle(), Health.DEGRADED)
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertEqual(self.state["latest_webnovel"], 3225)
        self.telegram = message(3227, "Second")
        self.cycle()
        self.assertEqual(self.send.call_count, 2)

    def test_multi_chapter_titleless_chain_and_tie_use_winners_first_page(self):
        self.pages = {3225: page(3225, "Baseline"), 3226: page(3226, None), 3227: page(3227, None)}
        for channel, expected in [
            (message(3225, "Baseline"), "Rentry [https://rentry.co/3226ss]"),
            (message(3226, "First") + message(3227, "Second"), "Telegram [https://telegra.ph/3226-First-10-25]"),
            (message(3227, "Second"), f"Telegram [{SOURCE.url}]"),
        ]:
            with self.subTest(expected=expected):
                self.state = active()
                self.telegram = channel
                with patch.object(parsers, "fetch_html", wraps=parsers.fetch_html) as fetch:
                    self.cycle()
                self.assertEqual([c.args[1] for c in fetch.call_args_list if c.args[0] == CONFIG],
                                 [parsers.rentry_chapter_url(n) for n in (3226, 3225, 3227, 3228)])
                body = notification_body(*self.send.call_args.args[1:])
                self.assertTrue(body.endswith(expected), body)
                self.assertIn("2 new chapters", body)
                self.assertEqual(self.state["emergency_provenance"]["checkpoint"]["chapter"], 3227)

    def test_stale_pending_artifact_conflicts_on_reading_evidence_alone(self):
        self.pages = {3226: page(3226, "First", "Shadow Slave"), 3227: page(3227, None)}
        self.send.side_effect = NotificationDeliveryError("http_error", 503)
        self.cycle()
        stale = copy.deepcopy(self.state)
        del stale["pending_notification"]["first_chapter_link"]
        self.assertEqual(validate_state(stale), stale)
        self.assertFalse(state_writer.monitor_artifact_superseded(self.state, stale))
        self.assertFalse(state_writer.monitor_artifact_superseded(stale, self.state))
        for state in (self.state, stale):
            state["pending_notification"].pop("emergency_provenance")
            state["latest_webnovel"] = 3228
        self.state["pending_notification"]["latest_pending_chapter"] = 3228
        self.assertFalse(state_writer.monitor_artifact_superseded(validate_state(self.state), validate_state(stale)))

    def test_shared_channel_post_loses_direct_link_on_pending_advance(self):
        self.telegram = message(3226, "First", link=False)
        self.send.side_effect = NotificationDeliveryError("http_error", 503)
        self.cycle()
        pending = self.state["pending_notification"]
        self.assertNotIn("first_chapter_link", pending)
        first = {"source": "Telegram", "chapter": 3226, "url": "https://t.me/shadow_slave_fastes/3226"}
        self.assertEqual(pending["emergency_provenance"]["evidence_url"], first["url"])
        self.assertTrue(notification_body(*self.send.call_args.args[1:]).endswith(f"Telegram [{SOURCE.url}]"))
        for variant in (first["url"], first["url"].replace("t.me/", "t.me/s/"), first["url"] + "?single"):
            pending["first_chapter_link"] = {**first, "url": variant}
            self.assertNotIn("first_chapter_link", validate_state(self.state)["pending_notification"])
        self.telegram = message(3227, "Second", link=False).replace(
            "https://t.me/shadow_slave_fastes/3227", first["url"] + "?single"
        )
        self.cycle()
        self.assertNotIn("first_chapter_link", self.state["pending_notification"])
        self.state["pending_notification"]["first_chapter_link"] = first
        self.state = validate_state(json.loads(json.dumps(self.state)))
        self.assertNotIn("first_chapter_link", self.state["pending_notification"])
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            monitor.try_deliver_pending(self.state, RunResult())
        self.assertTrue(notification_body(*self.send.call_args.args[1:]).endswith(f"Telegram [{SOURCE.url}]"))

    def test_equal_and_different_chapters_and_conflicting_chains(self):
        for tg, numbered, winner, chapter in (
            (message(3226, "First"), [(3226, "First")], SOURCE, 3226),
            (message(3227, "Second"), [(3226, "First")], SOURCE, 3227),
            (message(3226, "First"), [(3226, "First"), (3227, "Second")], CONFIG, 3227),
            (message(3226, "Other"), [(3226, "First"), (3227, "Second")], SOURCE, 3226),
            (message(3226, "Other") + message(3227, "Second"),
             [(3226, "First"), (3227, "Second"), (3228, "Third")], SOURCE, 3227),
        ):
            with self.subTest(chapter=chapter, source=winner.name):
                self.state = active()
                self.send.reset_mock()
                self.telegram = tg
                self.pages = {3225: page(3225, "Baseline"), **{n: page(n, title) for n, title in numbered}}
                with patch.object(monitor.logging, "warning") as log:
                    self.assertEqual(self.cycle(), Health.DEGRADED)
                if "Other" in tg:
                    self.assertTrue(any("title conflict" in c.args[0] for c in log.call_args_list))
                self.assertEqual(self.send.call_count, 1)
                self.assertEqual((self.state["latest_seen"], self.state["latest_url"]), (chapter, winner.url))

    def test_alternating_pending_provenance_recovery_advancement_and_retry(self):
        self.telegram = message(3226, "First")
        self.cycle()
        delivered = copy.deepcopy(self.state["emergency_provenance"])
        self.send.side_effect = NotificationDeliveryError("http_error", 503)
        self.pages = {3226: page(3226, "First"), 3227: page(3227, "Second")}
        self.assertEqual(self.cycle(), Health.FAILED)
        self.assertEqual(self.state["emergency_provenance"], delivered)
        pending = copy.deepcopy(self.state["pending_notification"])
        self.assertEqual(pending["emergency_provenance"]["chapter"], 3227)
        self.telegram = message(3228, "Third")
        self.cycle()
        self.pages.update({3228: page(3228, "Third"), 3229: page(3229, "Fourth")})
        self.cycle()
        for field in ("first_pending_chapter", "first_failure_at", "next_retry_at", "attempt_count"):
            self.assertEqual(self.state["pending_notification"][field], pending[field])
        self.assertEqual(self.send.call_count, 2)
        with patch.object(monitor, "pending_due", return_value=False), patch.object(monitor, "webnovel_due", return_value=True), patch.object(
            monitor, "check_webnovel", return_value=ChapterReport("WebNovel", 3227, "Second", WEBNOVEL_SOURCE.url)
        ):
            result = RunResult()
            monitor.run_watch_webnovel(self.state, result)
            self.assertEqual(result.status, Health.FAILED)
            self.assertFalse(monitor.emergency_active(self.state))
        self.state = validate_state(json.loads(json.dumps(self.state)))
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            monitor.try_deliver_pending(self.state, RunResult())
        self.assertEqual(self.state["emergency_provenance"]["chapter"], 3229)
        self.assertEqual(self.state["latest_seen"], 3229)
        self.assertEqual(self.state["latest_webnovel"], 3227)
        self.assertIn("Rentry [https://rentry.co/]", notification_body(*self.send.call_args.args[1:]))
        self.assertEqual(validate_state(self.state), self.state)

    def test_normal_target_supersedes_pending_after_recovery(self):
        self.pages = {3226: page(3226, "First", "Shadow Slave")}
        self.cycle()
        delivered = copy.deepcopy(self.state["emergency_provenance"])
        self.telegram = message(3227, "Second")
        self.send.side_effect = NotificationDeliveryError("http_error", 503)
        self.cycle()
        self.assertEqual(self.state["pending_notification"]["emergency_provenance"]["source"], SOURCE.name)
        target = ChapterReport("WebNovel", 3228, "Third", WEBNOVEL_SOURCE.url)
        with patch.object(monitor, "pending_due", return_value=False), patch.object(monitor, "webnovel_due", return_value=True), patch.object(
            monitor, "check_webnovel", return_value=target
        ):
            monitor.run_watch_webnovel(self.state, RunResult())
            self.assertEqual(self.state["mode"], "watch_free_sites")
            ordinary = ChapterReport(CONFIG.name, 3228, "Third", parsers.rentry_chapter_url(3228))
            with patch.object(monitor, "check_public_sites", return_value=[ordinary]):
                monitor.run_watch_free_sites(self.state, RunResult())
        self.assertEqual(self.state["emergency_provenance"], delivered)
        pending = self.state["pending_notification"]
        self.assertEqual(pending["latest_pending_chapter"], 3228)
        self.assertNotIn("emergency_provenance", pending)
        self.state = validate_state(self.state)
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            monitor.run_watch_free_sites(self.state, RunResult())
        self.assertEqual(self.state["latest_seen"], 3228)
        self.assertEqual(self.state["emergency_provenance"], delivered)
        self.assertIn("Rentry [https://rentry.co/]", notification_body(*self.send.call_args.args[1:]))
        self.assertEqual(validate_state(self.state), self.state)

    def test_invalid_records_and_stale_pending_evidence(self):
        self.send.side_effect = NotificationDeliveryError("http_error", 503)
        self.pages = {3226: page(3226, None, "Shadow Slave")}
        self.cycle()
        for field, value in (("source", "Unknown"), ("chapter", True), ("chapter", 3227),
                             ("evidence_url", "https://rentry.co/3227ss"), ("evidence_url", CONFIG.url)):
            bad = copy.deepcopy(self.state)
            bad["pending_notification"]["emergency_provenance"][field] = value
            with self.assertRaises(StateError):
                validate_state(bad)
        for field, value in (("url", SOURCE.url), ("sources", ["Telegram"]), ("sources", ["Rentry", False])):
            bad = copy.deepcopy(self.state)
            bad["pending_notification"][field] = value
            with self.assertRaises(StateError):
                validate_state(bad)
        earlier = copy.deepcopy(self.state)
        self.telegram = message(3227)
        self.cycle()
        self.assertFalse(state_writer.monitor_artifact_superseded(self.state, earlier))
        self.assertFalse(state_writer.monitor_artifact_superseded(earlier, self.state))

    def test_legacy_shared_evidence_migrates_without_inventing_delivered_link(self):
        self.state.update(latest_seen=3226, latest_title="First")
        self.state["pending_notification"] = pending_from_report(3226, ChapterReport("Telegram", 3227, "Second", SOURCE.url))
        old = {"source": "Telegram", "chapter": 3227, "evidence_url": "https://telegra.ph/3227-Second"}
        self.state["emergency_provenance"] = old
        self.state = validate_state(self.state)
        self.assertEqual(self.state["pending_notification"]["emergency_provenance"], old)
        self.assertEqual(self.state["emergency_provenance"], {**old, "legacy_delivered_chapter": 3226})
        self.assertEqual(validate_state(self.state), self.state)
        self.pages = {3227: page(3227, "Second"), 3228: page(3228, "Third")}
        self.cycle()
        self.assertEqual(self.state["latest_seen"], 3226)
        self.assertEqual(self.state["pending_notification"]["emergency_provenance"]["source"], CONFIG.name)
        self.assertEqual(self.state["emergency_provenance"]["evidence_url"], old["evidence_url"])


class AuthorityLogTests(unittest.TestCase):
    def test_safe_failures_at_monitor_entry(self):
        for status, reason in ((403, "http_access_denied"), (429, "rate_limited"), (503, "server_error")):
            resp = response(status, url=WEBNOVEL_SOURCE.url + "?secret=private")
            with patch("requests.Session.get", return_value=resp), patch("time.sleep"), self.assertLogs(level="ERROR") as log:
                monitor.required_webnovel_check(active(), RunResult())
            line = log.output[-1]
            for field in (f"status={status}", f"code=HTTP_{status}", "host=www.webnovel.com", "stage=http",
                          f"attempts={1 if status == 403 else 3}", reason):
                self.assertIn(field, line)
            self.assertNotIn("secret", line)
            self.assertNotIn("untrusted body", line)
        for exc, code in ((requests.HTTPError("private"), "HTTP_ERROR"), (requests.Timeout("private"), "NETWORK_TIMEOUT"),
                          (requests.ConnectionError("private"), "NETWORK_CONNECTION_ERROR"),
                          (requests.exceptions.SSLError("private"), "TLS_ERROR"),
                          (parsers.HttpFetchError("redirect_host_not_allowed", host="private.example"), "HTTP_UNSAFE_REDIRECT")):
            with patch.object(parsers, "fetch_html", side_effect=exc), self.assertLogs(level="ERROR") as log:
                monitor.required_webnovel_check(active(), RunResult())
            self.assertIn("code=" + code, log.output[-1])
            self.assertNotIn("status=", log.output[-1])
            self.assertNotIn("private", log.output[-1])
        for html, code in (("<body>private</body>", "PARSE_NO_CHAPTER_LINKS"),
                           ('<title>Just a moment...</title><form id="challenge-form">private</form>', "PAGE_CHALLENGE_SUSPECTED")):
            doc = HtmlDocument(html, ResponseMetadata(200, "www.webnovel.com", 2))
            with patch.object(parsers, "fetch_html", return_value=doc), self.assertLogs(level="ERROR") as log:
                monitor.required_webnovel_check(active(), RunResult())
            self.assertIn(f"code={code} stage=parse status=200 host=www.webnovel.com attempts=2", log.output[-1])
            self.assertNotIn("private", log.output[-1])
