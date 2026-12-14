"""Read-only observations for the configured public listing."""
from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Comment

from shadow_slave_monitor import parsers
from shadow_slave_monitor.config import SourceConfig
from shadow_slave_monitor.models import ChapterReport

_NEWEST = r"^\s*Newest\s*$"
_RELEASE_LABEL = re.compile(r"^(?:Chapter(?=\b|\d)|Ch\.)", re.I)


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
    present, anchors = parsers._semantic_section_anchors(soup, _NEWEST)
    if not present:
        anchors = soup.find_all("a", href=True)
    counts = dict(numbered_links=0, title_only_links=0, visible_release_labels=0,
                  unsupported_release_urls=0, agreeing_labels=0, conflicting_labels=0,
                  normalized_timestamps=0)
    for anchor in anchors:
        label = parsers._inactive_text(anchor)
        release = bool(_RELEASE_LABEL.match(label))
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
    counts["unlinked_release_labels_on_page"] = _unlinked_labels(soup)
    return present, anchors, counts


def _unlinked_labels(soup):
    # Standalone text can survive a template change that removes the anchors.
    return sum(
        1 for text in soup.find_all(string=re.compile(r"^\s*(?:Chapter\s+|Ch\.\s*)\S", re.I))
        if not isinstance(text, Comment) and not text.find_parent("a") and parsers._novel_buddy_visible(text.parent)
    )


def _candidate(soup, site, context):
    candidates = parsers.parse_novel_buddy_candidates(soup, site.url, context.target,
        context.target_title, context.historical, context.historical_title)
    return max(parsers.filter_public_candidates(candidates, site.name),
               key=lambda report: report.chapter, default=None)


def _release_error(anchors, site, report: ChapterReport, trusted_title: str | None) -> str | None:
    """Check both sides of each link, even when they disagree and parsing fails."""
    expected_url = report.url.rstrip("/").casefold()
    slug = re.sub(r"^chapter-(?:[0-9]+-)?", "", expected_url.rsplit("/", 1)[1])
    title = parsers._normalized_title(trusted_title or report.title)
    for anchor in anchors:
        href = anchor["href"]
        link = parsers._listing_chapter_link(
            href, site.url, site.allowed_hosts,
            r"/shadow-slave/chapter-(?:[0-9]{1,5}-)?(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)/?",
        )
        same_url = link and link[0].rstrip("/").casefold() == expected_url
        if not parsers._inactive_visible(anchor):
            if same_url:
                return "release_label_unverified"
            continue
        label = parsers._inactive_text(anchor)
        text = parsers._NOVEL_BUDDY_TIME.sub("", label)
        numbered = parsers.parse_novel_buddy_chapter_text(text) or parsers.parse_chapter_text(text)
        label_title = numbered[1] if numbered else parsers._title_only_label(text)
        if not same_url:
            if (parsers.parse_chapter_from_href(href) == report.chapter
                    or (link and link[1]["slug"].casefold() == slug)
                    or (numbered and numbered[0] == report.chapter)
                    or (label_title and parsers._title_slug(label_title) == slug)):
                return "conflicting_release_urls"
            continue
        if (label.split() != anchor.get_text(" ", strip=True).split()
                or (label and not _RELEASE_LABEL.match(label))
                or not (parsers.novel_buddy_candidate_from_anchor(anchor, site.url)
                        or parsers._novel_buddy_title_candidate(anchor, site.url))):
            return "release_label_unverified"
        if label_title:
            normalized = parsers._normalized_title(label_title)
            if title and title != normalized:
                return "release_label_unverified"
            title = normalized
    return None


