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
NUMBERED_PREVIOUS = '<a href="/shadow-slave/chapter-3200-silver">Chapter 3200 Silver</a>'
DETAIL = '<h1>Shadow Slave - Chapter Amber</h1>'
SECRET = "PRIVATE-CONTENT"


def listing(anchors):
    return "<section><h2>Newest</h2>" + anchors + "</section>"


def html(body, status=200):
    return HtmlDocument(body, ResponseMetadata(status, SITE.allowed_hosts[0], 1))


class PublicEvidenceTests(unittest.TestCase):
    def setUp(self):
        from shadow_slave_monitor import notifications, state_manager
        for module, name in ((state_manager, "load_state"), (state_manager, "save_state"),
                             (state_manager, "save_watchdog_state"), (notifications, "send_new_chapter"),
                             (notifications, "send_watchdog")):
            self.enterContext(patch.object(module, name, side_effect=AssertionError))

    def check(self, documents, context=None, exit_code=0):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            env = {"DIAGNOSTIC_MODE": "public_release_evidence", "GITHUB_STEP_SUMMARY": str(summary),
                   **(context or {})}
            with patch.dict(os.environ, env, clear=True), redirect_stdout(io.StringIO()) as stdout, \
                    patch.object(runner.http_client, "fetch_html", side_effect=[
                        html(doc) if type(doc) is str else doc for doc in documents]) as fetch, \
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

    def test_contradictions_in_newest_and_document_fallback(self):
        for conflict in (
            NUMBERED.replace("amber", "iron").replace("Amber", "Iron"),
            NUMBERED.replace("amber", "iron"),  # URL and label disagree, so no parser candidate.
            NUMBERED_PREVIOUS.replace("3200 Silver", "3201 Amber"),
            NUMBERED.replace("3201-amber", "3199-amber").replace("3201 Amber", "3199 Amber"),
            NUMBERED.replace("amber", "amber/").replace("Amber", "Iron"),
            NUMBERED.replace("amber", "amber?" + SECRET),
            TARGET.replace("amber", "iron"),
        ):
            for doc in (listing(NUMBERED + conflict), NUMBERED + conflict):
                with self.subTest(doc=doc):
                    result, calls = self.check([doc])
                    self.assertEqual(calls, [call(SITE)])
                    self.assertIsNone(result["validated_chapter"])

    def test_equivalent_duplicates_and_consecutive_releases(self):
        duplicate = NUMBERED.replace("/shadow-slave", SITE.url).replace('amber"', 'amber/"')
        links = NUMBERED + duplicate + NUMBERED_PREVIOUS
        for doc in (listing(links), links, listing(links) + NUMBERED.replace("Amber", "Iron")):
            with self.subTest(doc=doc):
                result, calls = self.check([doc], CONTEXT)
                self.assertEqual((calls, result["validated_chapter"]), ([call(SITE)], 3201))

    def test_contradiction_scope_follows_the_section_beyond_count_limit(self):
        links = NUMBERED + "".join(f'<a href="/item-{n}">Item</a>' for n in range(11))
        conflict = NUMBERED.replace("amber", "iron")
        for boundary, expected in (("", None), ("<h3>Archive</h3>", 3201)):
            with self.subTest(boundary=boundary):
                result, _ = self.check([listing(links + boundary + conflict)])
                self.assertEqual(result["numbered_links"], 1)
                self.assertEqual(result["validated_chapter"], expected)

    def test_contradictions_after_corroboration_block_detail(self):
        for previous, conflict in (
            (PREVIOUS, PREVIOUS.replace("silver", "iron")),
            (PREVIOUS, NUMBERED_PREVIOUS.replace("silver", "iron").replace("Silver", "Iron")),
            (NUMBERED_PREVIOUS, NUMBERED_PREVIOUS.replace("silver", "iron")),
            (NUMBERED_PREVIOUS, NUMBERED_PREVIOUS.replace("3200-silver", "3199-silver")),
            (PREVIOUS, TARGET.replace("amber", "iron")),
            (PREVIOUS, NUMBERED.replace("amber", "iron").replace("Amber", "Iron")),
        ):
            with self.subTest(previous=previous, conflict=conflict):
                result, calls = self.check([listing(TARGET + previous + conflict), DETAIL], CONTEXT)
                self.assertEqual(calls, [call(SITE)])
                self.assertIsNone(result["validated_chapter"])
                self.assertNotIn("detail_transport", result)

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

    def test_hidden_or_incomplete_detail_heading(self):
        for attr in ('hidden', 'aria-hidden="true"', 'aria-hidden=" TRUE "',
                     'style="DISPLAY: none !important"', 'style="visibility: hidden"',
                     'style="opacity: 0"'):
            for detail in (DETAIL.replace("<h1>", f"<h1 {attr}>"),
                           f"<section {attr}>{DETAIL}</section>",
                           DETAIL.replace("Amber", f"<span {attr}>Amber</span>")):
                with self.subTest(detail=detail):
                    result, calls = self.check([listing(TARGET + PREVIOUS), detail], CONTEXT)
                    self.assertEqual((len(calls), result["detail_confirmation"]), (2, "rejected"))
                    self.assertIsNone(result["validated_chapter"])

    def test_detail_heading_conflicts_and_declarations(self):
        for conflict in ("<h1>Another Book</h1>", "<h1>Chapter Iron</h1>",
                         "<h1>Other - Chapter Amber</h1>", "<h1>Shadow Slave - Chapter Iron</h1>",
                         "<h1>Chapter 3200 Silver</h1>", "<h2>Chapter 3200 Silver</h2>",
                         '<meta property="og:url" content="/another">', '<base href="/another">'):
            with self.subTest(conflict=conflict):
                result, _ = self.check([listing(TARGET + PREVIOUS), DETAIL + conflict], CONTEXT)
                self.assertEqual(result["detail_confirmation"], "rejected")
                self.assertIsNone(result["validated_chapter"])

    def test_visible_detail_and_duplicate_predecessor(self):
        detail = ('<link rel="canonical" href="/shadow-slave/chapter-amber/">'
                  '<h1 aria-hidden="false">Shadow Slave - Chapter <em>Amber</em></h1>'
                  '<h2>Chapter Amber</h2>')
        links = TARGET + NUMBERED_PREVIOUS + NUMBERED_PREVIOUS.replace('silver"', 'silver/"')
        result, calls = self.check([html(listing(links)), html(detail)], CONTEXT)
        self.assertEqual(calls, [call(SITE), call(SITE, SITE.url + "/chapter-amber", allow_redirects=False)])
        self.assertEqual((result["http_status"], result["detail_transport"]["http_status"],
                          result["validated_chapter"]), (200, 200, 3201))

    def test_only_200_documents_can_supply_evidence(self):
        for status in (101, 201, 204, 206, 301, 302, 304, 307, 403, 503, SECRET):
            for detail in (False, True):
                with self.subTest(status=status, detail=detail):
                    doc = html((DETAIL if detail else listing(NUMBERED)) + SECRET, status)
                    documents = [listing(TARGET + PREVIOUS), doc] if detail else [doc]
                    result, calls = self.check(documents, CONTEXT)
                    self.assertEqual(len(calls), 2 if detail else 1)
                    transport = result["detail_transport"] if detail else result
                    self.assertEqual(transport["http_status"], "unavailable" if status == SECRET else status)
                    self.assertEqual(transport["category"], "HTTP_POLICY_ERROR")
                    self.assertEqual(transport["classification"], "unexpected_http_status")
                    self.assertFalse(transport["http_completed"])
                    self.assertIsNone(transport["challenge_indicators"])
                    self.assertIsNone(result.get("validated_chapter"))
                    if detail:
                        self.assertEqual((result["context_aware"], result["http_status"],
                                          result["detail_confirmation"]), ("accepted", 200, "transport_failure"))
                    else:
                        self.assertEqual(result["outcome"], "transport_failure")
                        self.assertNotIn("context_free", result)

    def test_redirect_without_location_through_bounded_transport(self):
        response = requests.Response()
        response.url = SITE.url
        response.status_code = 302
        response.headers["Content-Type"] = "text/html"
        response._content = (listing(NUMBERED) + SECRET).encode()
        response._content_consumed = True
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(requests.Session, "get", return_value=response) as get, \
                patch.object(runner, "challenge_suspected", side_effect=AssertionError):
            result = runner.diagnose_public_release()["sources"][0]
        get.assert_called_once()
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual((result["http_status"], result["category"], result["outcome"]),
                         (302, "HTTP_POLICY_ERROR", "transport_failure"))
        self.assertNotIn(SECRET, json.dumps(result))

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
