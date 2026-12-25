"""Offline regression tests for collection, visible evidence and retained delivery history."""
import copy
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from shadow_slave_monitor import monitor, notifications, parsers, public_scan
from shadow_slave_monitor.models import ChapterReport, Health, RunResult
from shadow_slave_monitor.public_evidence import SITES, valid_evidence
from shadow_slave_monitor.state_manager import StateError, validate_state
from disabled_source_support import enable_retained_sources
from test_emergency_fallback import START, initialized, message
from test_public_monitoring import BASE, ENABLED, listing
from test_state_writer import state_writer
from test_structured_releases import OBSERVED
from test_targeted_public_source import page, placeholder


def check(name, html, *detail, baseline=BASE):
    with patch.object(parsers, "fetch_html", side_effect=[html, *detail]):
        return public_scan.check_source(SITES[name], baseline)


def anchor(n, title, *, series="shadow-slave"):
    return f'<a href="/{series}/chapter-{n}.html">Chapter {n}: {title}</a>'


class ListingTests(unittest.TestCase):
    def setUp(self):
        enable_retained_sources(self)

    def test_conflicting_highest_leaves_lower_verified_release(self):
        html = anchor(3227, "Later") + anchor(3226, "Lantern")
        results = {"NovelFull": check("NovelFull", html), "Telegram": [listing(3227, "Other", "Telegram")]}
        rows = public_scan.select(tuple(SITES.values()), BASE, results, RunResult())
        self.assertEqual(rows, [listing(name="NovelFull")])

    def test_scoped_lower_rows_survive_context_and_jump_limit(self):
        for name, heading, path in (
            ("NovelFull", "Latest chapters", "/shadow-slave/chapter-{}-{}.html"),
            ("FreeWebNovel.net", "6 Latest Chapters", "/shadow-slave/chapter-{}-{}.html"),
            ("Novel Buddy", "Newest", "/shadow-slave/chapter-{}-{}"),
            ("FreeWebNovel", "Latest Chapters", "/novel/shadow-slave/chapter-{}"),
        ):
            for high in (3227, 9999):
                with self.subTest(source=name, high=high):
                    def row(n, title):
                        return f'<a href="{path.format(n, title.lower())}">Chapter {n} {title}</a>'
                    html = (row(3230, "Catalog") + f"<section><h2>{heading}</h2>" + row(high, "Later")
                            + row(3226, "Lantern") + "</section>")
                    rows = check(name, html)
                    self.assertEqual({r["chapter"] for r in rows}, {3226, 3227} if high == 3227 else {3226})
                    bad = html.replace(f"Chapter {high} Later", "Chapter 3229 Later")
                    with self.assertRaises(parsers.ParseError):
                        check(name, bad)

    def test_structured_rows_keep_independently_validated_coverage(self):
        rows = check("Novel Buddy", OBSERVED, baseline=public_scan.Baseline(3266, None))
        self.assertTrue({3267, 3268}.issubset({r["chapter"] for r in rows}))
        with self.assertRaises(parsers.ParseError):
            check("Novel Buddy", OBSERVED.replace("Chapter 3268", "Chapter 3269"),
                  baseline=public_scan.Baseline(3266, None))

    def test_invisible_unrelated_and_noncanonical_are_not_publication(self):
        link = anchor(3226, "Lantern")
        cases = [f'<div {attr}>{link}</div>' for attr in (
            "hidden", 'aria-hidden="true"', 'style="display:none"', 'style="opacity:0"',
            'style="visibility:hidden"', 'role="navigation"', 'class="d-none"')]
        cases += [link.replace("Chapter 3226: Lantern", label) for label in (
            "", "Bookmark", "Comments", "Other Novel Chapter 3226", "<span hidden>Chapter 3226</span>",
            'Save <i style="display:none">Chapter 3226 Lantern</i>')]
        cases += [link.replace("/shadow-slave", path) for path in (
            "//novelfull.com/shadow-slave", "/other/../shadow-slave", "/shadow-slave/.", "/other")]
        cases += [f"<nav>{link}</nav>", f"<button>{link}</button>", '<base href="https://evil.invalid">' + link,
                  '<link rel="canonical" href="/another-novel.html">' + link]
        for html in cases:
            with self.subTest(html=html), self.assertRaises(parsers.ParseError):
                check("NovelFull", html)

    def test_visible_label_and_canonical_number_survive_failed_enrichment(self):
        html = '<a href="/chapters/3226">3226 Shadow Slave Chapter 3226 New</a>'
        self.assertEqual(check("ShadowSlave.Space", html, TimeoutError())[0]["chapter"], 3226)
        for bad in (html.replace("3226 Shadow", "3227 Shadow"), html.replace("Shadow Slave", "Other Novel"),
                    html.replace("<a ", "<a hidden ")):
            with self.subTest(html=bad), self.assertRaises(parsers.ParseError):
                check("ShadowSlave.Space", bad, TimeoutError())

    def test_source_specific_visibility_and_label_compatibility(self):
        for name, html in (
            ("NovelFull", '<a href="/shadow-slave/chapter-3226-night-watch.html">Chapter 3226 Night—Watch</a>'),
            ("ReadNovelFull", '<h3>Latest chapter</h3><a href="/shadow-slave/chapter-3226-kings-road.html">Chapter 3226 King’s Road</a>'),
            ("FreeWebNovel.net", '<a href="/shadow-slave/chapter-3226-king-s-road.html">Chapter 3226 King’s Road</a>'),
            ("Novel Buddy", '<a href="/shadow-slave/chapter-3226-kings-road">Ch. 3226</a>'),
            ("FreeWebNovel", '<a href="/novel/shadow-slave/chapter-3226">Chapter 3226 King’s Road</a>'),
            ("Telegram", message(3226, "Lantern")),
        ):
            with self.subTest(source=name):
                self.assertTrue(valid_evidence(check(name, html)[0]))
                with self.assertRaises(parsers.ParseError):
                    check(name, f'<div aria-hidden="true">{html}</div>')

    def test_bad_latest_scope_never_promotes_catalog(self):
        link = anchor(3226, "Lantern")
        nested = f"<main><div><h2>Latest Chapters</h2></div><div>{link}</div></main>"
        with self.assertRaises(parsers.ParseError):
            check("NovelFull", nested)
        for bad in ("", anchor(3227, "Later", series="other"), link.replace("Chapter 3226: Lantern", "Comments"),
                    link.replace("3226.html", "3226-different.html"), link.replace("<a ", "<a hidden ")):
            html = f"<section><h3>Latest Chapters</h3>{bad}</section><div>{link}</div>"
            with self.subTest(bad=bad), self.assertRaises(parsers.ParseError):
                check("NovelFull", html)

    def test_hidden_structured_labels_and_invisible_post_links_fail_closed(self):
        for name, html in (
            ("Novel Buddy", OBSERVED.replace("Chapter 3268 Crossroads", '<i class="d-none">Chapter 3268 Crossroads</i>')),
            ("Telegram", message(doc=False).replace("Read chapter", "<i hidden>Read chapter</i>")),
            ("Telegram", message(doc=False).replace("Read chapter", "Bookmark")),
            ("FreeWebNovel", '<a href="/novel/shadow-slave/chapter-3226"><span hidden>Chapter 3226 Lantern</span></a>'),
            ("NovelFull", anchor(3226, "Lantern").replace("Lantern", "<span hidden>Lantern</span>")),
        ):
            with self.subTest(name=name), self.assertRaises(parsers.ParseError):
                check(name, html)

    def test_enrichment_failure_is_local_and_conflicting_detail_vetoes_only_its_chapter(self):
        html = '<a href="/chapters/3227">Chapter 3227</a><a href="/chapters/3226">Chapter 3226</a>'
        for bad in ("Other Series Chapter 3227", "Shadow Slave Chapter 3228", "Shadow Slave Chapter 3227 - Chapter 3226"):
            with self.subTest(heading=bad):
                rows = check("ShadowSlave.Space", html, f"<h1>{bad}</h1>")
                self.assertEqual([r["chapter"] for r in rows], [3226])
        with patch.object(parsers, "parse_shadowslave_space_chapter_title", side_effect=ValueError):
            rows = check("ShadowSlave.Space", html, "<h1>Shadow Slave Chapter 3227</h1>")
        self.assertEqual([(r["chapter"], r["title"]) for r in rows], [(3227, None), (3226, None)])

    def test_legitimate_short_label_and_scoped_title_only_numbered_link(self):
        for name, html in (
            ("NovelFull", '<a href="/shadow-slave/chapter-3226.html">Chapter 3226</a>'),
            ("ShadowSlave.Space", '<a href="/chapters/3226">Chapter 3226: Lantern</a>'),
            ("FreeWebNovel", '<section><h3>Latest Chapters</h3><a href="/novel/shadow-slave/chapter-3226">Chapter Lantern</a></section>'),
            ("Novel Buddy", '<a href="/shadow-slave/chapter-3226-lantern">Chapter 3226 Lantern 2 hours ago</a>'),
        ):
            with self.subTest(name=name), patch.object(parsers, "fetch_html", return_value=html) as fetch:
                rows = public_scan.check_source(SITES[name], BASE)
                self.assertEqual([r["chapter"] for r in rows], [3226])
                self.assertTrue(valid_evidence(rows[0]))
                fetch.assert_called_once_with(SITES[name])


