"""State loading, validation, migration, and atomic persistence."""
from __future__ import annotations

import ast
import copy
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from shadow_slave_monitor.config import (
    LEGACY_PUBLIC_CYCLE_SECONDS, MAX_CHAPTER, MAX_WEBNOVEL_CYCLE, MIN_CHAPTER,
    PUBLIC_CYCLE_SECONDS, PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT, PUBLIC_SITES,
    PUBLIC_SOURCE_PARSER_REVISION, STATE_PATH, WATCHDOG_STATE_PATH, WEBNOVEL_EMERGENCY_FAILURE_LIMIT,
)
from shadow_slave_monitor.public_evidence import endpoint, public_coverage, valid_provenance
from shadow_slave_monitor.models import ReadingLink, first_new_chapter, unique_reading_links
from shadow_slave_monitor.timeutil import iso_now, parse_iso_datetime
from shadow_slave_monitor.emergency import EMERGENCY_SITES, emergency_evidence_url, valid_checkpoint

DISABLED_IN_REVISION_10 = frozenset({"Chikari", "SSNovel"})
DISABLED_IN_REVISION_12 = frozenset({"FreeWebNovel", "NovelFull"})
HISTORICALLY_ENABLED = DISABLED_IN_REVISION_10 | DISABLED_IN_REVISION_12
VALID_MODES = {"watch_public_sites", "watch_webnovel", "watch_free_sites"}
LEGACY_TIMING_FIELDS = {"last_webnovel_check", "webnovel_skip_count"}
# Immutable reference for the previous monitor schema. Read data from Git;
# never import or execute historical Python code.
LEGACY_MONITOR_SCHEMA_REF = "d98fa84891c7b571f824d7c5d18c1c8800cedcd4"

MONITOR_STATE_FIELDS = {
    "latest_seen",
    "latest_title",
    "latest_url",
    "latest_webnovel",
    "latest_webnovel_title",
    "mode",
    "target_chapter",
    "target_title",
    "target_url",
    "pending_notification",
    "public_source_failures",
    "public_source_failure_revision",
    "webnovel_failures",
    "webnovel_failure_cycle",
    "webnovel_success_cycle",
    "emergency_last_check_ok",
    "emergency_provenance",
    "public_provenance",
    "public_checkpoint",
    "public_cycle",
    "public_cycle_seconds",
    "public_scan_health",
    "updated_at",
}

WATCHDOG_STATE_FIELDS = {
    "current_outage_id",
    "open_outage_id",
    "last_alert_at",
    "last_alert_outage_id",
    "last_success_at",
    "latest_failed_conclusion",
    "latest_failed_run_url",
    "resolved_at",
}
WATCHDOG_TIMESTAMP_FIELDS = {"last_alert_at", "last_success_at", "resolved_at"}
WATCHDOG_STRING_FIELDS = WATCHDOG_STATE_FIELDS - WATCHDOG_TIMESTAMP_FIELDS

def initial_watchdog_state() -> dict[str, Any]:
    return {key: None for key in sorted(WATCHDOG_STATE_FIELDS)}

def validate_source_config() -> None:
    names = set()
    for site in PUBLIC_SITES:
        parsed = urlparse(site.url)
        if (not site.name or site.name in names or "," in site.name or type(site.enabled) is not bool
                or parsed.scheme != "https" or parsed.netloc not in site.allowed_hosts
                or site.enabled and site.name in {"Novel Phoenix", "NovelPing", "Chikari", "SSNovel", "WebNovel"}):
            raise StateError("configured public source list or enabled statuses are invalid")
        names.add(site.name)


