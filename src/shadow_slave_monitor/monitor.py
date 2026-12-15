#!/usr/bin/env python3
"""Entry point for Shadow Slave chapter monitoring."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from enum import StrEnum
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from shadow_slave_monitor import config, public_scan
from shadow_slave_monitor.config import MONITOR_RESULT_PATH, PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT, PUBLIC_SITE_ORDER, PUBLIC_SITE_WORKERS, PUBLIC_SITES, PUBLIC_SOURCE_RECOVERY_PROBE_INTERVAL, PUBLIC_SOURCE_RECOVERY_PROBE_WINDOW, STATE_PATH, SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT, WEBNOVEL_CHECK_INTERVAL, WEBNOVEL_CHECK_WINDOW, WEBNOVEL_EMERGENCY_FAILURE_LIMIT, WEBNOVEL_SOURCE
from shadow_slave_monitor.diagnostics import diagnostic_summary
from shadow_slave_monitor.models import VerifiedEmergencyReport, ChapterReport, Health, ReadingLink, RunResult, first_new_chapter
from shadow_slave_monitor.emergency import EMERGENCY_SITES, RENTRY_EMERGENCY_LIMIT, emergency_evidence_url
from shadow_slave_monitor.notifications import NotificationConfigError, NotificationDeliveryError, merge_pending, pending_due, pending_reading_link, report_from_pending, send_new_chapter, update_pending_after_failure
from shadow_slave_monitor.http_client import HttpFetchError
from shadow_slave_monitor.parsers import ParseError, ReadingDestinationConflict, check_public_site, check_webnovel, check_rentry, check_rentry_emergency, check_telegram_emergency_reports, require_valid_webnovel_report
from shadow_slave_monitor.state_manager import StateError, load_state, parse_int, public_cycle_boundary, save_state
from shadow_slave_monitor.timeutil import utc_now


class PendingDeliveryOutcome(StrEnum):
    NONE = "none"
    NOT_DELIVERED = "not_delivered"
    DELIVERED = "delivered"

TARGET_AWARE_PUBLIC_SOURCES = frozenset({
    "Telegram", "Novel Buddy", "FreeWebNovel", "NovelFull",
    "ReadNovelFull", "FreeWebNovel.net",
    "Rentry",
})

def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

def write_result(result: RunResult) -> None:
    MONITOR_RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    MONITOR_RESULT_PATH.write_text(json.dumps({"result": result.status.value, "reasons": result.reasons, "degraded_reasons": result.degraded_reasons}, indent=2) + "\n", encoding="utf-8")

def fail_and_save(result: RunResult, state: dict[str, Any] | None, reason: str) -> None:
    result.fail(reason)
    if state is not None:
        try:
            save_state(state)
        except Exception as exc:
            logging.error("Could not persist failed monitor state safely: %s", type(exc).__name__)
            result.fail("repository state could not be safely persisted")

def public_source_name_list(reports: list[ChapterReport]) -> str:
    return ", ".join(report.source for report in reports)

def aggregate_reports_for_chapter(reports: list[ChapterReport], chapter: int) -> ChapterReport | None:
    matching = [r for r in reports if r.chapter == chapter]
    if not matching:
        return None
    matching.sort(key=lambda r: PUBLIC_SITE_ORDER.get(r.source, 999))
    title = next((r.title for r in matching if r.title), None)
    first = matching[0]
    return ChapterReport(
        ", ".join(r.source for r in matching),
        chapter,
        title,
        first.url,
        ",".join(r.strategy for r in matching),
    )

def public_source_recovery_window_open() -> bool:
    """Return whether suppressed sources receive their deterministic UTC probe."""
    now = utc_now()
    elapsed = now.minute * 60 + now.second + now.microsecond / 1_000_000
    return elapsed % PUBLIC_SOURCE_RECOVERY_PROBE_INTERVAL.total_seconds() < PUBLIC_SOURCE_RECOVERY_PROBE_WINDOW.total_seconds()

def check_public_sites(
    result: RunResult,
    failure_counts: dict[str, int] | None = None,
    expected_chapter: int | None = None,
    expected_title: str | None = None,
    previous_chapter: int | None = None,
    previous_title: str | None = None,
) -> list[ChapterReport]:
    failure_counts = failure_counts if failure_counts is not None else {}
    enabled = [s for s in PUBLIC_SITES if s.enabled]
    for site in PUBLIC_SITES:
        if not site.enabled:
            logging.info("Skipping disabled public site: %s.", site.name)
    eligible = []
    waiting: set[str] = set()
    suppressed: list[str] = []
    recovery_window = public_source_recovery_window_open()
    for site in enabled:
        if site.name == "Rentry" and expected_chapter is None:
            logging.info("Skipping %s without a confirmed chapter target.", site.name)
            waiting.add(site.name)
            continue
        if failure_counts.get(site.name, 0) >= PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT and not recovery_window:
            suppressed.append(site.name)
            logging.info(
                "Skipping %s because it is temporarily suppressed after consecutive failures; periodic recovery probes remain enabled.",
                site.name,
            )
        else:
            eligible.append(site)
            if failure_counts.get(site.name, 0) >= PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT:
                logging.info("Retrying previously suppressed public source during recovery window: %s.", site.name)
    if suppressed and not eligible:
        result.fail("every enabled public source is temporarily suppressed outside the recovery window")
        return []
    reports_by_name: dict[str, ChapterReport] = {}
    errors: dict[str, Exception] = {}
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=min(PUBLIC_SITE_WORKERS, len(eligible) or 1)) as executor:
        futures = {}
        for site in eligible:
            if site.name in TARGET_AWARE_PUBLIC_SOURCES and expected_chapter is not None:
                future = executor.submit(
                    check_public_site, site, expected_chapter, expected_title,
                    previous_chapter, previous_title,
                )
            else:
                future = executor.submit(check_public_site, site)
            futures[future] = site
        for future in as_completed(futures):
            site = futures[future]
            try:
                report = future.result()
                if site.name == "Rentry" and report is None:
                    waiting.add(site.name)
                else:
                    reports_by_name[site.name] = report
            except Exception as exc:
                errors[site.name] = exc
    reports: list[ChapterReport] = []
    for site in eligible:
        if site.name in waiting:
            # A genuine 404 or recognized empty template is an availability check.
            # It must never accumulate failures or suppress later publication.
            failure_counts.pop(site.name, None)
        elif site.name in reports_by_name:
            report = reports_by_name[site.name]
            reports.append(report)
            failure_counts.pop(site.name, None)
        else:
            exc = errors[site.name]
            count = min(failure_counts.get(site.name, 0) + 1, PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT)
            failure_counts[site.name] = count
            failures.append(site.name)
            logging.warning("%s", diagnostic_summary(site, exc))
            logging.warning(
                "%s consecutive public-source failures for current watch cycle: %s/%s.",
                site.name, count, PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT,
            )
            if count == PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT:
                logging.warning(
                    "%s is temporarily suppressed after consecutive failures; periodic recovery probes remain enabled.", site.name
                )
    if failures and reports:
        result.degrade("optional public sources failed: " + ", ".join(sorted(failures)))
    if suppressed and reports:
        result.degrade("optional public sources temporarily suppressed: " + ", ".join(suppressed))
    if not reports and (not waiting or failures or suppressed):
        result.fail("every enabled public source failed or produced no trustworthy result")
    reports.sort(key=lambda r: PUBLIC_SITE_ORDER.get(r.source, 999))
    return reports

def set_watch_webnovel(state: dict[str, Any]) -> None:
    state["mode"] = "watch_webnovel"
    state["target_chapter"] = None
    state["target_title"] = None
    state["target_url"] = None
    state["public_source_failures"] = {}

def update_webnovel(state: dict[str, Any], report: ChapterReport, result: RunResult) -> bool:
    previous = parse_int(state.get("latest_webnovel"))
    if previous is not None and report.chapter < previous:
        result.fail(f"WebNovel regression rejected: reported {report.chapter} below stored {previous}")
        logging.error("WebNovel regression rejected: reported=%s stored=%s", report.chapter, previous)
        return False
    state["latest_webnovel"] = report.chapter
    state["latest_webnovel_title"] = report.title
    return True

def force_webnovel_check_enabled() -> bool:
    return os.environ.get("SHADOW_SLAVE_FORCE_WEBNOVEL_CHECK", "").strip().lower() in {"1", "true", "yes", "on"}

def webnovel_check_window_open() -> bool:
    """Return whether the current UTC time is in the deterministic WebNovel check window."""
    now = utc_now()
    elapsed_since_hour = now.minute * 60 + now.second + (now.microsecond / 1_000_000)
    interval_seconds = WEBNOVEL_CHECK_INTERVAL.total_seconds()
    window_seconds = WEBNOVEL_CHECK_WINDOW.total_seconds()
    return elapsed_since_hour % interval_seconds < window_seconds

def webnovel_due() -> bool:
    if force_webnovel_check_enabled():
        logging.info("Forcing WebNovel check because SHADOW_SLAVE_FORCE_WEBNOVEL_CHECK is enabled.")
        return True
    return webnovel_check_window_open()

def required_webnovel_check(state: dict[str, Any], result: RunResult) -> ChapterReport | None:
    try:
        report = check_webnovel(WEBNOVEL_SOURCE)
        require_valid_webnovel_report(report)
    except Exception as exc:
        result.fail("WebNovel could not be requested or parsed while needed")
        logging.error("%s", diagnostic_summary(WEBNOVEL_SOURCE, exc))
        return None
    if not update_webnovel(state, report, result):
        return None
    return report

def try_deliver_pending(state: dict[str, Any], result: RunResult) -> PendingDeliveryOutcome:
    pending = state.get("pending_notification")
    if pending is None:
        return PendingDeliveryOutcome.NONE
    if pending.get("conflicted_chapters"):
        result.fail("pending publication evidence is disputed")
        return PendingDeliveryOutcome.NOT_DELIVERED
    previous_seen, report = report_from_pending(pending)
    latest_seen = parse_int(state.get("latest_seen"))
    if (previous_seen != latest_seen or state["mode"] == "watch_public_sites"
            and "first_chapter_link" not in pending and "emergency_provenance" not in pending):
        report = replace(report, reading_link=None)
    if latest_seen is not None and report.chapter <= latest_seen:
        result.fail("pending notification is not newer than latest_seen")
        return PendingDeliveryOutcome.NOT_DELIVERED
    if not pending_due(pending):
        result.fail("required pending chapter notification remains undelivered")
        return PendingDeliveryOutcome.NOT_DELIVERED
    try:
        send_new_chapter(os.environ.get("NTFY_NEWCHAPTER"), previous_seen, report)
    except (NotificationDeliveryError, NotificationConfigError) as exc:
        category = exc.category if isinstance(exc, NotificationDeliveryError) else "configuration_error"
        logging.warning("Pending ntfy delivery failed safely: category=%s status=%s", category, getattr(exc, "status_code", None))
        update_pending_after_failure(pending, exc)
        result.fail("required pending chapter notification remains undelivered")
        return PendingDeliveryOutcome.NOT_DELIVERED
    state["latest_seen"] = report.chapter
    state["latest_title"] = report.title
    state["latest_url"] = report.url
    state["pending_notification"] = None
    if "emergency_provenance" in pending:
        state["emergency_provenance"] = pending["emergency_provenance"]
    if "public_provenance" in pending:
        state["public_provenance"] = pending["public_provenance"]
    if state["mode"] != "watch_public_sites":
        set_watch_webnovel(state)
    return PendingDeliveryOutcome.DELIVERED

def queue_or_send(state: dict[str, Any], report: ChapterReport, result: RunResult) -> None:
    previous_seen = parse_int(state.get("latest_seen"))
    try:
        send_new_chapter(os.environ.get("NTFY_NEWCHAPTER"), previous_seen, report)
    except (NotificationDeliveryError, NotificationConfigError) as exc:
        category = exc.category if isinstance(exc, NotificationDeliveryError) else "configuration_error"
        logging.warning("New-chapter ntfy delivery failed safely: category=%s status=%s", category, getattr(exc, "status_code", None))
        state["pending_notification"] = merge_pending(state.get("pending_notification"), previous_seen, report, exc)
        result.fail("required pending chapter notification remains undelivered")
        return
    state["latest_seen"] = report.chapter
    state["latest_title"] = report.title
    state["latest_url"] = report.url
    state["pending_notification"] = None
    if state["mode"] != "watch_public_sites":
        set_watch_webnovel(state)

def first_setup(state: dict[str, Any], result: RunResult) -> None:
    logging.info("Running first setup. No notification will be sent.")
    official = required_webnovel_check(state, result)
    if official is None:
        return
    public_reports = check_public_sites(
        result, state.setdefault("public_source_failures", {})
    )
    if result.status == Health.FAILED and not public_reports:
        return
    accepted = [r for r in public_reports if r.chapter <= official.chapter]
    public_latest = max((r.chapter for r in accepted), default=None)
    if public_latest is not None:
        aggregate = aggregate_reports_for_chapter(accepted, public_latest)
        if aggregate:
            state["latest_seen"] = aggregate.chapter
            state["latest_title"] = aggregate.title
            state["latest_url"] = aggregate.url
    if state.get("latest_seen") is None:
        state["latest_seen"] = official.chapter
        state["latest_title"] = official.title
        state["latest_url"] = official.url
    if official.chapter > int(state["latest_seen"]):
        state["mode"] = "watch_free_sites"
        state["target_chapter"] = official.chapter
        state["target_title"] = official.title
        state["target_url"] = official.url
    else:
        set_watch_webnovel(state)

def emergency_active(state: dict[str, Any]) -> bool:
    return state.get("webnovel_failures", 0) == WEBNOVEL_EMERGENCY_FAILURE_LIMIT


def report_persisted_webnovel_outage(state: dict[str, Any], result: RunResult) -> None:
    cycle = int(utc_now().timestamp() // WEBNOVEL_CHECK_INTERVAL.total_seconds())
    if (emergency_active(state) and state.get("emergency_last_check_ok") is True
            and state.get("webnovel_failure_cycle") == cycle):
        result.degrade("WebNovel remains unavailable; emergency source checked successfully; awaiting next scheduled cycle")
    elif state.get("webnovel_failures", 0):
        result.fail("WebNovel remains unavailable without a functioning emergency check")


def run_emergency_checks(state: dict[str, Any], result: RunResult) -> None:
    pending = state.get("pending_notification")
    baseline = max(state["latest_seen"], pending["latest_pending_chapter"] if pending else 0)
    endpoint_title = pending["title"] if pending else state["latest_title"]
    baseline_title = None
    record = (pending or state).get("emergency_provenance") or {}
    checkpoint = None
    if record.get("chapter") == baseline:
        checkpoint = record.get("checkpoint")
        if record["source"] == "Telegram":
            baseline_title = endpoint_title
    if state["latest_webnovel"] == baseline and state["latest_webnovel_title"]:
        baseline_title = state["latest_webnovel_title"]

    candidates = []
    usable = False
    # Configured priority checks Telegram first, so its baseline evidence is available below.
    for name, site in EMERGENCY_SITES.items():
        try:
            if name == "Telegram":
                reports = check_telegram_emergency_reports(site, baseline)
                if not reports:
                    raise ParseError("chapter_data_missing")
            else:
                current_title = next((r.title for r in candidates if r.chapter == baseline and r.title), None)
                # Check a resumed page against the current channel title as well as its fingerprint.
                expected_title = baseline_title or (current_title if checkpoint else None)
                reports = check_rentry_emergency(site, baseline, expected_title, checkpoint)
                if current_title:
                    known_titles = (baseline_title, endpoint_title if record.get("chapter") == baseline else None)
                    if any(known and " ".join(known.split()).casefold() != " ".join(current_title.split()).casefold()
                           for known in known_titles):
                        raise ParseError("chapter_heading_conflict")
            if not isinstance(reports, list):
                raise ParseError("chapter_data_invalid")
            for index, evidence in enumerate(reports, 1):
                if (not isinstance(evidence, ChapterReport) or evidence.source != name
                        or not emergency_evidence_url(name, evidence.url, evidence.chapter)
                        or name == "Rentry" and (index > RENTRY_EMERGENCY_LIMIT or evidence.chapter != baseline + index)):
                    raise ParseError("chapter_data_invalid")
            candidates.extend(reports)
            usable = True
        except Exception as exc:
            logging.warning("Emergency source check failed safely: %s", diagnostic_summary(site, exc))
    state["emergency_last_check_ok"] = usable
    if not usable:
        result.fail("WebNovel and both emergency sources are unavailable or untrustworthy")
        return
    result.degrade("WebNovel unavailable; emergency source checked successfully")
    # A contradiction also undermines any later page reached through that link.
    telegram_titles = {r.chapter: " ".join(r.title.split()).casefold() for r in candidates
                       if r.source == "Telegram" and r.title}
    for report in candidates:
        peer_title = telegram_titles.get(report.chapter)
        if (report.source == "Rentry" and peer_title and report.title
                and " ".join(report.title.split()).casefold() != peer_title):
            logging.warning("Emergency title conflict at chapter %d; rejecting evidence from %s.",
                            report.chapter, report.source)
            candidates = [r for r in candidates if r.source != "Rentry" or r.chapter < report.chapter]
            break
    if not candidates:
        return
    evidence = max(candidates, key=lambda r: (r.chapter, -PUBLIC_SITE_ORDER[r.source]))
    if evidence.chapter <= baseline:
        return
    provenance = {"source": evidence.source, "chapter": evidence.chapter, "evidence_url": evidence.url}
    for peer in candidates:
        if isinstance(peer, VerifiedEmergencyReport) and peer.chapter == evidence.chapter:
            provenance["checkpoint"] = peer.checkpoint
            break
    first = first_new_chapter(state["latest_seen"], evidence.chapter)
    link = next((ReadingLink(r.source, r.chapter, r.url) for r in candidates
                 if r.source == evidence.source and r.chapter == first), None)
    report = ChapterReport(evidence.source, evidence.chapter, evidence.title,
                           EMERGENCY_SITES[evidence.source].url, "emergency", reading_link=link)
    if pending is None:
        queue_or_send(state, report, result)
    else:
        state["pending_notification"] = merge_pending(pending, state["latest_seen"], report)
    if state["pending_notification"] is None:
        state["emergency_provenance"] = provenance
    else:
        state["pending_notification"]["emergency_provenance"] = provenance


def run_watch_webnovel(state: dict[str, Any], result: RunResult) -> None:
    had_failures = bool(state.get("webnovel_failures", 0))
    was_emergency = emergency_active(state)
    pending_outcome = try_deliver_pending(state, result)
    if pending_outcome == PendingDeliveryOutcome.DELIVERED and not had_failures:
        return
    if not webnovel_due():
        logging.info("Skipping WebNovel check because this run is outside the deterministic 20-minute UTC check window.")
        report_persisted_webnovel_outage(state, result)
        return
    cycle = int(utc_now().timestamp() // WEBNOVEL_CHECK_INTERVAL.total_seconds())
    scheduled = webnovel_check_window_open()
    new_cycle = scheduled and (state.get("webnovel_failure_cycle") is None
                              or cycle > state["webnovel_failure_cycle"]) and (
                                  state.get("webnovel_success_cycle") is None
                                  or cycle > state["webnovel_success_cycle"])
    # Keep later eligible attempts: they may recover inside a previously failed
    # cycle. Only failure counting and emergency dispatch are deduplicated.
    # Keep only authority-check failures local: a working emergency source can
    # degrade these, but must never conceal pending delivery or unrelated errors.
    official_result = RunResult()
    official = required_webnovel_check(state, official_result)
    if official is None:
        if new_cycle:
            state["webnovel_failure_cycle"] = cycle
            state["webnovel_failures"] = min(state.get("webnovel_failures", 0) + 1,
                                             WEBNOVEL_EMERGENCY_FAILURE_LIMIT)
            logging.warning("WebNovel failed scheduled cycles: %s/%s.",
                            state["webnovel_failures"], WEBNOVEL_EMERGENCY_FAILURE_LIMIT)
            if state["webnovel_failures"] == WEBNOVEL_EMERGENCY_FAILURE_LIMIT:
                if not was_emergency:
                    logging.warning("Emergency chapter detection active; authority remains unavailable.")
                run_emergency_checks(state, result)
                return
        if emergency_active(state):
            report_persisted_webnovel_outage(state, result)
        else:
            for reason in official_result.reasons:
                result.fail(reason)
        return
    if scheduled:
        state["webnovel_success_cycle"] = cycle
    if had_failures:
        logging.info("WebNovel recovered; emergency polling stopped; notification history and provenance retained.")
        state["webnovel_failures"] = 0
        state["emergency_last_check_ok"] = None
    latest_seen = parse_int(state.get("latest_seen"))
    pending = state.get("pending_notification")
    pending_latest = parse_int(pending.get("latest_pending_chapter")) if isinstance(pending, dict) else None
    baseline = max(v for v in [latest_seen, pending_latest] if v is not None) if any(v is not None for v in [latest_seen, pending_latest]) else None
    if baseline is not None and official.chapter <= baseline:
        set_watch_webnovel(state)
    else:
        state["public_source_failures"] = {}
        state["mode"] = "watch_free_sites"
        state["target_chapter"] = official.chapter
        state["target_title"] = official.title
        state["target_url"] = official.url
        logging.info("WebNovel is ahead; now watching public sites for chapter %s.", official.chapter)

def ordinary_reading_link(state: dict[str, Any], latest: ChapterReport, reports: list[ChapterReport],
                          original_target: int, original_title: str | None) -> tuple[ReadingLink | None, bool]:
    """Return the optional link and whether contradictory destination evidence forbids reuse."""
    first = first_new_chapter(state["latest_seen"], latest.chapter)
    displayed = latest.source.split(", ")
    if first is None or first == latest.chapter:
        return None, False
    pending = state.get("pending_notification")
    expected_title = original_title if original_target == first else None
    titles = [r.title for r in reports if r.chapter == first]
    titles.append(expected_title)
    if pending and pending["latest_pending_chapter"] == first:
        titles.append(pending["title"])
    peer_titles = {" ".join(title.casefold().split()) for title in titles if title}
    if len(peer_titles) > 1:
        return None, True
    if "Rentry" not in displayed:
        return None, False
    if pending:
        if (first != pending["first_pending_chapter"] or state["latest_seen"] != pending["previous_seen"]
                or latest.chapter <= pending["latest_pending_chapter"]):
            return None, False
        retained = pending_reading_link(pending)
        if retained and retained.matches(first, displayed) and (not peer_titles or retained.source != "Rentry"):
            return retained, False
    site = next((s for s in PUBLIC_SITES if s.enabled and s.name == "Rentry"), None)
    if site is None:
        return None, False
    try:
        report = next((r for r in reports if r.source == site.name and r.chapter == first), None)
        if report is None:
            report = check_rentry(site, first, expected_title)
        if report is None or report.source != site.name or report.chapter != first:
            return None, False
        if report.title:
            peer_titles.add(" ".join(report.title.casefold().split()))
        if len(peer_titles) > 1:
            return None, True
        link = ReadingLink(report.source, report.chapter, report.url)
        if link.matches(first, [site.name]):
            return link, False
    except ReadingDestinationConflict:
        return None, True
    except HttpFetchError as exc:
        if exc.reason == "noncanonical_chapter_url":
            return None, True
        logging.info("Optional first-chapter link unavailable: %s", exc.reason)
    except Exception as exc:
        logging.info("Optional first-chapter link unavailable: %s", type(exc).__name__)
    return None, False


def run_watch_free_sites(state: dict[str, Any], result: RunResult) -> None:
    pending_outcome = try_deliver_pending(state, result)
    if pending_outcome == PendingDeliveryOutcome.DELIVERED:
        return
    target = parse_int(state.get("target_chapter"))
    if target is None:
        result.fail("critical configuration value target_chapter is missing")
        set_watch_webnovel(state)
        return
    reports = check_public_sites(
        result, state.setdefault("public_source_failures", {}),
        target, state.get("target_title"), parse_int(state.get("latest_seen")), state.get("latest_title"),
    )
    if not reports:
        return
    original_target, original_title = target, state.get("target_title")
    highest = max(r.chapter for r in reports)
    official = None
    if highest > target:
        logging.warning("Public source reported %s above target %s; rechecking WebNovel.", highest, target)
        official = required_webnovel_check(state, result)
        if official is None:
            return
        if official.chapter > target:
            target = official.chapter
            state["target_chapter"] = target
            state["target_title"] = official.title
            state["target_url"] = official.url
        else:
            if highest > target + SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT:
                result.fail("suspicious public chapter jump rejected")
            logging.warning("Rejecting public reports above WebNovel-confirmed target %s.", target)
    exact = aggregate_reports_for_chapter(reports, target)
    if exact is None:
        if all(report.chapter > target for report in reports):
            result.fail("every enabled public source produced no trustworthy result for the WebNovel target")
        logging.info("No public source exactly matches target chapter %s.", target)
        return
    latest_webnovel = parse_int(state.get("latest_webnovel"))
    if latest_webnovel is not None and exact.chapter > latest_webnovel:
        result.fail("public source attempted to advance beyond WebNovel")
        return
    if exact.title is None and "Rentry" in exact.source.split(", ") and state.get("target_title"):
        # Publication was verified separately; the title belongs to WebNovel,
        # not to the title-less public page. Keep the parser report unmodified.
        logging.info("Using WebNovel-confirmed title for verified chapter %s.", target)
        exact = ChapterReport(exact.source, exact.chapter, state["target_title"], exact.url, exact.strategy)
    link, destination_conflict = ordinary_reading_link(state, exact, reports, original_target, original_title)
    if link:
        exact = replace(exact, reading_link=link)
    if state.get("pending_notification") is None:
        queue_or_send(state, exact, result)
    else:
        state["pending_notification"] = merge_pending(
            state["pending_notification"], parse_int(state.get("latest_seen")), exact,
            destination_conflict=destination_conflict,
        )
        try_deliver_pending(state, result)

def enter_public_mode(state: dict) -> None:
    """Migrate only after legacy state validation, before any production request."""
    pending = state["pending_notification"] or {}
    for history in (state, pending):
        checkpoint = (history.get("emergency_provenance") or {}).get("checkpoint")
        if checkpoint and checkpoint["chapter"] > (state["public_checkpoint"] or {}).get("chapter", 0):
            state["public_checkpoint"] = checkpoint
    state.update(mode="watch_public_sites", target_chapter=None, target_title=None, target_url=None,
                 public_source_failures={}, webnovel_failures=0, webnovel_failure_cycle=None,
                 emergency_last_check_ok=None)


def run_public_cycle(state: dict, result: RunResult) -> None:
    enter_public_mode(state)
    started = utc_now().timestamp()
    cycle = int(started // config.PUBLIC_CYCLE_SECONDS)
    previous = public_cycle_boundary(state)
    sites = tuple(site for site in PUBLIC_SITES if site.enabled)
    if not sites or len({site.name for site in sites}) != len(sites):
        result.fail("empty or duplicate public source inventory")
        return
    if previous is not None and cycle * config.PUBLIC_CYCLE_SECONDS <= previous:
        # A legacy :20 or :40 scan falls inside a new interval. Only the
        # actual clock preceding that recorded boundary indicates regression.
        logging.info("Skipping public scan covered by UTC boundary %s.", previous)
        if started < previous or state["public_scan_health"] == Health.FAILED:
            result.fail("public scan failed or cycle clock regressed")
        else:
            result.status = Health.SKIPPED
        try_deliver_pending(state, result)
        return

    baseline = public_scan.Baseline.from_state(state)
    results = public_scan.collect(sites, baseline)
    pending = state["pending_notification"]
    evidence = public_scan.select(sites, baseline, results, result, pending=pending)
    if not baseline.chapter and not evidence:
        result.fail("initial public baseline unavailable")
    # Only completed collection claims the start cycle. Delivery has separate health.
    state.update(public_cycle=cycle, public_cycle_seconds=config.PUBLIC_CYCLE_SECONDS,
                 public_scan_health=result.status.value)
    if evidence:
        report, proof = public_scan.release(state, evidence)
        for item in evidence:
            if "checkpoint" in item:
                state["public_checkpoint"] = item["checkpoint"]
        if baseline.chapter is None:
            state.update(latest_seen=report.chapter, latest_title=report.title,
                         latest_url=report.url, public_provenance=proof)
            return
        if pending is None:
            queue_or_send(state, report, result)
            destination = state["pending_notification"] or state
            destination["public_provenance"] = proof
            return
        # A peer may have caught up to an undelivered public endpoint.
        merge_pending(pending, state["latest_seen"], report)
        pending.update(public_provenance=proof, title=report.title, url=report.url)
    try_deliver_pending(state, result)


def run_authoritative_cycle(state: dict, first: bool, result: RunResult) -> None:
    if state["mode"] == "watch_public_sites":
        # An old official high-water mark is never a fresh target.
        set_watch_webnovel(state)
    if first:
        first_setup(state, result)
    elif state["mode"] == "watch_free_sites":
        run_watch_free_sites(state, result)
    else:
        run_watch_webnovel(state, result)


def main() -> None:
    configure_logging()
    result = RunResult()
    state: dict[str, Any] | None = None
    try:
        state, first = load_state(STATE_PATH)
        original_state_json = json.dumps(state, sort_keys=True, default=str)
        if config.OPERATING_POLICY is config.OperatingPolicy.PUBLIC:
            run_public_cycle(state, result)
        elif config.OPERATING_POLICY is config.OperatingPolicy.AUTHORITATIVE:
            run_authoritative_cycle(state, first, result)
        else:
            result.fail("invalid operating policy")
        if state is not None and (getattr(state, "needs_persistence", False)
                                  or json.dumps(state, sort_keys=True, default=str) != original_state_json):
            save_state(state)
        elif state is not None:
            logging.info("No operational state changes to persist.")
    except StateError as exc:
        result.fail(f"repository state could not be read or safely persisted: {exc}")
        logging.error("State validation failed closed: %s", exc)
    except Exception as exc:
        result.fail(f"unexpected monitor failure: {type(exc).__name__}")
        logging.error("Unexpected monitor failure safely contained: type=%s", type(exc).__name__)
    finally:
        write_result(result)
    if result.status == Health.FAILED:
        raise SystemExit(2)

if __name__ == "__main__":
    main()
