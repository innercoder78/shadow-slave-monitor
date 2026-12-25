"""Chapter source parsers."""
from __future__ import annotations

import hashlib
import logging
import json
from dataclasses import dataclass, replace
from contextvars import ContextVar
from functools import wraps
import re
import unicodedata
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup, Comment
import requests

from shadow_slave_monitor.config import MAX_CHAPTER, MIN_CHAPTER, TITLE_MAX_LENGTH, WEBNOVEL_CATALOG_URL, PUBLIC_SITES, SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT, SourceConfig
from shadow_slave_monitor.http_client import HttpFetchError, fetch_html, fetch_json, safe_exception_category
from shadow_slave_monitor.public_evidence import listing_path, slug_matches, title_key, valid_evidence, valid_title
from shadow_slave_monitor.models import ChapterReport, VerifiedEmergencyReport
from shadow_slave_monitor.emergency import RENTRY_EMERGENCY_LIMIT, valid_checkpoint, telegram_emergency_evidence_url
from shadow_slave_monitor.diagnostics import HtmlDocument, ResponseMetadata, bounded_counters, challenge_suspected, diagnostic_summary, parser_code

class ParseError(RuntimeError):
    """A parser failure with a controlled, log-safe reason."""

    def __init__(self, reason: str, *, counters: dict[str, int] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.code = parser_code(reason)
        self.counters = bounded_counters(counters)


# Each source check has its own context, including concurrent monitor workers.
_response_metadata: ContextVar[ResponseMetadata | None] = ContextVar("response_metadata", default=None)


def _fetch_source_html(site: SourceConfig, url: str | None = None, *, allow_redirects: bool = True) -> str:
    # Clear the previous page before an attempted fetch to avoid stale statuses.
    _response_metadata.set(None)
    if not allow_redirects:
        html = fetch_html(site, url, allow_redirects=False)
    else:
        html = fetch_html(site) if url is None else fetch_html(site, url)
    if isinstance(html, HtmlDocument):
        _response_metadata.set(html.metadata)
    return html


def _with_response_diagnostics(check):
    @wraps(check)
    def wrapped(site, *args, **kwargs):
        token = _response_metadata.set(None)
        try:
            return check(site, *args, **kwargs)
        except Exception as exc:
            metadata = _response_metadata.get()
            if metadata is not None:
                exc.status = metadata.status
                exc.host = metadata.host
                exc.attempts = metadata.attempts
            raise
        finally:
            _response_metadata.reset(token)
    return wrapped


def chapter_validity_category(value: Any) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if not isinstance(value, int):
        return "non_integer"
    if value < MIN_CHAPTER:
        return "below_minimum"
    if value > MAX_CHAPTER:
        return "above_maximum"
    return None

def valid_parsed_chapter(value: Any, source: str) -> int | None:
    category = chapter_validity_category(value)
    if category is not None:
        logging.warning("Discarding invalid parsed chapter from %s: category=%s", source or "unknown", category)
        return None
    return value

def filter_public_candidates(candidates: list[ChapterReport], source: str) -> list[ChapterReport]:
    valid: list[ChapterReport] = []
    for candidate in candidates:
        chapter = valid_parsed_chapter(candidate.chapter, source)
        if chapter is None:
            continue
        valid.append(candidate)
    return valid

def require_valid_webnovel_report(report: ChapterReport) -> ChapterReport:
    if (not isinstance(report, ChapterReport) or report.source != "WebNovel"
            or valid_parsed_chapter(report.chapter, "WebNovel") is None):
        raise ParseError("WebNovel parsed chapter is outside the trusted range")
    return report

def clean_title(title: str | None) -> str | None:
    if not title:
        return None
    title = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", title)
    title = re.sub(r"\s+", " ", title).strip(" :-–—\t\r\n")
    if len(title) > TITLE_MAX_LENGTH:
        title = title[:TITLE_MAX_LENGTH].rstrip()
    return title or None
def clean_ssnovel_title(title: str | None) -> str | None:
    title = clean_title(title)
    if not title:
        return None
    title = re.split(r"\s+\d{3,5}\s+", title, maxsplit=1)[0]
    return clean_title(title)


def parse_chapter_text(text: str) -> tuple[int, str | None] | None:
    patterns = [
        r"\bChapter\s+(\d{1,5})\b\s*[:\-–—]?\s*([^\n\r|]*)",
        r"\bCh(?:apter)?\.?\s*(\d{1,5})\b\s*[:\-–—]?\s*([^\n\r|]*)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1)), clean_title(match.group(2))
    return None


def parse_bare_chapter_text(text: str) -> tuple[int, str | None] | None:
    """Parse SSNovel-style chapter rows such as "2986 A Memory Most Dreadful"."""
    normalized = re.sub(r"\s+", " ", text).strip()
    if re.search(r"\b(from|to)\s+chapter\b", normalized, flags=re.IGNORECASE):
        return None

    match = re.match(r"^(\d{3,5})\s+(.+)$", normalized)
    if not match:
        return None

    title = clean_title(match.group(2))
    if not title:
        return None
    if title.casefold() == "latest":
        return int(match.group(1)), None
    if is_non_chapter_title(title):
        return None
    return int(match.group(1)), title


def is_ssnovel_non_chapter_title(title: str | None) -> bool:
    if not title:
        return True
    normalized = re.sub(r"\s+", " ", title).strip().casefold()
    if is_non_chapter_title(normalized):
        return True
    return bool(
        re.fullmatch(r"chapters?", normalized)
        or re.fullmatch(r"\d+\s*(?:/|of)\s*\d+", normalized)
        or re.fullmatch(r"\d+(?:\.\d+)?\s*(?:k|m)?\s*(?:words?|views?|comments?|ratings?|votes?)", normalized)
        or re.fullmatch(r"(?:last\s+checked|updated|update|timer|page|pages?|read|latest).*", normalized)
        or re.fullmatch(r"(?:\d+\s+)?(?:seconds?|minutes?|hours?|days?)\b.*", normalized)
    )


def parse_ssnovel_leading_chapter_text(text: str) -> tuple[int, str | None] | None:
    """Parse SSNovel chapter rows, preferring the leading row number over embedded text."""
    normalized = re.sub(r"\s+", " ", text).strip()
    if re.search(r"\b(from|to)\s+chapter\b", normalized, flags=re.IGNORECASE):
        return None
    if re.match(r"^\d{1,5}\s*(?:-|–|—|to)\s*\d{1,5}\b", normalized, flags=re.IGNORECASE):
        return None

    match = re.match(r"^(\d{3,5})\s+(.+)$", normalized)
    if not match:
        return None

    title = clean_ssnovel_title(match.group(2))
    if is_ssnovel_non_chapter_title(title):
        return None
    return int(match.group(1)), title


def is_non_chapter_title(title: str | None) -> bool:
    if not title:
        return False
    normalized = re.sub(r"\s+", " ", title).strip().casefold()
    ui_words = (
        "chapter",
        "latest",
        "read",
        "comments",
        "comment",
        "views",
        "view",
        "rating",
        "ratings",
        "votes",
        "vote",
        "words",
        "word",
        "pages",
        "page",
        "seconds",
        "minutes",
        "hours",
        "days",
        "ago",
        "next",
        "previous",
    )
    return normalized in ui_words or bool(re.fullmatch(r"[\d\W_]+", normalized))


def parse_chapter_from_href(href: str) -> int | None:
    lowered = href.casefold()
    if "shadow-slave" not in lowered:
        return None
    patterns = [
        r"(?:chapter|chap|ch)[\-/_.]?(\d{1,5})\b",
        r"/(\d{3,5})(?:[\-/_.][a-z0-9]|$)",
    ]
    for pattern in patterns:
        match = re.search(pattern, lowered)
        if match:
            return int(match.group(1))
    return None


def chapter_candidate_from_anchor(
    anchor: Any, base_url: str, allow_bare_text: bool = False, require_shadow_href: bool = False
) -> ChapterReport | None:
    text = anchor.get_text(" ", strip=True)
    href = anchor.get("href")
    if not href:
        return None

    parsed = parse_chapter_text(text)
    if not parsed and allow_bare_text:
        parsed = parse_bare_chapter_text(text)

    href_chapter = parse_chapter_from_href(href)
    if require_shadow_href and href_chapter is None:
        return None
    if not parsed and href_chapter is not None:
        parsed = href_chapter, None
    if not parsed:
        return None

    chapter, title = parsed
    if href_chapter is not None and href_chapter != chapter:
        return None
    return ChapterReport("", chapter, title, urljoin(base_url, href))


def ssnovel_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    text = anchor.get_text(" ", strip=True)
    href = anchor.get("href")
    if not href:
        return None

    parsed = parse_ssnovel_leading_chapter_text(text)
    if not parsed:
        return None

    chapter, title = parsed
    return ChapterReport("", chapter, title, urljoin(base_url, href))


def ssnovel_candidates_from_text(text: str, base_url: str) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        parsed = parse_ssnovel_leading_chapter_text(line)
        if parsed:
            chapter, title = parsed
            candidates.append(ChapterReport("", chapter, title, base_url))
    for index, line in enumerate(lines[:-1]):
        if not re.fullmatch(r"\d{3,5}", line):
            continue
        parsed = parse_ssnovel_leading_chapter_text(f"{line} {lines[index + 1]}")
        if parsed:
            chapter, title = parsed
            candidates.append(ChapterReport("", chapter, title, base_url))
    return candidates


def parse_ssnovel_candidates(soup: BeautifulSoup, base_url: str) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    seen: set[tuple[int, str]] = set()

    for anchor in soup.find_all("a"):
        candidate = ssnovel_candidate_from_anchor(anchor, base_url)
        if not candidate:
            continue
        key = (candidate.chapter, candidate.url)
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)

    for node in soup.find_all(["article", "li", "tr", "div", "p"]):
        text = node.get_text(" ", strip=True)
        if len(text) > 200:
            continue
        parsed = parse_ssnovel_leading_chapter_text(text)
        if not parsed:
            continue
        chapter, title = parsed
        link = node.find("a", href=True)
        url = urljoin(base_url, link["href"]) if link else base_url
        key = (chapter, url)
        if key not in seen:
            seen.add(key)
            candidates.append(ChapterReport("", chapter, title, url))

    for candidate in ssnovel_candidates_from_text(soup.get_text("\n", strip=True), base_url):
        key = (candidate.chapter, candidate.url)
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)

    return candidates


def chapter_candidates_from_text(text: str, base_url: str, allow_bare_text: bool = False) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    for line in [line.strip() for line in text.splitlines() if line.strip()]:
        parsed = parse_chapter_text(line)
        if not parsed and allow_bare_text:
            parsed = parse_bare_chapter_text(line)
        if parsed:
            chapter, title = parsed
            if title and is_non_chapter_title(title):
                continue
            candidates.append(ChapterReport("", chapter, title, base_url))
    return candidates


def find_section_nodes(soup: BeautifulSoup, heading_pattern: str) -> list[Any]:
    matches = soup.find_all(string=re.compile(heading_pattern, re.IGNORECASE))
    nodes: list[Any] = []
    for text_node in matches:
        element = text_node.parent
        if not element:
            continue

        nodes.append(element)
        nodes.extend(element.find_next_siblings(limit=1))

        parent = element.parent
        if parent and getattr(parent, "name", None) not in {"body", "html", "[document]"}:
            nodes.append(parent)
            nodes.extend(parent.find_next_siblings(limit=1))
    return nodes


def candidates_from_nodes(nodes: list[Any], base_url: str, allow_bare_text: bool = False) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    seen: set[tuple[int, str]] = set()
    for node in nodes:
        for anchor in node.find_all("a"):
            candidate = chapter_candidate_from_anchor(anchor, base_url, allow_bare_text)
            if not candidate:
                continue
            key = (candidate.chapter, candidate.url)
            if key not in seen:
                seen.add(key)
                candidates.append(candidate)
        for candidate in chapter_candidates_from_text(node.get_text("\n", strip=True), base_url, allow_bare_text):
            key = (candidate.chapter, candidate.url)
            if key not in seen:
                seen.add(key)
                candidates.append(candidate)
    return candidates


def chikari_candidate_from_href(href: str, base_url: str) -> ChapterReport | None:
    if not isinstance(href, str):
        return None
    try:
        url = urljoin(base_url, href)
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or hostname not in {"chikari.moe", "www.chikari.moe"}
        or parsed.netloc != hostname
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        return None

    match = re.fullmatch(r"/novels/shadow-slave/(\d{1,5})/?", parsed.path)
    if not match:
        return None
    return ChapterReport("", int(match.group(1)), None, url)


def parse_chikari_candidates(soup: BeautifulSoup, base_url: str) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    seen: set[tuple[int, str]] = set()
    for anchor in soup.find_all("a", href=True):
        candidate = chikari_candidate_from_href(anchor["href"], base_url)
        if candidate:
            key = (candidate.chapter, candidate.url)
            if key not in seen:
                seen.add(key)
                candidates.append(candidate)

    return candidates


def _chikari_application_shell(soup: BeautifulSoup) -> bool:
    """Recognize the observed unloaded app, without treating it as chapter evidence."""
    return bool(
        soup.select_one("body[data-sveltekit-preload-data]")
        and any(re.search(r"/_app/immutable/entry/start\.[a-zA-Z0-9_-]+\.js", script.string or "")
                for script in soup.find_all("script"))
    )


def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _fetch_source_json(site: SourceConfig, url: str) -> Any:
    _response_metadata.set(None)
    document = fetch_json(site, url)
    if isinstance(document, HtmlDocument):
        _response_metadata.set(document.metadata)
    try:
        return json.loads(document, object_pairs_hook=_unique_json_fields)
    except (ValueError, TypeError):
        raise ParseError("chapter_data_invalid") from None


def _chikari_api_candidates(site: SourceConfig) -> list[ChapterReport]:
    """Use only the public app's series identity and chapter-record endpoints."""
    identity = _fetch_source_json(site, "https://chikari.moe/api/series/shadow-slave")
    if (not isinstance(identity, dict) or identity.get("slug") != "shadow-slave"
            or identity.get("title") != "Shadow Slave" or identity.get("type") != "oel"):
        raise ParseError("series_identity_mismatch")
    data = _fetch_source_json(site, "https://chikari.moe/api/novels/shadow-slave/chapters")
    if (not isinstance(data, dict) or not isinstance(data.get("items"), list)
            or type(data.get("offset")) is not int or data["offset"] != 0
            or type(data.get("limit")) is not int or data["limit"] != 100):
        raise ParseError("chapter_data_invalid")
    # The observed default response is one descending page of at most 100
    # chapter records. Counts and pagination metadata never establish a chapter.
    items = data["items"]
    if not items:
        raise ParseError("chapter_data_missing")
    if len(items) > 100:
        raise ParseError("chapter_data_invalid")
    candidates: list[ChapterReport] = []
    seen: set[int] = set()
    for item in items:
        if not isinstance(item, dict) or item.get("lang") != "en":
            raise ParseError("chapter_data_invalid")
        number = item.get("number")
        # The API serializes chapter numbers as integral floats (e.g. 3210.0).
        if type(number) is float and number.is_integer():
            number = int(number)
        if chapter_validity_category(number) is not None or number in seen:
            raise ParseError("chapter_data_invalid")
        candidate = chikari_candidate_from_href(f"/novels/shadow-slave/{number}", site.url)
        if not candidate:
            raise ParseError("chapter_data_invalid")
        seen.add(number)
        candidates.append(ChapterReport("", number, _chikari_api_title(item.get("title"), number), candidate.url))
    # Fail closed if the endpoint stops returning the observed descending order.
    if [c.chapter for c in candidates] != sorted(seen, reverse=True):
        raise ParseError("chapter_data_invalid")
    return candidates


def _chikari_api_title(value: Any, chapter: int) -> str | None:
    """Strip only a leading chapter label that agrees with numeric API evidence."""
    if not isinstance(value, str):
        return None
    title = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    title = re.sub(r"\s+", " ", title).strip()
    prefix = re.match(r"^Chapter\s+([0-9]{1,5})(?=$|\s|[:\-–—])", title, re.IGNORECASE)
    if prefix and int(prefix.group(1)) == chapter:
        title = title[prefix.end():].lstrip()
        title = re.sub(r"^[:\-–—]\s*", "", title, count=1)
    # Unlike clean_title, retain punctuation belonging to the actual title.
    return title[:TITLE_MAX_LENGTH].rstrip() or None


