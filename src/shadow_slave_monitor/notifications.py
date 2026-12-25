"""ntfy notification sending and pending retry policy."""
from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import requests

from shadow_slave_monitor.config import NTFY_BASE_URL, NTFY_BODY_MAX_BYTES, NTFY_CONNECT_TIMEOUT_SECONDS, NTFY_READ_TIMEOUT_SECONDS, PENDING_RETRY_DELAYS_SECONDS, PENDING_RETRY_MAX_DELAY_SECONDS, PUBLIC_SITES
from shadow_slave_monitor.http_client import safe_exception_category
from shadow_slave_monitor.models import ChapterReport, ReadingLink, first_new_chapter, unique_reading_links
from shadow_slave_monitor.parsers import ParseError, chapter_validity_category, rentry_chapter_url
from shadow_slave_monitor.public_evidence import public_coverage
from shadow_slave_monitor.state_manager import parse_int
from shadow_slave_monitor.timeutil import iso_now, parse_iso_datetime, utc_now

class NotificationConfigError(RuntimeError):
    pass

class NotificationDeliveryError(RuntimeError):
    def __init__(self, category: str, status_code: int | None = None, retry_after_seconds: int | None = None) -> None:
        super().__init__(category)
        self.category = category
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds

def retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    try:
        seconds = int(value.strip())
        return seconds if 0 <= seconds <= PENDING_RETRY_MAX_DELAY_SECONDS else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    delay = int((dt.timestamp() - utc_now().timestamp()))
    return max(0, min(delay, PENDING_RETRY_MAX_DELAY_SECONDS))

NEW_CHAPTER_NOTIFICATION_TITLE = "Shadow Slave Chapter Monitor"
_SOURCE_DISPLAY_NAMES = {"ShadowSlave.Space": "ShadowSlave Space"}


def new_chapter_count(previous_seen: int | None, latest_chapter: int) -> int:
    """Return the actual chapter gap, with one as the safe fallback."""
    first = first_new_chapter(previous_seen, latest_chapter)
    return latest_chapter - first + 1 if first is not None else 1


def source_names(source: str, coverage: tuple[tuple[str, int], ...] = ()) -> list[str]:
    """Normalize aggregated sources into configured order without losing unknowns."""
    supplied = [name.strip() for name in source.split(",") if name.strip()]
    supplied.extend(name for name, _ in coverage)
    unique = list(dict.fromkeys(supplied))
    configured = {site.name: index for index, site in enumerate(PUBLIC_SITES)}
    known = sorted((name for name in unique if name in configured), key=configured.__getitem__)
    return [*known, *(name for name in unique if name not in configured)]


def _ordered_reading_links(links: tuple[ReadingLink, ...], names: list[str]) -> tuple[ReadingLink, ...]:
    by_source = {link.source: link for link in unique_reading_links(links)}
    return tuple(by_source[name] for name in names if name in by_source)


def reading_links_for_report(previous_seen: int | None, report: ChapterReport) -> tuple[ReadingLink, ...]:
    first = first_new_chapter(previous_seen, report.chapter)
    names = source_names(report.source, report.coverage)
    candidates = [*report.reading_links]
    if report.reading_link:
        candidates.append(report.reading_link)
    links = [link for link in candidates if link.matches(first, names)]
    # Ordinary exact-target attribution already verifies publication for this source,
    # even when the aggregate URL belongs to another member of the report.
    if (first is not None and first == report.chapter and "Rentry" in names
            and report.strategy not in {"emergency", "pending", "public"}
            and not any(link.source == "Rentry" for link in links)):
        synthesized = ReadingLink("Rentry", first, rentry_chapter_url(first))
        if synthesized.matches(first, names):
            links.append(synthesized)
    return _ordered_reading_links(tuple(links), names)


def reading_link_for_report(previous_seen: int | None, report: ChapterReport) -> ReadingLink | None:
    links = reading_links_for_report(previous_seen, report)
    return links[0] if links else None


