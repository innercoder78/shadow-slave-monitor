"""Read-only observations for the configured public listing."""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Comment

from shadow_slave_monitor import parsers
from shadow_slave_monitor.config import SourceConfig


@dataclass(frozen=True)
class Context:
    historical: int | None = None
    historical_title: str | None = None
    target: int | None = None
    target_title: str | None = None

    @classmethod
    def from_inputs(cls, environ):
        def pair(prefix):
            number = environ.get(f"DIAGNOSTIC_{prefix}_CHAPTER", "")
            title = environ.get(f"DIAGNOSTIC_{prefix}_TITLE", "")
            if not number and not title:
                return None, None
            if (not re.fullmatch(r"[1-9][0-9]{0,4}", number)
                    or parsers.chapter_validity_category(int(number))
                    or not title.isprintable() or not parsers._normalized_title(title)
                    or len(title) > parsers.TITLE_MAX_LENGTH or parsers.is_non_chapter_title(title)):
                raise ValueError("invalid_release_context")
            return int(number), title.strip()

        historical, previous_title = pair("HISTORICAL")
        target, target_title = pair("TARGET")
        if target is not None and (historical != target - 1 or
                parsers._normalized_title(previous_title) == parsers._normalized_title(target_title)):
            raise ValueError("invalid_release_context")
        return cls(historical, previous_title, target, target_title)


def _links(soup, site):
    present, anchors = parsers._semantic_section_anchors(soup, r"^\s*Newest\s*$")
    if not present:
        anchors = soup.find_all("a", href=True)
    counts = dict(numbered_links=0, title_only_links=0, visible_release_labels=0,
                  unsupported_release_urls=0, agreeing_labels=0, conflicting_labels=0,
                  normalized_timestamps=0)
    for anchor in anchors:
        label = parsers._inactive_text(anchor)
        release = bool(re.match(r"^(?:Chapter(?=\b|\d)|Ch\.)", label, re.I))
        counts["visible_release_labels"] += release
        counts["normalized_timestamps"] += bool(release and parsers._NOVEL_BUDDY_TIME.search(label))
        numbered = parsers._listing_chapter_link(anchor["href"], site.url, site.allowed_hosts,
            r"/shadow-slave/chapter-([0-9]{1,5})-([a-z0-9]+(?:-[a-z0-9]+)*)/?")
        titled = parsers._listing_chapter_link(anchor["href"], site.url, site.allowed_hosts,
            r"/shadow-slave/chapter-([a-z]+(?:-[a-z]+)*)/?")
        counts["numbered_links"] += bool(numbered)
        counts["title_only_links"] += bool(titled)
        if release:
            if not (numbered or titled):
                counts["unsupported_release_urls"] += 1
            elif (parsers.novel_buddy_candidate_from_anchor(anchor, site.url) or
                  parsers._novel_buddy_title_candidate(anchor, site.url)):
                counts["agreeing_labels"] += 1
            else:
                counts["conflicting_labels"] += 1
    # Standalone text can survive a template change that removes the anchors.
    # Keep this page-wide clue separate from the parser-scoped link counts.
    counts["unlinked_release_labels_on_page"] = sum(
        1 for text in soup.find_all(string=re.compile(r"^\s*(?:Chapter\s+|Ch\.\s*)\S", re.I))
        if not isinstance(text, Comment) and not text.find_parent("a") and parsers._inactive_visible(text.parent)
    )
    return present, anchors, counts


def _candidate(soup, site, context):
    candidates = parsers.parse_novel_buddy_candidates(soup, site.url, context.target,
        context.target_title, context.historical, context.historical_title)
    return max(parsers.filter_public_candidates(candidates, site.name),
               key=lambda report: report.chapter, default=None)