class PendingTests(unittest.TestCase):
    def setUp(self):
        enable_retained_sources(self)
        self.state = initialized()
        self.send = self.enterContext(patch.object(monitor, "send_new_chapter"))
        self.collect = self.enterContext(patch.object(public_scan, "collect"))
        self.due = self.enterContext(patch.object(monitor, "pending_due", return_value=True))

    def tick(self, minute, **results):
        self.collect.return_value = results
        outcome = RunResult()
        with patch.object(monitor, "utc_now", return_value=START + timedelta(minutes=minute)):
            monitor.run_public_cycle(self.state, outcome)
        self.state = validate_state(json.loads(json.dumps(self.state)))
        return outcome.status

    def legacy(self, source="NovelFull"):
        self.state["latest_webnovel"] = 3226
        pending = notifications.pending_from_report(3225, ChapterReport(source, 3226, "Lantern", SITES[source].url))
        self.state["pending_notification"] = pending
        return copy.deepcopy(pending)

    def test_legacy_coverage_survives_extension_and_reload_without_inventing_link(self):
        old = self.legacy()
        self.due.return_value = False
        self.tick(0, Telegram=[listing(3227, "Later", "Telegram")], FreeWebNovel=[listing(3227, "Later", "FreeWebNovel")])
        pending = self.state["pending_notification"]
        for key in ("next_retry_at", "attempt_count", "first_pending_chapter", "created_at"):
            self.assertEqual(pending[key], old[key])
        self.assertNotIn("NovelFull", [r["source"] for r in pending["public_provenance"]["evidence"]])
        self.due.return_value = True
        self.tick(5)
        body = notifications.notification_body(*self.send.call_args.args[1:])
        for label in ("NovelFull (3226)", "Telegram (3227)", "FreeWebNovel (3227)"):
            self.assertIn(label, body)
        self.assertNotIn("chapter-3226", body)
        self.assertEqual(self.state["latest_seen"], 3227)

    def test_endpoint_conflict_survives_skip_and_recovers(self):
        old = self.legacy()
        status = self.tick(0, Telegram=[listing(3226, "Different", "Telegram")], FreeWebNovel=[listing(name="FreeWebNovel")])
        self.send.assert_not_called()
        self.assertEqual(status, Health.FAILED)
        self.tick(5)
        self.send.assert_not_called()
        self.assertEqual(self.state["pending_notification"]["attempt_count"], old["attempt_count"])
        self.tick(20, Telegram=[listing(3226, "Lantern!", "Telegram")])
        self.send.assert_called_once()

    def test_conflict_with_earlier_public_evidence_holds_but_keeps_new_release(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.tick(0, FreeWebNovel=[listing(name="FreeWebNovel"), listing(3227, "Later", "FreeWebNovel")])
        self.send.reset_mock(side_effect=True)
        self.tick(20, Telegram=[listing(3226, "Wrong", "Telegram")], FreeWebNovel=[listing(3228, "Last", "FreeWebNovel")])
        self.send.assert_not_called()
        pending = self.state["pending_notification"]
        self.assertEqual(pending["latest_pending_chapter"], 3228)
        self.assertEqual(self.state["latest_seen"], 3225)
        self.tick(25)
        self.send.assert_not_called()
        self.tick(40, FreeWebNovel=[listing(name="FreeWebNovel")])
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_seen"], 3228)

    def test_lag_outage_and_unrelated_conflict_do_not_block_delivery(self):
        self.legacy()
        self.tick(0, Telegram=[listing(3224, "Old", "Telegram")], FreeWebNovel=[listing(3224, "Different", "FreeWebNovel")])
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_seen"], 3226)

    def test_legacy_dispute_survives_two_extensions_and_absent_source(self):
        before = self.legacy()
        self.tick(0, Telegram=[listing(3227, "Later", "Telegram"), listing(3226, "Different", "Telegram")])
        self.tick(20, FreeWebNovel=[listing(3228, "Last", "FreeWebNovel")])
        self.tick(40)
        pending = self.state["pending_notification"]
        self.assertEqual(pending["conflicted_chapters"], [3226])
        self.assertEqual(pending["sources"], ["Telegram", "FreeWebNovel", "NovelFull"])
        self.assertEqual(pending["attempt_count"], before["attempt_count"])
        self.send.assert_not_called()
        self.tick(60, NovelFull=check("NovelFull", anchor(3226, "Lantern"),
                                      baseline=public_scan.Baseline.from_state(self.state)))
        body = notifications.notification_body(*self.send.call_args.args[1:])
        for label in ("NovelFull (3226)", "Telegram (3227)", "FreeWebNovel (3228)"):
            self.assertIn(label, body)
        self.assertEqual(self.state["latest_seen"], 3228)

    def test_duplicate_conflicting_labels_in_one_listing_hold_due_retry(self):
        self.legacy()
        rows = check("NovelFull", anchor(3226, "Different") + anchor(3226, "Lantern"),
                     baseline=public_scan.Baseline.from_state(self.state))
        self.tick(0, NovelFull=rows)
        self.send.assert_not_called()
        self.tick(20, NovelFull=check("NovelFull", anchor(3226, "Lantern")))
        self.send.assert_called_once()

    def test_due_legacy_retry_without_recorded_destination_uses_general_link(self):
        self.legacy("Rentry")
        self.state["pending_notification"].pop("first_chapter_link")
        self.tick(0, FreeWebNovel=[listing(name="FreeWebNovel")])
        body = notifications.notification_body(*self.send.call_args.args[1:])
        self.assertNotIn("3226ss", body)
        self.assertIn(SITES["Rentry"].url, body)

    def test_legacy_reading_destination_must_be_stored_and_match_start(self):
        for stored in (False, True):
            self.state = initialized()
            self.legacy("Rentry")
            pending = self.state["pending_notification"]
            if not stored:
                pending.pop("first_chapter_link")
            self.due.return_value = False
            self.tick(0, FreeWebNovel=[listing(3227, "Later", "FreeWebNovel")])
            pending = self.state["pending_notification"]
            self.assertEqual("first_chapter_link" in pending, stored)
            self.due.return_value = True
            self.tick(5)
            body = notifications.notification_body(*self.send.call_args.args[1:])
            self.assertEqual("https://rentry.co/3226ss" in body, stored)
            self.assertIn("Rentry (3226)", body)

    def test_stored_emergency_url_and_coverage_survive_extension(self):
        self.legacy("Telegram")
        pending = self.state["pending_notification"]
        url = "https://telegra.ph/3226-Lantern-10-25"
        pending["emergency_provenance"] = dict(source="Telegram", chapter=3226, evidence_url=url)
        self.due.return_value = False
        self.tick(0, FreeWebNovel=[listing(3227, "Later", "FreeWebNovel")])
        self.assertEqual(self.state["pending_notification"]["first_chapter_link"]["url"], url)
        self.due.return_value = True
        self.tick(5)
        body = notifications.notification_body(*self.send.call_args.args[1:])
        self.assertIn(f"Telegram (3226) [{url}]", body)
        self.assertIn("FreeWebNovel (3227)", body)

    def test_writer_validates_history_and_rejects_dropped_hold(self):
        self.legacy()
        original = copy.deepcopy(self.state)
        self.tick(0, Telegram=[listing(3226, "Conflict", "Telegram")],
                  FreeWebNovel=[listing(3227, "Later", "FreeWebNovel")])
        held = copy.deepcopy(self.state)
        self.assertEqual(self.classify(original, held), "applicable")
        for bad in [[], [True], [3225], [3226, 3226], [3228], "3226"]:
            broken = copy.deepcopy(held)
            broken["pending_notification"]["conflicted_chapters"] = bad
            with self.assertRaises(StateError):
                validate_state(broken)
        for field, value in (("chapter", 3227), ("sources", ["Unknown"]), ("sources", ["Telegram"]),
                             ("first_chapter_link", {"source": "NovelFull", "chapter": 3226, "url": "unsafe"})):
            broken = copy.deepcopy(held)
            broken["pending_notification"]["public_provenance"]["history"][field] = value
            with self.assertRaises(StateError):
                validate_state(broken)
        dropped = copy.deepcopy(held)
        del dropped["pending_notification"]["conflicted_chapters"]
        self.assertEqual(self.classify(held, dropped), "conflicting")
        self.assertFalse(state_writer.monitor_artifact_superseded(held, dropped))
        forged = copy.deepcopy(held)
        forged["pending_notification"]["public_provenance"]["history"]["title"] = "Fabricated"
        self.assertEqual(self.classify(original, forged), "conflicting")
        self.tick(20, FreeWebNovel=[listing(name="FreeWebNovel")])
        self.assertEqual(self.classify(held, self.state), "applicable")

    @staticmethod
    def classify(before, after):
        with TemporaryDirectory() as tmp:
            current, candidate = Path(tmp) / "old", Path(tmp) / "new"
            current.write_text(json.dumps(before))
            candidate.write_text(json.dumps(after))
            return state_writer.classify_artifact("state/state.json", current, validate_state(before),
                                                  candidate, validate_state(after),
                                                  {"base_sha256": state_writer.sha256_file(current)})

    def test_slow_final_conflict_changes_release_and_coverage_before_send(self):
        ready, finish = Event(), Event()

        def scan(sites, baseline):
            rows = check("NovelFull", anchor(3228, "Last") + anchor(3227, "Later") + anchor(3226, "Lantern"))
            ready.set()
            if not finish.wait(10):
                raise AssertionError("coordinator did not wait")
            return {"NovelFull": rows, "Telegram": [listing(3228, "Different", "Telegram")],
                    "FreeWebNovel": [listing(name="FreeWebNovel")]}

        self.collect.side_effect = scan
        with ThreadPoolExecutor() as pool:
            future = pool.submit(self.tick, 0)
            try:
                self.assertTrue(ready.wait(10))
                self.send.assert_not_called()
                self.assertEqual(self.state["latest_seen"], 3225)
            finally:
                finish.set()
            future.result(timeout=10)
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_seen"], 3227)
        body = notifications.notification_body(*self.send.call_args.args[1:])
        self.assertIn("NovelFull (3226, 3227)", body)
        self.assertIn("FreeWebNovel (3226)", body)
        self.assertNotIn("Telegram", body)
        self.assertNotIn("3228", body)

    def test_disputed_predecessor_cannot_extend_continuity_chain(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        rows = check("Rentry", page(3226, "Lantern", "Shadow Slave"), page(3227, "Later"), placeholder(3228))
        self.tick(0, Rentry=rows)
        self.send.reset_mock(side_effect=True)
        resumed = check("Rentry", page(3228, "Last"), page(3227, "Later"), placeholder(3229),
                        baseline=public_scan.Baseline.from_state(self.state))
        self.tick(20, Rentry=resumed, FreeWebNovel=[listing(3226, "Disputed", "FreeWebNovel")])
        self.send.assert_not_called()
        self.assertEqual(self.state["public_checkpoint"]["chapter"], 3227)
        self.assertEqual(self.state["pending_notification"]["latest_pending_chapter"], 3227)
        self.tick(40, Rentry=resumed, FreeWebNovel=[listing(name="FreeWebNovel")])
        self.assertEqual(self.state["latest_seen"], 3228)
        self.send.assert_called_once()
