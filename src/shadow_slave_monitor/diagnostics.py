"""Bounded, controlled diagnostics for untrusted public source responses."""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup
import requests

from shadow_slave_monitor.config import SourceConfig

HTTP_POLICY_CODES = {
    "non_https_url": "HTTP_UNSAFE_REDIRECT",
    "redirect_host_not_allowed": "HTTP_UNSAFE_REDIRECT",
    "missing_redirect_location": "HTTP_UNSAFE_REDIRECT",
    "redirect_limit": "HTTP_UNSAFE_REDIRECT",
    "redirect_not_allowed": "HTTP_UNSAFE_REDIRECT",
    "noncanonical_chapter_url": "HTTP_UNSAFE_REDIRECT",
    "unexpected_content_type": "HTTP_UNSUPPORTED_CONTENT_TYPE",
    "response_too_large": "HTTP_RESPONSE_TOO_LARGE",
}
PARSE_CODES = {
    "authority_parser_failure": "PARSE_OTHER",
    "chapter_data_invalid": "PARSE_CHAPTER_INVALID",
    "chapter_data_missing": "PARSE_NO_CHAPTER_LINKS",
    "chapter_candidates_ambiguous": "PARSE_AMBIGUOUS_CHAPTER",
    "invalid_checkpoint_binding": "PARSE_CHAPTER_MISMATCH",
    "historical_fingerprint_mismatch": "PARSE_CHAPTER_MISMATCH",
    "fresh_continuity_missing_baseline_title": "PARSE_CHAPTER_MISMATCH",
    "fresh_continuity_hidden_navigation": "PARSE_CHAPTER_MISMATCH",
    "fresh_continuity_title_conflict": "PARSE_CHAPTER_MISMATCH",
    "continuity_predecessor_missing": "PARSE_CHAPTER_MISMATCH",
    "reciprocal_navigation_missing": "PARSE_CHAPTER_MISMATCH",
    "series_identity_mismatch": "PARSE_CHAPTER_MISMATCH",
    "chapter_heading_conflict": "PARSE_CHAPTER_MISMATCH",
    "chapter_page_confirmation_failed": "PARSE_CHAPTER_MISMATCH",
    "WebNovel parsed chapter is outside the trusted range": "PARSE_CHAPTER_INVALID",
    "chapter heading contained contradictory numeric evidence": "PARSE_CHAPTER_MISMATCH",
    "chapter heading did not confirm expected target title": "PARSE_CHAPTER_MISMATCH",
    "Could not find WebNovel Latest Release chapter in catalog page.": "PARSE_NO_CHAPTER_LINKS",
}
COUNTER_NAMES = frozenset({
    "links_inspected", "series_path_links", "canonical_chapter_links", "invalid_chapters",
    "challenge_indicators",
})
MAX_COUNTER = 9999


def bounded_counters(counters: dict[str, int] | None) -> dict[str, int]:
    return {
        key: max(0, min(value, MAX_COUNTER))
        for key, value in (counters or {}).items()
        if key in COUNTER_NAMES and isinstance(value, int)
    }


def safe_host(value: str | None) -> str | None:
    """Accept only bounded DNS hostnames, never a URL or arbitrary attribute."""
    if not isinstance(value, str) or len(value) > 253:
        return None
    value = value.casefold()
    return value if re.fullmatch(r"[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?", value) else None


def host_from_url(url: str) -> str | None:
    try:
        return safe_host(urlparse(url).hostname)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ResponseMetadata:
    status: int
    host: str | None
    attempts: int


class HtmlDocument(str):
    """A string with transport metadata; plain-string parser mocks still work."""

    metadata: ResponseMetadata

    def __new__(cls, html: str, metadata: ResponseMetadata) -> HtmlDocument:
        instance = super().__new__(cls, html)
        instance.metadata = metadata
        return instance


def challenge_suspected(soup: BeautifulSoup) -> bool:
    """Require a challenge-specific DOM marker plus an interstitial heading."""
    headings = [node.get_text(" ", strip=True).casefold() for node in soup.find_all(["title", "h1"])]
    interstitial = any(text in {
        "just a moment...", "just a moment…", "checking your browser",
        "verify you are human", "attention required! | cloudflare",
    } for text in headings)
    marker = soup.find(id="challenge-form") is not None or soup.find(id="cf-challenge-running") is not None
    return bool(interstitial and marker)


