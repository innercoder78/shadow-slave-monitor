"""Offline permanent policy tests. Child processes use synthetic checks only."""
import copy
import hashlib
import json
import multiprocessing
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from shadow_slave_monitor import (
    config, diagnose_runner, diagnose_source, monitor, notifications, parsers,
    public_scan, state_manager, watchdog,
)
from shadow_slave_monitor.config import SourceConfig
from shadow_slave_monitor.models import ChapterReport, Health, RunResult
from shadow_slave_monitor.public_evidence import SITES, title_key
from shadow_slave_monitor.public_scan import Baseline, check_source, collect
from shadow_slave_monitor.state_manager import StateError, initial_state, validate_state
from test_checkpoint_navigation import EDITED, NEXT, SAVED
from test_emergency_fallback import START, active, initialized, message
from test_state_writer import state_writer
from test_structured_releases import OBSERVED
from test_targeted_public_source import page, placeholder

ENABLED = tuple(SITES.values())
BASE = Baseline(3225, "Baseline")


def listing(number=3226, title="Lantern", name="FreeWebNovel.net"):
    slug = "-".join(title_key(title).split())
    urls = {
        "Telegram": f"https://t.me/shadow_slave_fastes/{number}",
        "FreeWebNovel": f"https://freewebnovel.com/novel/shadow-slave/chapter-{number}",
        "NovelFull": f"https://novelfull.com/shadow-slave/chapter-{number}.html",
        "FreeWebNovel.net": f"https://freewebnovel.net/shadow-slave/chapter-{number}-{slug}.html",
        "ReadNovelFull": f"https://readnovelfull.com/shadow-slave/chapter-{number}-{slug}.html",
    }
    return dict(source=name, chapter=number, title=title, url=urls[name])


def together(barrier, site, baseline):
    barrier.wait(timeout=20)
    return [site.name, baseline.chapter]


def blocked(event, site, baseline):
    if site.name == "Telegram":
        event.wait(60)
    elif site.name == "ReadNovelFull":
        raise ValueError("synthetic")
    else:
        return [listing()]


def ordered(barrier, done, release, site, baseline):
    barrier.wait(timeout=20)
    if site.name == "Telegram":
        if not release.wait(20):
            raise RuntimeError
    else:
        done.set()
    return [listing(baseline.chapter + 1, "Later", site.name)]


def fixture_check(barrier, site, baseline):
    fixtures = {
        "Telegram": message(3268, "Crossroads"),
        "Novel Buddy": OBSERVED,
        "ShadowSlave.Space": '<a href="/chapters/3268">Chapter 3268</a>',
        "FreeWebNovel.net": '<a href="/shadow-slave/chapter-3268-crossroads.html">Chapter 3268 Crossroads</a>',
        "Rentry": page(3268, "Crossroads", "Shadow Slave"),
    }
    slug = '<a href="/shadow-slave/chapter-3268-crossroads.html">Chapter 3268 Crossroads</a>'
    fixtures["ReadNovelFull"] = "<div><span>Latest chapter:</span>" + slug + "</div>"

    def fetch(source, url=None, **kwargs):
        if source != site or not site.enabled:
            raise AssertionError
        if url and site.name == "ShadowSlave.Space":
            return "<h1>Shadow Slave Chapter 3268 Crossroads</h1>"
        if url and url.endswith("3269ss"):
            return placeholder(3269)
        barrier.wait(timeout=20)
        return fixtures.get(site.name, slug)

    with patch.object(parsers, "fetch_html", side_effect=fetch), \
            patch("requests.sessions.Session.request", side_effect=AssertionError("network")):
        return check_source(site, baseline)


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.context = multiprocessing.get_context("spawn")

    def test_all_enabled_start_before_any_can_finish_including_larger_inventories(self):
        self.assertEqual(len(ENABLED), 6)
        for size in (6, 9, 20):
            with self.subTest(size=size):
                sites = ENABLED + tuple(SourceConfig(f"S{i}", "https://example.org", True, ("example.org",))
                                        for i in range(size - len(ENABLED)))
                barrier = self.context.Barrier(size)
                result = collect(sites, BASE, timeout=35, check=partial(together, barrier))
                self.assertEqual(result, {site.name: [site.name, BASE.chapter] for site in sites})

    def test_all_production_parsers_reach_mock_transport_concurrently(self):
        barrier = self.context.Barrier(len(ENABLED))
        baseline = Baseline(3267, "War Zealots")
        results = collect(ENABLED, baseline, timeout=35, check=partial(fixture_check, barrier))
        outcome = RunResult()
        rows = public_scan.select(ENABLED, baseline, results, outcome)
        self.assertEqual([row["source"] for row in rows], list(SITES))
        self.assertEqual({row["chapter"] for row in rows}, {3268})
        self.assertEqual(outcome.status, Health.HEALTHY)

    def test_blocked_process_is_killed_and_exception_isolated(self):
        event = self.context.Event()
        sites = [SITES[n] for n in ("Telegram", "FreeWebNovel.net", "ReadNovelFull")]
        result = collect(sites, BASE, timeout=3, check=partial(blocked, event))
        self.assertEqual(result, {"FreeWebNovel.net": [listing()]})
        self.assertFalse(multiprocessing.active_children())

    def test_slower_higher_priority_worker_and_pending_wait_for_complete_collection(self):
        sites = (SITES["Telegram"], SITES["FreeWebNovel.net"])
        barrier = self.context.Barrier(2)
        done = self.context.Event()
        release = self.context.Event()
        state = initialized()
        state["pending_notification"] = notifications.pending_from_report(
            3225, ChapterReport("ReadNovelFull", 3226, "Lantern", SITES["ReadNovelFull"].url))
        state["latest_webnovel"] = 3226
        def dispatch(sources, baseline):
            self.assertEqual(sources, sites)
            send.assert_not_called()
            results = collect(sources, baseline, check=partial(ordered, barrier, done, release))
            self.assertEqual(len(results), 2)
            send.assert_not_called()
            return results
        with patch.object(monitor, "PUBLIC_SITES", sites), patch.object(public_scan, "collect", dispatch), \
                patch.object(monitor, "pending_due", return_value=True), patch.object(monitor, "send_new_chapter") as send:
            with ThreadPoolExecutor() as pool:
                cycle = pool.submit(monitor.run_public_cycle, state, RunResult())
                try:
                    self.assertTrue(done.wait(20))
                    self.assertFalse(cycle.done())
                    send.assert_not_called()
                finally:
                    release.set()
                cycle.result(timeout=25)
        send.assert_called_once()
        self.assertTrue(done.is_set())
        self.assertEqual(send.call_args.args[2].source, "Telegram, FreeWebNovel.net")
        self.assertEqual(state["latest_seen"], 3227)
        self.assertEqual(state, validate_state(state))


