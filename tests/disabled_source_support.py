"""Keep retained parser coverage available after production disablement."""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

from shadow_slave_monitor import monitor, parsers, public_evidence
from shadow_slave_monitor.config import PUBLIC_SITES

RETAINED = ("FreeWebNovel", "NovelFull")
ENABLED_COPIES = {
    site.name: replace(site, enabled=True)
    for site in PUBLIC_SITES if site.name in RETAINED
}
ENABLED_SITES = tuple(ENABLED_COPIES.get(site.name, site) for site in PUBLIC_SITES)


def enable_retained_sources(test):
    """Allow existing parser tests to exercise retained disabled integrations."""
    test.enterContext(patch.object(parsers, "PUBLIC_SITES", ENABLED_SITES))
    test.enterContext(patch.object(monitor, "PUBLIC_SITES", ENABLED_SITES))
    test.enterContext(patch.dict(public_evidence.SITES, ENABLED_COPIES, clear=False))
    return ENABLED_COPIES