def validate_watchdog_state(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise StateError("watchdog_state.json must contain a JSON object")
    unknown = set(data) - WATCHDOG_STATE_FIELDS
    missing = WATCHDOG_STATE_FIELDS - set(data)
    if unknown:
        raise StateError(f"watchdog_state.json contains unknown fields: {sorted(unknown)}")
    if missing:
        raise StateError(f"watchdog_state.json is missing fields: {sorted(missing)}")
    clean: dict[str, Any] = {}
    for key in WATCHDOG_TIMESTAMP_FIELDS:
        value = data.get(key)
        if value is not None and (not isinstance(value, str) or parse_iso_datetime(value) is None):
            raise StateError(f"{key} must be a valid timestamp string or null")
        clean[key] = value
    for key in WATCHDOG_STRING_FIELDS:
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            raise StateError(f"{key} must be a string or null")
        clean[key] = value
    return {key: clean.get(key) for key in sorted(WATCHDOG_STATE_FIELDS)}

class StateError(RuntimeError):
    pass


class LoadedState(dict[str, Any]):
    """Operational state with a nonserialized, read-only-load migration signal."""

    needs_persistence: bool = False


def historical_public_inventory() -> dict[str, tuple[str, bool, tuple[str, ...]]]:
    """Recover the trusted previous inventory without a compatibility alias."""
    try:
        result = subprocess.run(
            ["git", "show", f"{LEGACY_MONITOR_SCHEMA_REF}:src/shadow_slave_monitor/config.py"],
            cwd=Path(__file__).resolve().parents[2], check=True, capture_output=True,
            encoding="utf-8", timeout=10,
        )
        tree = ast.parse(result.stdout)
        assignment = next(node for node in tree.body if isinstance(node, ast.AnnAssign)
                          and isinstance(node.target, ast.Name) and node.target.id == "PUBLIC_SITES")
        if not isinstance(assignment.value, ast.Tuple):
            raise ValueError("invalid inventory")
        inventory = {}
        for node in assignment.value.elts:
            if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name)
                    or node.func.id != "SourceConfig" or len(node.args) != 4 or node.keywords):
                raise ValueError("invalid inventory entry")
            name, url, enabled, hosts = (ast.literal_eval(arg) for arg in node.args)
            if (not isinstance(name, str) or name in inventory or not isinstance(url, str)
                    or type(enabled) is not bool or not isinstance(hosts, tuple)
                    or not hosts or any(not isinstance(host, str) for host in hosts)):
                raise ValueError("invalid inventory fields")
            inventory[name] = (url, enabled, hosts)
        return inventory
    except (OSError, subprocess.SubprocessError, SyntaxError, ValueError, StopIteration) as exc:
        raise StateError("trusted historical state schema is unavailable; refusing migration") from exc


def retire_legacy_navigation(data: dict[str, Any]) -> dict[str, Any]:
    """Validate the old inventory before deleting only retired operational data."""
    failures = data.get("public_source_failures", {})
    configured = {site.name for site in PUBLIC_SITES}
    unknown_failures = set(failures) - configured if isinstance(failures, dict) else set()
    if "source_positions" not in data and not unknown_failures:
        return data
    revision = data.get("public_source_failure_revision")
    if revision is not None and (type(revision) is not int or not 1 <= revision <= PUBLIC_SOURCE_PARSER_REVISION):
        raise StateError("legacy navigation state has an incompatible schema revision")
    historical = historical_public_inventory()
    # The pinned inventory predates later enabled-to-disabled transitions.
    current = {site.name: (site.url, site.enabled or site.name in HISTORICALLY_ENABLED, site.allowed_hosts)
               for site in PUBLIC_SITES}
    if any(historical.get(name) != config for name, config in current.items()):
        raise StateError("current inventory disagrees with trusted historical state schema")
    retired = {name: config for name, config in historical.items() if name not in current}
    if len(retired) != 1 or not all(config[1] for config in retired.values()):
        raise StateError("historical inventory retirement is ambiguous")
    positions = data.get("source_positions", {})
    if not isinstance(positions, dict):
        raise StateError("legacy navigation state must be an object")
    for name, position in positions.items():
        if name not in retired or not isinstance(position, dict) or set(position) != {"chapter", "url"}:
            raise StateError("legacy navigation state contains an unknown source or invalid fields")
        chapter = valid_chapter(position["chapter"], allow_none=False)
        url = position["url"]
        if not isinstance(url, str) or "%" in url or any(ord(char) < 33 for char in url):
            raise StateError("legacy navigation state contains an invalid URL")
        try:
            parsed = urlparse(url)
            base = urlparse(retired[name][0])
            host = (parsed.hostname or "").casefold()
        except ValueError as exc:
            raise StateError("legacy navigation state contains an invalid URL") from exc
        # This is the previous schema's numbered chapter-slug shape, scoped to
        # the series path and hosts read from the immutable inventory.
        pattern = re.escape(base.path.rstrip("/")) + r"/chapter-([0-9]{1,5})-[a-z0-9]+(?:-[a-z0-9]+)*/?"
        match = re.fullmatch(pattern, parsed.path, re.IGNORECASE)
        if (parsed.scheme != "https" or host not in retired[name][2]
                or parsed.netloc.casefold() != host or parsed.params or parsed.query or parsed.fragment
                or not match or int(match.group(1)) != chapter):
            raise StateError("legacy navigation state contains a noncanonical URL")
    clean = copy.deepcopy(data)
    clean.pop("source_positions", None)
    if isinstance(failures, dict):
        for name in retired:
            if name in failures:
                count = failures[name]
                if type(count) is not int or not 1 <= count <= PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT:
                    raise StateError("retired failure count is invalid")
                del clean["public_source_failures"][name]
    return clean

def parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None

def valid_chapter(value: Any, *, allow_none: bool = True) -> int | None:
    if value is None and allow_none:
        return None
    parsed = parse_int(value)
    if parsed is None or parsed < MIN_CHAPTER or parsed > MAX_CHAPTER:
        raise StateError(f"invalid chapter value for state field: {value!r}")
    return parsed

def initial_state() -> dict[str, Any]:
    return {
        "latest_seen": None,
        "latest_title": None,
        "latest_url": None,
        "latest_webnovel": None,
        "latest_webnovel_title": None,
        "mode": "watch_webnovel",
        "target_chapter": None,
        "target_title": None,
        "target_url": None,
        "pending_notification": None,
        "public_source_failures": {},
        "public_source_failure_revision": PUBLIC_SOURCE_PARSER_REVISION,
        "webnovel_failures": 0,
        "webnovel_failure_cycle": None,
        "webnovel_success_cycle": None,
        "emergency_last_check_ok": None,
        "emergency_provenance": None,
        "public_provenance": None,
        "public_checkpoint": None,
        "public_cycle": None,
        "public_scan_health": None,
        "updated_at": None,
    }

def _optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise StateError(f"{name} must be a string or null")
    return value

def _pending_sources_match(proof, sources):
    names = {name for name, _ in public_coverage(proof)}
    return sources == [site.name for site in PUBLIC_SITES if site.name in names]


