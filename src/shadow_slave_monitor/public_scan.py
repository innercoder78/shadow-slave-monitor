"""One independent, interruptible check per enabled source, then a single decision."""
from __future__ import annotations

import json
import logging
import multiprocessing
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from shadow_slave_monitor import parsers
from shadow_slave_monitor.config import (
    PUBLIC_SCAN_TIMEOUT_SECONDS, SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT, SourceConfig,
)
from shadow_slave_monitor.diagnostics import diagnostic_summary
from shadow_slave_monitor.emergency import RENTRY_EMERGENCY_LIMIT
from shadow_slave_monitor.models import ChapterReport, ReadingLink, RunResult, VerifiedEmergencyReport
from shadow_slave_monitor.public_evidence import (
    SITES, endpoint, pending_history, public_coverage, title_key, valid_evidence, valid_provenance,
)


@dataclass(frozen=True, slots=True)
class Baseline:
    chapter: int | None
    title: str | None
    checkpoint: tuple = ()
    pending_first: int | None = None

    @classmethod
    def from_state(cls, state: dict) -> Baseline:
        """Snapshot only validated evidence. No shared mutable state enters a worker."""
        pending = state["pending_notification"]
        number = pending["latest_pending_chapter"] if pending else state["latest_seen"]
        title = pending["title"] if pending else state["latest_title"]
        checkpoint = state["public_checkpoint"]
        saved = tuple(checkpoint.items()) if checkpoint and checkpoint["chapter"] == number else ()
        return cls(number, title, saved, pending["first_pending_chapter"] if pending else None)


class _DisputedOnly(parsers.ParseError):
    """A standalone check has no publishable result, but peers need the disputes."""

    def __init__(self, result):
        super().__init__("chapter_candidates_ambiguous")
        self.result = result


def check_source(site: SourceConfig, baseline: Baseline) -> list[dict] | dict:
    """Keep disputes separate from publication, including across the JSON boundary."""
    if not site.enabled or SITES.get(site.name) != site:
        raise parsers.ParseError("chapter_data_invalid")
    if site.name == "Telegram":
        reports = parsers.numbered_telegram_reports(site, public_scan=True)
    elif site.name == "Rentry":
        if baseline.chapter is None:
            raise parsers.ParseError("chapter_data_missing")
        reports = parsers.check_rentry_emergency(
            site, baseline.chapter, baseline.title, dict(baseline.checkpoint) or None,
            public_scan=True, compare_pending=baseline.pending_first is not None,
        )
    else:
        reports = parsers.check_public_listing(site, baseline.chapter, baseline.title, baseline.pending_first)
    evidence = {}
    disputes = {}
    predecessor = None
    for report in reports:
        if not isinstance(report, ChapterReport) or report.source != site.name:
            raise parsers.ParseError("chapter_data_invalid")
        item = dict(source=site.name, chapter=report.chapter, title=report.title, url=report.url)
        if isinstance(report, VerifiedEmergencyReport):
            item["checkpoint"] = report.checkpoint
        if not valid_evidence(item):
            raise parsers.ParseError("chapter_data_invalid")
        if site.name == "Rentry" and report.strategy == "Rentry:predecessor":
            predecessor = item
            continue
        previous = evidence.get(report.chapter)
        if not previous or not previous["title"]:
            evidence[report.chapter] = item
        elif report.title and title_key(previous["title"]) != title_key(report.title):
            disputes[report.chapter] = [previous, item]
    rows = [row for number, row in evidence.items() if number not in disputes]
    if predecessor:
        return {"evidence": rows, "predecessor": predecessor}
    if not disputes:
        return rows
    result = {"evidence": rows, "disputes": list(disputes.values())}
    if not rows and baseline.pending_first is None:
        raise _DisputedOnly(result)
    return result


def _worker(check, site, baseline, destination):
    try:
        try:
            result = check(site, baseline)
        except _DisputedOnly as exc:
            result = exc.result
        destination.write_text(json.dumps(result), encoding="utf-8")
    except Exception as exc:
        logging.warning("Public check failed safely: %s", diagnostic_summary(site, exc))