def confirm_detail(page: str, site: SourceConfig, candidate: ChapterReport) -> bool:
    soup = BeautifulSoup(page, "html.parser")
    if not parsers._novel_buddy_declarations(soup, site.url, candidate.url):
        return False
    try:
        parsers._confirm_novel_buddy_chapter_page(page, candidate.chapter, candidate.title)
    except parsers.ParseError:
        return False

    expected = parsers._normalized_title(candidate.title)
    confirmed = False
    for heading in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        if not parsers._novel_buddy_visible(heading):
            continue
        text = parsers._novel_buddy_text(heading)
        if heading.name != "h1":
            if not (_RELEASE_LABEL.match(text) or parsers.parse_chapter_text(text)
                    or re.search(r"[-–—]\s*Chapter\b", text, re.I)):
                continue
            label = re.sub(r"^Shadow Slave\s*-\s*", "", text, flags=re.I)
            numbered = parsers.parse_novel_buddy_chapter_text(label)
            if numbered and numbered[0] != candidate.chapter:
                return False
            title = numbered[1] if numbered else parsers._title_only_label(label)
            if not (numbered or title) or (title and parsers._normalized_title(title) != expected):
                return False
            continue
        match = re.fullmatch(r"Shadow Slave\s*-\s*Chapter\s+(.+)", text, re.I)
        if not match or parsers._normalized_title(match[1]) != expected:
            return False
        confirmed = True
    return confirmed


def evaluate(soup: BeautifulSoup, site: SourceConfig, context: Context):
    listing = parsers._novel_buddy_listing(soup, site.url)
    if listing is not None:
        rows = listing.rows
        valid = sum(row.report is not None for row in rows)
        counts = dict(valid_rows=valid, malformed_rows=len(rows) - valid,
                      numbered_links=sum(row.numbered_link for row in rows), title_only_links=0,
                      visible_release_labels=sum(row.visible_label for row in rows),
                      unsupported_release_urls=sum(row.visible_label and not row.numbered_link for row in rows),
                      agreeing_labels=valid, conflicting_labels=sum(
                          row.visible_label and row.numbered_link and not row.report for row in rows),
                      normalized_timestamps=0, unlinked_release_labels_on_page=_unlinked_labels(soup))
        present, anchors, first_title = listing.newest, [], None
        free = listing.latest()
        aware = (listing.latest(context.target, context.target_title, context.historical, context.historical_title)
                 if context.historical is not None else None)
    else:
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
    if listing is not None and listing.rows and not listing.identity:
        result["outcome"] = "listing_identity_unverified"
        return result, None
    if not best:
        result["outcome"] = "insufficient_context" if result["missing_verification_context"] else "parser_rejected"
        return result, None
    if context.historical and best.chapter not in {context.historical, context.target}:
        result["outcome"] = "chapter_outside_supplied_context"
        return result, None
    if listing is not None:
        # Structured selection already checked every row, including discarded claims.
        result.update(validated_chapter=best.chapter, outcome="validated")
        return result, None
    headings = [parsers._inactive_text(tag) for tag in soup.find_all("h1") if parsers._inactive_visible(tag)]
    if (any(title and not re.search(r"\bShadow Slave\b", title, re.I) for title in headings)
            or not parsers._novel_buddy_declarations(soup, site.url, site.url)):
        result["outcome"] = "listing_identity_unverified"
        return result, None
    # Keep parser selection and counts bounded, but never truncate contrary
    # evidence within the same heading-delimited section.
    peers = parsers._semantic_section_anchors(soup, _NEWEST, max_anchors=None)[1] if present else anchors
    if result["predecessor"] == "verified":
        previous = (parsers.novel_buddy_candidate_from_anchor(anchors[1], site.url)
                    or parsers._novel_buddy_title_report(
                        anchors[1], site.url, context.target, context.target_title,
                        context.historical, context.historical_title))
        error = (_release_error(peers, site, previous, context.historical_title)
                 if previous else "release_label_unverified")
        if error:
            result.update(predecessor="contradictory_or_invalid", outcome=error)
            return result, None
    trusted = context.target_title if best.chapter == context.target else context.historical_title
    error = _release_error(peers, site, best, trusted)
    if error:
        result["outcome"] = error
        return result, None
    if best.chapter == context.target and parsers.parse_chapter_from_href(best.url) is None:
        result.update(detail_confirmation="pending", outcome="detail_required")
        return result, best
    result.update(validated_chapter=best.chapter, outcome="validated")
    return result, None
