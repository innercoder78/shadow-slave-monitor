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
from shadow_slave_monitor.public_evidence import SITES
from shadow_slave_monitor.public_scan import Baseline, check_source, collect
from shadow_slave_monitor.state_manager import StateError, initial_state, validate_state
from test_emergency_fallback import START, active, initialized, message
from test_state_writer import state_writer
from test_structured_releases import OBSERVED
from test_targeted_public_source import page, placeholder

ENABLED = tuple(SITES.values())
BASE = Baseline(3225, "Baseline")


def listing(number=3226, title="Lantern", name="FreeWebNovel"):
    urls = {
        "Telegram": f"https://t.me/shadow_slave_fastes/{number}",
        "FreeWebNovel": f"https://freewebnovel.com/novel/shadow-slave/chapter-{number}",
        "NovelFull": f"https://novelfull.com/shadow-slave/chapter-{number}.html",
    }
    return dict(source=name, chapter=number, title=title, url=urls[name])


def together(barrier, site, baseline):
    barrier.wait(timeout=20)
    return [site.name, baseline.chapter]


def blocked(event, site, baseline):
    if site.name == "Telegram":
        event.wait(60)
    elif site.name == "NovelFull":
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
        "FreeWebNovel": '<a href="/novel/shadow-slave/chapter-3268">Chapter 3268: Crossroads</a>',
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
        self.assertEqual(len(ENABLED), 8)
        for size in (8, 9, 20):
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
        sites = [SITES[n] for n in ("Telegram", "FreeWebNovel", "NovelFull")]
        result = collect(sites, BASE, timeout=3, check=partial(blocked, event))
        self.assertEqual(result, {"FreeWebNovel": [listing()]})
        self.assertFalse(multiprocessing.active_children())

    def test_slower_higher_priority_worker_and_pending_wait_for_complete_collection(self):
        sites = (SITES["Telegram"], SITES["FreeWebNovel"])
        barrier = self.context.Barrier(2)
        done = self.context.Event()
        release = self.context.Event()
        state = initialized()
        state["pending_notification"] = notifications.pending_from_report(
            3225, ChapterReport("NovelFull", 3226, "Lantern", SITES["NovelFull"].url))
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
        self.assertEqual(send.call_args.args[2].source, "Telegram, FreeWebNovel")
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
        self.tick({"FreeWebNovel": [listing()]}, 21)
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
        self.tick({"FreeWebNovel": [listing()]}, 20)
        self.send.assert_called_once()
        self.assertEqual(self.state["latest_webnovel"], 3225)

    def test_ordinary_gap_does_not_claim_unverified_intermediate(self):
        self.tick({"NovelFull": [listing(3227, "Later", "NovelFull")],
                   "Telegram": [listing(3224, "Earlier", "Telegram")]})
        body = notifications.notification_body(*self.send.call_args.args[1:])
        self.assertIn("advanced by 2", body)
        self.assertIn("NovelFull (3227)", body)
        self.assertNotIn("3226", body)
        self.assertNotIn("Telegram", body)

    def test_ordered_tie_formatting_and_deduplication(self):
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), placeholder(3227)])
        self.tick({"Rentry": rows, "FreeWebNovel": [listing(title="LANTERN!")],
                   "Telegram": [listing(name="Telegram")] * 2})
        self.send.assert_called_once()
        report = self.send.call_args.args[2]
        self.assertEqual(report.source, "Telegram, FreeWebNovel, Rentry")
        self.assertIn("https://rentry.co/3226ss", notifications.notification_body(3225, report))

    def pages(self, pages):
        with patch.object(parsers, "fetch_html", side_effect=pages):
            return check_source(SITES["Rentry"], Baseline.from_state(self.state))

    def test_distinct_endpoints_and_accurate_coverage(self):
        rows = self.pages([page(3226, "Lantern"), page(3225, "Baseline"), page(3227, "Later"), placeholder(3228)])
        self.tick({"Rentry": rows, "Telegram": [listing(name="Telegram")], "FreeWebNovel": [listing(3227, "Later")]})
        self.send.assert_called_once()
        body = notifications.notification_body(*self.send.call_args.args[1:])
        for text in ("Telegram (3226)", "FreeWebNovel (3227)", "Rentry (3226, 3227)", "https://rentry.co/3226ss"):
            self.assertIn(text, body)
        self.assertNotIn("3227ss", body)
        self.assertEqual(self.state["latest_seen"], 3227)

    def test_hard_jump_boundary_even_with_agreement_and_invalid_high(self):
        for name in ("NovelFull", "Telegram"):
            self.assertEqual(self.tick({name: [listing(3251, name=name)]}), Health.FAILED)
            self.state = initialized()
        self.tick({name: [listing(3251, name=name)] for name in ("NovelFull", "Telegram")})
        self.send.assert_not_called()
        self.tick({"FreeWebNovel": [dict(listing(3240), url="https://example.com"), listing(3250)],
                   "Telegram": [listing(3251, name="Telegram")]}, 20)
        self.assertEqual(self.state["latest_seen"], 3250)

    def test_conflict_rejects_dependent_chain_but_preserves_lower_release(self):
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), page(3227, "Later"), page(3228, "Last"), placeholder(3229)])
        self.tick({"Rentry": rows, "Telegram": [listing(3227, "Different", "Telegram")]})
        self.assertEqual(self.state["latest_seen"], 3226)
        self.assertEqual(self.state["public_checkpoint"]["chapter"], 3226)
        self.assertEqual(self.tick({"FreeWebNovel": [listing(3227, "A")],
                                    "Telegram": [listing(3227, "B", "Telegram")]}, 20), Health.FAILED)
        self.send.assert_called_once()

    def test_reanchor_after_peer_advance_retains_old_checkpoint(self):
        rows = self.pages([page(3226, "Lantern", "Shadow Slave"), placeholder(3227)])
        self.tick({"Rentry": rows, "FreeWebNovel": [listing(3227, "Later")]})
        self.assertEqual(self.state["public_checkpoint"], rows[0]["checkpoint"])
        with self.assertRaises(parsers.ParseError):
            self.pages([page(3228, "Last"), page(3227, "Wrong")])
        rows = self.pages([page(3228, "Last"), page(3227, "Later"), placeholder(3229)])
        self.tick({"Rentry": rows}, 20)
        self.assertEqual(self.state["public_checkpoint"]["anchor_chapter"], 3227)

    def test_peer_catching_up_before_due_retry_adds_verified_coverage(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.tick({"FreeWebNovel": [listing()]})
        self.send.side_effect = None
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"Telegram": [listing(name="Telegram")]}, 20)
        self.assertEqual(self.send.call_args.args[2].source, "Telegram, FreeWebNovel")
        self.assertEqual(self.state["latest_seen"], 3226)
        self.tick({"NovelFull": [listing(name="NovelFull")]}, 40)
        self.assertEqual(self.send.call_count, 2)

    def test_pending_merge_backoff_retry_and_delivery_separation(self):
        self.send.side_effect = notifications.NotificationDeliveryError("timeout")
        self.assertEqual(self.tick({"Telegram": [listing(name="Telegram")]}), Health.FAILED)
        pending = copy.deepcopy(self.state["pending_notification"])
        self.assertEqual(self.state["latest_seen"], 3225)
        self.assertIsNone(self.state["public_provenance"])
        with patch.object(monitor, "pending_due", return_value=False):
            self.assertEqual(self.tick({"FreeWebNovel": [listing(3227, "Later")]}, 20), Health.FAILED)
        merged = self.state["pending_notification"]
        for key in ("attempt_count", "next_retry_at", "first_pending_chapter", "created_at"):
            self.assertEqual(pending[key], merged[key])
        self.assertEqual(merged["sources"], ["Telegram", "FreeWebNovel"])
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
            self.tick({"FreeWebNovel": [listing(3227, "Later")]})
        proof = self.state["pending_notification"]["public_provenance"]
        self.assertEqual(proof["prior_emergency"], prior)
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"FreeWebNovel": [listing(3228, "After")]}, 20)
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

    def test_cycle_interrupted_delayed_failed_and_recovered(self):
        self.collect.side_effect = InterruptedError
        with self.assertRaises(InterruptedError):
            self.tick({}, 12)
        self.assertIsNone(self.state["public_cycle"])
        self.collect.side_effect = None
        self.assertEqual(self.tick({}, 19), Health.FAILED)
        self.assertEqual(self.tick({}, 19), Health.FAILED)
        self.assertEqual(self.tick({"Rentry": []}, 20), Health.DEGRADED)
        self.assertEqual(self.tick({}, 29), Health.SKIPPED)
        self.assertEqual(self.collect.call_count, 3)
        self.assertIsNone(watchdog.latest_success([dict(status="completed", conclusion="success", monitor_result="skipped",
                                                      updated_at=START.isoformat())]))
        self.assertEqual(watchdog.monitor_completion_result(dict(monitor_result="healthy", conclusion="failure")), "failed")

    def test_empty_inventory_fails(self):
        with patch.object(monitor, "PUBLIC_SITES", ()):
            self.assertEqual(self.tick({}), Health.FAILED)
        self.collect.assert_not_called()
        self.assertIsNone(self.state["public_cycle"])

    def test_tamper_protection_and_writer_conflict(self):
        self.tick({"FreeWebNovel": [listing()]})
        for field, value in (("source", "NovelPing"), ("url", "https://freewebnovel.com/novel/other/chapter-3226"),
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
        self.tick({"FreeWebNovel": [listing()]})
        with patch.object(monitor, "pending_due", return_value=True):
            self.assertEqual(self.tick({}, 20), Health.FAILED)
            self.send.side_effect = None
            self.assertEqual(self.tick({"FreeWebNovel": [listing()]}, 40), Health.DEGRADED)
            self.tick({}, 45)
            self.tick({"FreeWebNovel": [listing()]}, 60)
        self.assertEqual(self.collect.call_count, 4)
        self.assertEqual([call.args[0] for call in self.collect.call_args_list], [ENABLED] * 4)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.state["latest_seen"], 3226)

    def test_ordinary_pending_migration_and_failure_does_not_change_coverage(self):
        self.state["latest_webnovel"] = 3226
        pending = notifications.pending_from_report(
            3225, ChapterReport("NovelFull", 3226, "Lantern", SITES["NovelFull"].url))
        self.state["pending_notification"] = copy.deepcopy(pending)
        with patch.object(monitor, "pending_due", return_value=False):
            self.tick({"FreeWebNovel": [listing()]})
        self.assertEqual(self.state["pending_notification"], pending)
        self.send.assert_not_called()
        with patch.object(monitor, "pending_due", return_value=True):
            self.tick({"FreeWebNovel": [listing(3227, "Later")]}, 20)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1], 3225)
        self.assertEqual(self.state["latest_seen"], 3227)
        self.assertIsNone(self.state["pending_notification"])

    def test_reactivation_can_enter_fallback_after_four_fresh_failures(self):
        self.state = initial_state()
        self.tick({"FreeWebNovel": [listing()]})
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
        self.tick({"FreeWebNovel": [listing(3227, "Later")]})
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
            3225, ChapterReport("NovelFull", 3226, "Lantern", SITES["NovelFull"].url))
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
        site = SITES["NovelFull"]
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