def collect(sites, baseline, *, timeout=PUBLIC_SCAN_TIMEOUT_SECONDS, check=check_source):
    """Start the entire inventory before joining. A stuck GET cannot hold up shutdown.

    Private result files avoid blocking on a pipe or inheriting session objects.
    Read only after process exit, never consume partial output from killed workers.
    """
    context = multiprocessing.get_context("spawn")
    jobs = {}
    results = {}
    with TemporaryDirectory() as folder:
        deadline = time.monotonic() + timeout
        try:
            for index, site in enumerate(sites):
                path = Path(folder) / str(index)
                process = context.Process(target=_worker, args=(check, site, baseline, path))
                process.start()
                jobs[site.name] = process, path
            for process, _ in jobs.values():
                process.join(max(0, deadline - time.monotonic()))
            for name, (process, path) in jobs.items():
                if process.is_alive():
                    process.kill()
                    logging.warning("Public check timed out: %s", name)
                elif process.exitcode == 0 and path.is_file():
                    try:
                        results[name] = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        logging.warning("Invalid worker output: %s", name)
        finally:
            for process, _ in jobs.values():
                if process.is_alive():
                    process.kill()
                process.join(timeout=1)
                process.close()
    return results


def _comparison_titles(result, site, baseline, titles):
    """Revalidate the underlying claims. Only their titles enter comparison."""
    if not isinstance(result.get("evidence"), list):
        return False
    if site.name == "Rentry":
        prior = result.get("predecessor")
        if (set(result) == {"evidence", "predecessor"} and baseline.pending_first
                and valid_evidence(prior) and prior["source"] == site.name
                and prior["chapter"] == baseline.chapter and prior["title"]
                and prior["checkpoint"]["anchor_type"] == "label"
                and prior["checkpoint"]["anchor_chapter"] == baseline.chapter):
            titles.setdefault(baseline.chapter, set()).add(title_key(prior["title"]))
            return True
        return False
    if set(result) != {"evidence", "disputes"} or not isinstance(result["disputes"], list):
        return False
    for pair in result["disputes"]:
        if (not isinstance(pair, list) or len(pair) != 2
                or not all(valid_evidence(row) and row["source"] == site.name and row["title"] for row in pair)):
            continue
        number = pair[0]["chapter"]
        keys = {title_key(row["title"]) for row in pair}
        if (pair[1]["chapter"] != number or len(keys) != 2
                or baseline.chapter and number > baseline.chapter + SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT):
            continue
        titles.setdefault(number, set()).update(keys)
    return True


def _reconcile_pending(pending, titles):
    """Hold only disputed coverage. Silence neither creates nor clears a dispute."""
    observed = set(titles)
    proof = pending.get("public_provenance", {})
    claims = [(pending["latest_pending_chapter"], pending["title"])]
    claims.extend((row["chapter"], row["title"]) for row in proof.get("evidence", []))
    if history := proof.get("history"):
        claims.append((history["chapter"], history["title"]))
    covered = {number for number, _ in claims}
    if link := pending.get("first_chapter_link"):
        covered.add(link["chapter"])
    for number, title in claims:
        if title:
            titles.setdefault(number, set()).add(title_key(title))
    held = set(pending.get("conflicted_chapters", [])) - observed
    held.update(number for number in covered if len(titles.get(number, ())) > 1)
    if held:
        pending["conflicted_chapters"] = sorted(held)
    else:
        pending.pop("conflicted_chapters", None)