def _verify_chikari_api_chapter(site: SourceConfig, candidate: ChapterReport) -> ChapterReport:
    """Confirm only the selected record using the public reader's detail response."""
    data = _fetch_source_json(
        site, f"https://chikari.moe/api/novels/shadow-slave/chapters/{candidate.chapter}/read",
    )
    if not isinstance(data, dict):
        raise ParseError("chapter_data_invalid")
    number = data.get("number")
    if type(number) is float and number.is_integer():
        number = int(number)
    if (chapter_validity_category(number) is not None or number != candidate.chapter
            or data.get("novel_slug") != "shadow-slave" or data.get("novel_title") != "Shadow Slave"
            or data.get("lang") != "en"):
        raise ParseError("chapter_page_confirmation_failed")
    if (data.get("locked") is not False or not isinstance(data.get("body"), str)
            or not data["body"].strip()):
        raise ParseError("chapter_data_missing")
    title = _chikari_api_title(data.get("title"), number) or candidate.title
    return ChapterReport("", number, title, candidate.url)


def parse_chikari_chapter_title(html: str, chapter: int) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    pattern = re.compile(rf"^\s*Chapter\s+({chapter})\b\s*[:\-–—]?\s*(.*?)\s*$", re.IGNORECASE)
    for tag_name in ("h1", "h2", "title"):
        for heading in soup.find_all(tag_name):
            match = pattern.fullmatch(heading.get_text(" ", strip=True))
            if not match:
                continue
            title_text = match.group(2)
            if tag_name == "title":
                title_text = re.sub(
                    r"\s*(?:·|-|\|)\s*chikari\.moe\s*$",
                    "",
                    title_text,
                    flags=re.IGNORECASE,
                )
            title = clean_title(title_text)
            if title and not is_non_chapter_title(title):
                return title
    return None


def _listing_chapter_link(
    href: Any, base_url: str, hosts: tuple[str, ...], path_pattern: str,
) -> tuple[str, re.Match[str]] | None:
    # Check raw syntax before urljoin can erase controls, empty delimiters or dot segments.
    if not isinstance(href, str) or len(href) > 2048 or not re.fullmatch(
        r"(?:https://[a-z0-9.-]+/|/)?[a-z0-9-]+(?:/[a-z0-9-]+)*/?", href, re.I | re.ASCII,
    ):
        return None
    url = urljoin(base_url, href)
    parsed = urlparse(url)
    path = re.fullmatch(path_pattern, parsed.path, re.I | re.ASCII)
    if parsed.scheme != "https" or parsed.netloc.casefold() not in hosts or not path:
        return None
    return url, path


_NOVEL_BUDDY_TIME = re.compile(
    r"(?:^|\s+)(?:about\s+)?\d+\s+(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)\s+ago"
    r"(?:\s+\d+)?\s*$", re.I,
)
_NOVEL_BUDDY_HOSTS = ("novelbuddy.me", "www.novelbuddy.me")
_NOVEL_BUDDY_ID = r"[a-z0-9]+"
_NOVEL_BUDDY_OLD_LISTING = r"/shadow-slave/?"
_NOVEL_BUDDY_TITLES_LISTING = rf"/titles/{_NOVEL_BUDDY_ID}-shadow-slave/?"
_NOVEL_BUDDY_OLD_NUMBERED = r"/shadow-slave/chapter-([0-9]{1,5})-([a-z0-9]+(?:-[a-z0-9]+)*)/?"
_NOVEL_BUDDY_TITLES_NUMBERED = (
    rf"/titles/{_NOVEL_BUDDY_ID}-shadow-slave/{_NOVEL_BUDDY_ID}-chapter-([0-9]{{1,5}})-([a-z0-9]+(?:-[a-z0-9]+)*)/?"
)
_NOVEL_BUDDY_OLD_NUMBERED_STRICT = r"/shadow-slave/chapter-([1-9][0-9]{0,4})-([a-z0-9]+(?:-[a-z0-9]+)*)"
_NOVEL_BUDDY_TITLES_NUMBERED_STRICT = (
    rf"/titles/{_NOVEL_BUDDY_ID}-shadow-slave/{_NOVEL_BUDDY_ID}-chapter-([1-9][0-9]{{0,4}})-([a-z0-9]+(?:-[a-z0-9]+)*)"
)
_NOVEL_BUDDY_OLD_TITLED = r"/shadow-slave/chapter-([a-z]+(?:-[a-z]+)*)/?"
_NOVEL_BUDDY_TITLES_TITLED = (
    rf"/titles/{_NOVEL_BUDDY_ID}-shadow-slave/{_NOVEL_BUDDY_ID}-chapter-([a-z]+(?:-[a-z]+)*)/?"
)


def _novel_buddy_link(href: Any, base_url: str, *patterns: str) -> tuple[str, re.Match[str]] | None:
    for pattern in patterns:
        link = _listing_chapter_link(href, base_url, _NOVEL_BUDDY_HOSTS, pattern)
        if link:
            return link
    return None


def _novel_buddy_listing_path(path: str) -> bool:
    return bool(re.fullmatch(_NOVEL_BUDDY_OLD_LISTING, path, re.I | re.ASCII)
                or re.fullmatch(_NOVEL_BUDDY_TITLES_LISTING, path, re.I | re.ASCII))


def _novel_buddy_series_id(path: str) -> str | None:
    match = re.fullmatch(rf"/titles/({_NOVEL_BUDDY_ID})-shadow-slave(?:/.*)?/?", path, re.I | re.ASCII)
    return match[1].casefold() if match else None


def _novel_buddy_chapter_path_ok(path: str, chapter: int, title: str) -> bool:
    slug = _title_slug(title)
    normalized = path.rstrip("/")
    if normalized.casefold() == f"/shadow-slave/chapter-{chapter}-{slug}":
        return True
    return bool(re.fullmatch(
        rf"/titles/{_NOVEL_BUDDY_ID}-shadow-slave/{_NOVEL_BUDDY_ID}-chapter-{chapter}-{re.escape(slug)}",
        normalized, re.I | re.ASCII,
    ))


def parse_novel_buddy_chapter_text(text: str) -> tuple[int, str | None] | None:
    normalized = _NOVEL_BUDDY_TIME.sub("", re.sub(r"\s+", " ", text).strip())
    match = re.fullmatch(
        r"(?:Chapter|Ch\.)\s*([0-9]{1,5})(?:\s*[:\-–—]\s*(.*)|\s+(.+))?", normalized, re.I,
    )
    if not match:
        return None
    title = clean_title(match[2] or match[3])
    return int(match[1]), None if is_non_chapter_title(title) else title


def novel_buddy_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    link = _novel_buddy_link(anchor.get("href"), base_url,
                             _NOVEL_BUDDY_OLD_NUMBERED, _NOVEL_BUDDY_TITLES_NUMBERED)
    if not link:
        return None
    url, path = link
    chapter = int(path[1])
    if chapter_validity_category(chapter) is not None:
        return None
    text = anchor.get_text(" ", strip=True)
    parsed = parse_novel_buddy_chapter_text(text)
    if not parsed:
        # A missing label can use the canonical number. An explicit chapter
        # label must corroborate the link, even when it supplies only a title.
        if re.search(r"\b(?:Chapter(?=\b|\d)|Ch\.)", text, re.I):
            title = _title_only_label(_NOVEL_BUDDY_TIME.sub("", text))
            if not title or _title_slug(title) != path[2].casefold():
                return None
            return ChapterReport("", chapter, title, url)
        return ChapterReport("", chapter, None, url)
    number, title = parsed
    if number != chapter or (title and _title_slug(title) != path[2].casefold()):
        return None
    return ChapterReport("", chapter, title, url)


def _novel_buddy_title_candidate(anchor: Any, base_url: str) -> tuple[str, str] | None:
    link = _novel_buddy_link(anchor.get("href"), base_url,
                             _NOVEL_BUDDY_OLD_TITLED, _NOVEL_BUDDY_TITLES_TITLED)
    if not link:
        return None
    url, path = link
    title = _title_only_label(_NOVEL_BUDDY_TIME.sub("", anchor.get_text(" ", strip=True)))
    if not title or _title_slug(title) != path[1].casefold():
        return None
    return title, url


def _novel_buddy_visible(tag: Any) -> bool:
    return _inactive_visible(tag) and all(
        node.get("aria-hidden", "").strip().casefold() != "true"
        and not node.has_attr("inert")
        and not {"hidden", "d-none", "invisible", "sr-only", "visually-hidden"}.intersection(node.get("class", ()))
        and not re.search(r"(?:^|;)\s*(?:opacity\s*:\s*0(?:\.0+)?%?|visibility\s*:\s*collapse)"
                          r"\s*(?:!important\s*)?(?:;|$)", node.get("style", ""), re.I)
        for node in (tag, *tag.parents)
    )


def _novel_buddy_text(tag: Any) -> str:
    return " ".join(word for text in tag.strings if _novel_buddy_visible(text.parent)
                    for word in text.split())


def _novel_buddy_declarations(soup: BeautifulSoup, base_url: str, expected_url: str) -> bool:
    declarations = [tag.get("href") for tag in soup.select('link[rel~="canonical"]')]
    declarations.extend(tag.get("content") for tag in soup.select('meta[property="og:url"]'))
    expected_path = urlparse(expected_url).path
    listing_identity = expected_url == base_url or _novel_buddy_listing_path(expected_path)
    path = re.escape(expected_path.rstrip("/")) + "/?"
    for value in declarations:
        if expected_url == base_url and isinstance(value, str):
            value = value.removesuffix("?utm_source=chatgpt.com")
        if listing_identity and isinstance(value, str):
            cleaned = value.removesuffix("?utm_source=chatgpt.com")
            for listing_pattern in (_NOVEL_BUDDY_OLD_LISTING, _NOVEL_BUDDY_TITLES_LISTING):
                if _listing_chapter_link(cleaned, base_url, _NOVEL_BUDDY_HOSTS, listing_pattern):
                    break
            else:
                listing_pattern = None
            if listing_pattern:
                continue
        if not _listing_chapter_link(value, base_url, _NOVEL_BUDDY_HOSTS, path):
            return False
    return not soup.find("base", href=True)


@dataclass(frozen=True)
class _NovelBuddyRow:
    report: ChapterReport | None
    # Keep independent claims even when the three fields disagree.
    numbers: set[int]
    slugs: set[str]
    numbered_link: bool
    visible_label: bool


def _novel_buddy_row(item: Any, base_url: str, *, public_scan=False) -> _NovelBuddyRow | None:
    anchors = item.find_all("a")
    visible_link = _public_visible if public_scan else _novel_buddy_visible
    visible = [a for a in anchors if visible_link(a)]
    if anchors and not visible:
        return None
    labels = [tag for tag in item.select("[data-chapter-name]") if _novel_buddy_visible(tag)]
    numbers, slugs = set(), set()
    # A missing attribute cannot establish a chapter, but a visible conflicting
    # label in its place must still veto the selected release.
    texts = [_novel_buddy_text(tag) for tag in labels]
    if not labels:
        texts = [str(t).strip() for t in item.strings if not t.find_parent("button")
                 and _novel_buddy_visible(t.parent) and re.match(r"^\s*(?:Chapter|Ch\.)", t, re.I)]
    for text in texts:
        numbers.update(int(n) for n in re.findall(r"\b(?:Chapter|Ch\.)\s*([0-9]{1,5})\b", text, re.I))
        parsed = parse_chapter_text(text)
        title = parsed[1] if parsed else _title_only_label(text)
        if title:
            slugs.add(_title_slug(title))

    for tag in visible:
        # Even an unsafe destination can contradict a trusted release.
        href = tag.get("href", "")
        if match := re.search(r"/chapter-([0-9]{1,5})\b", href, re.I):
            numbers.add(int(match[1]))
        if match := re.search(r"/chapter-(?:[0-9]{1,5}-)?([a-z0-9-]+)", href, re.I):
            slugs.add(match[1].casefold())
        column = tag.find(recursive=False)
        position = _novel_buddy_text(column) if column else ""
        if re.fullmatch(r"[0-9]{1,5}", position):
            numbers.add(int(position))

    if len(visible) != 1:
        return _NovelBuddyRow(None, numbers, slugs, False, bool(labels))
    anchor = visible[0]
    column = anchor.find(recursive=False)
    link = _novel_buddy_link(anchor.get("href"), base_url,
                             _NOVEL_BUDDY_OLD_NUMBERED_STRICT, _NOVEL_BUDDY_TITLES_NUMBERED_STRICT)
    label = labels[0] if len(labels) == 1 else None
    report = None
    if (link and anchor.parent is item and anchor.get("data-chapter-row") == "true"
            and column and column.name == "span" and not column.find("button")
            and label and label.name == "span" and label.get("data-chapter-name") == "true"
            and label.find_parent("a") is anchor and not label.find_parent("button")
            and not label.find("button")
            and (not public_scan or (_public_text(column) == _novel_buddy_text(column)
                                     and _public_text(label) == texts[0]))):
        numbered = _inactive_label(texts[0], "Novel Buddy")
        if numbered and numbered[1]:
            chapter, title = numbered
            if (numbers == {chapter} and _novel_buddy_text(column) == str(chapter)
                    and _novel_buddy_chapter_path_ok(urlparse(link[0]).path, chapter, title)):
                report = ChapterReport("", chapter, title, link[0])
    return _NovelBuddyRow(report, numbers, slugs, bool(link), bool(labels))


@dataclass(frozen=True)
class _NovelBuddyListing:
    rows: list[_NovelBuddyRow]
    identity: bool = False
    newest: bool = False

    def latest(
        self, target: int | None = None, target_title: str | None = None,
        previous: int | None = None, previous_title: str | None = None,
    ) -> ChapterReport | None:
        if not self.identity or not self.newest or not self.rows:
            return None
        first = self.rows[0].report
        if not first:
            return None  # Never promote the next row over a broken first release.
        protected = {first.chapter, target}
        titles = {_title_slug(first.title): first.chapter}
        if target is not None and target_title:
            titles[_title_slug(target_title)] = target
        if first.chapter == previous and previous_title:
            if _normalized_title(first.title) != _normalized_title(previous_title):
                return None
        last = None
        for row in self.rows:
            report = row.report
            if not report:
                if protected.intersection(row.numbers) or row.slugs.intersection(titles):
                    return None
                continue
            if last is not None and report.chapter >= last:
                return None
            last = report.chapter
            if titles.get(_title_slug(report.title), report.chapter) != report.chapter:
                return None
            if (report.chapter == target and target_title
                    and _normalized_title(target_title) != _normalized_title(report.title)):
                return None
        return first


def _novel_buddy_listing(
    soup: BeautifulSoup, base_url: str, *, public_scan=False,
) -> _NovelBuddyListing | None:
    """None means legacy markup. An invalid structured listing must stay rejected."""
    tabs = [button for button in soup.select("section button") if _novel_buddy_visible(button)
            and any(_novel_buddy_text(span) == "Chapters" for span in button.find_all("span", recursive=False))]
    if not tabs and not soup.select_one('[data-chapter-row], [data-chapter-name], section [aria-label="Sort order"]'):
        return None
    if len(tabs) != 1 or tabs[0].get("aria-pressed") != "true":
        return _NovelBuddyListing([])
    section = tabs[0].find_parent("section")

    def scoped(selector):
        return [tag for tag in section.select(selector)
                if tag.find_parent("section") is section and _novel_buddy_visible(tag)]

    groups = scoped('[role="group"][aria-label="Sort order"]')
    markers = scoped('[data-chapter-row], [data-chapter-name]')
    if len(groups) != 1 or not markers:
        return _NovelBuddyListing([])
    group, listing = groups[0], markers[0].find_parent("ul")
    if (not listing or listing.find_parent("section") is not section
            or any(tag.find_parent("ul") is not listing for tag in markers)
            or any(tag.name != "li" and _novel_buddy_visible(tag)
                   for tag in listing.find_all(recursive=False))):
        return _NovelBuddyListing([])
    controls = [(_novel_buddy_text(button), button.get("aria-pressed"))
                for button in group.find_all("button") if _novel_buddy_visible(button)]
    newest = (len(controls) == 2 and set(controls) == {("Newest", "true"), ("Oldest", "false")}
              and not any(_novel_buddy_text(button).split()[:1] == ["Reviews"]
                          for button in scoped('button[aria-pressed="true"]')))
    headings = [_novel_buddy_text(h) for h in soup.find_all("h1") if _novel_buddy_visible(h)]
    identity = (headings == ["Shadow Slave"]
                and bool(_novel_buddy_link(base_url, base_url, _NOVEL_BUDDY_OLD_LISTING, _NOVEL_BUDDY_TITLES_LISTING))
                and _novel_buddy_declarations(soup, base_url, base_url))
    rows = [row for item in listing.find_all("li", recursive=False)
            if _novel_buddy_visible(item) and (row := _novel_buddy_row(item, base_url, public_scan=public_scan))]
    series_ids = {
        series_id for row in rows if row.report
        for series_id in [_novel_buddy_series_id(urlparse(row.report.url).path)] if series_id
    }
    declared_ids = set()
    for tag in soup.select('link[rel~="canonical"], meta[property="og:url"]'):
        value = tag.get("href" if tag.name == "link" else "content", "")
        if isinstance(value, str):
            series_id = _novel_buddy_series_id(urlparse(urljoin(base_url, value.split("?", 1)[0])).path)
            if series_id:
                declared_ids.add(series_id)
    if len(series_ids) > 1 or len(declared_ids) > 1 or (series_ids and declared_ids and series_ids != declared_ids):
        identity = False
    return _NovelBuddyListing(rows, identity, newest)