class PublicTests(unittest.TestCase):
    def setUp(self):
        self.state = initialized()
        self.send = self.enterContext(patch.object(monitor, "send_new_chapter"))
        self.collect = self.enterContext(patch.object(public_scan, "collect"))
        self.now = self.enterContext(patch.object(monitor, "utc_now", return_value=START))
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("network")))
        self.official = self.enterContext(patch.object(monitor, "check_webnovel", side_effect=AssertionError))
        self.original_fallback = monitor.run_emergency_checks
        self.emergency = self.enterContext(patch.object(monitor, "run_emergency_checks", side_effect=AssertionError))

    def tick(self, results, minute=0):
        self.now.return_value = START + timedelta(minutes=minute)
        self.collect.return_value = results
        result = RunResult()
        monitor.run_public_cycle(self.state, result)
        self.assertEqual(validate_state(json.loads(json.dumps(self.state))), self.state)
        self.assertEqual(self.state["mode"], "watch_public_sites")
        self.official.assert_not_called()
        self.emergency.assert_not_called()
        return result.status

    def test_default_initialization_all_enabled_and_force_ignored(self):
        self.assertIs(config.OPERATING_POLICY, config.OperatingPolicy.PUBLIC)
        self.state = initial_state()
        self.collect.return_value = {"Telegram": [listing(name="Telegram")]}
        with patch.object(monitor, "load_state", return_value=(self.state, True)), \
                patch.object(monitor, "save_state") as save, patch.object(monitor, "write_result"), \
                patch.dict(monitor.os.environ, {"SHADOW_SLAVE_FORCE_WEBNOVEL_CHECK": "true"}):
            monitor.main()
            monitor.main()
        self.collect.assert_called_once_with(ENABLED, Baseline(None, None))
        self.assertEqual(self.state["public_cycle_seconds"], 900)
        self.assertEqual(state_manager.public_cycle_boundary(self.state), START.timestamp())
        self.official.assert_not_called()
        self.emergency.assert_not_called()
        save.assert_called_once()
        self.send.assert_not_called()
        self.assertEqual(self.state["latest_seen"], 3226)
        self.assertIsNone(self.state["latest_webnovel"])
        self.assertEqual(validate_state(self.state), self.state)
        self.assertEqual(self.tick({"Telegram": [listing(3227, name="Telegram")]}, 20), Health.DEGRADED)
        self.send.assert_called_once()

    def test_failed_first_scan_never_alerts_history(self):
        self.state = initial_state()
        self.assertEqual(self.tick({}), Health.FAILED)
        self.assertEqual(self.tick({}), Health.FAILED)
        self.assertIsNone(self.state["latest_seen"])
        self.tick({"FreeWebNovel.net": [listing()]}, 21)
        self.assertEqual(self.state["latest_seen"], 3226)
        self.send.assert_not_called()

    def test_migration_legacy_revision_and_both_authority_modes(self):
        for old in (active(), initialized(), dict(initialized(), mode="watch_free_sites", target_chapter=3227,
                                                  latest_webnovel=3227, target_title="Later", target_url="stored")):
            old["public_source_failure_revision"] = 9
            old["public_source_failures"] = {"Telegram": 4, "Novel Buddy": 4}
            self.state = validate_state(old)
            self.tick({"Telegram": [listing(3225, "Baseline", "Telegram")]}, 17)
            self.assertEqual(self.collect.call_args.args[0], ENABLED)
            for key in ("latest_seen", "latest_url", "latest_title", "latest_webnovel", "latest_webnovel_title"):
                self.assertEqual(self.state[key], old[key])
            for key in ("target_chapter", "target_url", "target_title", "webnovel_failure_cycle", "emergency_last_check_ok"):
                self.assertIsNone(self.state[key])
            self.assertEqual(self.state["webnovel_failures"], 0)
            self.assertFalse(self.state["public_source_failures"])
            saved = copy.deepcopy(self.state)
            monitor.enter_public_mode(self.state)
            self.assertEqual(saved, self.state)
        self.send.assert_not_called()

    def test_one_source_advance_and_late_peers_never_duplicate(self):
        self.assertEqual(self.tick({"Telegram": [listing(name="Telegram")]}), Health.DEGRADED)
        report = self.send.call_args.args[2]
        self.assertEqual((report.source, report.chapter), ("Telegram", 3226))
        self.assertNotIn("fastes/3226", notifications.notification_body(3225, report))
        self.tick({"FreeWebNovel.net": [listing()]}, 20)
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_webnovel"], 3225)

    def test_ordinary_gap_does_not_claim_unverified_intermediate(self):
        self.tick({"ReadNovelFull": [listing(3227, "Later", "ReadNovelFull")],
                   "Telegram": [listing(3224, "Earlier", "Telegram")]})
        body = notifications.notification_body(*self.send.call_args.args[1:])
        self.assertIn("advanced by 2", body)
        self.assertIn("ReadNovelFull (3227)", body)
        self.assertNotIn("3226", body)
        self.assertNotIn("Telegram", body)

    def test_ordered_tie_formatting_and_deduplication(self):
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), placeholder(3227)])
        self.tick({"Rentry": rows, "FreeWebNovel.net": [listing(title="LANTERN!")],
                   "Telegram": [listing(name="Telegram")] * 2})
        self.send.assert_called_once()
        report = self.send.call_args.args[2]
        self.assertEqual(report.source, "Telegram, FreeWebNovel.net, Rentry")
        self.assertIn("https://rentry.co/3226ss", notifications.notification_body(3225, report))

    def pages(self, pages):
        with patch.object(parsers, "fetch_html", side_effect=pages):
            return check_source(SITES["Rentry"], Baseline.from_state(self.state))

    def test_checkpoint_recovery_and_peer_first_delivery_across_restarts(self):
        history = dict(source="Rentry", chapter=3270, evidence_url=SAVED["url"], checkpoint=SAVED)
        for peer_first in (False, True):
            with self.subTest(peer_first=peer_first):
                self.send.reset_mock()
                self.state = validate_state(dict(initialized(), latest_seen=3270, latest_title="Scorched Earth",
                    latest_url=SITES["Rentry"].url, emergency_provenance=history, public_checkpoint=SAVED))
                with self.assertRaises(parsers.ParseError):
                    self.pages([NEXT, EDITED.replace("Scorched Earth", "Wrong Heading")])
                peer = {"Telegram": [listing(3271, "Raiding Party", "Telegram")]}
                self.tick(peer if peer_first else {})
                self.state = validate_state(json.loads(json.dumps(self.state)))
                self.assertEqual(self.state["public_checkpoint"], SAVED)
                if peer_first:
                    self.assertEqual(Baseline.from_state(self.state).checkpoint, ())
                    rows = self.pages([placeholder(3272)])
                else:
                    rows = self.pages([NEXT, EDITED, placeholder(3272)])
                self.tick({"Rentry": rows}, 15)
                self.send.assert_called_once()
                self.assertEqual(self.state["latest_seen"], 3271)
                self.state = state_writer.validate_state(json.loads(json.dumps(self.state)))
                if not peer_first:
                    row = self.state["public_provenance"]["evidence"][0]
                    self.assertEqual(self.state["public_checkpoint"], row["checkpoint"])
                    self.assertEqual(self.state["public_checkpoint"]["anchor_chapter"], 3270)
                edited_next = NEXT.replace("fresh bread", "warm bread").replace("Next chapter", "3272 Later")
                rows = self.pages([page(3272, "Later"), edited_next, placeholder(3273)])
                self.tick({"Rentry": rows}, 30)
                self.assertEqual([call.args[2].chapter for call in self.send.call_args_list], [3271, 3272])
                self.assertEqual(self.state["emergency_provenance"], history)
                self.assertEqual(self.state["public_checkpoint"]["anchor_chapter"], 3271)

    def test_pending_hold_and_original_evidence_survive_fresh_verification(self):
        first = page(3226, "Lantern", "Shadow Slave")
        rows = self.pages([first, placeholder(3227)])
        original = copy.deepcopy(rows[0])
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.tick({"Rentry": rows})
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            edited = first.replace("fresh bread", "warm bread")
            later = page(3227, "Later")
            result = self.pages([later, edited, placeholder(3228)])
            self.tick({"Rentry": result, "Telegram": [listing(3226, "Different", "Telegram")]}, 15)
            self.send.assert_called_once()
            self.assertEqual(self.state["pending_notification"]["conflicted_chapters"], [3226])
            self.assertEqual(self.state["public_checkpoint"], original["checkpoint"])
            self.state = state_writer.validate_state(json.loads(json.dumps(self.state)))
            self.tick({"Rentry": self.pages([later, edited, placeholder(3228)])}, 30)
        self.assertIsNone(self.state["pending_notification"])
        self.assertEqual(self.state["public_provenance"]["evidence"], [original, result["evidence"][0]])
        self.assertEqual(self.state["public_checkpoint"], result["evidence"][0]["checkpoint"])
        self.assertEqual([c.args[2].chapter for c in self.send.call_args_list], [3226, 3227])

    def test_distinct_endpoints_and_accurate_coverage(self):
        rows = self.pages([page(3226, "Lantern"), page(3225, "Baseline"), page(3227, "Later"), placeholder(3228)])
        self.tick({"Rentry": rows, "Telegram": [listing(name="Telegram")], "FreeWebNovel.net": [listing(3227, "Later")]})
        self.send.assert_called_once()
        body = notifications.notification_body(*self.send.call_args.args[1:])
        for text in ("Telegram (3226)", "FreeWebNovel.net (3227)", "Rentry (3226, 3227)", "https://rentry.co/3226ss"):
            self.assertIn(text, body)
        self.assertNotIn("3227ss", body)
        self.assertEqual(self.state["latest_seen"], 3227)

    def test_hard_jump_boundary_even_with_agreement_and_invalid_high(self):
        for name in ("ReadNovelFull", "Telegram"):
            self.assertEqual(self.tick({name: [listing(3251, name=name)]}), Health.FAILED)
            self.state = initialized()
        self.tick({name: [listing(3251, name=name)] for name in ("ReadNovelFull", "Telegram")})
        self.send.assert_not_called()
        self.tick({"FreeWebNovel.net": [dict(listing(3240), url="https://example.com"), listing(3250)],
                   "Telegram": [listing(3251, name="Telegram")]}, 20)
        self.assertEqual(self.state["latest_seen"], 3250)

    def test_conflict_rejects_dependent_chain_but_preserves_lower_release(self):
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), page(3227, "Later"), page(3228, "Last"), placeholder(3229)])
        self.tick({"Rentry": rows, "Telegram": [listing(3227, "Different", "Telegram")]})
        self.assertEqual(self.state["latest_seen"], 3226)
        self.assertEqual(self.state["public_checkpoint"]["chapter"], 3226)
        self.assertEqual(self.tick({"FreeWebNovel.net": [listing(3227, "A")],
                                    "Telegram": [listing(3227, "B", "Telegram")]}, 20), Health.FAILED)
        self.send.assert_called_once()

    def test_reanchor_after_peer_advance_retains_old_checkpoint(self):
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), placeholder(3227)])
        self.tick({"Rentry": rows, "FreeWebNovel.net": [listing(3227, "Later")]})
        self.assertEqual(self.state["public_checkpoint"], rows[0]["checkpoint"])
        with self.assertRaises(parsers.ParseError):
            self.pages([page(3228, "Last"), page(3227, "Wrong")])
        rows = self.pages([page(3228, "Last"), page(3227, "Later"), placeholder(3229)])
        self.tick({"Rentry": rows}, 20)
        self.assertEqual(self.state["public_checkpoint"]["anchor_chapter"], 3227)

    def test_peer_catching_up_before_due_retry_adds_verified_coverage(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.tick({"FreeWebNovel.net": [listing()]})
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"Telegram": [listing(name="Telegram")]}, 20)
        self.assertEqual(self.send.call_args.args[2].source, "Telegram, FreeWebNovel.net")
        self.assertEqual(self.state["latest_seen"], 3226)
        self.tick({"ReadNovelFull": [listing(name="ReadNovelFull")]}, 40)
        self.assertEqual(self.send.call_count, 2)

    def test_pending_merge_backoff_retry_and_delivery_separation(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.assertEqual(self.tick({"Telegram": [listing(name="Telegram")]}), Health.FAILED)
        pending = copy.deepcopy(self.state["pending_notification"])
        self.assertEqual(self.state["latest_seen"], 3225)
        self.assertIsNone(self.state["public_provenance"])
        with patch.object(monitor, "pending_due", return_value=False):
            self.assertEqual(self.tick({"FreeWebNovel.net": [listing(3227, "Later")]}, 20), Health.FAILED)
        merged = self.state["pending_notification"]
        for key in ("attempt_count", "next_retry_at", "first_pending_chapter", "created_at"):
            self.assertEqual(pending[key], merged[key])
        self.assertEqual(merged["sources"], ["Telegram", "FreeWebNovel.net"])
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            self.assertEqual(self.tick({}, 25), Health.SKIPPED)
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertEqual(self.state["public_provenance"], merged["public_provenance"])

    def test_public_advance_retains_superseded_emergency_evidence(self):
        self.state = active()
        pending = notifications.pending_from_report(
            3225, ChapterReport("Telegram", 3226, "Lantern", SITES["Telegram"].url))
        prior = dict(source="Telegram", chapter=3226, evidence_url=listing(name="Telegram")["url"])
        pending["emergency_provenance"] = prior
        self.state["pending_notification"] = pending
        self.state = validate_state(self.state)
        with patch.object(monitor, "pending_due", return_value=False):
            self.tick({"FreeWebNovel.net": [listing(3227, "Later")]})
        proof = self.state["pending_notification"]["public_provenance"]
        self.assertEqual(proof["prior_emergency"], prior)
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"FreeWebNovel.net": [listing(3228, "After")]}, 20)
        self.assertEqual(self.state["public_provenance"]["prior_emergency"], prior)
        self.send.assert_called_once()

    def test_emergency_history_and_pending_preserved_and_promoted(self):
        self.state = active()
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), placeholder(3227)])
        history = dict(source="Rentry", chapter=3226, evidence_url=rows[0]["url"], checkpoint=rows[0]["checkpoint"])
        pending = notifications.pending_from_report(3226, ChapterReport("Telegram", 3227, "Later", SITES["Telegram"].url))
        pending["emergency_provenance"] = dict(source="Telegram", chapter=3227, evidence_url=listing(3227, name="Telegram")["url"])
        self.state.update(latest_seen=3226, latest_title="Lantern", latest_url=SITES["Rentry"].url,
                          emergency_provenance=history, pending_notification=pending)
        self.state = validate_state(self.state)
        with patch.object(monitor, "pending_due", return_value=False):
            self.tick({"Rentry": []})
        self.assertEqual(self.state["pending_notification"], pending)
        self.assertEqual(self.state["emergency_provenance"], history)
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"Rentry": []}, 20)
        self.assertEqual(self.collect.call_count, 2)
        self.assertEqual(self.state["public_checkpoint"], history["checkpoint"])
        self.assertEqual(self.state["emergency_provenance"], pending["emergency_provenance"])

    def test_quarter_hours_and_authoritative_timing_are_independent(self):
        self.assertEqual(config.PUBLIC_CHECK_INTERVAL, timedelta(minutes=15))
        self.assertEqual(config.WEBNOVEL_CHECK_INTERVAL, timedelta(minutes=20))
        self.assertEqual(config.MAX_WEBNOVEL_CYCLE, 253402300799 // 1200)
        for minute in range(60):
            status = self.tick({"Rentry": []}, minute)
            self.assertEqual(status, Health.DEGRADED if minute in (0, 15, 30, 45) else Health.SKIPPED)
            self.assertEqual(monitor.webnovel_check_window_open(), minute % 20 < 8)
            self.assertEqual(self.state["public_cycle_seconds"], 900)
            self.assertEqual(self.state["public_cycle"], int(START.timestamp()) // 900 + minute // 15)
        self.assertEqual([call.args[0] for call in self.collect.call_args_list], [ENABLED] * 4)
        self.send.assert_not_called()

    def test_delayed_collection_crossing_boundary_claims_only_its_start(self):
        def cross_boundary(sites, baseline):
            self.now.return_value = START + timedelta(minutes=16)
            return {"Rentry": []}

        self.collect.side_effect = cross_boundary
        self.tick({}, 14)
        self.assertEqual(state_manager.public_cycle_boundary(self.state), START.timestamp())
        self.collect.side_effect = None
        self.assertEqual(self.tick({"Rentry": []}, 16), Health.DEGRADED)
        self.assertEqual(self.tick({}, 14), Health.FAILED)
        self.assertEqual(self.tick({}, 29), Health.SKIPPED)
        self.assertEqual(self.tick({"Rentry": []}, 59), Health.DEGRADED)
        self.assertEqual(state_manager.public_cycle_boundary(self.state), START.timestamp() + 45 * 60)
        self.assertEqual(self.collect.call_count, 3)

    def test_legacy_history_preserves_actual_boundary_and_health_until_next_scan(self):
        for start, due in ((0, 15), (20, 30), (40, 45)):
            for health in ("healthy", "degraded", "failed"):
                with self.subTest(start=start, health=health):
                    boundary = int(START.timestamp()) + 60 * start
                    legacy = dict(initialized(), mode="watch_public_sites", public_cycle=boundary // 1200,
                                  public_scan_health=health)
                    self.state = validate_state(validate_state(legacy))
                    self.collect.reset_mock()
                    self.assertEqual(self.tick({}, start - 1), Health.FAILED)
                    for minute in (start, due - 1):
                        self.assertEqual(self.tick({}, minute), Health.FAILED if health == "failed" else Health.SKIPPED)
                        self.assertEqual(state_manager.public_cycle_boundary(self.state), boundary)
                        self.assertEqual(self.state, legacy)
                    self.collect.assert_not_called()
                    self.assertEqual(self.tick({"Rentry": []}, due), Health.DEGRADED)
                    self.assertEqual(state_manager.public_cycle_boundary(self.state), START.timestamp() + due * 60)
                    self.assertTrue(state_writer.preserves_public_cycle(legacy, self.state))
                    saved = copy.deepcopy(self.state)
                    self.state = validate_state(validate_state(saved))
                    self.assertEqual(self.tick({}, due + 5), Health.SKIPPED)
                    self.assertEqual(self.state, saved)
                    self.collect.assert_called_once()

    def test_rejected_write_leaves_first_new_cycle_retryable(self):
        original = dict(initialized(), mode="watch_public_sites", public_cycle=int(START.timestamp()) // 1200,
                        public_scan_health="healthy")
        self.now.return_value = START + timedelta(minutes=15)
        self.collect.return_value = {"Rentry": []}
        with patch.object(monitor, "load_state", side_effect=lambda _: (validate_state(original), False)), \
                patch.object(monitor, "save_state", side_effect=[StateError("rejected"), None]) as save, \
                patch.object(monitor, "write_result") as write:
            with self.assertRaises(SystemExit):
                monitor.main()
            self.assertEqual(write.call_args.args[0].status, Health.FAILED)
            monitor.main()
            self.assertEqual(write.call_args.args[0].status, Health.DEGRADED)
        self.assertEqual(save.call_count, 2)
        self.assertEqual(save.call_args_list[0], save.call_args_list[1])
        self.assertEqual(self.collect.call_count, 2)
        self.send.assert_not_called()

    def test_retry_during_legacy_overlap_preserves_health_and_history(self):
        self.state.update(latest_webnovel=3226, public_cycle=int(START.timestamp()) // 1200 + 1,
                          public_scan_health="healthy", mode="watch_public_sites")
        self.state["pending_notification"] = notifications.pending_from_report(
            3225, ChapterReport("ReadNovelFull", 3226, "Lantern", SITES["ReadNovelFull"].url))
        original = copy.deepcopy(self.state)
        with patch.object(monitor, "pending_due", return_value=True):
            self.assertEqual(self.tick({}, 25), Health.SKIPPED)
        self.collect.assert_not_called()
        self.assertTrue(state_writer.preserves_public_cycle(original, self.state))
        self.assertTrue(state_writer.preserves_pending_history(original, self.state))
        self.tick({"FreeWebNovel.net": [listing()]}, 30)
        self.send.assert_called_once()

    def test_cycle_interrupted_delayed_failed_and_recovered(self):
        self.collect.side_effect = InterruptedError
        with self.assertRaises(InterruptedError):
            self.tick({}, 12)
        self.assertIsNone(self.state["public_cycle"])
        self.collect.side_effect = None
        self.assertEqual(self.tick({}, 14), Health.FAILED)
        self.assertEqual(self.tick({}, 14), Health.FAILED)
        self.assertEqual(self.tick({"Rentry": []}, 15), Health.DEGRADED)
        for minute in (19, 20, 29):
            self.assertEqual(self.tick({}, minute), Health.SKIPPED)
        self.assertEqual(self.collect.call_count, 3)
        self.assertIsNone(watchdog.latest_success([dict(status="completed", conclusion="success", monitor_result="skipped",
                                                      updated_at=START.isoformat())]))
        self.assertEqual(watchdog.monitor_completion_result(dict(monitor_result="healthy", conclusion="failure")), "failed")

    def test_cadence_specific_validation_and_authority_bounds(self):
        state = dict(self.state, public_cycle=253402300799 // 900, public_cycle_seconds=900,
                     public_scan_health="healthy", webnovel_success_cycle=config.MAX_WEBNOVEL_CYCLE)
        self.assertEqual(validate_state(state), state)
        for value in (None, False, 0, 900.0, "900", 300, 1200):
            with self.subTest(seconds=value), self.assertRaises(StateError):
                validate_state(dict(state, public_cycle_seconds=value))
        for bad in (dict(state, public_cycle=state["public_cycle"] + 1),
                    dict(state, public_cycle=None, public_scan_health=None),
                    dict(state, webnovel_success_cycle=config.MAX_WEBNOVEL_CYCLE + 1),
                    dict(self.state, public_cycle=config.MAX_WEBNOVEL_CYCLE + 1, public_scan_health="healthy")):
            with self.assertRaises(StateError):
                validate_state(bad)

    def test_writer_checks_absolute_time_and_forbids_cadence_rollback(self):
        old = dict(initialized(), mode="watch_public_sites", public_cycle=int(START.timestamp()) // 1200,
                   public_scan_health="healthy")
        new = dict(old, public_cycle=int(START.timestamp()) // 900, public_cycle_seconds=900)
        later_old = dict(old, public_cycle=old["public_cycle"] + 1)
        quarter = dict(new, public_cycle=new["public_cycle"] + 1)
        half = dict(new, public_cycle=new["public_cycle"] + 2)
        self.assertTrue(state_writer.monitor_artifact_superseded(new, old))
        self.assertFalse(state_writer.monitor_artifact_superseded(new, dict(old, public_cycle=new["public_cycle"])))
        with TemporaryDirectory() as tmp:
            current, artifact = (Path(tmp) / name for name in ("current", "artifact"))
            for before, after, leased, stale in (
                (later_old, quarter, "conflicting", "conflicting"),
                (later_old, half, "applicable", "conflicting"),
                (new, later_old, "conflicting", "conflicting"),
                (new, old, "conflicting", "superseded"),
                (old, new, "conflicting", "superseded"),
                (new, dict(new, public_scan_health="failed"), "conflicting", "conflicting"),
                (new, dict(new, mode="watch_webnovel"), "applicable", "conflicting"),
                (new, dict(old, mode="watch_webnovel"), "conflicting", "conflicting"),
            ):
                current.write_text(json.dumps(before))
                artifact.write_text(json.dumps(after))
                for base, expected in ((state_writer.sha256_file(current), leased), ("0" * 64, stale)):
                    actual = state_writer.classify_artifact(
                        "state/state.json", current, validate_state(before),
                        artifact, validate_state(after), {"base_sha256": base},
                    )
                    self.assertEqual(actual, expected)
        pending = notifications.pending_from_report(
            3225, ChapterReport("ReadNovelFull", 3226, "Lantern", SITES["ReadNovelFull"].url))
        held = validate_state(dict(old, latest_webnovel=3226,
                                   pending_notification=dict(pending, conflicted_chapters=[3226])))
        retry = validate_state(dict(new, latest_webnovel=3226, pending_notification=pending))
        self.assertFalse(state_writer.preserves_pending_history(held, retry))
        self.assertTrue(state_writer.preserves_pending_history(held, dict(retry, public_cycle=quarter["public_cycle"])))

    def test_empty_inventory_fails(self):
        with patch.object(monitor, "PUBLIC_SITES", ()):
            self.assertEqual(self.tick({}), Health.FAILED)
        self.collect.assert_not_called()
        self.assertIsNone(self.state["public_cycle"])

    def test_tamper_protection_and_writer_conflict(self):
        self.tick({"FreeWebNovel.net": [listing()]})
        for field, value in (("source", "NovelPing"), ("url", "https://freewebnovel.net/shadow-slave/chapter-3226-other.html"),
                             ("title", "Fake"), ("chapter", True), ("chapter", 3227)):
            state = copy.deepcopy(self.state)
            state["public_provenance"]["evidence"][0][field] = value
            with self.assertRaises(StateError):
                validate_state(state)
        for field, value in (("public_cycle", True), ("public_provenance", None), ("target_chapter", 3225),
                             ("public_scan_health", "skipped")):
            with self.assertRaises(StateError):
                validate_state(dict(self.state, **{field: value}))
        stale = dict(self.state, public_cycle=self.state["public_cycle"] - 1)
        self.assertFalse(state_writer.monitor_artifact_superseded(self.state, stale))
        with TemporaryDirectory() as tmp:
            current, artifact = (Path(tmp) / name for name in ("current", "artifact"))
            current.write_text(json.dumps(self.state))
            artifact.write_text(json.dumps(stale))
            for base in ("0" * 64, hashlib.sha256(current.read_bytes()).hexdigest()):
                self.assertEqual(state_writer.classify_artifact("state/state.json", current, self.state,
                                 artifact, stale, {"base_sha256": base}), "conflicting")

    def test_every_enabled_source_every_cycle_despite_failures_and_retries(self):
        self.state["public_source_failures"] = {s.name: 4 for s in ENABLED}
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.tick({"FreeWebNovel.net": [listing()]})
        with patch.object(monitor, "pending_due", return_value=True):
            self.assertEqual(self.tick({}, 20), Health.FAILED)
            self.send.side_effect = None
            self.assertEqual(self.tick({"FreeWebNovel.net": [listing()]}, 40), Health.DEGRADED)
            self.assertEqual(self.tick({}, 44), Health.SKIPPED)
            self.tick({"FreeWebNovel.net": [listing()]}, 45)
            self.tick({"FreeWebNovel.net": [listing()]}, 60)
        self.assertEqual(self.collect.call_count, 5)
        self.assertEqual([call.args[0] for call in self.collect.call_args_list], [ENABLED] * 5)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.state["latest_seen"], 3226)

    def test_ordinary_pending_migration_and_failure_does_not_change_coverage(self):
        self.state["latest_webnovel"] = 3226
        pending = notifications.pending_from_report(
            3225, ChapterReport("ReadNovelFull", 3226, "Lantern", SITES["ReadNovelFull"].url))
        self.state["pending_notification"] = copy.deepcopy(pending)
        with patch.object(monitor, "pending_due", return_value=False):
            self.tick({"FreeWebNovel.net": [listing()]})
        self.assertEqual(self.state["pending_notification"], pending)
        self.send.assert_not_called()
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"FreeWebNovel.net": [listing(3227, "Later")]}, 20)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1], 3225)
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertIsNone(self.state["pending_notification"])

    def test_reactivation_can_enter_fallback_after_four_fresh_failures(self):
        self.state = initial_state()
        self.tick({"FreeWebNovel.net": [listing()]})
        self.official.side_effect = TimeoutError
        with patch.object(monitor, "run_emergency_checks", wraps=self.original_fallback) as fallback, \
                patch.object(monitor, "check_telegram_emergency_reports",
                             return_value=[ChapterReport("Telegram", 3227, "Later", listing(3227, name="Telegram")["url"])]), \
                patch.object(monitor, "check_rentry_emergency", return_value=[]):
            for index in range(1, 5):
                self.now.return_value = START + timedelta(minutes=20 * index)
                result = RunResult()
                monitor.run_authoritative_cycle(self.state, False, result)
                self.assertEqual(self.state["webnovel_failures"], index)
                self.assertEqual(validate_state(self.state), self.state)
                self.assertEqual(fallback.call_count, int(index == 4))
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertIsNone(self.state["latest_webnovel"])
        self.send.assert_called_once()

    def test_pending_checkpoint_tampering_and_retry_link(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), placeholder(3227)])
        self.tick({"Rentry": rows})
        pending = self.state["pending_notification"]
        self.assertEqual(pending["first_chapter_link"]["url"], rows[0]["url"])
        self.assertIsNone(self.state["public_provenance"])
        # Simulate independent JSON objects, as seen by the writer.
        bad = json.loads(json.dumps(self.state))
        bad["public_checkpoint"]["digest"] = "0" * 64
        with self.assertRaises(StateError):
            validate_state(bad)
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"Rentry": []}, 20)
        self.assertIn(rows[0]["url"], notifications.notification_body(*self.send.call_args.args[1:]))
        self.assertEqual(self.state["public_provenance"], pending["public_provenance"])

    def test_reactivation_requires_fresh_confirmation_before_target(self):
        self.tick({"FreeWebNovel.net": [listing(3227, "Later")]})
        proof = self.state["public_provenance"]
        self.official.side_effect = [ChapterReport("WebNovel", n, "Official", config.WEBNOVEL_SOURCE.url)
                                    for n in (3225, 3227, 3228)]
        with patch.object(config, "OPERATING_POLICY", config.OperatingPolicy.AUTHORITATIVE), \
                patch.object(monitor, "load_state", return_value=(self.state, False)), \
                patch.object(monitor, "save_state", side_effect=validate_state), patch.object(monitor, "write_result"):
            for minute, expected in ((20, None), (40, None), (60, 3228)):
                self.now.return_value = START + timedelta(minutes=minute)
                monitor.main()
                self.assertEqual(self.state["target_chapter"], expected)
                self.assertEqual(self.state["public_provenance"], proof)
                self.assertEqual(self.state["latest_seen"], 3227)
        self.send.assert_called_once()


