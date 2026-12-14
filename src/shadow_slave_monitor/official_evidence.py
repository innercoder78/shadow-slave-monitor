"""Read-only corroboration of a parser result against official listing markup."""
from __future__ import annotations

import re

from bs4 import BeautifulSoup, Comment, Tag

from shadow_slave_monitor import parsers
from shadow_slave_monitor.config import TITLE_MAX_LENGTH
from shadow_slave_monitor.models import ChapterReport

BOOK_ID = "22196546206090805"
BOOK_URL = f"https://www.webnovel.com/book/{BOOK_ID}"
# Official canonical URLs may include the book slug before its numeric ID.
_BOOK = r"(?:https://(?:www\.)?webnovel\.com)?/book/(?:[a-z0-9-]+_)?([0-9]+)"
_RELEASE = re.compile(_BOOK + r"/(?:[a-z0-9-]+_)?[1-9][0-9]*/?")
_LABEL = re.compile(r"^\s*Latest\s+Release\s*[:：]?\s*$", re.I)
_CHAPTER = re.compile(r"(?:Chapter|Ch\.?)\s+([1-9][0-9]{0,4})(?:\s*[:–—-]\s*|\s+)(.+)", re.I)


def book_identity(soup: BeautifulSoup) -> str:
    head = soup.head
    if head is None or soup.find("base", href=True):
        return "unverified"
    declarations = [tag.get("href") for tag in head.select('link[rel~="canonical"]')]
    declarations.extend(tag.get("content") for tag in head.select('meta[property="og:url"]'))
    if not declarations:
        return "unverified"
    verified = True
    for value in declarations:
        match = re.fullmatch(_BOOK + r"(?:/catalog)?/?", value or "")
        if match and match[1] != BOOK_ID:
            return "mismatch"
        if match is None:
            verified = False
    return "verified" if verified else "unverified"


def normalized_title(title: str | None) -> str:
    return " ".join((title or "").casefold().split())


def corroborated_release(soup: BeautifulSoup, report: ChapterReport) -> bool:
    """Require every visible release label to directly identify the parsed chapter."""
    found = False
    for label in soup.find_all(string=_LABEL):
        if isinstance(label, Comment) or not parsers._inactive_visible(label.parent):
            continue
        for parent in label.parents:
            identifiers = " ".join([parent.get("id", ""), *parent.get("class", []), parent.get("itemprop", "")])
            if re.search(r"review|comment", identifiers, re.I) or parent.name in {"blockquote", "article"}:
                return False
        # Accept an adjacent anchor or its single wrapper. Never scan subsequent
        # sections, reviews or the whole catalog for a matching chapter number.
        # An isolated label element can own the label text, or a container
        # can hold the text directly before its release link.
        position = label.parent if label.parent.string is label else label
        siblings = (node for node in position.next_siblings
                    if not isinstance(node, Comment) and (isinstance(node, Tag) or str(node).strip()))
        neighbor = next(siblings, None)
        if not isinstance(neighbor, Tag) or not parsers._inactive_visible(neighbor):
            return False
        if neighbor.name not in {"a", "span", "p", "div"}:
            return False
        if neighbor.name != "a":
            children = [node for node in neighbor.contents if isinstance(node, Tag) or str(node).strip()]
            if len(children) != 1 or not isinstance(children[0], Tag) or children[0].name != "a":
                return False
            neighbor = children[0]
        link = _RELEASE.fullmatch(neighbor.get("href", ""))
        chapter = _CHAPTER.fullmatch(parsers._inactive_text(neighbor))
        if (not parsers._inactive_visible(neighbor) or not link or link[1] != BOOK_ID
                or not chapter or int(chapter[1]) != report.chapter
                or len(chapter[2]) > TITLE_MAX_LENGTH
                or normalized_title(chapter[2]) != normalized_title(report.title)):
            return False
        # A second adjacent chapter link makes the release association ambiguous.
        for following in siblings:
            if isinstance(following, Tag) and (following.name == "a" or following.find("a", href=True)):
                return False
        found = True
    return found
