"""Public publication evidence shared with the dependency-free state writer."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

from shadow_slave_monitor.config import (
    MAX_CHAPTER, MIN_CHAPTER, PUBLIC_SITES, SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT,
    TITLE_MAX_LENGTH,
)
from shadow_slave_monitor.emergency import emergency_evidence_url, valid_checkpoint
from shadow_slave_monitor.models import ReadingLink, unique_reading_links

SITES = {site.name: site for site in PUBLIC_SITES if site.enabled}
_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_NOVEL_BUDDY_ID = r"[a-z0-9]+"
_PATHS = {
    "Novel Buddy": rf"/shadow-slave/chapter-(\d+)-({_SLUG})/?",
    "ShadowSlave.Space": r"/chapters/(\d+)/?",
    "FreeWebNovel": r"/novel/shadow-slave/chapter-(\d+)/?",
    "NovelFull": rf"/shadow-slave/chapter-(\d+)(?:-({_SLUG}))?\.html",
    "ReadNovelFull": rf"/shadow-slave/chapter-(\d+)-({_SLUG})\.html",
    "FreeWebNovel.net": rf"/shadow-slave/chapter-(\d+)-({_SLUG})\.html",
}
_NOVEL_BUDDY_TITLES_PATH = (
    rf"/titles/{_NOVEL_BUDDY_ID}-shadow-slave/{_NOVEL_BUDDY_ID}-chapter-(\d+)-({_SLUG})/?"
)


def title_key(title: str) -> str:
    """Compare complete word sequences, allowing presentation punctuation."""
    text = unicodedata.normalize("NFC", title).casefold()
    return " ".join(re.findall(r"[^\W_]+", re.sub("['’]", "", text)))


def valid_title(title: object) -> bool:
    return (title is None or isinstance(title, str) and 0 < len(title) <= TITLE_MAX_LENGTH
            and title == title.strip() and bool(title_key(title))
            and not any(unicodedata.category(c) in {"Cc", "Cf"} for c in title)
            and not re.search(r"https?://|www\.", title, re.I))


def valid_number(number: object) -> bool:
    return type(number) is int and MIN_CHAPTER <= number <= MAX_CHAPTER


def slug_matches(source: str, slug: str, title: str) -> bool:
    # Some publishers tokenize apostrophes, others elide them. Preserve every
    # other word boundary and the stricter structured-row spelling.
    variants = [title]
    if source != "Novel Buddy":
        variants.append(re.sub("['’]", " ", title))
        variants.extend(re.sub("[–—]", " ", text) for text in variants.copy())
    return any(title_key(unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode())
               == title_key(slug) for text in variants)


def listing_path(source: str, url: str) -> re.Match | None:
    """Use one canonical path contract for visible claims and persisted rows."""
    if (source not in SITES or source not in _PATHS or len(url) > 2048
            or not re.fullmatch(r"https://[a-zA-Z0-9.-]+/[a-zA-Z0-9/.-]+", url)):
        return None
    parsed = urlsplit(url)
    if parsed.netloc.casefold() not in SITES[source].allowed_hosts:
        return None
    match = re.fullmatch(_PATHS[source], parsed.path, re.I | re.ASCII)
    if match or source != "Novel Buddy":
        return match
    return re.fullmatch(_NOVEL_BUDDY_TITLES_PATH, parsed.path, re.I | re.ASCII)


def valid_evidence(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    source, chapter = item.get("source"), item.get("chapter")
    url, title = item.get("url"), item.get("title")
    fields = {"source", "chapter", "url", "title"}
    if source == "Rentry":
        fields.add("checkpoint")
    if (set(item) != fields or not isinstance(source, str) or source not in SITES
            or not valid_number(chapter) or not valid_title(title)
            or not isinstance(url, str) or len(url) > 2048):
        return False
    if source == "Rentry":
        return emergency_evidence_url(source, url, chapter) and valid_checkpoint(item["checkpoint"], chapter)
    if source == "Telegram":
        if not title or not emergency_evidence_url(source, url, chapter):
            return False
        if urlsplit(url).hostname in {"telegra.ph", "www.telegra.ph"}:
            slug = urlsplit(url).path.strip("/").split("-", 1)[1]
            slug = re.sub(r"-(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])(?:-\d+)?$", "", slug)
            return title_key(slug) == title_key(title)
        return True
    if source == "FreeWebNovel" and not title:
        return False
    match = listing_path(source, url)
    if not match or match[1] != str(chapter):
        return False
    return not title or match.lastindex != 2 or slug_matches(source, match[2], title)


def endpoint(evidence: list[dict]) -> tuple[int, str | None, str]:
    chapter = max(item["chapter"] for item in evidence)
    latest = [item for item in evidence if item["chapter"] == chapter]
    title = next((item["title"] for item in latest if item["title"]), None)
    return chapter, title, SITES[latest[0]["source"]].url


def first_chapter_reading_links(
    evidence: list[dict], first: int | None, sources: list[str],
) -> tuple[ReadingLink, ...]:
    """Return independently verified first-chapter destinations, one per source."""
    links = []
    for row in evidence:
        link = ReadingLink(row["source"], row["chapter"], row["url"])
        if link.matches(first, sources):
            links.append(link)
    return unique_reading_links(links)


def public_coverage(proof: dict) -> tuple[tuple[str, int], ...]:
    history = proof.get("history")
    pairs = []
    if history:
        pairs.extend((name, history["chapter"]) for name in history["sources"])
        if link := history.get("first_chapter_link"):
            pairs.append((link["source"], link["chapter"]))
    pairs.extend((row["source"], row["chapter"]) for row in proof["evidence"])
    return tuple(dict.fromkeys(pairs))


def pending_history(pending: dict) -> dict:
    """Snapshot only what the previous writer actually recorded."""
    history = dict(chapter=pending["latest_pending_chapter"], title=pending["title"],
                   sources=list(dict.fromkeys(pending["sources"])))
    if "first_chapter_link" in pending:
        history["first_chapter_link"] = pending["first_chapter_link"]
    elif prior := pending.get("emergency_provenance"):
        link = dict(source=prior["source"], chapter=prior["chapter"], url=prior["evidence_url"])
        if ReadingLink.from_record(link, pending["first_pending_chapter"], pending["sources"]):
            history["first_chapter_link"] = link
    return history


def _valid_history(history: object, baseline: int, prior: dict | None) -> bool:
    if (not isinstance(history, dict) or set(history) - {"chapter", "title", "sources", "first_chapter_link"}
            or "title" not in history or not valid_title(history["title"])
            or not valid_number(history.get("chapter")) or history["chapter"] != baseline):
        return False
    sources = history.get("sources")
    configured = {site.name for site in PUBLIC_SITES}
    if (not isinstance(sources, list) or not sources
            or not all(isinstance(name, str) and name in configured for name in sources)
            or len(set(sources)) != len(sources) or prior and sources != [prior["source"]]):
        return False
    if "first_chapter_link" in history:
        link = history["first_chapter_link"]
        if (not isinstance(link, dict) or not valid_number(link.get("chapter"))
                or link["chapter"] > baseline or not ReadingLink.from_record(link, link["chapter"], sources)):
            return False
    return True


def valid_provenance(record: object, chapter: int, title: str | None, url: str) -> bool:
    if not isinstance(record, dict):
        return False
    fields = {"baseline", "evidence"}
    if "prior_emergency" in record:
        fields.add("prior_emergency")
        prior = record["prior_emergency"]
        if (not isinstance(prior, dict)
                or set(prior) - {"source", "chapter", "evidence_url", "checkpoint"}
                or not emergency_evidence_url(prior.get("source"), prior.get("evidence_url"), prior.get("chapter"))
                or prior["chapter"] != record.get("baseline")
                or "checkpoint" in prior and not valid_checkpoint(prior["checkpoint"], prior["chapter"])):
            return False
    if "history" in record:
        fields.add("history")
        if not _valid_history(record["history"], record.get("baseline"), record.get("prior_emergency")):
            return False
    if set(record) != fields:
        return False
    baseline, evidence = record["baseline"], record["evidence"]
    if (baseline is not None and not valid_number(baseline)
            or not isinstance(evidence, list) or not evidence or not all(map(valid_evidence, evidence))):
        return False
    keys = [(item["source"], item["chapter"]) for item in evidence]
    priority = {name: i for i, name in enumerate(SITES)}
    if keys != sorted(set(keys), key=lambda k: (priority[k[0]], k[1])):
        return False
    titles = {}
    numbers = {number for _, number in keys}
    for item in evidence:
        number = item["chapter"]
        if item["source"] == "Rentry" and (baseline is None or
                number != baseline + 1 and number - 1 not in numbers):
            return False
        if item["title"]:
            key = title_key(item["title"])
            if titles.setdefault(number, key) != key:
                return False
    # Merged retries may span multiple bounded advances. Each step needs proof.
    previous = baseline
    for number in sorted(numbers):
        if previous is None:
            if number != chapter or any(item["source"] == "Rentry" for item in evidence):
                return False
        elif not 0 < number - previous <= SUSPICIOUS_PUBLIC_CHAPTER_JUMP_LIMIT:
            return False
        previous = number
    return endpoint(evidence) == (chapter, title, url)