def validate_pending(pending: Any, latest_seen: int | None) -> dict[str, Any] | None:
    if pending is None:
        return None
    if not isinstance(pending, dict):
        raise StateError("pending_notification must be an object or null")
    legacy_latest_value = pending.get("latest_pending_chapter", pending.get("chapter"))
    previous_seen = valid_chapter(pending.get("previous_seen"), allow_none=True)
    first_value = pending.get("first_pending_chapter")
    if first_value is None:
        first_value = (previous_seen + 1) if previous_seen is not None else legacy_latest_value
    first = valid_chapter(first_value, allow_none=False)
    latest = valid_chapter(legacy_latest_value, allow_none=False)
    if latest_seen is not None and latest <= latest_seen:
        raise StateError("pending latest chapter must be newer than latest_seen")
    attempts = parse_int(pending.get("attempt_count", pending.get("attempts", 0)))
    if attempts is None or attempts < 0:
        raise StateError("pending attempt_count must be a non-negative integer")
    created_at = pending.get("created_at")
    if parse_iso_datetime(created_at) is None:
        raise StateError("pending created_at must be a valid timestamp")
    retry_fields: dict[str, Any] = {}
    for key in ("first_failure_at", "last_attempt_at", "next_retry_at"):
        value = pending.get(key, created_at)
        if parse_iso_datetime(value) is None:
            raise StateError(f"pending {key} must be a valid timestamp")
        retry_fields[key] = value
    last_http_status = parse_int(pending.get("last_http_status")) if pending.get("last_http_status") is not None else None
    if pending.get("last_http_status") is not None and last_http_status is None:
        raise StateError("pending last_http_status must be an integer or null")
    migrated = {
        "previous_seen": previous_seen,
        "first_pending_chapter": first,
        "latest_pending_chapter": latest,
        "title": _optional_str(pending.get("title"), "pending.title"),
        "sources": [str(s) for s in pending.get("sources", [pending.get("source")]) if isinstance(s, str) and s.strip()],
        "url": _optional_str(pending.get("url"), "pending.url") or "",
        "created_at": created_at,
        "first_failure_at": retry_fields["first_failure_at"],
        "last_attempt_at": retry_fields["last_attempt_at"],
        "next_retry_at": retry_fields["next_retry_at"],
        "attempt_count": attempts,
        "last_error_category": _optional_str(pending.get("last_error_category"), "pending.last_error_category"),
        "last_http_status": last_http_status,
    }
    if not migrated["sources"]:
        raise StateError("pending sources must contain at least one source")
    # A historical range can disagree with the delivery baseline. Preserve the
    # endpoint for retry and omit optional evidence when its start is ambiguous.
    if previous_seen == latest_seen and first == first_new_chapter(previous_seen, latest):
        stored_links = []
        if "first_chapter_link" in pending:
            stored_links.append(pending.get("first_chapter_link"))
        records = pending.get("first_chapter_links")
        if isinstance(records, list):
            stored_links.extend(records)
        links = unique_reading_links([
            link for record in stored_links
            if (link := ReadingLink.from_record(record, first, migrated["sources"]))
        ])
        if links:
            order = {name: index for index, name in enumerate(migrated["sources"])}
            links = tuple(sorted(links, key=lambda link: order.get(link.source, len(order))))
            primary = ReadingLink.from_record(pending.get("first_chapter_link"), first, migrated["sources"])
            migrated["first_chapter_link"] = asdict(primary or links[0])
            if len(links) > 1:
                migrated["first_chapter_links"] = [asdict(link) for link in links]
    if "emergency_provenance" in pending:
        migrated["emergency_provenance"] = copy.deepcopy(pending["emergency_provenance"])
        if pending.get("sources") != migrated["sources"]:
            raise StateError("invalid pending emergency sources")
    if "public_provenance" in pending:
        proof = pending["public_provenance"]
        if ("emergency_provenance" in pending or latest_seen is None
                or not valid_provenance(proof, latest, migrated["title"], migrated["url"])
                or proof["baseline"] is None or proof["baseline"] < latest_seen
                or "history" in proof and proof["baseline"] == latest_seen
                or not _pending_sources_match(proof, pending.get("sources"))):
            raise StateError("pending public release disagrees with its evidence")
        link = migrated.get("first_chapter_link")
        historical_link = proof.get("history", {}).get("first_chapter_link")
        if historical_link and historical_link != link:
            raise StateError("pending historical reading link disagrees with range")
        evidence_links = [link] if link else []
        evidence_links.extend(migrated.get("first_chapter_links", []))
        if not historical_link and any(
                not any(all(row[k] == value for k, value in item.items()) for row in proof["evidence"])
                for item in evidence_links):
            raise StateError("pending reading link has no matching publication evidence")
        migrated["public_provenance"] = copy.deepcopy(proof)
    if "conflicted_chapters" in pending:
        held = pending["conflicted_chapters"]
        covered = {latest}
        if link := migrated.get("first_chapter_link"):
            covered.add(link["chapter"])
        covered.update(item["chapter"] for item in migrated.get("first_chapter_links", []))
        if proof := migrated.get("public_provenance"):
            covered.update(number for _, number in public_coverage(proof))
        if (not isinstance(held, list) or not held
                or any(type(n) is not int or n not in covered for n in held)
                or held != sorted(set(held))):
            raise StateError("invalid pending publication dispute")
        migrated["conflicted_chapters"] = held.copy()
    return migrated

def validate_emergency_state(state: dict[str, Any]) -> None:
    """Validate active status separately from retained notification provenance."""
    failures = state["webnovel_failures"]
    cycle = state["webnovel_failure_cycle"]
    success_cycle = state["webnovel_success_cycle"]
    checked = state["emergency_last_check_ok"]
    if type(failures) is not int or not 0 <= failures <= WEBNOVEL_EMERGENCY_FAILURE_LIMIT:
        raise StateError("webnovel_failures must be an integer between zero and four")
    for name, value in (("webnovel_failure_cycle", cycle), ("webnovel_success_cycle", success_cycle)):
        if value is not None and (type(value) is not int or not 0 <= value <= MAX_WEBNOVEL_CYCLE):
            raise StateError(f"{name} must be a bounded cycle integer or null")
    if failures and (cycle is None or state["mode"] != "watch_webnovel"
                     or state["latest_seen"] is None
                     or state["latest_webnovel"] is None and not state["public_provenance"]):
        raise StateError("WebNovel failure history requires an initialized authoritative monitoring phase")
    if failures and success_cycle is not None and success_cycle >= cycle:
        raise StateError("a successful cycle cannot retain consecutive failure history from that cycle or earlier")
    if success_cycle is not None and state["latest_webnovel"] is None:
        raise StateError("successful cycle requires an authoritative chapter confirmation")
    if failures == WEBNOVEL_EMERGENCY_FAILURE_LIMIT:
        if type(checked) is not bool:
            raise StateError("active emergency requires an explicit check outcome")
    elif checked is not None:
        raise StateError("inactive emergency cannot have an active check outcome")
    _validate_notification_provenance(state)


