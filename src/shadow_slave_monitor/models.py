"""Shared data models."""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import StrEnum

from shadow_slave_monitor.config import MIN_CHAPTER, MAX_CHAPTER
from shadow_slave_monitor.emergency import emergency_evidence_url


def first_new_chapter(previous: int | None, latest: int) -> int | None:
    if type(latest) is not int or not MIN_CHAPTER <= latest <= MAX_CHAPTER:
        return None
    if previous is None:
        return latest
    if type(previous) is not int:
        return None
    if MIN_CHAPTER <= previous < latest:
        return previous + 1
    if previous == MIN_CHAPTER - 1 and latest == MIN_CHAPTER:
        return latest
    return None


@dataclass(frozen=True, slots=True)
class ReadingLink:
    source: str
    chapter: int
    url: str

    def matches(self, first: int | None, sources: list[str]) -> bool:
        return (self.chapter == first and self.source in sources
                and emergency_evidence_url(self.source, self.url, self.chapter)
                and (self.source != "Telegram" or self.url.startswith(("https://telegra.ph/", "https://www.telegra.ph/"))))

    @classmethod
    def from_record(cls, record: object, first: int | None, sources: list[str]) -> ReadingLink | None:
        if not isinstance(record, dict) or set(record) != {"source", "chapter", "url"}:
            return None
        link = cls(**record)
        return link if link.matches(first, sources) else None


class Health(StrEnum):
    SKIPPED = "skipped"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILED = "failed"

def unique_reading_links(links: tuple[ReadingLink, ...] | list[ReadingLink]) -> tuple[ReadingLink, ...]:
    """Keep the first verified destination for each source."""
    unique: dict[str, ReadingLink] = {}
    for link in links:
        unique.setdefault(link.source, link)
    return tuple(unique.values())


@dataclass(frozen=True, slots=True)
class ChapterReport:
    source: str
    chapter: int
    title: str | None
    url: str
    strategy: str = "unknown"
    coverage: tuple[tuple[str, int], ...] = field(default=(), kw_only=True)
    reading_link: ReadingLink | None = field(default=None, kw_only=True)
    reading_links: tuple[ReadingLink, ...] = field(default=(), kw_only=True)

@dataclass(frozen=True, slots=True)
class VerifiedEmergencyReport(ChapterReport):
    checkpoint: dict = field(kw_only=True)


@dataclass(slots=True)
class RunResult:
    status: Health = Health.HEALTHY
    reasons: list[str] = field(default_factory=list)
    degraded_reasons: list[str] = field(default_factory=list)

    def degrade(self, reason: str) -> None:
        if self.status != Health.FAILED:
            self.status = Health.DEGRADED
        self.degraded_reasons.append(reason)

    def fail(self, reason: str) -> None:
        self.status = Health.FAILED
        self.reasons.append(reason)