def source_lines(source: str, *, reading_link: ReadingLink | None = None,
                 reading_links: tuple[ReadingLink, ...] = (), include_urls: bool = True,
                 coverage: tuple[tuple[str, int], ...] = ()) -> list[str]:
    names = source_names(source, coverage)
    configured_urls = {site.name: site.url for site in PUBLIC_SITES}
    destinations = {link.source: link.url for link in reading_links}
    if reading_link:
        destinations.setdefault(reading_link.source, reading_link.url)
    lines = []
    for name in names:
        url = destinations.get(name) or configured_urls.get(name)
        # Unknown historical attribution remains visible, but its stored URL is untrusted.
        label = _SOURCE_DISPLAY_NAMES.get(name, name)
        numbers = [str(n) for n in sorted({number for site, number in coverage if site == name})]
        if numbers:
            label += " (" + ", ".join(numbers) + ")"
        lines.append(f"{label} [{url}]" if include_urls and url else label)
    return lines


def _fits_ntfy_body(body: str) -> bool:
    return len(body.encode("utf-8")) <= NTFY_BODY_MAX_BYTES

def notification_body(previous_seen: int | None, latest: ChapterReport) -> str:
    if chapter_validity_category(latest.chapter) is not None:
        raise ParseError("chapter_data_invalid")
    count = new_chapter_count(previous_seen, latest.chapter)
    availability = (
        "There is 1 new chapter available on the free sites."
        if count == 1 else f"There are {count} new chapters available on the free sites."
    )
    coverage = latest.coverage if count > 1 else ()
    if coverage:
        availability = f"The latest public chapter advanced by {count}. Verified chapters are listed by source."
    latest_line = f"Latest Chapter: {latest.chapter}" + (f" — {latest.title}" if latest.title else "")
    names = source_names(latest.source, coverage)
    heading = "SOURCE:" if len(names) == 1 else "SOURCES:"

    def build(lines: list[str], chapter_line: str = latest_line) -> str:
        return "\n".join([availability, chapter_line, "", heading, *lines])

    body = build(source_lines(latest.source, coverage=coverage,
                              reading_links=reading_links_for_report(previous_seen, latest)))
    if _fits_ntfy_body(body):
        return body

    # URLs are the least important and largest optional part of an overlong body.
    body = build(source_lines(latest.source, coverage=coverage, include_urls=False))
    if _fits_ntfy_body(body):
        return body

    # Keep the chapter number and as many complete source names as possible.  Never
    # truncate a URL or split a Unicode character while applying this rare fallback.
    kept: list[str] = []
    for name in source_lines(latest.source, coverage=coverage, include_urls=False):
        candidate = build([*kept, name], f"Latest Chapter: {latest.chapter}")
        if not _fits_ntfy_body(candidate):
            break
        kept.append(name)
    return build(kept, f"Latest Chapter: {latest.chapter}")

def _post_ntfy(topic: str, title: str, body: str) -> None:
    url = f"{NTFY_BASE_URL}/{topic}"
    try:
        response = requests.post(url, data=body.encode("utf-8"), headers={"Title": title}, timeout=(NTFY_CONNECT_TIMEOUT_SECONDS, NTFY_READ_TIMEOUT_SECONDS))
        retry_after = retry_after_seconds(response.headers.get("Retry-After"))
        if response.status_code >= 400:
            raise NotificationDeliveryError("http_error", response.status_code, retry_after)
    except NotificationDeliveryError:
        raise
    except requests.RequestException as exc:
        raise NotificationDeliveryError(safe_exception_category(exc), None, None) from exc

def send_new_chapter(topic: str | None, previous_seen: int | None, latest: ChapterReport) -> None:
    if not topic:
        raise NotificationConfigError("NTFY_NEWCHAPTER is missing")
    _post_ntfy(topic, NEW_CHAPTER_NOTIFICATION_TITLE, notification_body(previous_seen, latest))
    logging.info("Sent ntfy notification for chapter %s.", latest.chapter)