def parser_code(reason: str) -> str:
    if reason.startswith("Could not find any chapter links on "):
        return "PARSE_NO_CHAPTER_LINKS"
    return PARSE_CODES.get(reason, "PARSE_OTHER")


def diagnostic_summary(source: SourceConfig, exc: BaseException) -> str:
    """Render allowlisted fields only; exception text and page attributes stay private."""
    # Resolve exception classes at call time to avoid the parser/HTTP import cycle.
    from shadow_slave_monitor.http_client import HttpFetchError
    from shadow_slave_monitor.parsers import ParseError

    reason, stage, code = "unexpected_internal_error", "internal", "CHECK_INTERNAL_ERROR"
    status = None
    if isinstance(exc, requests.Timeout):
        code, stage, reason = "NETWORK_TIMEOUT", "network", "timeout"
    elif isinstance(exc, requests.exceptions.SSLError):
        code, stage, reason = "TLS_ERROR", "network", "tls_certificate_or_handshake_error"
    elif isinstance(exc, requests.ConnectionError):
        code, stage, reason = "NETWORK_CONNECTION_ERROR", "network", "connection_error"
    elif isinstance(exc, requests.HTTPError):
        if exc.response is not None:
            status = exc.response.status_code
        code = f"HTTP_{status}" if type(status) is int and 100 <= status <= 599 else "HTTP_ERROR"
        stage, reason = "http", "http_access_denied" if status == 403 else "http_status_failure"
        if status == 429:
            reason = "rate_limited"
        elif type(status) is int and 500 <= status <= 599:
            reason = "server_error"
    elif isinstance(exc, requests.RequestException):
        code, stage, reason = "NETWORK_REQUEST_ERROR", "network", "request_error"
    elif isinstance(exc, HttpFetchError):
        reason = exc.reason if exc.reason in HTTP_POLICY_CODES else "http_policy_error"
        code, stage = HTTP_POLICY_CODES.get(reason, "HTTP_POLICY_ERROR"), "response"
    elif isinstance(exc, ParseError):
        reason, stage = "unclassified_failure", "parse"
        raw_reason = exc.reason
        if isinstance(raw_reason, str):
            code = parser_code(raw_reason)
            if raw_reason in PARSE_CODES:
                reason = raw_reason
            elif code == "PARSE_NO_CHAPTER_LINKS":
                reason = "no_trustworthy_chapter_links"
        if code == "PARSE_NO_CHAPTER_LINKS" and getattr(exc, "code", None) == "PARSE_CHAPTER_INVALID":
            code, reason = "PARSE_CHAPTER_INVALID", "chapter_outside_trusted_range"
        if code in {"PARSE_CHAPTER_MISMATCH", "PARSE_CHAPTER_INVALID", "PARSE_AMBIGUOUS_CHAPTER"}:
            stage = "chapter_validation"
        if code == "PARSE_NO_CHAPTER_LINKS" and getattr(exc, "challenge", False) is True:
            code, reason = "PAGE_CHALLENGE_SUSPECTED", "recognizable_challenge_indicators"
    if status is None:
        status = getattr(exc, "status", None)
    fields = [f"source={source.name!r}", f"code={code}", f"stage={stage}"]
    if type(status) is int and 100 <= status <= 599:
        fields.append(f"status={status}")
    # A rejected redirect's arbitrary hostname is not suitable for public logs.
    host = safe_host(getattr(exc, "host", None))
    if host is None and isinstance(exc, requests.RequestException):
        if exc.response is not None:
            host = host_from_url(exc.response.url)
        if host is None and exc.request is not None:
            host = host_from_url(exc.request.url)
    if host in {h.casefold() for h in source.allowed_hosts}:
        fields.append(f"host={host}")
    attempts = getattr(exc, "attempts", None)
    if type(attempts) is int and 0 <= attempts <= MAX_COUNTER:
        fields.append(f"attempts={attempts}")
    fields.append(f"reason={reason!r}")
    fields.extend(f"{key}={value}" for key, value in sorted(bounded_counters(getattr(exc, "counters", None)).items()))
    return "Source check failed: " + " ".join(fields)