def _validate_notification_provenance(state: dict[str, Any]) -> None:
    seen, official = state["latest_seen"], state["latest_webnovel"]
    pending = state["pending_notification"]
    historical = state["emergency_provenance"]
    public = state["public_provenance"]
    covered = False
    if public is not None:
        if not isinstance(public, dict) or seen is None:
            raise StateError("public evidence requires initialized public history")
        try:
            number, title, url = endpoint(public["evidence"])
            covered = number == seen
            if number > seen or not valid_provenance(
                public, number, state["latest_title"] if covered else title,
                state["latest_url"] if covered else url,
            ):
                raise StateError("invalid delivered public evidence")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise StateError("malformed public release evidence") from exc
    if seen is not None and official is None and public is None:
        raise StateError("notified chapter history requires a confirmed authoritative baseline")
    if historical is not None:
        if seen is None or official is None and public is None or not isinstance(historical, dict):
            raise StateError("emergency provenance requires initialized chapter history")
        # Older writers could overwrite the only delivered evidence on a failed
        # later delivery. Preserve the actual covering record and its limitation.
        cover = historical.get("legacy_delivered_chapter")
        record = {k: v for k, v in historical.items() if k != "legacy_delivered_chapter"}
        source_url = _emergency_record_url(record)
        number = record["chapter"]
        known = pending["latest_pending_chapter"] if pending else seen
        if number > known:
            raise StateError("emergency evidence exceeds known chapter history")
        if "legacy_delivered_chapter" in historical:
            if (type(cover) is not int or not MIN_CHAPTER <= cover < number or cover > seen
                    or "checkpoint" in record or record["source"] != "Telegram"
                    or cover == seen and state["latest_url"] != source_url):
                raise StateError("invalid historical shared emergency evidence")
            if number == known and number > seen and pending.get("emergency_provenance") != record:
                raise StateError("legacy covering evidence disagrees with its pending endpoint")
        elif number > seen and record["source"] == "Telegram" and "checkpoint" not in record and pending:
            # Split the legacy single record only when its notification matches.
            if number == known:
                if ("emergency_provenance" in pending or pending["sources"] != ["Telegram"]
                        or pending["url"] != source_url or pending["previous_seen"] != seen):
                    raise StateError("legacy emergency pending attribution disagrees with its evidence")
                pending["emergency_provenance"] = record
            elif official is None or number > official:
                raise StateError("superseded historical evidence exceeds authority")
            if official is None or seen > official:
                if state["latest_url"] != source_url:
                    raise StateError("legacy emergency delivery has the wrong source URL")
                historical["legacy_delivered_chapter"] = seen
            elif number == known:
                state["emergency_provenance"] = None
        elif number > seen:
            raise StateError("delivered evidence exceeds delivered history")
        elif number == seen and state["latest_url"] != source_url:
            raise StateError("delivered emergency URL disagrees with its evidence")
    if seen is not None and (official is None or seen > official) and not covered:
        if (not historical or historical.get("legacy_delivered_chapter", historical["chapter"]) != seen
                or state["latest_url"] != EMERGENCY_SITES[historical["source"]].url):
            raise StateError("latest_seen beyond authority requires emergency notification provenance")
    if pending and "public_provenance" in pending:
        proof = pending["public_provenance"]
        if proof["baseline"] > max(seen, official or 0) and "prior_emergency" not in proof:
            raise StateError("pending public advance has no trusted starting point")
    if pending and "emergency_provenance" in pending:
        record = pending["emergency_provenance"]
        source_url = _emergency_record_url(record)
        if (official is None and not public or seen is None or record["chapter"] != pending["latest_pending_chapter"]
                or pending["url"] != source_url or pending["sources"] != [record["source"]]):
            raise StateError("pending emergency notification disagrees with its evidence")
    elif pending and "public_provenance" not in pending and (
        official is not None and pending["latest_pending_chapter"] > official
        or official is None and (covered or state["mode"] == "watch_public_sites")
    ):
        raise StateError("pending chapter beyond authority requires emergency notification provenance")