class SourceTests(unittest.TestCase):
    def test_real_structured_listing_and_telegram_validation(self):
        with patch.object(parsers, "fetch_html", return_value=OBSERVED):
            self.assertEqual(check_source(SITES["Novel Buddy"], Baseline(3267, None))[0]["chapter"], 3268)
        with patch.object(parsers, "fetch_html", return_value=message()):
            self.assertEqual(check_source(SITES["Telegram"], Baseline(None, None))[0]["chapter"], 3226)
        with patch.object(parsers, "fetch_html", return_value=message().replace("https://telegra.ph", "https://evil.example")):
            with self.assertRaises(parsers.ParseError):
                check_source(SITES["Telegram"], BASE)

    def test_title_only_requires_known_context_and_matching_detail(self):
        html = '<div><span>Latest chapter:</span><a href="/shadow-slave/chapter-baseline.html">Chapter Baseline</a></div>'
        for title in ("Baseline", "Other"):
            with patch.object(parsers, "fetch_html", side_effect=[html, f"<h2>Chapter {title}</h2>"]) as fetch:
                if title == "Baseline":
                    self.assertEqual(check_source(SITES["ReadNovelFull"], BASE), [])
                else:
                    with self.assertRaises(parsers.ParseError):
                        check_source(SITES["ReadNovelFull"], BASE)
                self.assertEqual(fetch.call_count, 2)
        with patch.object(parsers, "fetch_html", return_value=html), self.assertRaises(parsers.ParseError):
            check_source(SITES["ReadNovelFull"], Baseline(3225, "Other"))

    def test_no_disabled_requests_or_unanchored_discovery(self):
        with patch.object(parsers, "fetch_html") as fetch:
            for site in config.PUBLIC_SITES:
                if not site.enabled or site.name == "Rentry":
                    with self.assertRaises(parsers.ParseError):
                        check_source(site, Baseline(None, None))
            fetch.assert_not_called()

    def test_diagnostics_use_pending_public_baseline_without_writes(self):
        state = initialized()
        monitor.enter_public_mode(state)
        state["latest_webnovel"] = 3226
        state["pending_notification"] = notifications.pending_from_report(
            3225, ChapterReport("ReadNovelFull", 3226, "Lantern", SITES["ReadNovelFull"].url))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            original = json.dumps(state)
            path.write_text(original)
            self.assertEqual(diagnose_runner._baseline_snapshot(path)[0], 3226)
            with patch.object(parsers, "fetch_html", return_value=placeholder(3227)) as fetch:
                self.assertEqual(diagnose_source.diagnose_source("Rentry", state_path=path), 0)
                fetch.assert_called_once_with(SITES["Rentry"], "https://rentry.co/3227ss", allow_redirects=False)
            self.assertEqual(path.read_text(), original)

    def test_listing_rejects_contradictions_and_unsafe_higher_claims(self):
        from disabled_source_support import enable_retained_sources
        copies = enable_retained_sources(self)
        site = copies["NovelFull"]
        valid = '<a href="/shadow-slave/chapter-3226.html">Chapter 3226 Lantern</a>'
        for bad in ('<a href="/other/chapter-3227.html">Chapter 3227</a>',
                    '<a href="/shadow-slave/chapter-3227.html">Chapter 3228</a>',
                    '<a href="/shadow-slave/chapter-3227-other.html">Chapter 3227 Lantern</a>',
                    '<a href="/shadow-slave/chapter-3227.html#">Chapter 3227</a>',
                    '<a href="/shadow-slave/chapter-9999.html">Chapter 9999</a>'):
            with self.subTest(bad=bad), patch.object(parsers, "fetch_html", return_value=bad + valid):
                self.assertEqual(check_source(site, BASE)[0]["chapter"], 3226)
        for bad in ("<h1>Other Series</h1>", valid.replace("Lantern", "Incorrect")):
            with patch.object(parsers, "fetch_html", return_value=bad + valid), self.assertRaises(parsers.ParseError):
                check_source(site, BASE)