def select(sites, baseline: Baseline, results: dict, result: RunResult, *, pending=None) -> list[dict]:
    """Only compare independently valid evidence. Contradictions taint dependent pages."""
    accepted = []
    usable = set()
    failures = set()
    titles = {}
    if not pending and baseline.chapter and baseline.title:
        titles[baseline.chapter] = {title_key(baseline.title)}
    for site in sites:
        rows = results.get(site.name)
        if isinstance(rows, dict):
            if not _comparison_titles(rows, site, baseline, titles):
                failures.add(site.name)
                continue
            if "disputes" in rows or not rows["evidence"]:
                failures.add(site.name)
            rows = rows["evidence"]
            if not rows:
                continue  # Comparisons alone cannot count as an unchanged listing.
        if not isinstance(rows, list):
            failures.add(site.name)
            continue
        if not rows:
            # Only these parsers can produce a verified result without a numbered URL.
            if baseline.chapter and site.name in {"Rentry", "Novel Buddy", "NovelFull", "ReadNovelFull", "FreeWebNovel.net"}:
                usable.add(site.name)
            else:
                failures.add(site.name)
        for index, row in enumerate(rows, 1):
            if not valid_evidence(row) or row["source"] != site.name:
                failures.add(site.name)
                if site.name == "Rentry":
                    break
                continue
            number = row["chapter"]
            if site.name == "Rentry" and (
                baseline.chapter is None or number != baseline.chapter + index or index > RENTRY_EMERGENCY_LIMIT
            ):
                failures.add(site.name)
                break
            if baseline.chapter and number > baseline.chapter + SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT:
                failures.add(site.name)
                continue
            if row["title"]:
                titles.setdefault(number, set()).add(title_key(row["title"]))
            accepted.append(row)

    if pending:
        _reconcile_pending(pending, titles)
    proof = (pending or {}).get("public_provenance")
    conflicts = {n for n, keys in titles.items() if len(keys) > 1}
    conflicts.update((pending or {}).get("conflicted_chapters", ()))
    advances = {}
    for row in accepted:
        name, number = row["source"], row["chapter"]
        if number in conflicts or (name == "Rentry" and any(
            min(baseline.chapter, row["checkpoint"]["anchor_chapter"]) <= n <= number for n in conflicts
        )):
            failures.add(name)
            continue
        usable.add(name)
        if not baseline.chapter or number > baseline.chapter or proof and number > proof["baseline"]:
            key = name, number
            if key not in advances or row["title"] and not advances[key]["title"]:
                advances[key] = row
    if conflicts:
        logging.warning("Conflicting public titles at chapters %s.", sorted(conflicts))
    if not usable:
        result.fail("no trustworthy public source result")
    elif failures:
        result.degrade("unusable public evidence: " + ", ".join(sorted(failures)))
    if not baseline.chapter and advances:
        latest = max(number for _, number in advances)
        return [row for row in advances.values() if row["chapter"] == latest]
    return list(advances.values())


def release(state, evidence):
    """Merge only verified coverage, retaining the pending delivery's original range."""
    pending = state["pending_notification"]
    previous = (pending or {}).get("public_provenance")
    baseline = pending["latest_pending_chapter"] if pending else state["latest_seen"]
    if previous:
        baseline = previous["baseline"]
        known = {(item["source"], item["chapter"]): item for item in previous["evidence"]}
        for item in evidence:
            key = item["source"], item["chapter"]
            if key not in known or not known[key]["title"] and item["title"] and known[key]["url"] == item["url"]:
                known[key] = item
        evidence = list(known.values())
    priority = {name: index for index, name in enumerate(SITES)}
    evidence.sort(key=lambda item: (priority[item["source"]], item["chapter"]))
    chapter, title, url = endpoint(evidence)
    proof = {"baseline": baseline, "evidence": evidence}
    if previous and "history" in previous:
        proof["history"] = previous["history"]
    elif pending and not previous:
        proof["history"] = pending_history(pending)
    prior = (previous or {}).get("prior_emergency") or (pending or {}).get("emergency_provenance")
    if prior:
        proof["prior_emergency"] = prior
    coverage = public_coverage(proof)
    names = list(dict.fromkeys(row["source"] for row in evidence))
    first = state["latest_seen"] + 1 if state["latest_seen"] else None
    links = (ReadingLink(row["source"], row["chapter"], row["url"]) for row in evidence)
    link = next((link for link in links if link.matches(first, names)), None)
    report = ChapterReport(", ".join(names), chapter, title, url, "public", coverage=coverage, reading_link=link)
    if not valid_provenance(proof, chapter, title, url):
        raise ValueError("invalid public release evidence")
    return report, proof