def _emergency_record_url(record: Any) -> str:
    fields = {"source", "chapter", "evidence_url"}
    if isinstance(record, dict) and "checkpoint" in record:
        if not valid_checkpoint(record["checkpoint"], record.get("chapter")):
            raise StateError("invalid continuity checkpoint")
        fields.add("checkpoint")
    if (not isinstance(record, dict) or set(record) != fields
            or not emergency_evidence_url(record["source"], record["evidence_url"], record["chapter"])):
        raise StateError("emergency provenance requires canonical source-specific chapter evidence")
    return EMERGENCY_SITES[record["source"]].url


def public_cycle_boundary(state: dict[str, Any]) -> int | None:
    """UTC epoch seconds of the actual scan boundary, including untagged v1 history."""
    cycle = state.get("public_cycle")
    if cycle is None:
        return None
    return cycle * state.get("public_cycle_seconds", LEGACY_PUBLIC_CYCLE_SECONDS)


def validate_state(data: dict[str, Any]) -> dict[str, Any]:
    validate_source_config()
    data = retire_legacy_navigation(data)
    unknown = set(data) - MONITOR_STATE_FIELDS - LEGACY_TIMING_FIELDS
    if unknown:
        raise StateError(f"state.json contains unknown fields: {sorted(unknown)}")
    state = initial_state()
    for key in state:
        if key in data:
            state[key] = copy.deepcopy(data[key])
    latest_seen = valid_chapter(state.get("latest_seen"), allow_none=True)
    latest_webnovel = valid_chapter(state.get("latest_webnovel"), allow_none=True)
    target = valid_chapter(state.get("target_chapter"), allow_none=True)
    mode = state.get("mode")
    if mode not in VALID_MODES:
        raise StateError("invalid monitoring mode")
    cycle, health = state["public_cycle"], state["public_scan_health"]
    # An absent tag denotes the original 20-minute schema. Preserve its exact
    # representation on skips and retries until a new collection completes.
    seconds = data.get("public_cycle_seconds", LEGACY_PUBLIC_CYCLE_SECONDS)
    if "public_cycle_seconds" in data:
        if cycle is None or type(seconds) is not int or seconds != PUBLIC_CYCLE_SECONDS:
            raise StateError("invalid public cycle cadence")
        state["public_cycle_seconds"] = seconds
    if ((cycle is None) != (health is None)
            or cycle is not None and (type(cycle) is not int or not 0 <= cycle <= 253402300799 // seconds
                                      or health not in ("healthy", "degraded", "failed")
                                      or latest_seen is None and health != "failed")):
        raise StateError("invalid public scan history")
    if mode == "watch_public_sites" and any(state[key] is not None for key in (
        "target_chapter", "target_title", "target_url", "webnovel_failure_cycle", "emergency_last_check_ok",
    )):
        raise StateError("public monitoring cannot have an active authority target or outage")
    if mode == "watch_free_sites" and target is None:
        raise StateError("target_chapter is required in watch_free_sites mode")
    if target is not None and latest_webnovel is not None and target > latest_webnovel:
        raise StateError("target_chapter cannot be greater than latest_webnovel")
    for key in ("latest_title", "latest_url", "latest_webnovel_title", "target_title", "target_url"):
        state[key] = _optional_str(state.get(key), key)
    if state.get("updated_at") is not None and parse_iso_datetime(state.get("updated_at")) is None:
        raise StateError("updated_at must be a valid timestamp or null")
    state["latest_seen"] = latest_seen
    state["latest_webnovel"] = latest_webnovel
    state["target_chapter"] = target
    state["pending_notification"] = validate_pending(state.get("pending_notification"), latest_seen)
    validate_emergency_state(state)
    checkpoint = state["public_checkpoint"]
    pending = state["pending_notification"]
    known = pending["latest_pending_chapter"] if pending else latest_seen
    if checkpoint is not None and (not isinstance(checkpoint, dict)
            or not valid_checkpoint(checkpoint, checkpoint.get("chapter"))
            or known is None or checkpoint["chapter"] > known):
        raise StateError("invalid retained public checkpoint")
    for history in (state, pending or {}):
        proof = history.get("public_provenance") or {}
        for item in proof.get("evidence", []):
            if "checkpoint" in item and (not checkpoint or checkpoint["chapter"] < item["chapter"]
                    or checkpoint["chapter"] == item["chapter"] and checkpoint != item["checkpoint"]):
                raise StateError("retained checkpoint disagrees with public release evidence")
    # Absence denotes the legacy schema; do not let initial_state's current
    # default hide that one-time migration signal.
    has_revision = "public_source_failure_revision" in data
    revision = data.get("public_source_failure_revision")
    if has_revision and (type(revision) is not int or not 1 <= revision <= PUBLIC_SOURCE_PARSER_REVISION):
        raise StateError("public_source_failure_revision is unsupported")
    failures = state.get("public_source_failures")
    if not isinstance(failures, dict):
        raise StateError("public_source_failures must be an object")
    enabled_names = {site.name for site in PUBLIC_SITES if site.enabled}
    accepted_names = set(enabled_names)
    if revision is None or revision < 10:
        accepted_names.update(DISABLED_IN_REVISION_10)
    if revision is None or revision < 12:
        accepted_names.update(DISABLED_IN_REVISION_12)
    if revision is None or revision < 8:
        accepted_names.add("Novel Phoenix")
    clean_failures: dict[str, int] = {}
    for source, count in failures.items():
        if source not in accepted_names:
            raise StateError("public_source_failures contains an unknown or disabled source")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1 or count > PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT:
            raise StateError(
                "public_source_failures counts must be integers between 1 and "
                f"{PUBLIC_SITE_CONSECUTIVE_FAILURE_LIMIT}"
            )
        if source in enabled_names:
            clean_failures[source] = count
    # Keep the pre-7 reset and the revision 9 target-only parser migration.
    if revision is None or revision < 7:
        clean_failures.clear()
    elif revision < 10:
        if revision < 9:
            clean_failures.pop("Rentry", None)
        # Old suppression may reflect rejected numbered labels or title-only rows.
        clean_failures.pop("FreeWebNovel", None)
    if revision is not None and revision < 11:
        clean_failures.pop("Novel Buddy", None)
    state["public_source_failures"] = {key: clean_failures[key] for key in sorted(clean_failures)}
    state["public_source_failure_revision"] = PUBLIC_SOURCE_PARSER_REVISION
    return state