def send_watchdog(topic: str | None, body: str) -> None:
    if not topic:
        raise NotificationConfigError("NTFY_ERROR_TOPIC is missing")
    _post_ntfy(topic, "Shadow Slave monitor error", body)
    logging.info("Watchdog ntfy alert sent.")

def retry_delay_seconds(attempt_count: int, retry_after: int | None = None) -> int:
    if retry_after is not None:
        return min(max(0, retry_after), PENDING_RETRY_MAX_DELAY_SECONDS)
    if attempt_count <= len(PENDING_RETRY_DELAYS_SECONDS):
        return PENDING_RETRY_DELAYS_SECONDS[attempt_count - 1]
    return PENDING_RETRY_MAX_DELAY_SECONDS

def pending_from_report(previous_seen: int | None, latest: ChapterReport, err: NotificationDeliveryError | NotificationConfigError | None = None) -> dict[str, Any]:
    now = utc_now(); now_s = now.isoformat(timespec="seconds")
    status = err.status_code if isinstance(err, NotificationDeliveryError) else None
    category = err.category if isinstance(err, NotificationDeliveryError) else ("configuration_error" if err else None)
    delay = retry_delay_seconds(1, err.retry_after_seconds if isinstance(err, NotificationDeliveryError) else None)
    pending = {
        "previous_seen": previous_seen,
        "first_pending_chapter": (previous_seen + 1) if previous_seen is not None else latest.chapter,
        "latest_pending_chapter": latest.chapter,
        "title": latest.title,
        "sources": source_names(latest.source),
        "url": latest.url,
        "created_at": now_s,
        "first_failure_at": now_s,
        "last_attempt_at": now_s,
        "next_retry_at": (now + timedelta(seconds=delay)).isoformat(timespec="seconds"),
        "attempt_count": 1,
        "last_error_category": category,
        "last_http_status": status,
    }

    _store_pending_reading_links(pending, reading_links_for_report(previous_seen, latest))
    return pending


def _store_pending_reading_links(pending: dict[str, Any], links: tuple[ReadingLink, ...]) -> None:
    pending.pop("first_chapter_link", None)
    pending.pop("first_chapter_links", None)
    if not links:
        return
    pending["first_chapter_link"] = asdict(links[0])
    if len(links) > 1:
        pending["first_chapter_links"] = [asdict(link) for link in links]


def _records_from_pending_links(pending: dict[str, Any]) -> list[object]:
    records: list[object] = []
    stored = pending.get("first_chapter_links")
    if isinstance(stored, list):
        records.extend(stored)
    if "first_chapter_link" in pending:
        records.append(pending["first_chapter_link"])
    return records


def pending_reading_links(pending: dict[str, Any], *, stored_only: bool = False) -> tuple[ReadingLink, ...]:
    latest = pending["latest_pending_chapter"]
    first = first_new_chapter(pending.get("previous_seen"), latest)
    if first is None or first != pending.get("first_pending_chapter"):
        return ()
    sources = pending["sources"]
    stored_present = "first_chapter_link" in pending or "first_chapter_links" in pending
    links = [link for record in _records_from_pending_links(pending)
             if (link := ReadingLink.from_record(record, first, sources))]
    if stored_present or stored_only:
        return _ordered_reading_links(tuple(links), sources)
    # Older writers saved only the endpoint. It proves the start of a single release.
    if first == latest and "public_provenance" not in pending:
        record = pending.get("emergency_provenance")
        if record:
            link = ReadingLink(record["source"], record["chapter"], record["evidence_url"])
            return (link,) if link.matches(first, sources) else ()
        if "Rentry" in sources:
            link = ReadingLink("Rentry", first, rentry_chapter_url(first))
            return (link,) if link.matches(first, sources) else ()
    return ()