def declared_url_matches(soup, site, expected_url):
    declarations = [tag.get("href") for tag in soup.select('link[rel~="canonical"]')]
    declarations.extend(tag.get("content") for tag in soup.select('meta[property="og:url"]'))
    path_pattern = re.escape(urlsplit(expected_url).path.rstrip("/")) + "/?"
    return not soup.find("base", href=True) and all(
        parsers._listing_chapter_link(value, site.url, site.allowed_hosts, path_pattern)
        for value in declarations)


def evaluate(soup: BeautifulSoup, site: SourceConfig, context: Context):
    present, anchors, counts = _links(soup, site)
    first_title = parsers._novel_buddy_title_candidate(anchors[0], site.url) if present and anchors else None
    if first_title and (not parsers._inactive_visible(anchors[0]) or
                        parsers._inactive_text(anchors[0]).split() != anchors[0].get_text(" ", strip=True).split()):
        first_title = None
    free = _candidate(soup, site, Context())
    aware = _candidate(soup, site, context) if context.historical is not None else None
    missing = bool(first_title and not free and context.historical is None)
    result = dict(newest_present=present, **counts,
                  context_free="accepted" if free else "insufficient_context" if first_title else "rejected",
                  context_aware="not_supplied" if context.historical is None else
                                "accepted" if aware else "rejected",
                  missing_verification_context=missing, predecessor="not_required",
                  detail_confirmation="not_required", validated_chapter=None)
    best = free if context.historical is None else aware
    if (first_title and context.target
            and parsers._normalized_title(first_title[0]) == parsers._normalized_title(context.target_title)):
        result["predecessor"] = "verified" if aware else "missing" if len(anchors) < 2 else "contradictory_or_invalid"
    elif first_title and context.historical and not context.target and not aware:
        result.update(context_aware="insufficient_context", missing_verification_context=True)
    if not best:
        result["outcome"] = "insufficient_context" if result["missing_verification_context"] else "parser_rejected"
        return result, None
    if not present:
        # The production fallback chooses the maximum numbered candidate. Two
        # incompatible links for that same number cannot identify one release.
        peers = [report for anchor in anchors
                 if (report := parsers.novel_buddy_candidate_from_anchor(anchor, site.url))
                 and report.chapter == best.chapter]
        if len({report.url.rstrip("/").casefold() for report in peers}) > 1:
            result["outcome"] = "conflicting_release_urls"
            return result, None
    if context.historical and best.chapter not in {context.historical, context.target}:
        result["outcome"] = "chapter_outside_supplied_context"
        return result, None
    headings = [parsers._inactive_text(tag) for tag in soup.find_all("h1") if parsers._inactive_visible(tag)]
    if (any(title and not re.search(r"\bShadow Slave\b", title, re.I) for title in headings)
            or not declared_url_matches(soup, site, site.url)):
        result["outcome"] = "listing_identity_unverified"
        return result, None
    # Validate visible evidence for each anchor used for acceptance. Hidden
    # corroboration or an unrelated label on a numbered URL is insufficient.
    used = anchors[:2] if result["predecessor"] == "verified" else [
        anchor for anchor in anchors if (link := parsers._listing_chapter_link(
            anchor.get("href"), site.url, site.allowed_hosts, r"/shadow-slave/chapter-[a-z0-9-]+/?"))
        and link[0] == best.url]
    for anchor in used:
        label = parsers._inactive_text(anchor)
        raw = anchor.get_text(" ", strip=True)
        if (not (parsers.novel_buddy_candidate_from_anchor(anchor, site.url)
                 or parsers._novel_buddy_title_candidate(anchor, site.url))
                or not parsers._inactive_visible(anchor) or label.split() != raw.split()
                or (label and not re.match(r"^(?:Chapter(?=\b|\d)|Ch\.)", label, re.I))):
            result["outcome"] = "release_label_unverified"
            return result, None
    if best.chapter == context.target and parsers.parse_chapter_from_href(best.url) is None:
        result.update(detail_confirmation="pending", outcome="detail_required")
        return result, best
    result.update(validated_chapter=best.chapter, outcome="validated")
    return result, None
