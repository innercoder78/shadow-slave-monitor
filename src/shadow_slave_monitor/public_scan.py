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
from shadow_slave_monitor.public_evidence import SITES, endpoint, title_key, valid_evidence, valid_provenance


@dataclass(frozen=True, slots=True)
class Baseline:
    chapter: int | None
    title: str | None
    checkpoint: tuple = ()

    @classmethod
    def from_state(cls, state: dict) -> Baseline:
        """Snapshot only validated evidence. No shared mutable state enters a worker."""
        pending = state["pending_notification"]
        number = pending["latest_pending_chapter"] if pending else state["latest_seen"]
        title = pending["title"] if pending else state["latest_title"]
        checkpoint = state["public_checkpoint"]
        if checkpoint and checkpoint["chapter"] == number:
            return cls(number, title, tuple(checkpoint.items()))
        return cls(number, title)


def check_source(site: SourceConfig, baseline: Baseline) -> list[dict]:
    if not site.enabled or SITES.get(site.name) != site:
        raise parsers.ParseError("chapter_data_invalid")
    if site.name == "Telegram":
        reports = parsers.numbered_telegram_reports(site)
    elif site.name == "Rentry":
        if baseline.chapter is None:
            raise parsers.ParseError("chapter_data_missing")
        reports = parsers.check_rentry_emergency(
            site, baseline.chapter, baseline.title, dict(baseline.checkpoint) or None,
        )
    else:
        reports = [parsers.check_public_site(
            site, previous_chapter=baseline.chapter, previous_title=baseline.title, public_scan=True,
        )]
    evidence = []
    for report in reports:
        if not isinstance(report, ChapterReport) or report.source != site.name:
            raise parsers.ParseError("chapter_data_invalid")
        item = dict(source=site.name, chapter=report.chapter, title=report.title, url=report.url)
        if isinstance(report, VerifiedEmergencyReport):
            item["checkpoint"] = report.checkpoint
        if not valid_evidence(item):
            if (report.chapter == baseline.chapter and baseline.title and report.title
                    and title_key(report.title) == title_key(baseline.title)
                    and site.name in {"Novel Buddy", "NovelFull", "ReadNovelFull", "FreeWebNovel.net"}
                    and parsers.parse_chapter_from_href(report.url) is None
                    and parsers._safe_success_url(site, report)):
                # A verified title-only match has no independently numbered URL.
                return []
            raise parsers.ParseError("chapter_data_invalid")
        evidence.append(item)
    return evidence


def _worker(check, site, baseline, destination):
    try:
        evidence = check(site, baseline)
        destination.write_text(json.dumps(evidence), encoding="utf-8")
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


def select(sites, baseline: Baseline, results: dict, result: RunResult, *, pending_public=False) -> list[dict]:
    """Only compare independently valid evidence. Contradictions taint dependent pages."""
    accepted = []
    usable = set()
    failures = set()
    titles = {}
    if baseline.chapter and baseline.title:
        titles[baseline.chapter] = {title_key(baseline.title)}
    for site in sites:
        rows = results.get(site.name)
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

    conflicts = {n for n, keys in titles.items() if len(keys) > 1}
    advances = {}
    for row in accepted:
        name, number = row["source"], row["chapter"]
        if number in conflicts or (name == "Rentry" and any(
            baseline.chapter <= n <= number for n in conflicts
        )):
            failures.add(name)
            continue
        usable.add(name)
        if not baseline.chapter or number > baseline.chapter or pending_public and number == baseline.chapter:
            advances.setdefault((name, number), row)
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
        known = {(item["source"], item["chapter"]) for item in previous["evidence"]}
        evidence = previous["evidence"] + [
            item for item in evidence if (item["source"], item["chapter"]) not in known
        ]
    priority = {name: index for index, name in enumerate(SITES)}
    evidence.sort(key=lambda item: (priority[item["source"]], item["chapter"]))
    chapter, title, url = endpoint(evidence)
    coverage = tuple((row["source"], row["chapter"]) for row in evidence)
    names = list(dict.fromkeys(name for name, _ in coverage))
    first = state["latest_seen"] + 1 if state["latest_seen"] else None
    links = (ReadingLink(row["source"], row["chapter"], row["url"]) for row in evidence)
    link = next((link for link in links if link.matches(first, names)), None)
    report = ChapterReport(", ".join(names), chapter, title, url, "public", coverage=coverage, reading_link=link)
    proof = {"baseline": baseline, "evidence": evidence}
    prior = (previous or {}).get("prior_emergency") or (pending or {}).get("emergency_provenance")
    if prior:
        proof["prior_emergency"] = prior
    if not valid_provenance(proof, chapter, title, url):
        raise ValueError("invalid public release evidence")
    return report, proof