def load_state(path: Path = STATE_PATH) -> tuple[dict[str, Any], bool]:
    if not path.exists():
        logging.info("state.json is missing; first setup run will initialize monitor state.")
        return initial_state(), True
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StateError(f"state.json could not be read: {type(exc).__name__}") from exc
    if not raw.strip():
        raise StateError("state.json is empty")
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError(f"state.json is malformed JSON at line {exc.lineno} column {exc.colno}") from exc
    if not isinstance(loaded, dict):
        raise StateError("state.json must contain a JSON object")
    retired = retire_legacy_navigation(loaded)
    state = LoadedState(validate_state(retired))
    state.needs_persistence = retired != loaded
    # A previous setup may have reached the authority but failed all public
    # checks. Resume initialization without notifying historical chapters.
    first_setup = state["latest_seen"] is None and state["pending_notification"] is None
    return state, first_setup

def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent or Path(".")), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    clean = validate_state(state)
    if path.exists():
        existing, _ = load_state(path)
        if all(clean[key] == existing[key] for key in clean if key != "updated_at"):
            if not getattr(existing, "needs_persistence", False):
                logging.info("No operational state changes to persist.")
                return
            # A quiet run still persists the one-time schema retirement. Keep
            # its operational timestamp rather than inventing a chapter event.
            clean["updated_at"] = existing["updated_at"]
            atomic_write_json(path, clean)
            logging.info("Persisted validated state schema retirement atomically.")
            return
    clean["updated_at"] = iso_now()
    atomic_write_json(path, clean)
    logging.info("Saved state.json atomically.")

def load_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise StateError(f"{path.name} must be a JSON object")
    return data

def save_watchdog_state(state: dict[str, Any], path: Path = WATCHDOG_STATE_PATH) -> None:
    atomic_write_json(path, validate_watchdog_state(state))
