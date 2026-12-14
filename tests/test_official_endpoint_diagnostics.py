"""Synthetic listings and mocked HTTP responses for the isolated endpoint mode."""
from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

import requests

from shadow_slave_monitor import diagnose_runner as diagnostic, official_evidence, parsers
from test_runner_diagnostics import PRIVATE, response

BOOK = official_evidence.BOOK_URL
CATALOG = BOOK + "/catalog"


def listing(chapter=3268, title="Private Title", book=BOOK):
    return (f'<head><link rel="canonical" href="{book}"></head><div><b>Latest Release</b>'
            f'<a href="{book}/release_123">Chapter {chapter}: {title}</a></div>')


class OfficialAccessTests(unittest.TestCase):
    def setUp(self):
        self.get = self.enterContext(patch("requests.Session.get"))
        self.sleep = self.enterContext(patch("shadow_slave_monitor.http_client.time.sleep"))
        for target in ("shadow_slave_monitor.diagnose_runner._baseline_snapshot",
                       "shadow_slave_monitor.state_manager.load_state",
                       "shadow_slave_monitor.state_manager.save_state",
                       "shadow_slave_monitor.notifications.send_new_chapter",
                       "requests.sessions.Session.request"):
            guard = self.enterContext(patch(target, side_effect=AssertionError("unexpected side effect")))
            self.addCleanup(guard.assert_not_called)
        self.enterContext(patch.dict(os.environ, DIAGNOSTIC_MODE="webnovel_access", GITHUB_STEP_SUMMARY=""))

    def observe(self, catalog, main):
        self.get.side_effect = [catalog, main]
        self.get.reset_mock()
        outcome = diagnostic.diagnose_official_access()
        self.assertEqual([c.args[0] for c in self.get.call_args_list], [CATALOG, BOOK])
        self.assertEqual([s["endpoint"] for s in outcome["sources"]], ["catalog", "main_book"])
        for forbidden in (PRIVATE, "Private Title", "<div>", "https://", "192.0.2.1"):
            self.assertNotIn(forbidden, json.dumps(outcome))
        return outcome["comparison"], outcome["sources"]

    def test_denials_are_independent_and_never_retried(self):
        for c, m in ((403, 403), (403, 200), (200, 403)):
            with self.subTest(c=c, m=m):
                comparison, sources = self.observe(response(listing(), c), response(listing(), m, url=BOOK))
                self.assertEqual(comparison, "unavailable")
                for status, item in zip((c, m), sources):
                    self.assertEqual((item["http_status"], item["attempts"], item["final_host"]),
                                     (status, 1, "www.webnovel.com"))
                    self.assertEqual(item["http_completed"], status == 200)
                    self.assertEqual(item["chapter"], 3268 if status == 200 else None)
                    self.assertEqual(item["parser_category"], "accepted" if status == 200 else "not_run")
        self.sleep.assert_not_called()

    def test_comparison_uses_number_and_full_normalized_title(self):
        for chapter, title, expected in ((3268, "PRIVATE   TITLE", "agreement"),
                                         (3269, "Private Title", "disagreement"),
                                         (3268, "Private Other", "disagreement")):
            result, sources = self.observe(response(listing()), response(listing(chapter, title)))
            self.assertEqual(result, expected)
            self.assertTrue(all(s["book_identity"] == "verified" for s in sources))

    def test_corroboration_boundaries(self):
        wrong = BOOK.replace("22196546206090805", "123")
        for html, identity, parser in (
            (listing(book=wrong), "mismatch", "accepted"),
            (listing().replace(BOOK + "/release", wrong + "/release"), "verified", "accepted"),
            (listing().split("</head>", 1)[1], "unverified", "accepted"),
            (listing().replace("<div>", '<div class="user-reviews">'), "verified", "accepted"),
            (listing().replace("<a ", "<a hidden "), "verified", "accepted"),
            (listing().replace("<a ", "<h2>Reviews</h2><a "), "verified", "accepted"),
            (listing().replace("</div>", '<a href="/other">Chapter 3269: Other</a></div>'), "verified", "accepted"),
            ("Latest Release: 3268 entries, 403 reviews", "unverified", "rejected"),
        ):
            comparison, (item, _) = self.observe(response(html), response(listing()))
            self.assertEqual((item["chapter"], item["book_identity"], item["parser_category"], comparison),
                             (None, identity, parser, "unavailable"))

    def test_challenge_indicators_and_redirects(self):
        denied = response(status=403)
        denied.headers["cf-mitigated"] = "challenge"
        challenge = response('<title>Checking your browser</title><div id="challenge-form"></div>')
        _, sources = self.observe(denied, challenge)
        self.assertTrue(all(s["challenge_indicators"] for s in sources))
        self.assertEqual(sources[1]["failure_reason"], "challenge_page_suspected")
        redirect = response(status=302)
        redirect.is_redirect = True
        redirect.headers["Location"] = "https://192.0.2.1/private"
        bad_type = response()
        bad_type.headers["Content-Type"] = "application/pdf"
        _, sources = self.observe(redirect, bad_type)
        self.assertEqual([s["policy_rejection"] for s in sources], ["redirect_not_allowed", "unexpected_content_type"])
        redirect.iter_content.assert_not_called()
        bad_type.iter_content.assert_not_called()

    def test_retry_limits(self):
        for failure, expected in ((requests.Timeout(PRIVATE), "timeout"),
                                  (requests.exceptions.SSLError(PRIVATE), "tls_certificate_or_handshake_error"),
                                  (response(status=503), "server_error")):
            self.get.reset_mock()
            self.get.side_effect = [failure] * 3 + [response(listing())]
            outcome = diagnostic.diagnose_official_access()
            first, second = outcome["sources"]
            self.assertEqual((first["classification"], first["attempts"], second["chapter"]), (expected, 3, 3268))
            self.assertEqual([c.args[0] for c in self.get.call_args_list], [CATALOG] * 3 + [BOOK])

    def test_invalid_catalog_configuration_fails_before_fetch(self):
        with patch.object(diagnostic, "WEBNOVEL_SOURCE", url="https://192.0.2.1"), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(diagnostic.main(), 2)
        self.get.assert_not_called()
        self.assertIn("unexpected_catalog_endpoint", output.getvalue())
        self.assertNotIn("192.0.2.1", output.getvalue())

    def test_exit_codes_and_sanitized_internal_failure(self):
        self.get.side_effect = [response(status=403), response(status=403)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(diagnostic.main(), 0)
        self.get.side_effect = [response(listing()), response(listing())]
        with patch.object(parsers, "parse_webnovel_latest", side_effect=[RuntimeError(PRIVATE),
                          parsers.parse_webnovel_latest(listing())]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(diagnostic.main(), 2)
        self.assertIn('"chapter": 3268', output.getvalue())
        self.assertNotIn(PRIVATE, output.getvalue())
        self.get.reset_mock()
        with patch.dict(os.environ, DIAGNOSTIC_MODE=PRIVATE), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(diagnostic.main(), 2)
        self.get.assert_not_called()
        self.assertNotIn(PRIVATE, output.getvalue())