def parse_novel_buddy_candidates(
    soup: BeautifulSoup, base_url: str,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    listing = _novel_buddy_listing(soup, base_url)
    if listing is not None:
        report = listing.latest(expected_chapter, expected_title, previous_chapter, previous_title)
        return [report] if report else []

    def numbered(anchor: Any) -> ChapterReport | None:
        report = novel_buddy_candidate_from_anchor(anchor, base_url)
        if report:
            for number, title in ((expected_chapter, expected_title), (previous_chapter, previous_title)):
                if report.chapter == number and title:
                    slug = f"chapter-{number}-{_title_slug(title)}"
                    path = urlparse(report.url).path.rstrip("/").casefold()
                    if (not (path.endswith("/" + slug) or path.endswith("-" + slug))
                            or (report.title and _normalized_title(report.title) != _normalized_title(title))):
                        return None
        return report

    present, anchors = _semantic_section_anchors(soup, r"^\s*Newest\s*$")
    if not present:
        return [candidate for anchor in soup.find_all("a", href=True) if (candidate := numbered(anchor))]
    if not anchors:
        return []
    first_numeric = numbered(anchors[0])
    if first_numeric:
        return [first_numeric]
    first = _novel_buddy_title_candidate(anchors[0], base_url)
    if not first:
        return []
    chapter = _trusted_title_chapter(first[0], expected_chapter, expected_title,
                                     previous_chapter, previous_title)
    if (chapter is not None and previous_chapter is not None
            and chapter_validity_category(previous_chapter) is None
            and chapter == previous_chapter):
        return [ChapterReport("", chapter, first[0], first[1])]
    if (chapter_validity_category(expected_chapter) is not None
            or not _normalized_title(expected_title)
            or chapter != expected_chapter):
        return []
    if (chapter_validity_category(previous_chapter) is not None
            or previous_chapter != expected_chapter - 1 or len(anchors) < 2):
        return []
    predecessor = (numbered(anchors[1])
                   or _novel_buddy_title_report(anchors[1], base_url, expected_chapter,
                                                expected_title, previous_chapter, previous_title))
    if not predecessor or predecessor.chapter != expected_chapter - 1:
        return []
    return [ChapterReport("", chapter, first[0], first[1])]


def _novel_buddy_title_report(
    anchor: Any, base_url: str, expected_chapter: int | None, expected_title: str | None,
    previous_chapter: int | None, previous_title: str | None,
) -> ChapterReport | None:
    candidate = _novel_buddy_title_candidate(anchor, base_url)
    if not candidate:
        return None
    chapter = _trusted_title_chapter(candidate[0], expected_chapter, expected_title,
                                     previous_chapter, previous_title)
    return ChapterReport("", chapter, candidate[0], candidate[1]) if chapter is not None else None


def _semantic_section_anchors(
    soup: BeautifulSoup, marker_pattern: str, *, require_unique: bool = True,
    max_ancestors: int = 4, max_anchors: int | None = 12, section: Any = None,
) -> tuple[bool, list[Any]]:
    """Find ordered anchors in a small, heading-delimited semantic section."""
    markers = soup.find_all(string=re.compile(marker_pattern, re.IGNORECASE))
    if (require_unique and len(markers) != 1) or not markers:
        return bool(markers), []
    marker = markers[0]
    node = section if section is not None else marker.parent
    for _ in range(max_ancestors):
        if node is None or getattr(node, "name", None) in {"body", "html", "[document]"}:
            break
        descendants = list(node.descendants)
        try:
            marker_index = descendants.index(marker)
        except ValueError:
            node = node.parent
            continue
        anchors: list[Any] = []
        for item in descendants[marker_index + 1:]:
            if (getattr(item, "name", None) in {"h1", "h2", "h3", "h4", "h5", "h6"}
                    and item.get_text(" ", strip=True)
                    and not re.search(marker_pattern, item.get_text(" ", strip=True), re.IGNORECASE)):
                break
            if getattr(item, "name", None) == "a" and item.get("href") and (max_anchors is None or item not in anchors):
                anchors.append(item)
                if max_anchors is not None and len(anchors) >= max_anchors:
                    break
        if anchors or section is not None:
            return True, anchors
        node = node.parent
    return True, []


def shadowslave_space_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    """Parse a canonical ShadowSlave.Space chapter link without trusting its UI text."""
    href = anchor.get("href")
    if not href:
        return None

    url = urljoin(base_url, href)
    parsed_url = urlparse(url)
    if (
        parsed_url.scheme != "https"
        or parsed_url.netloc.casefold() not in {"shadowslave.space", "www.shadowslave.space"}
        or parsed_url.params
        or parsed_url.query
        or parsed_url.fragment
    ):
        return None

    match = re.fullmatch(r"/chapters/(\d{1,5})/?", unquote(parsed_url.path))
    if not match:
        return None
    return ChapterReport("", int(match.group(1)), None, url)


def parse_shadowslave_space_candidates(soup: BeautifulSoup, base_url: str) -> list[ChapterReport]:
    """Return unique candidates proved by ShadowSlave.Space's canonical chapter URLs."""
    candidates: list[ChapterReport] = []
    seen: set[tuple[int, str]] = set()
    for anchor in soup.find_all("a", href=True):
        candidate = shadowslave_space_candidate_from_anchor(anchor, base_url)
        if candidate and (candidate.chapter, candidate.url) not in seen:
            seen.add((candidate.chapter, candidate.url))
            candidates.append(candidate)
    return candidates


def _freewebnovel_chapter_link(anchor: Any, base_url: str) -> tuple[int, str] | None:
    link = _listing_chapter_link(anchor.get("href"), base_url, ("freewebnovel.com", "www.freewebnovel.com"),
                                r"/novel/shadow-slave/chapter-([0-9]{1,5})/?")
    if not link:
        return None
    url, path = link
    chapter = int(path[1])
    return (chapter, url) if chapter_validity_category(chapter) is None else None


def _freewebnovel_label(text: str, chapter: int) -> tuple[str | None, bool] | None:
    """Ignore non-evidence. A conflicting number or overlong title vetoes this chapter."""
    text = re.sub(r"\s+", " ", text).strip()
    numbered = re.fullmatch(r"Chapter\s+([0-9]{1,5})(?:(?:\s*:\s*|\s+)(.*))?", text, re.I)
    if numbered:
        if int(numbered[1]) != chapter:
            return None, True
        raw_title = numbered[2]
        title = clean_title(raw_title)
    elif not re.match(r"Chapter\s+\d", text, re.I) and not parse_chapter_text(text):
        raw_title = re.sub(r"^Chapter\s+", "", text, count=1, flags=re.I)
        title = _title_only_label(text)
    else:
        return None
    if (not title or is_non_chapter_title(title)
            or re.fullmatch(r"(?:pages?\s+\d+(?:\s+of\s+\d+)?|\d+(?:\.\d+)?\s*(?:[km]\s*)?"
                            r"(?:views?|ratings?|votes?|comments?|words?))", title, re.I)):
        return None
    # Compare the full label before display-length truncation can hide a suffix.
    return (title if _normalized_title(raw_title) else None), numbered is not None


def freewebnovel_candidate_from_anchor(
    anchor: Any, base_url: str, *, allow_title_only: bool = False,
) -> ChapterReport | None:
    link = _freewebnovel_chapter_link(anchor, base_url)
    if not link:
        return None
    chapter, url = link
    label = _freewebnovel_label(anchor.get_text(" ", strip=True), chapter)
    if not label:
        return None
    title, numbered = label
    if title and (numbered or allow_title_only):
        return ChapterReport("", chapter, title, url)
    return None


def _latest_anchors(soup, marker, marker_pattern, *, public=False):
    section = marker.find_parent("section")
    if public and section is None:
        # Do not climb past an empty latest block into a sibling catalog.
        section = marker.find_parent(["article", "div"])
    _, anchors = _semantic_section_anchors(soup, marker_pattern, max_anchors=None, section=section)
    if section is None and not anchors:
        # Some templates put the heading and list directly under body.
        listing = marker.parent.find_next_sibling()
        if listing and listing.name in {"div", "ul", "ol", "a"} and not listing.find(re.compile(r"^h[1-6]$")):
            if listing.name == "a":
                while listing and listing.name == "a":
                    anchors.append(listing)
                    listing = listing.find_next_sibling()
            else:
                anchors = listing.find_all("a", href=True)
    return anchors


def parse_freewebnovel_candidates(
    soup: BeautifulSoup, base_url: str,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    """Prefer canonical links scoped to FreeWebNovel's semantic latest section."""
    marker_pattern = r"^\s*(?:\d+\s+)?Latest\s+Chapters\b"
    markers = soup.find_all(string=re.compile(marker_pattern, re.I))
    if len(markers) > 1:
        return []
    if markers:
        anchors = _latest_anchors(soup, markers[0], marker_pattern)
    else:
        anchors = soup.find_all("a", href=True)

    # Compare every explicit label for a chapter, including duplicate links
    # with a different URL spelling. Keep eligibility tied to the first latest row.
    titles: dict[int, set[str | None]] = {}
    for number, title in ((expected_chapter, expected_title), (previous_chapter, previous_title)):
        if _has_title_context(number, title):
            titles.setdefault(number, set()).add(_normalized_title(title))

    first_only = bool(markers and titles)
    found: dict[tuple[int, str], ChapterReport] = {}
    for index, anchor in enumerate(anchors):
        link = _freewebnovel_chapter_link(anchor, base_url)
        if not link:
            continue
        chapter, url = link
        label = _freewebnovel_label(anchor.get_text(" ", strip=True), chapter)
        if not label:
            continue
        title, numbered = label
        titles.setdefault(chapter, set()).add(_normalized_title(title))
        if title and (numbered or markers) and (not first_only or index == 0):
            found.setdefault((chapter, url), ChapterReport("", chapter, title, url))
    return [report for report in found.values() if len(titles[report.chapter]) == 1]


def _canonical_slug_chapter_url(
    href: Any, base_url: str, hosts: set[str], path_pattern: str
) -> ChapterReport | None:
    """Validate an untrusted chapter href without accepting URL syntax tricks."""
    if not isinstance(href, str) or not href or "%" in href:
        return None
    try:
        url = urljoin(base_url, href)
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").casefold()
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != "https"
        or hostname not in hosts
        or parsed.netloc.casefold() != hostname
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        return None
    match = re.fullmatch(path_pattern, parsed.path, flags=re.IGNORECASE)
    if not match:
        return None
    chapter = int(match.group(1))
    if chapter_validity_category(chapter) is not None:
        return None
    return ChapterReport("", chapter, None, url)


def _title_slug(title: str) -> str:
    """Produce the conservative ASCII slug used to corroborate a visible title."""
    normalized = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    normalized = re.sub(r"['\N{RIGHT SINGLE QUOTATION MARK}]", "", normalized)
    return re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-")


def _normalized_title(title: str | None) -> str | None:
    """Normalize only whitespace and case for conservative title comparison."""
    if not isinstance(title, str):
        return None
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :-–—\t\r\n")
    return cleaned.casefold() if cleaned and len(cleaned) <= TITLE_MAX_LENGTH else None


def _trusted_title_chapter(
    title: str | None, expected_chapter: int | None, expected_title: str | None,
    previous_chapter: int | None, previous_title: str | None,
) -> int | None:
    """Map a title only to one unambiguous trusted chapter context."""
    normalized = _normalized_title(title)
    if not normalized:
        return None
    if (chapter_validity_category(previous_chapter) is None
            and chapter_validity_category(expected_chapter) is None
            and previous_chapter > expected_chapter):
        return None
    matches = {
        chapter for chapter, trusted_title in (
            (expected_chapter, expected_title), (previous_chapter, previous_title),
        )
        if chapter_validity_category(chapter) is None
        and _normalized_title(trusted_title) == normalized
    }
    return next(iter(matches)) if len(matches) == 1 else None


def _has_title_context(chapter: int | None, title: str | None) -> bool:
    return chapter_validity_category(chapter) is None and _normalized_title(title) is not None


def _title_only_label(text: str) -> str | None:
    match = re.fullmatch(r"\s*Chapter\s+(.+?)\s*", text, re.IGNORECASE)
    if not match or re.search(r"\b\d{1,5}\b", match.group(1)):
        return None
    title = clean_title(match.group(1))
    return title if title and not is_non_chapter_title(title) else None


def _title_slug_candidate(anchor: Any, base_url: str, hosts: set[str]) -> tuple[str, str] | None:
    """Validate the exact title-only URL shape and its visible title/slug agreement."""
    href = anchor.get("href")
    if not isinstance(href, str) or not href or "%" in href:
        return None
    try:
        url = urljoin(base_url, href)
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold()
    except (TypeError, ValueError):
        return None
    if (parsed.scheme != "https" or host not in hosts or parsed.netloc.casefold() != host
            or parsed.params or parsed.query or parsed.fragment):
        return None
    path = re.fullmatch(r"/shadow-slave/chapter-([a-z0-9]+(?:-[a-z0-9]+)*)\.html", parsed.path)
    title = _title_only_label(anchor.get_text(" ", strip=True))
    if not path or not title or _title_slug(title) != path.group(1).casefold():
        return None
    return title, url


def _title_only_report(
    anchor: Any, base_url: str, hosts: set[str], expected_chapter: int | None,
    expected_title: str | None, previous_chapter: int | None, previous_title: str | None,
) -> ChapterReport | None:
    candidate = _title_slug_candidate(anchor, base_url, hosts)
    if not candidate:
        return None
    title, url = candidate
    chapter = _trusted_title_chapter(title, expected_chapter, expected_title,
                                     previous_chapter, previous_title)
    return ChapterReport("", chapter, title, url) if chapter is not None else None


def _inactive_visible(node: Any) -> bool:
    """Exclude non-content and explicitly hidden evidence without mutating the DOM."""
    return all(
        parent.name not in {"script", "style", "template", "noscript", "nav", "aside", "footer"}
        and not parent.has_attr("hidden")
        and str(parent.get("aria-hidden", "")).casefold() != "true"
        and not re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", parent.get("style", ""), re.I)
        for parent in [node, *node.parents] if getattr(parent, "attrs", None) is not None
    )


def _inactive_chapter_url(href: Any, base_url: str, source: str) -> ChapterReport | None:
    # Check RAW syntax first: urljoin/urlparse erase empty delimiters, controls
    # and dot segments. Never turn those malformed inputs into canonical links.
    paths = {
        "Novel Phoenix": r"/novel/shadow-slave/chapter-([1-9][0-9]{0,4})/?",
        "NovelPing": r"/book/shadow-slave/chapter-([1-9][0-9]{0,4})-[a-z0-9]+(?:-[a-z0-9]+)*",
    }
    site = next(site for site in PUBLIC_SITES if site.name == source)
    hosts = set(site.allowed_hosts)
    authority = "(?:" + "|".join(re.escape(host) for host in hosts) + ")"
    if not isinstance(href, str) or len(href) > 2048 or not re.fullmatch(
        rf"(?:https://{authority})?{paths[source]}", href,
    ):
        return None
    return _canonical_slug_chapter_url(href, base_url, hosts, paths[source])


def _inactive_text(node: Any) -> str:
    return " ".join(str(text).strip() for text in node.find_all(string=True)
                    if not isinstance(text, Comment) and _inactive_visible(text.parent) and str(text).strip())


def _inactive_label(text: str, source: str) -> tuple[int, str | None] | None:
    text = re.sub(r"\s+", " ", text).strip()
    match = re.fullmatch(r"Chapter\s+([1-9][0-9]{0,4})(?:\s*[:\-–—]\s*(.*)|\s+(.+))?", text, re.I)
    if not match or chapter_validity_category(int(match[1])) is not None:
        return None
    raw_title = match[2] or match[3]
    title = clean_title(raw_title)
    # A second chapter label is contradictory numeric evidence, not a title.
    if title and (not _normalized_title(raw_title) or is_non_chapter_title(title)
                  or re.search(r"\bChapter\s+[0-9]+\b", title, re.I)):
        return None
    return int(match[1]), title


def _inactive_candidate(anchor: Any, base_url: str, source: str) -> ChapterReport | None:
    if not _inactive_visible(anchor):
        return None
    candidate = _inactive_chapter_url(anchor.get("href"), base_url, source)
    label = _inactive_label(_inactive_text(anchor), source)
    if candidate is None or label is None or candidate.chapter != label[0]:
        return None
    chapter, title = label
    if source == "Novel Phoenix" and title is None:
        return None  # Preserve the retained parser's required-title boundary.
    attribute = anchor.get("title")
    if attribute:
        labelled = _inactive_label(attribute, source)
        if re.match(r"\s*Chapter\b", attribute, re.I) and labelled is None:
            return None
        if labelled and labelled[0] != chapter:
            return None
        if labelled is None and _normalized_title(attribute) is None:
            return None
        attribute_title = labelled[1] if labelled else clean_title(attribute)
        if attribute_title and title and _normalized_title(attribute_title) != _normalized_title(title):
            return None
        title = title or attribute_title
    if source == "NovelPing" and title:
        slug = urlparse(candidate.url).path.split(f"/chapter-{chapter}-", 1)[1]
        if _title_slug(title) != slug:
            return None
    return ChapterReport(source, chapter, title, candidate.url, f"{source}:canonical_listing")


def _inactive_latest_groups(soup: BeautifulSoup, marker_pattern: str) -> list[list[Any]]:
    """Associate a literal release label with adjacent content, never a page-wide scan.

    These semantic boundaries are deliberately conservative, not claims about
    unobserved CSS selectors. A changed template must remain inconclusive.
    """
    groups = []
    for marker in soup.find_all(string=re.compile(marker_pattern, re.I)):
        if isinstance(marker, Comment):
            continue
        element = marker.parent
        if element is None or not _inactive_visible(element):
            continue
        scopes = [element]
        sibling = element.find_next_sibling()
        # Collect adjacent inline chapter links; a single block wrapper may
        # contain the release. Do not walk into a following catalog section.
        while sibling is not None:
            if sibling.name in {"h1", "h2", "h3", "h4", "h5", "h6", "section", "nav", "aside"}:
                break
            scopes.append(sibling)
            if sibling.name not in {"a", "span", "small", "b", "strong", "time"}:
                break
            sibling = sibling.find_next_sibling()
        groups.append([anchor for scope in scopes
                       for anchor in ([scope] if scope.name == "a" else scope.find_all("a", href=True))
                       if _inactive_visible(anchor)])
    return groups


def _inactive_consensus(
    candidates: list[ChapterReport], *, latest_only: bool = True, reference_chapter: int | None = None,
) -> list[ChapterReport]:
    by_chapter: dict[int, ChapterReport] = {}
    for candidate in candidates:
        previous = by_chapter.get(candidate.chapter)
        if previous and previous.title and candidate.title and _normalized_title(previous.title) != _normalized_title(candidate.title):
            raise ParseError("inactive_release_conflict")
        if previous is None or (candidate.title and not previous.title):
            by_chapter[candidate.chapter] = candidate
    if latest_only and len(by_chapter) > 1:
        raise ParseError("inactive_release_conflict")
    if reference_chapter is not None:
        if chapter_validity_category(reference_chapter) is not None:
            raise ParseError("chapter_data_invalid")
        if any(chapter > reference_chapter + SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT for chapter in by_chapter):
            raise ParseError("inactive_suspicious_jump")
    return sorted(by_chapter.values(), key=lambda candidate: candidate.chapter, reverse=True)


def _inactive_page_identity(soup: BeautifulSoup, *, required: bool = False) -> None:
    if challenge_suspected(soup):
        raise ParseError("chapter_data_missing")
    headings = [_inactive_text(node) for node in soup.find_all("h1") if _inactive_visible(node)]
    if ((required and not headings)
            or any(not re.fullmatch(r"Shadow\s+Slave", heading, re.I) for heading in headings)):
        raise ParseError("series_identity_mismatch")


def _inactive_release_groups(groups: list[list[Any]], base_url: str, validator) -> list[ChapterReport]:
    candidates = []
    for anchors in groups:
        found = []
        for anchor in anchors:
            candidate = validator(anchor, base_url)
            if candidate is not None:
                found.append(candidate)
            elif re.search(r"\bChapter\s+[0-9]+\b", _inactive_text(anchor), re.I):
                # Do not silently discard a contradictory/unsafe release then
                # accept another link from the same latest-release evidence.
                raise ParseError("inactive_latest_link_invalid")
        if not found:
            raise ParseError("inactive_latest_link_missing")
        candidates.extend(found)
    return candidates


def novel_phoenix_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    """Retained numbered path and visible title; reject raw URL normalization tricks."""
    return _inactive_candidate(anchor, base_url, "Novel Phoenix")


def parse_novel_phoenix_candidates(
    soup: BeautifulSoup, base_url: str, *, reference_chapter: int | None = None,
) -> list[ChapterReport]:
    _inactive_page_identity(soup)
    groups = _inactive_latest_groups(soup, r"^\s*Latest\s+Release\s*:?\s*$")
    candidates = _inactive_release_groups(groups, base_url, novel_phoenix_candidate_from_anchor)
    return _inactive_consensus(candidates, reference_chapter=reference_chapter)


def novelping_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    """Canonical numbered/title-slug path for diagnostic evidence."""
    return _inactive_candidate(anchor, base_url, "NovelPing")


def parse_novelping_candidates(
    soup: BeautifulSoup, base_url: str, *, reference_chapter: int | None = None,
) -> list[ChapterReport]:
    """Conservative semantic adapter; raw live template still needs verification."""
    _inactive_page_identity(soup, required=True)
    groups = _inactive_latest_groups(soup, r"^\s*Latest\s+chapter\s*:?\s*$")
    candidates = _inactive_release_groups(groups, base_url, novelping_candidate_from_anchor)
    return _inactive_consensus(candidates, reference_chapter=reference_chapter)


def novelfull_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    """Parse only canonical NovelFull Shadow Slave chapter links."""
    href = anchor.get("href")
    if not isinstance(href, str) or not href:
        return None
    try:
        url = urljoin(base_url, href)
        parsed_url = urlparse(url)
        hostname = parsed_url.hostname
    except (TypeError, ValueError):
        return None
    if (
        parsed_url.scheme != "https"
        or hostname not in {"novelfull.com", "www.novelfull.com"}
        or parsed_url.netloc.casefold() != hostname
        or parsed_url.params
        or parsed_url.query
        or parsed_url.fragment
    ):
        return None
    path_match = re.fullmatch(
        r"/shadow-slave/chapter-(\d{1,5})(?:-[a-z0-9]+(?:-[a-z0-9]+)*)?\.html",
        parsed_url.path,
    )
    if not path_match:
        return None
    url_chapter = int(path_match.group(1))
    if chapter_validity_category(url_chapter) is not None:
        return None

    visible = parse_chapter_text(anchor.get_text(" ", strip=True))
    if visible:
        visible_chapter, title = visible
        if visible_chapter != url_chapter:
            return None
        if title and is_non_chapter_title(title):
            title = None
    else:
        title = None
    return ChapterReport("", url_chapter, title, url)


def parse_novelfull_candidates(
    soup: BeautifulSoup, base_url: str,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    """Return unique NovelFull candidates proved by canonical anchor URLs."""
    candidates: list[ChapterReport] = []
    seen: set[tuple[int, str]] = set()
    for anchor in soup.find_all("a", href=True):
        candidate = novelfull_candidate_from_anchor(anchor, base_url)
        if candidate and (candidate.chapter, candidate.url) not in seen:
            seen.add((candidate.chapter, candidate.url))
            candidates.append(candidate)
    if not (_has_title_context(expected_chapter, expected_title)
            or _has_title_context(previous_chapter, previous_title)):
        return candidates
    marker_pattern = r"^\s*Latest\s+chapters\s*$"
    markers = soup.find_all(string=re.compile(marker_pattern, re.IGNORECASE))
    if len(markers) > 1:
        return []
    if not markers or not markers[0].parent:
        return candidates
    _, anchors = _semantic_section_anchors(soup, marker_pattern)
    if not anchors:
        return []
    numbered_first = novelfull_candidate_from_anchor(anchors[0], base_url)
    if numbered_first:
        return [numbered_first]
    if len(anchors) < 2:
        return []
    first = _title_slug_candidate(anchors[0], base_url, {"novelfull.com", "www.novelfull.com"})
    if first:
        first_chapter = _trusted_title_chapter(first[0], expected_chapter, expected_title,
                                               previous_chapter, previous_title)
        if first_chapter is not None and first_chapter == previous_chapter:
            return [ChapterReport("", first_chapter, first[0], first[1]), *candidates]
        predecessor = (novelfull_candidate_from_anchor(anchors[1], base_url)
                       or _title_only_report(anchors[1], base_url,
                                             {"novelfull.com", "www.novelfull.com"},
                                             expected_chapter, expected_title,
                                             previous_chapter, previous_title))
        if (expected_chapter is not None and first_chapter == expected_chapter and predecessor
                and predecessor.chapter == expected_chapter - 1):
            return [ChapterReport("", expected_chapter, first[0], first[1]), *candidates]
    return []


def _slug_html_candidate(anchor: Any, base_url: str, hosts: set[str]) -> ChapterReport | None:
    """Validate a canonical Shadow Slave slug URL and corroborate visible chapter text."""
    candidate = _canonical_slug_chapter_url(
        anchor.get("href"), base_url, hosts,
        r"/shadow-slave/chapter-(\d{1,5})-[a-z0-9]+(?:-[a-z0-9]+)*\.html",
    )
    if not candidate:
        return None
    visible_text = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True)).strip()
    visible = parse_chapter_text(visible_text)
    if visible and visible[0] != candidate.chapter:
        return None
    title = visible[1] if visible else None
    if title and is_non_chapter_title(title):
        title = None
    return ChapterReport("", candidate.chapter, title, candidate.url)


def readnovelfull_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    return _slug_html_candidate(
        anchor, base_url, {"readnovelfull.com", "www.readnovelfull.com"}
    )


def parse_readnovelfull_candidates(
    soup: BeautifulSoup, base_url: str,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    """Trust only one unambiguous semantic latest-chapter area."""
    markers = soup.find_all(string=re.compile(r"^\s*Latest\s+chapter\s*:?\s*$", re.IGNORECASE))
    if len(markers) != 1 or not markers[0].parent:
        return []
    heading = markers[0].parent
    scopes = [heading, *heading.find_next_siblings(limit=1)]
    parent = heading.parent
    if parent and getattr(parent, "name", None) not in {"body", "html", "[document]"}:
        scopes.append(parent)
    found: dict[tuple[int, str], ChapterReport] = {}
    for scope in scopes:
        anchors = [scope] if getattr(scope, "name", None) == "a" else scope.find_all("a", href=True)
        for anchor in anchors:
            candidate = readnovelfull_candidate_from_anchor(anchor, base_url)
            if candidate:
                found[(candidate.chapter, candidate.url)] = candidate
    # Contradictory canonical entries in a singular latest area are ambiguous.
    chapters = {candidate.chapter for candidate in found.values()}
    if found:
        return list(found.values()) if len(chapters) == 1 else []
    if ((_normalized_title(expected_title) and chapter_validity_category(expected_chapter) is None)
            or (_normalized_title(previous_title) and chapter_validity_category(previous_chapter) is None)):
        title_only: dict[str, tuple[str, str]] = {}
        for scope in scopes:
            anchors = [scope] if getattr(scope, "name", None) == "a" else scope.find_all("a", href=True)
            for anchor in anchors:
                candidate = _title_slug_candidate(
                    anchor, base_url, {"readnovelfull.com", "www.readnovelfull.com"}
                )
                if candidate:
                    title_only[candidate[1]] = candidate
        if len(title_only) == 1:
            title, url = next(iter(title_only.values()))
            chapter = _trusted_title_chapter(title, expected_chapter, expected_title,
                                             previous_chapter, previous_title)
            if chapter is not None:
                return [ChapterReport("", chapter, title, url)]
    return []


def freewebnovel_net_candidate_from_anchor(anchor: Any, base_url: str) -> ChapterReport | None:
    return _slug_html_candidate(
        anchor, base_url, {"freewebnovel.net", "www.freewebnovel.net"}
    )


def parse_freewebnovel_net_candidates(
    soup: BeautifulSoup, base_url: str,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    """Scan only independently canonical .net chapter anchors."""
    found: dict[tuple[int, str], ChapterReport] = {}
    for anchor in soup.find_all("a", href=True):
        candidate = freewebnovel_net_candidate_from_anchor(anchor, base_url)
        if candidate:
            found[(candidate.chapter, candidate.url)] = candidate
    if not (_has_title_context(expected_chapter, expected_title)
            or _has_title_context(previous_chapter, previous_title)):
        return list(found.values())
    marker_pattern = r"^\s*\d{1,3}\s+Latest\s+Chapters?\s*(?:\[\s*Updated\s+[^\]\r\n]+\s*\])?\s*$"
    markers = soup.find_all(string=re.compile(marker_pattern, re.IGNORECASE))
    if len(markers) > 1:
        return []
    if not markers or not markers[0].parent:
        return list(found.values())
    _, anchors = _semantic_section_anchors(soup, marker_pattern)
    if not anchors:
        return []
    numbered_first = freewebnovel_net_candidate_from_anchor(anchors[0], base_url)
    if numbered_first:
        return [numbered_first]
    if len(anchors) < 2:
        return []
    first = _title_slug_candidate(
        anchors[0], base_url, {"freewebnovel.net", "www.freewebnovel.net"}
    )
    if not first:
        return []
    first_chapter = _trusted_title_chapter(first[0], expected_chapter, expected_title,
                                           previous_chapter, previous_title)
    if first_chapter is not None and first_chapter == previous_chapter:
        return [ChapterReport("", first_chapter, first[0], first[1]), *found.values()]
    predecessor = (freewebnovel_net_candidate_from_anchor(anchors[1], base_url)
                   or _title_only_report(anchors[1], base_url,
                                         {"freewebnovel.net", "www.freewebnovel.net"},
                                         expected_chapter, expected_title,
                                         previous_chapter, previous_title))
    if (expected_chapter is None or first_chapter != expected_chapter or not predecessor
            or predecessor.chapter != expected_chapter - 1):
        return []
    return [ChapterReport("", expected_chapter, first[0], first[1]), *found.values()]


def parse_shadowslave_space_chapter_title(html: str, expected_chapter: int) -> str | None:
    """Extract a title only from a heading that identifies the selected chapter."""
    soup = BeautifulSoup(html, "html.parser")
    for tag_name in ("h1", "h2", "title"):
        for heading in soup.find_all(tag_name):
            text = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).strip()
            match = re.match(
                r"^Shadow\s+Slave\s+Chapter\s+(\d{1,5})\b(.*)$",
                text,
                flags=re.IGNORECASE,
            )
            if not match or int(match.group(1)) != expected_chapter:
                continue

            remainder = re.sub(r"^[\s:;,.\-–—|]+", "", match.group(2))
            repeated = re.match(
                rf"^Chapter\s+{expected_chapter}\b(.*)$",
                remainder,
                flags=re.IGNORECASE,
            )
            if repeated:
                remainder = re.sub(r"^[\s:;,.\-–—|]+", "", repeated.group(1))
                remainder = re.sub(
                    rf"^{expected_chapter}\s*:\s*",
                    "",
                    remainder,
                    count=1,
                )

            title = clean_title(remainder)
            if not title or is_non_chapter_title(title):
                continue
            normalized = title.casefold()
            if re.fullmatch(rf"(?:shadow\s+slave\s+)?chapter\s+{expected_chapter}", normalized):
                continue
            if re.fullmatch(r"(?:read(?:\s+(?:online|now))?|latest|new|home|next|previous)", normalized):
                continue
            return title
    return None


def parse_telegram_doc_title(text: str) -> tuple[int, str | None] | None:
    normalized = re.sub(r"\s+", " ", text).strip()
    match = re.search(r"\b(\d{3,5})\s+(.+?)\.docx\b", normalized, flags=re.IGNORECASE)
    if not match:
        return None

    title = clean_title(match.group(2))
    if not title or is_non_chapter_title(title):
        return None
    return int(match.group(1)), title


def parse_telegram_telegra_link(href: str) -> ChapterReport | None:
    if not isinstance(href, str) or not href or "%" in href:
        return None
    try:
        parsed_url = urlparse(href)
        host = (parsed_url.hostname or "").casefold()
    except (TypeError, ValueError):
        return None
    if (parsed_url.scheme != "https" or host not in {"telegra.ph", "www.telegra.ph"}
            or parsed_url.netloc.casefold() != host or parsed_url.params
            or parsed_url.query or parsed_url.fragment):
        return None

    path = re.fullmatch(r"/([^/]+)/?", parsed_url.path)
    if not path:
        return None
    slug = path.group(1)
    match = re.fullmatch(r"(\d{3,5})-(.+)", slug)
    if not match:
        return None

    month = r"(?:0?[1-9]|1[0-2])"
    day = r"(?:0?[1-9]|[12]\d|3[01])"
    title_slug = re.sub(rf"-{month}-{day}(?:-\d+)?$", "", match.group(2))
    title = clean_title(title_slug.replace("-", " "))
    if not title or is_non_chapter_title(title):
        return None
    return ChapterReport("", int(match.group(1)), title, href)


def closest_href(node: Any, base_url: str) -> str | None:
    if getattr(node, "name", None) == "a" and node.get("href"):
        return urljoin(base_url, node["href"])

    child_link = node.find("a", href=True) if hasattr(node, "find") else None
    if child_link:
        return urljoin(base_url, child_link["href"])

    parent_link = node.find_parent("a", href=True) if hasattr(node, "find_parent") else None
    if parent_link:
        return urljoin(base_url, parent_link["href"])
    return None


def telegram_doc_candidates_from_node(node: Any, base_url: str) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    seen_chapters: set[int] = set()

    for title_node in node.select(".tgme_widget_message_document_title") if hasattr(node, "select") else []:
        parsed = parse_telegram_doc_title(title_node.get_text(" ", strip=True))
        if not parsed:
            continue
        chapter, title = parsed
        if chapter in seen_chapters:
            continue
        candidates.append(ChapterReport("", chapter, title, closest_href(title_node, base_url) or base_url))
        seen_chapters.add(chapter)

    for document_node in node.select(".tgme_widget_message_document_wrap") if hasattr(node, "select") else []:
        parsed = parse_telegram_doc_title(document_node.get_text(" ", strip=True))
        if not parsed:
            continue
        chapter, title = parsed
        if chapter in seen_chapters:
            continue
        candidates.append(ChapterReport("", chapter, title, closest_href(document_node, base_url) or base_url))
        seen_chapters.add(chapter)

    for match in re.finditer(r"\b(\d{3,5})\s+(.+?)\.docx\b", node.get_text("\n", strip=True), flags=re.IGNORECASE):
        parsed = parse_telegram_doc_title(match.group(0))
        if not parsed:
            continue
        chapter, title = parsed
        if chapter in seen_chapters:
            continue
        candidates.append(ChapterReport("", chapter, title, base_url))
        seen_chapters.add(chapter)

    return candidates


@_with_response_diagnostics
def check_telegram_emergency_reports(site: SourceConfig, baseline: int) -> list[ChapterReport]:
    """Discover independently numbered evidence without authoritative title context.

    This intentionally does not call the ordinary, target-aware parser: its
    document-text and title-context fallbacks are unsuitable as an authority.
    No chapter content or external document link is fetched.
    """
    from shadow_slave_monitor.config import SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT

    if site.name != "Telegram" or not site.enabled or chapter_validity_category(baseline) is not None:
        raise ParseError("chapter_data_invalid")
    reports = numbered_telegram_reports(site)
    numbers = {report.chapter for report in reports}
    highest = max(numbers)
    if (highest - baseline > SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT
            and not set(range(baseline + 1, highest + 1)).issubset(numbers)):
        raise ParseError("chapter_candidates_ambiguous")
    return reports


@_with_response_diagnostics
def numbered_telegram_reports(site: SourceConfig, *, public_scan=False) -> list[ChapterReport]:
    """Verify independently numbered posts without inferring a release target."""
    if site.name != "Telegram" or not site.enabled:
        raise ParseError("chapter_data_invalid")
    soup = BeautifulSoup(_fetch_source_html(site), "html.parser")
    if challenge_suspected(soup):
        raise ParseError("chapter_data_missing")
    if public_scan:
        for tag in soup.select(".tgme_widget_message_document_title, .tgme_widget_message a[href]"):
            if not tag.parent:
                continue
            label = _public_text(tag)
            if not label or label.split() != tag.get_text(" ", strip=True).split():
                tag.decompose()
            elif tag.name == "a" and "telegra.ph/" in tag["href"] and not (
                    re.match(r"^(?:Read (?:the )?)?(?:Shadow Slave )?Ch(?:apter)?\b", label, re.I)
                    or label == tag["href"]):
                tag.decompose()
    channel = urlparse(site.url).path.removeprefix("/s/").strip("/")
    claims = []
    reports: dict[int, ChapterReport] = {}
    for node in soup.select(".tgme_widget_message"):
        if not re.fullmatch(rf"{re.escape(channel)}/[1-9][0-9]*", node.get("data-post", "")):
            continue
        if public_scan and (not _public_visible(node) or node.select_one(".tgme_widget_message")):
            continue
        try:
            evidence = _numbered_telegram_post(site, node)
        except (ParseError, ValueError):
            if not public_scan:
                raise
            # A malformed post proves nothing about its peers or a dispute.
            continue
        if public_scan:
            if all(valid_evidence(dict(source=site.name, chapter=r.chapter, title=r.title, url=r.url))
                   for r in evidence):
                claims.extend(evidence)
            continue
        for report in evidence:
            previous = reports.get(report.chapter)
            if previous and _normalized_title(previous.title) != _normalized_title(report.title):
                raise ParseError("chapter_candidates_ambiguous")
            if previous is None:
                reports[report.chapter] = report
    if not public_scan:
        claims = list(reports.values())
    if not claims:
        raise ParseError("chapter_data_missing")
    return [ChapterReport("Telegram", report.chapter, report.title, report.url,
                          "Telegram:emergency_numbered_evidence") for report in claims]


def _numbered_telegram_post(site: SourceConfig, node: Any) -> list[ChapterReport]:
    """Validate the document/link relationships within one canonical post."""
    evidence: list[ChapterReport] = []
    documents: list[tuple[int, str, str | None]] = []
    title_documents: list[tuple[str, str | None]] = []
    for title_node in node.select(".tgme_widget_message_document_title"):
        text = re.sub(r"\s+", " ", title_node.get_text(" ", strip=True)).strip()
        if not re.fullmatch(r"[1-9][0-9]{2,4}\s+.+\.docx", text, re.IGNORECASE):
            title_only = re.fullmatch(r"(.+?)\.docx", text, re.IGNORECASE)
            if title_only and not re.search(r"\b[0-9]+\b", title_only[1]):
                title = clean_title(title_only[1])
                if title:
                    title_documents.append((title, closest_href(title_node, "")))
            continue
        parsed = parse_telegram_doc_title(text)
        if parsed is None or chapter_validity_category(parsed[0]) is not None:
            raise ParseError("chapter_data_invalid")
        chapter, title = parsed
        # Emergency evidence must be canonical as supplied. Resolving it
        # first can erase empty query/fragment delimiters or control bytes.
        href = closest_href(title_node, "")
        if href and not telegram_emergency_evidence_url(href, chapter, site.url):
            raise ParseError("chapter_data_invalid")
        documents.append((chapter, title, href))
    for anchor in node.find_all("a", href=True):
        href = urljoin(site.url, anchor["href"])
        # Only numbered chapter-shaped links are evidence; title-only links
        # and arbitrary numbers in the surrounding message cannot authorize.
        # Document filenames are validated separately. Their title may
        # itself contain "Chapter N" without being a chapter-link label.
        document_anchor = anchor.select_one(".tgme_widget_message_document_title") is not None
        label = None if document_anchor else parse_chapter_text(anchor.get_text(" ", strip=True))
        # Decode only to recognize and reject encoded chapter-shaped URLs;
        # accepted evidence must still pass the original canonical URL.
        if not re.search(r"/[0-9]+-", unquote(href)) and label is None:
            continue
        report = parse_telegram_telegra_link(href)
        if report is None or not telegram_emergency_evidence_url(anchor["href"], report.chapter, site.url):
            raise ParseError("chapter_data_invalid")
        if label and (label[0] != report.chapter or
                      (label[1] and _normalized_title(label[1]) != _normalized_title(report.title))):
            raise ParseError("chapter_candidates_ambiguous")
        evidence.append(report)
    for chapter, title, href in documents:
        corroboration = [r for r in evidence if r.chapter == chapter]
        if not href and not corroboration:
            raise ParseError("chapter_candidates_ambiguous")
        # A title repeated by a document and link must not quietly move to
        # another number. Properly paired chapters may share a title.
        doc_numbers = {number for number, doc_title, _ in documents
                       if _normalized_title(doc_title) == _normalized_title(title)}
        link_numbers = {r.chapter for r in evidence
                        if _normalized_title(r.title) == _normalized_title(title)}
        if link_numbers and doc_numbers != link_numbers:
            raise ParseError("chapter_candidates_ambiguous")
    # Build evidence by chapter, not by message: a single post may release
    # several independently numbered documents and matching chapter links.
    for chapter, title, href in documents:
        corroboration = [r for r in evidence if r.chapter == chapter]
        evidence.append(ChapterReport("", chapter, title, href or corroboration[0].url))
    for title, href in title_documents:
        matches = {r.chapter for r in evidence if _normalized_title(r.title) == _normalized_title(title)}
        if evidence and (len(matches) != 1 or
                         (href and not telegram_emergency_evidence_url(href, next(iter(matches)), site.url))):
            raise ParseError("chapter_candidates_ambiguous")
    return evidence


def check_telegram_emergency(site: SourceConfig, baseline: int) -> ChapterReport:
    return max(check_telegram_emergency_reports(site, baseline), key=lambda report: report.chapter)


def parse_telegram_candidates(
    soup: BeautifulSoup, base_url: str,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    candidates: list[ChapterReport] = []
    seen: set[tuple[int, str]] = set()

    def add(candidate: ChapterReport | None) -> None:
        if not candidate:
            return
        key = (candidate.chapter, candidate.url)
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)

    message_nodes = soup.select(".tgme_widget_message")
    nodes: list[Any] = list(message_nodes) if message_nodes else [soup]

    for node in nodes:
        telegra_reports: list[ChapterReport] = []
        for anchor in node.find_all("a", href=True):
            href = urljoin(base_url, anchor["href"])
            report = parse_telegram_telegra_link(href)
            if report:
                telegra_reports.append(report)

        doc_candidates = telegram_doc_candidates_from_node(node, base_url)
        doc_by_chapter = {report.chapter: report for report in doc_candidates}
        telegra_by_chapter = {report.chapter: report for report in telegra_reports}
        for report in telegra_reports:
            doc_candidate = doc_by_chapter.get(report.chapter)
            if doc_candidate:
                report = ChapterReport("", report.chapter, doc_candidate.title, report.url)
            add(report)

        for doc_candidate in doc_candidates:
            if doc_candidate.chapter not in telegra_by_chapter:
                add(doc_candidate)

    if (message_nodes and (_has_title_context(expected_chapter, expected_title)
                           or _has_title_context(previous_chapter, previous_title))):
        title_messages: list[tuple[int, str, str, int | None]] = []
        chapter_evidence: list[tuple[int, int | None]] = []
        for index, node in enumerate(message_nodes):
            numbered = telegram_doc_candidates_from_node(node, base_url)
            telegraphs = [parse_telegram_telegra_link(urljoin(base_url, a["href"]))
                          for a in node.find_all("a", href=True)]
            trusted_numbers = {r.chapter for r in [*numbered, *telegraphs] if r}
            if trusted_numbers:
                chapter_evidence.append((index, next(iter(trusted_numbers))
                                         if len(trusted_numbers) == 1 else None))

            docs = []
            for title_node in node.select(".tgme_widget_message_document_title"):
                text = re.sub(r"\s+", " ", title_node.get_text(" ", strip=True)).strip()
                match = re.fullmatch(r"(.+?)\.docx", text, re.IGNORECASE)
                if match and not re.search(r"\b\d{1,5}\b", match.group(1)):
                    title = clean_title(match.group(1))
                    if title:
                        docs.append(title)
            slug_titles: list[tuple[str, str]] = []
            for anchor in node.find_all("a", href=True):
                href = anchor["href"]
                if not isinstance(href, str) or "%" in href:
                    continue
                try:
                    url = urljoin(base_url, href)
                    parsed = urlparse(url)
                except ValueError:
                    continue
                host = (parsed.hostname or "").casefold()
                if (parsed.scheme != "https" or host not in {"telegra.ph", "www.telegra.ph"}
                        or parsed.netloc.casefold() != host or parsed.params or parsed.query or parsed.fragment):
                    continue
                slug = parsed.path.strip("/")
                slug = re.sub(r"-(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])(?:-\d+)?$", "", slug)
                if slug and not re.match(r"^\d{3,5}-", slug):
                    slug_titles.append((clean_title(slug.replace("-", " ")) or "", url))
            if len(docs) == 1 and len(slug_titles) == 1 and not trusted_numbers:
                doc_title, (slug_title, url) = docs[0], slug_titles[0]
                if _normalized_title(doc_title) == _normalized_title(slug_title):
                    resolved = _trusted_title_chapter(
                        doc_title, expected_chapter, expected_title,
                        previous_chapter, previous_title,
                    )
                    title_messages.append((index, doc_title, url, resolved))
                    chapter_evidence.append((index, resolved))
        previous_messages = [message for message in title_messages
                             if message[3] is not None and message[3] == previous_chapter]
        newest_index = chapter_evidence[-1][0] if chapter_evidence else None
        if len(previous_messages) == 1:
            index, title, url, chapter = previous_messages[0]
            if index == newest_index:
                add(ChapterReport("", chapter, title, url))
        targets = ([message for message in title_messages if message[3] == expected_chapter]
                   if _has_title_context(expected_chapter, expected_title) else [])
        if len(targets) == 1 and targets[0][0] == newest_index:
            index, title, url, _ = targets[0]
            target_position = next(
                position for position, evidence in enumerate(chapter_evidence)
                if evidence[0] == index
            )
            predecessor = (chapter_evidence[target_position - 1][1]
                           if target_position > 0 else None)
            if predecessor == expected_chapter - 1:
                add(ChapterReport("", expected_chapter, title, url))

    if message_nodes and not candidates:
        for anchor in soup.find_all("a", href=True):
            add(parse_telegram_telegra_link(urljoin(base_url, anchor["href"])))
        for doc_candidate in telegram_doc_candidates_from_node(soup, base_url):
            add(doc_candidate)

    return candidates


def parse_webnovel_latest(html: str) -> ChapterReport:
    soup = BeautifulSoup(html, "html.parser")
    if challenge_suspected(soup):
        error = ParseError("chapter_data_missing")
        error.challenge = True
        raise error
    lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]

    for index, line in enumerate(lines):
        if "latest release" not in line.casefold():
            continue
        nearby = "\n".join(lines[index : index + 12])
        parsed = parse_chapter_text(nearby)
        if parsed:
            chapter, title = parsed
            return require_valid_webnovel_report(ChapterReport("WebNovel", chapter, title, WEBNOVEL_CATALOG_URL, "webnovel_latest_release"))

    text = soup.get_text("\n")
    marker = re.search(r"Latest\s+Release\s*[:：]?", text, flags=re.IGNORECASE)
    if marker:
        snippet = text[marker.end() : marker.end() + 1000]
        parsed = parse_chapter_text(snippet)
        if parsed:
            chapter, title = parsed
            return require_valid_webnovel_report(ChapterReport("WebNovel", chapter, title, WEBNOVEL_CATALOG_URL, "webnovel_latest_release"))

    raise ParseError("Could not find WebNovel Latest Release chapter in catalog page.")


@_with_response_diagnostics
def check_webnovel(source: SourceConfig) -> ChapterReport:
    logging.info("Checking WebNovel catalog Latest Release.")
    html = _fetch_source_html(source)
    try:
        report = parse_webnovel_latest(html)
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError("authority_parser_failure") from exc
    logging.info("WebNovel reports chapter %s.", report.chapter)
    return report


def iter_public_candidates(
    soup: BeautifulSoup, base_url: str, site_name: str = "",
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> list[ChapterReport]:
    if site_name and not any(site.name == site_name and site.enabled for site in PUBLIC_SITES):
        return []
    if site_name == "Rentry":
        # Target-only pages must never enter generic index discovery.
        return []
    if site_name == "SSNovel":
        return parse_ssnovel_candidates(soup, base_url)
    if site_name == "Chikari":
        return parse_chikari_candidates(soup, base_url)
    if site_name == "Telegram":
        return parse_telegram_candidates(soup, base_url, expected_chapter, expected_title, previous_chapter, previous_title)
    if site_name == "Novel Buddy":
        return parse_novel_buddy_candidates(soup, base_url, expected_chapter, expected_title,
                                            previous_chapter, previous_title)
    if site_name == "ShadowSlave.Space":
        return parse_shadowslave_space_candidates(soup, base_url)
    if site_name == "FreeWebNovel":
        return parse_freewebnovel_candidates(soup, base_url, expected_chapter, expected_title, previous_chapter, previous_title)
    if site_name == "NovelFull":
        return parse_novelfull_candidates(soup, base_url, expected_chapter, expected_title, previous_chapter, previous_title)
    if site_name == "ReadNovelFull":
        return parse_readnovelfull_candidates(soup, base_url, expected_chapter, expected_title, previous_chapter, previous_title)
    if site_name == "FreeWebNovel.net":
        return parse_freewebnovel_net_candidates(soup, base_url, expected_chapter, expected_title, previous_chapter, previous_title)

    candidates: list[ChapterReport] = []
    for anchor in soup.find_all("a"):
        candidate = chapter_candidate_from_anchor(anchor, base_url)
        if candidate:
            candidates.append(candidate)

    if candidates:
        return candidates

    # Fallback for pages that render the latest chapter as plain text.
    return chapter_candidates_from_text(soup.get_text("\n"), base_url)


def parse_latest_from_chapter_page(html: str, url: str) -> ChapterReport | None:
    soup = BeautifulSoup(html, "html.parser")
    href_chapter = parse_chapter_from_href(url)
    text = soup.get_text("\n", strip=True)

    if href_chapter is not None:
        for heading in soup.find_all(["h1", "h2", "title"]):
            parsed = parse_chapter_text(heading.get_text(" ", strip=True))
            if parsed and parsed[0] == href_chapter:
                return ChapterReport("", href_chapter, parsed[1], url)
        return ChapterReport("", href_chapter, None, url)

    parsed = parse_chapter_text(text)
    if not parsed:
        return None
    chapter, title = parsed
    return ChapterReport("", chapter, title, url)


def _confirm_title_only_chapter_page(html: str, expected_title: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    headings = soup.find_all(["h1", "h2"])
    if any(parse_chapter_text(heading.get_text(" ", strip=True)) for heading in headings):
        raise ParseError("chapter heading contained contradictory numeric evidence")
    titles = [
        title for title in (
            _title_only_label(heading.get_text(" ", strip=True))
            for heading in headings
        ) if title
    ]
    if (len({_normalized_title(title) for title in titles}) != 1
            or _normalized_title(titles[0]) != _normalized_title(expected_title)):
        raise ParseError("chapter heading did not confirm expected target title")
    return titles[0]


def _confirm_novel_buddy_chapter_page(
    html: str, expected_chapter: int, expected_title: str,
) -> str:
    """Confirm a title-only target from the source's exact series/chapter H1."""
    expected_normalized = _normalized_title(expected_title)
    if (chapter_validity_category(expected_chapter) is not None
            or not expected_normalized):
        raise ParseError("chapter_page_confirmation_failed")
    soup = BeautifulSoup(html, "html.parser")
    confirmations: list[str] = []
    for heading in soup.find_all("h1"):
        text = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).strip()
        match = re.fullmatch(r"(.+?)\s*-\s*Chapter\s+(.+)", text, re.IGNORECASE)
        if not match:
            if parse_chapter_text(text):
                raise ParseError("chapter_page_confirmation_failed")
            continue
        if match[1].strip().casefold() != "shadow slave":
            raise ParseError("chapter_page_confirmation_failed")
        title = clean_title(match[2])
        numbered = parse_chapter_text(f"Chapter {match[2]}")
        if numbered:
            raise ParseError("chapter_page_confirmation_failed")
        if not title or not _normalized_title(title):
            raise ParseError("chapter_page_confirmation_failed")
        confirmations.append(title)
    normalized = {_normalized_title(title) for title in confirmations}
    if normalized != {expected_normalized}:
        raise ParseError("chapter_page_confirmation_failed")
    return expected_title


def _safe_success_url(site: SourceConfig, report: ChapterReport) -> str | None:
    """Recheck chapter link syntax for logging without changing accepted reports."""
    url = report.url
    if (not isinstance(url, str) or len(url) > 2048
            or not re.fullmatch(r"https://[a-zA-Z0-9.-]+/[a-zA-Z0-9/_.-]+", url)):
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    hosts = {item.casefold() for item in site.allowed_hosts}
    if site.name == "Telegram":
        hosts |= {"telegra.ph", "www.telegra.ph"}
    if host not in hosts or parsed.netloc.casefold() != host:
        return None
    if site.name == "Chikari":
        candidate = chikari_candidate_from_href(url, site.url)
    elif site.name == "Telegram":
        candidate = parse_telegram_telegra_link(url)
    elif site.name == "Rentry":
        return url if chapter_validity_category(report.chapter) is None and url == rentry_chapter_url(report.chapter) else None
    else:
        soup = BeautifulSoup("", "html.parser")
        anchor = soup.new_tag("a", href=url)
        anchor.string = f"Chapter {report.chapter} {report.title or ''}"
        validators = {
            "Novel Buddy": novel_buddy_candidate_from_anchor,
            "ShadowSlave.Space": shadowslave_space_candidate_from_anchor,
            "FreeWebNovel": freewebnovel_candidate_from_anchor,
            "Novel Phoenix": novel_phoenix_candidate_from_anchor,
            "NovelPing": novelping_candidate_from_anchor,
            "NovelFull": novelfull_candidate_from_anchor,
            "ReadNovelFull": readnovelfull_candidate_from_anchor,
            "FreeWebNovel.net": freewebnovel_net_candidate_from_anchor,
        }
        validator = validators.get(site.name)
        candidate = validator(anchor, site.url) if validator else None
        if candidate is None and site.name in {"NovelFull", "ReadNovelFull", "FreeWebNovel.net"}:
            anchor.string = f"Chapter {report.title or ''}"
            title_link = _title_slug_candidate(anchor, site.url, hosts)
            return url if title_link else None
        if candidate is None and site.name == "Novel Buddy":
            anchor.string = f"Chapter {report.title or ''}"
            title_link = _novel_buddy_title_candidate(anchor, site.url)
            return url if title_link else None
    return url if candidate and candidate.chapter == report.chapter else None


def _log_public_success(site: SourceConfig, report: ChapterReport) -> None:
    """Log only a bounded chapter title and independently checked canonical URL."""
    title = report.title
    if isinstance(title, str):
        # Inspect both original and control-free text before truncation/redaction.
        control_free = "".join(ch for ch in title if unicodedata.category(ch) not in {"Cc", "Cf"})
        if re.search(r"https?://|www\.|\b(?:authorization|cookie|password|passwd|token|api[_ -]?key|secret)"
                     r"\s*[:=]|\bbearer\s+\S+|[^\s@]+@[^\s@]+", title + " " + control_free, re.IGNORECASE):
            title = "(title omitted)"
        else:
            title = clean_title("".join(" " if unicodedata.category(ch) in {"Cc", "Cf"} else ch
                                       for ch in title))
    else:
        title = None
    url = _safe_success_url(site, report)
    logging.info("%s reports chapter %s: %s (%s)", site.name, report.chapter,
                 title or "(no title)", url or "URL omitted")


def rentry_chapter_url(chapter: int) -> str:
    """Construct the exact URL for a bounded chapter number."""
    if chapter_validity_category(chapter) is not None:
        raise ParseError("chapter_data_invalid")
    return f"https://rentry.co/{chapter}ss"


class ReadingDestinationConflict(ParseError):
    """Positive page evidence that invalidates a previously verified reading link."""


class _RentryContinuityRequired(ParseError):
    """A substantial title-less page needs an independently verified predecessor."""

    def __init__(self):
        super().__init__("series_identity_mismatch")


@dataclass(frozen=True)
class _RentryPage:
    chapter: int
    title: str | None
    explicit_identity: bool
    navigation: frozenset[str]
    content_digest: str | None
    previous_title: str | None
    next_title: str | None
    placeholder_digest: str | None
    hidden_navigation: bool

    def checkpoint(self, anchor: tuple[int, str, str]) -> dict:
        number, kind, value = anchor
        url = rentry_chapter_url(self.chapter)
        payload = [1, self.chapter, url, number, kind, value, self.content_digest]
        digest = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()
        return {"version": 1, "chapter": self.chapter, "url": url, "anchor_chapter": number,
                "anchor_type": kind, "anchor_value": value, "digest": digest}

    def matches_checkpoint(self, checkpoint: dict, anchor: tuple[int, str, str]) -> bool:
        if self.checkpoint(anchor) == checkpoint:
            return True
        # Only v1 includes the literal forward label. Recheck the entire binding.
        return (checkpoint["version"] == 1 and self.placeholder_digest is not None
                and replace(self, content_digest=self.placeholder_digest).checkpoint(anchor) == checkpoint)

    def report(self, strategy: str) -> ChapterReport:
        return ChapterReport("Rentry", self.chapter, self.title, rentry_chapter_url(self.chapter), strategy)


def _rentry_navigation_title(label: str, destination: int, forward: bool) -> str | None:
    """Accept directional controls, numbered placeholders or numbered titles."""
    direction = r"next" if forward else r"prev(?:ious)?"
    opposite = r"prev(?:ious)?" if forward else r"next"
    if re.fullmatch(direction + r"(?: chapter)?", label, re.I) or label in (str(destination), f"{destination}ss"):
        return None
    match = re.fullmatch(rf"{destination} (.+)", label)
    if (not match or not valid_title(match[1]) or is_non_chapter_title(match[1])
            or re.search(rf"\b{opposite}\b|[0-9]", match[1], re.I)):
        raise ParseError("chapter_page_confirmation_failed")
    return match[1]


def _check_navigation_title(label: str | None, title: str | None) -> None:
    if label and title and _normalized_title(label) != _normalized_title(title):
        raise ParseError("chapter_heading_conflict")


def _resume_rentry_anchor(
    previous: _RentryPage, candidate: _RentryPage, baseline_title: str | None,
    checkpoint: dict, *, public_scan: bool,
) -> tuple[int, str, str]:
    """Both pages have passed publication checks and link to each other."""
    anchor = (checkpoint["anchor_chapter"], checkpoint["anchor_type"], checkpoint["anchor_value"])
    if anchor[0] == previous.chapter - 1 and anchor[1] == "matched_title":
        _check_navigation_title(previous.previous_title, anchor[2])
    if previous.matches_checkpoint(checkpoint, anchor):
        return anchor
    if not public_scan:
        raise ParseError("historical_fingerprint_mismatch")

    # Rebind the successor to today's verified baseline. The old checkpoint
    # still describes the earlier observation, even if we can resume discovery.
    logging.warning("Historical fingerprint mismatch at chapter %d.", previous.chapter)
    if anchor[1] == "matched_title" and (not valid_title(anchor[2]) or is_non_chapter_title(anchor[2])):
        raise ParseError("invalid_checkpoint_binding")
    if previous.hidden_navigation or candidate.hidden_navigation:
        raise ParseError("fresh_continuity_hidden_navigation")
    if not valid_title(previous.title) or not valid_title(candidate.title):
        raise ParseError("fresh_continuity_title_conflict")
    if baseline_title is not None:
        if (not valid_title(baseline_title) or not previous.title
                or _normalized_title(previous.title) != _normalized_title(baseline_title)):
            raise ParseError("fresh_continuity_title_conflict")
    elif not previous.explicit_identity:
        raise ParseError("fresh_continuity_missing_baseline_title")
    for label, heading in ((previous.next_title, candidate.title), (candidate.previous_title, previous.title)):
        if label and _normalized_title(label) != _normalized_title(heading):
            raise ParseError("fresh_continuity_title_conflict")

    if previous.explicit_identity:
        fresh = (previous.chapter, "label", "Shadow Slave")
    else:
        fresh = (previous.chapter, "matched_title", previous.title)
    logging.warning("Fresh continuity verified for chapters %d and %d.", previous.chapter, candidate.chapter)
    return fresh


def _rentry_content_digest(article, title, identity, navigation) -> str:
    visible = " ".join(article.get_text(" ", strip=True).split())
    content = json.dumps([title, identity, visible, sorted(navigation)], separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def _published_rentry_page(
    html: str, url: str, expected_chapter: int, expected_title: str | None, *, emergency: bool = False,
    public_scan: bool = False, successor_title: str | None = None,
) -> _RentryPage | None:
    """Validate canonical structure, contradictions and publication before identity binding."""
    if url != rentry_chapter_url(expected_chapter):
        raise ReadingDestinationConflict("chapter_page_confirmation_failed")
    if emergency and isinstance(html, HtmlDocument) and html.metadata.status != 200:
        raise ParseError("chapter_page_confirmation_failed")
    soup = BeautifulSoup(html, "html.parser")
    if challenge_suspected(soup):
        raise ParseError("chapter_page_confirmation_failed")
    canonicals = soup.select('link[rel="canonical"]')
    if any(node.get("href") and node["href"].strip() and node["href"] != url for node in canonicals):
        raise ReadingDestinationConflict("chapter_page_confirmation_failed")
    if len(canonicals) != 1 or canonicals[0].get("href") != url:
        raise ParseError("chapter_page_confirmation_failed")
    # Filtering below removes hidden links from the historical fingerprint.
    # Remember them so a duplicate or unsafe link cannot disappear during fresh verification.
    hidden_navigation = public_scan and any(
        not link["href"].startswith("#") and not _public_visible(link)
        for link in soup.select(".entry-text article a[href]")
    )
    # Exclude content that cannot supply visible chapter evidence.
    for node in list(soup.select("script, style, template, noscript, nav, footer, aside, [hidden], [aria-hidden='true']")):
        if node.parent is not None:
            node.decompose()
    for node in list(soup.select("[style]")):
        if node.parent is not None and re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", node.get("style", ""), re.I):
            node.decompose()
    containers = soup.select(".entry-text")
    articles = soup.select(".entry-text article")
    if len(containers) != 1 or len(articles) != 1:
        raise ParseError("chapter_data_missing")
    article = articles[0]
    if public_scan and any(
        not _public_visible(tag) or _public_text(tag).split() != tag.get_text(" ", strip=True).split()
        for tag in article.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p"])
    ):
        raise ParseError("chapter_data_invalid")
    if (article.select("form, input, iframe, object, embed")
            or soup.select("#challenge-form, #cf-challenge-running, input[type='password']")):
        raise ParseError("chapter_page_confirmation_failed")
    identity = False
    for label in article.find_all(["h1", "h2", "h3", "p"]):
        text = re.sub(r"\s+", " ", label.get_text(" ", strip=True)).strip()
        if re.fullmatch(r"(?:Novel\s*:\s*)?Shadow Slave", text, re.I):
            identity = True
        elif re.match(r"Novel\s*:", text, re.I):
            if text.partition(":")[2].strip():
                raise ReadingDestinationConflict("series_identity_mismatch")
            raise ParseError("series_identity_mismatch")
    headings = []
    for heading in article.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        text = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).strip()
        if re.fullmatch(r"(?:Novel\s*:\s*)?Shadow Slave", text, re.I):
            continue
        match = re.fullmatch(r"(?:Chapter\s+)?([1-9][0-9]{0,4})(?:\s+(.+))?", text, re.I)
        if not match:
            raise ParseError("chapter_heading_conflict")
        if int(match.group(1)) != expected_chapter:
            raise ReadingDestinationConflict("chapter_heading_conflict")
        raw_title = match.group(2)
        if raw_title and _normalized_title(raw_title) is None:
            raise ParseError("chapter_heading_conflict")
        title = clean_title(raw_title)
        if title and (re.search(r"\b[0-9]{1,5}\b", title) or is_non_chapter_title(title)):
            raise ParseError("chapter_heading_conflict")
        if title and expected_title and _normalized_title(title) != _normalized_title(expected_title):
            raise ReadingDestinationConflict("chapter_heading_conflict")
        headings.append((heading, title))
    if len(headings) != 1:
        raise ParseError("chapter_candidates_ambiguous")
    heading, title = headings[0]
    # The document title repeats the visible heading in genuine examples. It
    # cannot establish identity, but contradictory metadata must fail closed.
    document_titles = soup.find_all("title")
    if len(document_titles) > 1 or (emergency and not document_titles):
        raise ParseError("chapter_heading_conflict")
    heading_text = heading.get_text(" ", strip=True)
    if emergency:
        heading_words = heading_text.casefold().split()
        titles = [document_titles[0].get_text(" ", strip=True)]
        titles.extend(meta.get("content", "") for meta in
                      soup.select('meta[property="og:title"], meta[name="twitter:title"]'))
        for value in titles:
            words = value.casefold().split()
            if words != ["rentry"] and words != heading_words:
                raise ParseError("chapter_heading_conflict")
        for meta in soup.select('meta[property="og:url"], meta[name="twitter:url"]'):
            if meta.get("content") != url:
                raise ParseError("chapter_page_confirmation_failed")
    elif document_titles:
        document_title = document_titles[0].get_text(" ", strip=True)
        if document_title.casefold() != "rentry" and _normalized_title(document_title) != _normalized_title(heading_text):
            if document_title:
                raise ReadingDestinationConflict("chapter_heading_conflict")
            raise ParseError("chapter_heading_conflict")

    adjacent_urls = {f"https://rentry.co/{expected_chapter - 1}ss",
                     f"https://rentry.co/{expected_chapter + 1}ss"}
    navigation = set()
    previous_title = next_title = forward_link = None
    for link in article.find_all("a"):
        href = link.get("href")
        if link in heading.descendants and href == "#" + heading.get("id", ""):
            continue
        if href not in adjacent_urls:
            if href:
                raise ReadingDestinationConflict("chapter_page_confirmation_failed")
            raise ParseError("chapter_page_confirmation_failed")
        # Standalone links bypass the paragraph checks. Removing hidden
        # descendants can also leave an empty anchor with a valid href.
        if emergency or public_scan:
            visible_label = _public_text(link)
            if not visible_label or visible_label.split() != link.get_text(" ", strip=True).split():
                raise ParseError("chapter_page_confirmation_failed")
        if emergency:
            if href in navigation:
                raise ParseError("chapter_page_confirmation_failed")
            if href.endswith(f"/{expected_chapter + 1}ss"):
                next_title = _rentry_navigation_title(visible_label, expected_chapter + 1, True)
                forward_link = link
            else:
                previous_title = _rentry_navigation_title(visible_label, expected_chapter - 1, False)
        navigation.add(href)
    content_digest = placeholder_digest = None
    if emergency:
        content_digest = _rentry_content_digest(article, title, identity, navigation)
        # Reconstruct just one known v1 representation, only for the validated
        # link to a published successor with a matching visible heading. Never
        # substitute identical text elsewhere in the article.
        if next_title and successor_title and _normalized_title(next_title) == _normalized_title(successor_title):
            forward_link.string = f"{expected_chapter + 1}ss"
            placeholder_digest = _rentry_content_digest(article, title, identity, navigation)
    # Remove navigation before counting meaningful, visible prose.
    for link in list(article.find_all("a")):
        link.decompose()
    for label in list(article.find_all(["h1", "h2", "h3", "p"])):
        if re.fullmatch(r"(?:Novel\s*:\s*)?Shadow Slave", label.get_text(" ", strip=True), re.I):
            label.decompose()
    placeholder_message = re.compile(
        r"(?:coming soon|not yet published|chapter not yet available|stay tuned|placeholder)", re.I,
    )
    paragraphs = []
    unknown_text = []
    seen = set()
    body_nodes = {id(p) for p in heading.find_all_next("p") if article in p.parents}
    for p in article.find_all("p"):
        text = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        if not text:
            continue
        remainder = placeholder_message.sub("", text).strip(" .!:-–—")
        if not remainder:
            continue
        unknown_text.append(text)
        key = text.casefold()
        if id(p) in body_nodes and key not in seen:
            seen.add(key)
            paragraphs.append(text)
    # Unwrapped text or unfamiliar markup is not the observed empty template.
    template_shape = (heading.parent.name == "div" and heading.parent.parent is article
                      and len(article.find_all("div")) == 1
                      and all(node.name in {"div", "p", "h1", "h2", "hr"}
                              for node in article.find_all())
                      and all(not str(text).strip() or text.find_parent(["p", "h1", "h2"])
                              for text in article.find_all(string=True)))
    body = " ".join(paragraphs)
    words = re.findall(r"[^\W\d_]+", body, re.UNICODE)
    if (len(paragraphs) < 3 or len(body) < 800 or len(words) < 150
            or len({word.casefold() for word in words}) < 40
            or sum(ch.isalpha() for ch in body) < len(body) * 0.65):
        if (not title and navigation == adjacent_urls and template_shape
                and sum(map(len, unknown_text)) <= 200
                and len(re.findall(r"[^\W\d_]+", " ".join(unknown_text))) <= 40):
            return None
        raise ParseError("chapter_data_missing")
    if not identity:
        if (heading.name != "h2" or heading.parent.name != "div"
                or heading.parent.parent is not article):
            raise ParseError("series_identity_mismatch")
        if not title and (not template_shape or navigation != adjacent_urls):
            raise ParseError("series_identity_mismatch")
    return _RentryPage(expected_chapter, title, identity, frozenset(navigation), content_digest,
                       previous_title, next_title, placeholder_digest, hidden_navigation)


def parse_rentry_chapter_page(
    html: str, url: str, expected_chapter: int, expected_title: str | None,
    *, previous_html: str | None = None, previous_chapter: int | None = None,
    previous_title: str | None = None, _required_navigation: str | None = None,
) -> ChapterReport | None:
    """Ordinary verification always uses the authoritative target."""
    page = _published_rentry_page(html, url, expected_chapter, expected_title)
    if page is None:
        return None
    if _required_navigation is not None and _required_navigation not in page.navigation:
        raise ParseError("chapter_page_confirmation_failed")
    if not page.explicit_identity:
        if page.title:
            if _normalized_title(page.title) != _normalized_title(expected_title):
                raise ParseError("series_identity_mismatch")
        else:
            if previous_html is None:
                raise _RentryContinuityRequired()
            if (chapter_validity_category(previous_chapter) is not None
                    or previous_chapter != expected_chapter - 1 or not _normalized_title(previous_title)):
                raise ParseError("series_identity_mismatch")
            previous = parse_rentry_chapter_page(
                previous_html, rentry_chapter_url(previous_chapter), previous_chapter,
                previous_title, _required_navigation=url,
            )
            if previous is None or _normalized_title(previous.title) != _normalized_title(previous_title):
                raise ParseError("series_identity_mismatch")
    return page.report("Rentry:verified_target")


def _fetch_rentry_page(site: SourceConfig, url: str, *, predecessor: bool = False) -> str | None:
    try:
        return _fetch_source_html(site, url, allow_redirects=False)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404 and exc.response.url == url:
            if predecessor:
                logging.warning("Continuity predecessor missing.")
                raise
            return None
        raise


def check_rentry(
    site: SourceConfig, expected_chapter: int | None, expected_title: str | None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> ChapterReport | None:
    # No authoritative target is a clean skip, including first setup.
    if expected_chapter is None:
        return None
    url = rentry_chapter_url(expected_chapter)
    html = _fetch_rentry_page(site, url)
    if html is None:
        return None
    try:
        return parse_rentry_chapter_page(html, url, expected_chapter, expected_title)
    except _RentryContinuityRequired:
        if (chapter_validity_category(previous_chapter) is not None
                or previous_chapter != expected_chapter - 1
                or not _normalized_title(previous_title)):
            raise
    # Fetch only the immediately preceding confirmed chapter, never follow an
    # untrusted href or scan future candidates. Anchor failures remain failures.
    previous_html = _fetch_source_html(site, rentry_chapter_url(previous_chapter), allow_redirects=False)
    return parse_rentry_chapter_page(
        html, url, expected_chapter, expected_title, previous_html=previous_html,
        previous_chapter=previous_chapter, previous_title=previous_title,
    )


@_with_response_diagnostics
def check_rentry_emergency(
    site: SourceConfig, baseline: int, baseline_title: str | None, checkpoint: dict | None = None,
    *, public_scan: bool = False, compare_pending: bool = False,
) -> list[ChapterReport]:
    """Check a bounded prefix and optionally compare an independently labeled predecessor."""
    if site.name != "Rentry" or not site.enabled or chapter_validity_category(baseline) is not None:
        raise ParseError("chapter_data_invalid")
    if baseline == MAX_CHAPTER:
        raise ParseError("chapter_data_invalid")
    if checkpoint is not None and not valid_checkpoint(checkpoint, baseline):
        raise ParseError("invalid_checkpoint_binding")
    # Both pages must pass public visibility checks before a changed label
    # can corroborate a saved fingerprint, including during emergency resume.
    verify_visibility = public_scan or checkpoint is not None
    verified = []
    previous = None
    anchor = None
    for number in range(baseline + 1, min(baseline + RENTRY_EMERGENCY_LIMIT, MAX_CHAPTER) + 1):
        url = rentry_chapter_url(number)
        try:
            html = _fetch_rentry_page(site, url)
            if html is None:
                break
            page = _published_rentry_page(
                html, url, number, None, emergency=True,
                public_scan=verify_visibility if previous is None else public_scan,
            )
            if page is None:
                break
            if page.explicit_identity:
                anchor = (number, "label", "Shadow Slave")
            else:
                prior_url = rentry_chapter_url(number - 1)
                if prior_url not in page.navigation:
                    raise ParseError("reciprocal_navigation_missing")
                if previous is None:
                    # Only the first unlabelled page can need an additional GET.
                    # An exact 404 here is an unverifiable anchor, not a clean candidate miss.
                    prior_html = _fetch_rentry_page(site, prior_url, predecessor=True)
                    previous = _published_rentry_page(
                        prior_html, prior_url, baseline, None if compare_pending else baseline_title,
                        emergency=True, public_scan=verify_visibility,
                        successor_title=page.title if checkpoint else None,
                    )
                    if previous is None:
                        raise ParseError("continuity_predecessor_missing")
                    if url not in previous.navigation:
                        raise ParseError("reciprocal_navigation_missing")
                    predecessor = None
                    if compare_pending and previous.title:
                        different = baseline_title and title_key(previous.title) != title_key(baseline_title)
                        if previous.explicit_identity:
                            # The complete article can contradict a pending title independently.
                            # It must never authorize a successor through that contradiction.
                            predecessor = VerifiedEmergencyReport(
                                site.name, baseline, previous.title, prior_url, "Rentry:predecessor",
                                checkpoint=previous.checkpoint((baseline, "label", "Shadow Slave")),
                            )
                            if different:
                                return [predecessor]
                        elif different:
                            raise ReadingDestinationConflict("chapter_heading_conflict")
                    if checkpoint is not None:
                        anchor = _resume_rentry_anchor(previous, page, baseline_title, checkpoint,
                                                       public_scan=public_scan)
                    elif previous.explicit_identity:
                        anchor = (baseline, "label", "Shadow Slave")
                    elif previous.title and _normalized_title(previous.title) == _normalized_title(baseline_title):
                        anchor = (baseline, "matched_title", previous.title)
                    else:
                        raise ParseError("series_identity_mismatch")
                    if predecessor:
                        verified.append(predecessor)
                elif url not in previous.navigation:
                    raise ParseError("reciprocal_navigation_missing")
            if number == baseline + 1:
                _check_navigation_title(page.previous_title, baseline_title)
            if previous:
                _check_navigation_title(previous.next_title, page.title)
                _check_navigation_title(page.previous_title, previous.title)
        except (ParseError, requests.RequestException, HttpFetchError) as exc:
            if not verified:
                raise
            logging.warning("Consecutive scan stopped at chapter %d. %s", number, diagnostic_summary(site, exc))
            break
        verified.append(VerifiedEmergencyReport(site.name, number, page.title, url, "Rentry:emergency_verified",
                                                checkpoint=page.checkpoint(anchor)))
        previous = page
    return verified


_PUBLIC_ANCHORS = {
    "Novel Buddy": novel_buddy_candidate_from_anchor,
    "NovelFull": novelfull_candidate_from_anchor,
    "ReadNovelFull": readnovelfull_candidate_from_anchor,
    "FreeWebNovel.net": freewebnovel_net_candidate_from_anchor,
    "FreeWebNovel": freewebnovel_candidate_from_anchor,
    "ShadowSlave.Space": shadowslave_space_candidate_from_anchor,
}


def _public_visible(tag):
    return _novel_buddy_visible(tag) and all(
        node.name not in {"button", "form", "select", "dialog"}
        and node.get("role", "").casefold() not in {"navigation", "button", "menu", "menuitem"}
        for node in (tag, *tag.parents)
    )


def _public_text(tag):
    return " ".join(word for text in tag.strings if _public_visible(text.parent) for word in text.split())


def _public_href(value):
    # Validate raw syntax before URL resolution can erase unsafe components.
    return isinstance(value, str) and len(value) <= 2048 and re.fullmatch(
        r"(?:https://[a-z0-9.-]+/|/)?[a-z0-9-]+(?:/[a-z0-9-]+)*(?:\.html)?/?", value, re.I | re.ASCII,
    )


def _check_public_identity(site, soup, expected):
    if soup.find("base", href=True):
        raise ParseError("series_identity_mismatch")
    for tag in soup.select('link[rel~="canonical"], meta[property="og:url"]'):
        value = tag.get("href" if tag.name == "link" else "content", "")
        if site.name == "Novel Buddy" and expected == site.url:
            value = value.removesuffix("?utm_source=chatgpt.com")
        if value in {"/", site.url, site.url + "/"} and not urlparse(expected).path:
            continue
        if not _public_href(value):
            raise ParseError("series_identity_mismatch")
        parsed = urlparse(urljoin(site.url, value))
        expected_path = urlparse(expected).path.rstrip("/")
        actual_path = parsed.path.rstrip("/")
        identity_ok = actual_path == expected_path
        if (site.name == "Novel Buddy" and expected == site.url
                and _novel_buddy_listing_path(parsed.path)):
            identity_ok = True
        if parsed.netloc.casefold() not in site.allowed_hosts or not identity_ok:
            raise ParseError("series_identity_mismatch")


_SPACE_LISTING_LABEL = re.compile(
    r"(?:([0-9]{1,5}) )?(?:Shadow Slave )?Chapter ([0-9]{1,5})(?: New)?(?:\s*[:–—-]\s*(.+))?",
    re.I,
)


def _visible_markers(soup, pattern):
    return [
        marker for marker in soup.find_all(string=re.compile(pattern, re.I))
        if not isinstance(marker, Comment) and marker.parent and _public_visible(marker.parent)
    ]


def _anchors_after_marker(container, marker, pattern):
    if container is None:
        return []
    descendants = list(container.descendants)
    try:
        marker_index = descendants.index(marker)
    except ValueError:
        return []
    anchors = []
    for item in descendants[marker_index + 1:]:
        if (getattr(item, "name", None) in {"h1", "h2", "h3", "h4", "h5", "h6"}
                and item.get_text(" ", strip=True)
                and not re.search(pattern, item.get_text(" ", strip=True), re.IGNORECASE)):
            break
        if getattr(item, "name", None) == "a" and item.get("href"):
            anchors.append(item)
    return anchors


def _public_latest_anchors(site, soup, marker, pattern):
    """Collect listing anchors for the current public templates without using catalogs."""
    if site.name == "ShadowSlave.Space":
        container = marker.find_parent("section") or marker.find_parent(["article", "div", "main"])
        return _anchors_after_marker(container, marker, pattern)
    if site.name == "ReadNovelFull":
        parent = marker.parent
        container = parent.find_parent(["div", "section", "article", "li", "p"]) if parent else None
        anchors = _anchors_after_marker(container or parent, marker, pattern)
        if anchors:
            return anchors
        sibling = parent.find_next_sibling() if parent is not None else None
        found = []
        while sibling is not None:
            if getattr(sibling, "name", None) == "a" and sibling.get("href"):
                found.append(sibling)
            elif getattr(sibling, "find_all", None):
                found.extend(sibling.find_all("a", href=True))
            sibling = sibling.find_next_sibling()
        return found
    if site.name == "FreeWebNovel.net":
        wrap = marker.find_parent(["section", "article", "div"])
        anchors = _anchors_after_marker(wrap, marker, pattern)
        if anchors:
            return anchors
        listing = wrap.find_next_sibling() if wrap is not None else None
        if (listing and listing.name in {"div", "ul", "ol"}
                and not listing.find(re.compile(r"^h[1-6]$"))):
            return listing.find_all("a", href=True)
        return []
    return _latest_anchors(soup, marker, pattern, public=True)


def _shadowslave_space_listing_match(text):
    normalized = re.sub(r"\s+", " ", text or "").strip()
    match = _SPACE_LISTING_LABEL.fullmatch(normalized)
    if not match or match[1] and match[1] != match[2]:
        return None
    if match[3] and (not _normalized_title(match[3]) or is_non_chapter_title(match[3])):
        return None
    return match


def _shadowslave_space_public_candidate(anchor, base_url):
    """Accept listing cards whose visible label agrees with decorative number/New text."""
    visible = _public_text(anchor)
    full = " ".join(anchor.get_text(" ", strip=True).split())
    visible_match = _shadowslave_space_listing_match(visible)
    if not visible_match:
        return None
    if full.split() != visible.split():
        full_match = _shadowslave_space_listing_match(full)
        if not full_match or full_match[2] != visible_match[2]:
            return None
        if full_match[3] and visible_match[3] and (
                _normalized_title(full_match[3]) != _normalized_title(visible_match[3])):
            return None
        title = visible_match[3] or full_match[3]
    else:
        title = visible_match[3]
    link = shadowslave_space_candidate_from_anchor(anchor, base_url)
    if not link or str(link.chapter) != visible_match[2]:
        return None
    return ChapterReport("", link.chapter, clean_title(title) if title else None, link.url)


def _public_anchors(site, soup):
    pattern = r"^\s*(?:\d+\s+)?Latest\s+Chapters?\b"
    if site.name == "Novel Buddy":
        pattern = r"^\s*Newest\s*$"
    if site.name == "ReadNovelFull":
        pattern = r"^\s*Latest\s+chapter\s*:?\s*$"
    markers = soup.find_all(string=re.compile(pattern, re.I))
    if site.name in {"ShadowSlave.Space", "FreeWebNovel.net", "ReadNovelFull"}:
        visible = _visible_markers(soup, pattern)
        if not markers and site.name != "ReadNovelFull":
            return False, soup.find_all("a", href=True)
        if len(visible) != 1:
            raise ParseError("chapter_data_missing")
        return True, _public_latest_anchors(site, soup, visible[0], pattern)
    if not markers and site.name != "ReadNovelFull":
        return False, soup.find_all("a", href=True)
    if len(markers) != 1 or not _public_visible(markers[0].parent):
        raise ParseError("chapter_data_missing")
    return True, _latest_anchors(soup, markers[0], pattern, public=True)


def _public_numbered(site, anchor, text, scoped):
    # Some legacy parsers intentionally accept a bare href when a target is
    # known. Independent publication requires a visible release label as well.
    if site.name == "ShadowSlave.Space":
        return _shadowslave_space_public_candidate(anchor, site.url)
    if not text or text.split() != anchor.get_text(" ", strip=True).split():
        return None
    if site.name == "FreeWebNovel":
        return freewebnovel_candidate_from_anchor(anchor, site.url, allow_title_only=scoped)
    elif site.name == "Novel Buddy":
        if not parse_novel_buddy_chapter_text(text) and not _title_only_label(_NOVEL_BUDDY_TIME.sub("", text)):
            return None
    else:
        label = re.fullmatch(r"(?:Shadow Slave )?Ch(?:apter)?\.?\s*[0-9]{1,5}"
                             r"(?:(?:\s*[:–—-]\s*|\s+)([^|]+))?", text, re.I)
        if not label or label[1] and (not _normalized_title(label[1]) or is_non_chapter_title(label[1])):
            return None
    return _PUBLIC_ANCHORS[site.name](anchor, site.url)


def _unchanged_title(site, anchor, baseline, title):
    if (not baseline or not title or not _public_visible(anchor) or not _public_href(anchor.get("href"))
            or _public_text(anchor).split() != anchor.get_text(" ", strip=True).split()):
        return False
    if site.name == "Novel Buddy":
        candidate = _novel_buddy_title_candidate(anchor, site.url)
    elif site.name in {"NovelFull", "ReadNovelFull", "FreeWebNovel.net"}:
        candidate = _title_slug_candidate(anchor, site.url, set(site.allowed_hosts))
    else:
        return False
    if not candidate or _normalized_title(candidate[0]) != _normalized_title(title):
        return False
    detail = BeautifulSoup(_fetch_source_html(site, candidate[1]), "html.parser")
    _check_public_identity(site, detail, candidate[1])
    for heading in detail.find_all(["h1", "h2"]):
        heading.string = _public_text(heading)
    if site.name == "Novel Buddy":
        _confirm_novel_buddy_chapter_page(str(detail), baseline, title)
    else:
        _confirm_title_only_chapter_page(str(detail), title)
    return True


def _enrich_public_space(site, report):
    try:
        detail = BeautifulSoup(_fetch_source_html(site, report.url), "html.parser")
    except Exception as exc:
        logging.warning("Public title enrichment failed safely: %s", safe_exception_category(exc))
        return report
    try:
        _check_public_identity(site, detail, report.url)
    except ParseError:
        return None
    titles = {}
    for heading in detail.find_all(["h1", "h2", "title"]):
        text = _public_text(heading)
        label = parse_chapter_text(text)
        if label and (not re.match(r"^(?:Shadow Slave )?Chapter\b", text, re.I)
                      or any(int(n) != report.chapter for n in re.findall(r"\bChapter\s+([0-9]+)", text, re.I))):
            return None
        heading.string = text
        try:
            title = parse_shadowslave_space_chapter_title(str(heading), report.chapter)
        except Exception as exc:
            logging.warning("Public title parser failed safely: %s", safe_exception_category(exc))
            return report
        if title:
            titles[title_key(title)] = title
    if len(titles) > 1:
        return None
    return ChapterReport(site.name, report.chapter, next(iter(titles.values()), None), report.url)


def _structured_disputes(listing: _NovelBuddyListing) -> set[int]:
    """Check newest-first order once per disputed chapter, keeping both claims."""
    titles = {}
    for row in listing.rows:
        report = row.report
        if report and valid_evidence(dict(source="Novel Buddy", chapter=report.chapter,
                                          title=report.title, url=report.url)):
            titles.setdefault(report.chapter, set()).add(title_key(report.title))
    disputed = {number for number, keys in titles.items() if len(keys) > 1}
    layout = []
    seen = set()
    for row in listing.rows:
        if row.report and row.report.chapter in disputed:
            # Only the layout check uses the first position. Malformed rows
            # still participate in its vetoes and no duplicate can be published.
            if row.report.chapter in seen:
                continue
            seen.add(row.report.chapter)
        layout.append(row)
    if not _NovelBuddyListing(layout, listing.identity, listing.newest).latest():
        raise ParseError("chapter_data_invalid")
    return disputed


@_with_response_diagnostics
def check_public_listing(
    site: SourceConfig, baseline: int | None, baseline_title: str | None, pending_first: int | None,
) -> list[ChapterReport]:
    """Keep independently numbered releases through cross-source comparison."""
    if not site.enabled or site.name not in _PUBLIC_ANCHORS or site not in PUBLIC_SITES:
        raise ParseError("chapter_data_invalid")
    soup = BeautifulSoup(_fetch_source_html(site), "html.parser")
    if challenge_suspected(soup):
        raise ParseError("chapter_data_missing")
    _check_public_identity(site, soup, site.url)
    for heading in soup.find_all("h1"):
        label = _public_text(heading)
        if (label and not re.search(r"\bShadow\s*Slave\b", label, re.I)
                and not re.fullmatch(r"(?:Latest )?Chapters?", label, re.I)):
            raise ParseError("series_identity_mismatch")

    listing = _novel_buddy_listing(soup, site.url, public_scan=True) if site.name == "Novel Buddy" else None
    veto = set()
    scoped = False
    unchanged = False
    if listing is not None:
        # Apply the structured listing's target-specific duplicate and malformed
        # row checks to each release. Never fall back to unstructured links.
        conflicts = _structured_disputes(listing)
        # Index malformed claims and repeated title slugs once for the whole
        # list. Re-running latest(target) for each chapter would be quadratic.
        slugs = set()
        ambiguous = set()
        for row in listing.rows:
            if not row.report:
                veto.update(row.numbers)
                ambiguous.update(row.slugs)
            else:
                slug = _title_slug(row.report.title)
                if slug in slugs:
                    ambiguous.add(slug)
                slugs.add(slug)
        # A repeated slug must not erase one side of a verified dispute.
        candidates = [row.report for row in listing.rows if row.report and (
            row.report.chapter in conflicts or _title_slug(row.report.title) not in ambiguous
        )]
    else:
        scoped, anchors = _public_anchors(site, soup)
        candidates = []
        first_listing = True
        for index, anchor in enumerate(anchors):
            href = anchor.get("href")
            text = _public_text(anchor) if _public_href(href) else ""
            path = listing_path(site.name, urljoin(site.url, href)) if text else None
            report = _public_numbered(site, anchor, text, scoped) if path else None
            if path and any(n != path[1] for n in re.findall(
                    r"\bCh(?:apter)?\.?\s*([0-9]{1,5})\b", text, re.I)):
                veto.add(int(path[1]))
                report = None
            # Homepage listings may begin with a non-chapter control link.
            first_claim = path if site.name == "ShadowSlave.Space" else index == 0
            if site.name == "ShadowSlave.Space":
                first_claim = bool(
                    path
                    or re.search(r"/chapters/\d+", href or "")
                    or _shadowslave_space_listing_match(text)
                    or _shadowslave_space_listing_match(_public_text(anchor) if href else "")
                )
            if scoped and first_listing and first_claim:
                first_listing = False
                if not report:
                    if (site.name == "ReadNovelFull" and len(anchors) != 1
                            or not _unchanged_title(site, anchor, baseline, baseline_title)):
                        raise ParseError("chapter_data_invalid")
                    unchanged = True
            if report:
                if (site.name == "FreeWebNovel.net" and report.title and path and path.lastindex == 2
                        and not slug_matches(site.name, path[2], report.title)):
                    raise ParseError("chapter_data_invalid")
                if unchanged and report.chapter > baseline:
                    raise ParseError("chapter_candidates_ambiguous")
                candidates.append(report)
        if site.name == "ReadNovelFull" and len({r.chapter for r in candidates}) > 1:
            raise ParseError("chapter_candidates_ambiguous")

    accepted = {}
    disputed = {}
    for report in candidates:
        number = report.chapter
        if baseline is not None and number > baseline + SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT:
            continue
        if not valid_evidence(dict(source=site.name, chapter=number, url=report.url, title=report.title)):
            if scoped and not unchanged and report is candidates[0]:
                raise ParseError("chapter_data_invalid")
            continue
        previous = accepted.get(number)
        if previous and previous.title and report.title and title_key(previous.title) != title_key(report.title):
            # Preserve the opposing claim even without a pending retry. A peer
            # must not reintroduce this chapter after the local comparison.
            disputed[number] = ChapterReport(site.name, number, report.title, report.url)
        if not previous or not previous.title:
            accepted[number] = ChapterReport(site.name, number, report.title, report.url)
    for number in veto:
        if number not in disputed:
            accepted.pop(number, None)
    if site.name == "ShadowSlave.Space" and accepted and not accepted[max(accepted)].title:
        number = max(accepted)
        enriched = _enrich_public_space(site, accepted.pop(number))
        if enriched:
            accepted[number] = enriched
    if not accepted:
        if unchanged:
            return []
        raise ParseError("chapter_data_missing")
    # A lone stale endpoint suffices for health. Keep every pending and
    # newer claim, including contradictory titles that must block a retry.
    latest = max(accepted)
    floor = pending_first or baseline or 0
    numbers = [n for n in sorted(accepted, reverse=True) if n == latest or n >= floor]
    return [accepted[n] for n in numbers] + [disputed[n] for n in numbers if n in disputed]


@_with_response_diagnostics
def check_public_site(
    site: SourceConfig,
    expected_chapter: int | None = None, expected_title: str | None = None,
    previous_chapter: int | None = None, previous_title: str | None = None,
) -> ChapterReport | None:
    if not site.enabled or not any(source.name == site.name and source.enabled for source in PUBLIC_SITES):
        raise ParseError("public source is disabled or unconfigured")
    logging.info("Checking %s.", site.name)
    if site.name == "Rentry":
        report = check_rentry(site, expected_chapter, expected_title, previous_chapter, previous_title)
        if report is not None:
            _log_public_success(site, report)
        return report
    soup = BeautifulSoup(_fetch_source_html(site), "html.parser")
    raw_candidates = iter_public_candidates(soup, site.url, site.name, expected_chapter, expected_title,
                                            previous_chapter, previous_title)
    chikari_api = (site.name == "Chikari" and not raw_candidates and _chikari_application_shell(soup)
                   and not challenge_suspected(soup))
    if chikari_api:
        raw_candidates = _chikari_api_candidates(site)
    candidates = filter_public_candidates(raw_candidates, site.name)
    if not candidates:
        counters = {"challenge_indicators": int(challenge_suspected(soup)),
                    "invalid_chapters": len(raw_candidates) - len(candidates)}
        if site.name == "Chikari":
            anchors = soup.find_all("a", href=True)
            series_links = 0
            for anchor in anchors:
                try:
                    path = urlparse(urljoin(site.url, anchor["href"])).path
                    series_links += int(path.startswith("/novels/shadow-slave/"))
                except (TypeError, ValueError):
                    pass
            canonical_links = sum(chikari_candidate_from_href(anchor["href"], site.url) is not None
                                  for anchor in anchors)
            counters.update(links_inspected=len(anchors), series_path_links=series_links,
                            canonical_chapter_links=canonical_links)
        error = ParseError(f"Could not find any chapter links on {site.name}.", counters=counters)
        error.challenge = bool(counters["challenge_indicators"])
        if raw_candidates:
            error.code = "PARSE_CHAPTER_INVALID"
        elif error.challenge:
            error.code = "PAGE_CHALLENGE_SUSPECTED"
        raise error
    best = max(candidates, key=lambda item: item.chapter)
    if chikari_api:
        best = _verify_chikari_api_chapter(site, best)
    elif (site.name in {"Novel Buddy", "NovelFull", "ReadNovelFull", "FreeWebNovel.net"}
          and best.title and best.chapter == expected_chapter
          and _normalized_title(best.title) == _normalized_title(expected_title)
          and parse_chapter_from_href(best.url) is None):
        page_html = _fetch_source_html(site, best.url)
        if site.name == "Novel Buddy":
            page_title = _confirm_novel_buddy_chapter_page(page_html, best.chapter, best.title)
        else:
            page_title = _confirm_title_only_chapter_page(page_html, best.title)
        best = ChapterReport("", best.chapter, page_title, best.url)
    strategy = "Chikari:verified_api_record" if chikari_api else f"{site.name}:latest_candidate"
    report = ChapterReport(site.name, best.chapter, best.title, best.url, strategy)
    if report.source == "ShadowSlave.Space" and report.title is None:
        try:
            detail = _fetch_source_html(site, report.url)
            title = parse_shadowslave_space_chapter_title(detail, report.chapter)
            report = ChapterReport(report.source, report.chapter, title, report.url, report.strategy)
        except ReadingDestinationConflict:
            raise
        except Exception as exc:
            logging.warning(
                "ShadowSlave.Space title enrichment failed safely: category=%s type=%s",
                safe_exception_category(exc),
                type(exc).__name__,
            )
    if report.source == "Chikari" and report.title is None and not chikari_api:
        try:
            title = parse_chikari_chapter_title(_fetch_source_html(site, report.url), report.chapter)
            report = ChapterReport(report.source, report.chapter, title, report.url, report.strategy)
            if title is None:
                logging.warning("Chikari title enrichment found no trustworthy matching title.")
        except Exception as exc:
            logging.warning(
                "Chikari title enrichment failed safely: category=%s type=%s",
                safe_exception_category(exc),
                type(exc).__name__,
            )
    _log_public_success(site, report)
    return report
