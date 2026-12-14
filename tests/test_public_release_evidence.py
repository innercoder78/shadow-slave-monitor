"""All HTML and chapter context here are synthetic, including the detail pages."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

import requests

from shadow_slave_monitor import diagnose_runner as runner
from shadow_slave_monitor.diagnostics import HtmlDocument, ResponseMetadata
from shadow_slave_monitor.http_client import HttpFetchError

SITE = next(site for site in runner.PUBLIC_SITES if site.name == "Novel Buddy")
BASELINE = {"DIAGNOSTIC_HISTORICAL_CHAPTER": "3200", "DIAGNOSTIC_HISTORICAL_TITLE": "Silver"}
CONTEXT = {**BASELINE, "DIAGNOSTIC_TARGET_CHAPTER": "3201", "DIAGNOSTIC_TARGET_TITLE": "Amber"}
TARGET = '<a href="/shadow-slave/chapter-amber">Chapter Amber <span>2 hours ago</span></a>'
PREVIOUS = '<a href="/shadow-slave/chapter-silver">Chapter Silver</a>'
NUMBERED = '<a href="/shadow-slave/chapter-3201-amber">Chapter 3201 Amber</a>'
DETAIL = '<h1>Shadow Slave - Chapter Amber</h1>'
SECRET = "PRIVATE-CONTENT"


def listing(anchors):
    return "<section><h2>Newest</h2>" + anchors + "</section>"


def html(body):
    return HtmlDocument(body, ResponseMetadata(200, SITE.allowed_hosts[0], 1))


class PublicEvidenceTests(unittest.TestCase):
    def check(self, documents, context=None, exit_code=0):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            env = {"DIAGNOSTIC_MODE": "public_release_evidence", "GITHUB_STEP_SUMMARY": str(summary),
                   **(context or {})}
            with patch.dict(os.environ, env, clear=True), redirect_stdout(io.StringIO()) as stdout, \
                    patch.object(runner.http_client, "fetch_html", side_effect=[
                        html(doc) if isinstance(doc, str) else doc for doc in documents]) as fetch, \
                    patch.object(runner, "_baseline_snapshot", side_effect=AssertionError), \
                    patch.object(requests.Session, "request", side_effect=AssertionError):
                self.assertEqual(runner.main(), exit_code)
            output = stdout.getvalue()
            self.assertNotIn(SECRET, output)
            if summary.exists():
                rendered = summary.read_text()
                self.assertNotIn(SECRET, rendered)
                self.assertNotIn(SITE.url, rendered)
                data = json.loads(rendered.split("```json\n")[1].split("\n```")[0])
            else:
                data = {}
            return (data.get("sources") or [data])[0], fetch.call_args_list

    def test_numbered_and_title_only_without_context(self):
        numbered, calls = self.check([listing(NUMBERED)])
        self.assertEqual(calls, [call(SITE)])
        self.assertEqual((numbered["validated_chapter"], numbered["context_free"]), (3201, "accepted"))
        title, calls = self.check([listing(TARGET + PREVIOUS)])
        self.assertEqual(calls, [call(SITE)])
        self.assertEqual(title["outcome"], "insufficient_context")
        self.assertTrue(title["missing_verification_context"])
        self.assertEqual((title["title_only_links"], title["visible_release_labels"],
                          title["normalized_timestamps"], title["agreeing_labels"]), (2, 2, 1, 2))

    def test_historical_match_and_consecutive_target(self):
        result, calls = self.check([listing(PREVIOUS)], BASELINE)
        self.assertEqual((calls, result["validated_chapter"]), ([call(SITE)], 3200))
        result, calls = self.check([listing(TARGET + PREVIOUS), DETAIL], CONTEXT)
        self.assertEqual(calls, [call(SITE), call(SITE, SITE.url + "/chapter-amber", allow_redirects=False)])
        self.assertEqual((result["context_free"], result["context_aware"], result["predecessor"],
                          result["detail_confirmation"], result["validated_chapter"]),
                         ("insufficient_context", "accepted", "verified", "confirmed", 3201))

    def test_missing_and_contradictory_predecessor(self):
        for previous, expected in (("", "missing"), (NUMBERED, "contradictory_or_invalid"),
                                   (PREVIOUS.replace("silver", "iron"), "contradictory_or_invalid")):
            with self.subTest(expected=expected):
                result, calls = self.check([listing(TARGET + previous)], CONTEXT)
                self.assertEqual((result["predecessor"], calls), (expected, [call(SITE)]))
                self.assertIsNone(result["validated_chapter"])

    def test_number_title_identity_and_url_conflicts(self):
        for doc in (listing(NUMBERED.replace("3201", "3202")), listing(NUMBERED.replace("Amber", "Silver")),
                    listing(TARGET.replace("/shadow-slave", "/another") + PREVIOUS),
                    listing(NUMBERED) + "<h1>Another Book</h1>",
                    NUMBERED + NUMBERED.replace("3201 Amber", "3202 Amber"),
                    listing(NUMBERED) + '<link rel="canonical" href="/another">',
                    listing(NUMBERED.replace("chapter-3201-amber", "chapter-3201-amber?private")),
                    listing(NUMBERED.replace("Chapter 3201 Amber", "different release")),
                    NUMBERED + NUMBERED.replace("amber", "silver").replace("Amber", "Silver")):
            with self.subTest(doc=doc):
                result, calls = self.check([doc], CONTEXT)
                self.assertIsNone(result["validated_chapter"])
                self.assertEqual(calls, [call(SITE)])

    def test_missing_changed_and_malformed_sections(self):
        for doc, present, accepted in ((NUMBERED, False, True), (TARGET, False, False),
                                       (listing("<p>Chapter Amber</p>"), True, False),
                                       (listing(NUMBERED) * 2, True, False),
                                       (listing(TARGET.replace("href=", "hidden href=")), True, False)):
            result, calls = self.check([doc])
            self.assertEqual(calls, [call(SITE)])
            self.assertEqual((result["newest_present"], bool(result["validated_chapter"])), (present, accepted))
            if "<p>" in doc:
                self.assertEqual(result["unlinked_release_labels_on_page"], 1)

    def test_detail_rejections_preserve_listing_results(self):
        for detail, expected in ((DETAIL.replace("Shadow Slave", "Other"), "rejected"),
                                 (DETAIL.replace("Amber", SECRET), "rejected"),
                                 (DETAIL + '<link rel="canonical" href="/another">', "rejected"),
                                 (HttpFetchError("redirect_not_allowed"), "transport_failure"),
                                 (requests.Timeout(SECRET), "transport_failure")):
            result, calls = self.check([listing(TARGET + PREVIOUS), detail], CONTEXT)
            self.assertEqual((len(calls), result["http_status"], result["detail_confirmation"]),
                             (2, 200, expected))
            self.assertEqual(result["context_aware"], "accepted")
            self.assertIsNone(result["validated_chapter"])

    def test_source_and_internal_failures(self):
        response = requests.Response()
        response.status_code = 403
        response.headers["cf-mitigated"] = "challenge"
        for failure, expected in ((requests.HTTPError(SECRET, response=response), "access_denied"),
                                  (requests.Timeout(SECRET), "timeout")):
            result, calls = self.check([failure])
            self.assertEqual((result["classification"], calls), (expected, [call(SITE)]))
            self.assertFalse(result["http_completed"])
        challenge = '<title>Checking your browser</title><form id="challenge-form"></form>'
        result, calls = self.check([challenge + SECRET])
        self.assertEqual((result["outcome"], calls), ("challenge", [call(SITE)]))
        self.check([RuntimeError(SECRET)], exit_code=2)

    def test_state_and_notification_isolation(self):
        from shadow_slave_monitor import notifications, state_manager
        for module, name in ((state_manager, "load_state"), (state_manager, "save_state"),
                             (state_manager, "save_watchdog_state"), (notifications, "send_new_chapter"),
                             (notifications, "send_watchdog")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError))
        result, calls = self.check([listing(TARGET + PREVIOUS), DETAIL], CONTEXT)
        self.assertEqual((result["validated_chapter"], len(calls)), (3201, 2))

    def test_invalid_context_precedes_requests(self):
        for context in ({"DIAGNOSTIC_TARGET_CHAPTER": "1"}, {"DIAGNOSTIC_HISTORICAL_TITLE": SECRET},
                        {**CONTEXT, "DIAGNOSTIC_TARGET_CHAPTER": "3202"},
                        {**BASELINE, "DIAGNOSTIC_HISTORICAL_CHAPTER": "10001"},
                        {**CONTEXT, "DIAGNOSTIC_TARGET_TITLE": " silver "},
                        {**BASELINE, "DIAGNOSTIC_HISTORICAL_TITLE": "one\ntwo"}):
            result, calls = self.check([], context, exit_code=2)
            self.assertEqual((result["setup_error"], calls), ("invalid_release_context", []))