def pending_reading_link(pending: dict[str, Any]) -> ReadingLink | None:
    links = pending_reading_links(pending)
    return links[0] if links else None


def report_from_pending(pending: dict[str, Any]) -> tuple[int | None, ChapterReport]:
    previous_seen = parse_int(pending.get("previous_seen")) if pending.get("previous_seen") is not None else None
    sources = pending.get("sources") if isinstance(pending.get("sources"), list) else []
    source = ", ".join(source_names(",".join(str(s) for s in sources)))
    strategy = "emergency" if "emergency_provenance" in pending else "pending"
    proof = pending.get("public_provenance")
    coverage = public_coverage(proof) if proof else ()
    if proof:
        source = ", ".join(dict.fromkeys(row["source"] for row in proof["evidence"]))
    stored = pending_reading_links(pending, stored_only=True)
    reconstructed = pending_reading_links(pending)
    return previous_seen, ChapterReport(source, int(pending["latest_pending_chapter"]), pending.get("title"),
                                        pending.get("url", ""), strategy, coverage=coverage,
                                        reading_link=reconstructed[0] if reconstructed else None,
                                        reading_links=stored)

def pending_due(pending: dict[str, Any]) -> bool:
    due = parse_iso_datetime(pending.get("next_retry_at"))
    return due is None or utc_now() >= due

def update_pending_after_failure(pending: dict[str, Any], err: NotificationDeliveryError | NotificationConfigError) -> None:
    now = utc_now(); attempts = (parse_int(pending.get("attempt_count")) or 0) + 1
    retry_after = err.retry_after_seconds if isinstance(err, NotificationDeliveryError) else None
    pending["attempt_count"] = attempts
    pending["last_attempt_at"] = now.isoformat(timespec="seconds")
    pending["next_retry_at"] = (now + timedelta(seconds=retry_delay_seconds(attempts, retry_after))).isoformat(timespec="seconds")
    pending["last_error_category"] = err.category if isinstance(err, NotificationDeliveryError) else "configuration_error"
    pending["last_http_status"] = err.status_code if isinstance(err, NotificationDeliveryError) else None

def merge_pending(
    pending: dict[str, Any] | None, previous_seen: int | None, latest: ChapterReport,
    err: NotificationDeliveryError | NotificationConfigError | None = None, *,
    destination_conflict: bool = False,
) -> dict[str, Any]:
    if pending is None:
        return pending_from_report(previous_seen, latest, err)
    if latest.chapter < pending["latest_pending_chapter"]:
        return pending
    original_links = pending_reading_links(pending)
    if (latest.strategy == "public" and "first_chapter_link" not in pending
            and "first_chapter_links" not in pending
            and "emergency_provenance" not in pending):
        # A legacy fallback URL reconstructed for display is not stored proof.
        original_links = ()
    if latest.chapter > pending["latest_pending_chapter"]:
        pending.pop("emergency_provenance", None)
        pending.pop("public_provenance", None)
        pending["latest_pending_chapter"] = latest.chapter
        pending["title"] = latest.title
        pending["url"] = latest.url
        pending["sources"] = source_names(latest.source, latest.coverage)
    elif latest.strategy == "public":
        pending["sources"] = source_names(latest.source, latest.coverage)
    elif "emergency_provenance" not in pending and "public_provenance" not in pending:
        existing = ",".join(str(s) for s in pending.get("sources", []))
        pending["sources"] = source_names(f"{existing},{latest.source}")
    first = first_new_chapter(previous_seen, latest.chapter)
    kept: list[ReadingLink] = []
    if not destination_conflict and previous_seen == pending["previous_seen"] and first == pending["first_pending_chapter"]:
        for link in (*original_links, *reading_links_for_report(previous_seen, latest)):
            if link.matches(first, pending["sources"]):
                kept.append(link)
    _store_pending_reading_links(pending, _ordered_reading_links(tuple(kept), pending["sources"]))
    return pending
