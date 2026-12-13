"""Exercise the retained parser with mocked responses and its historical inventory."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from shadow_slave_monitor import parsers
from shadow_slave_monitor.config import PUBLIC_SITES


class RetainedParserCase(TestCase):
    source = replace(next(site for site in PUBLIC_SITES if site.name == "Chikari"), enabled=True)

    def setUp(self):
        super().setUp()
        inventory = tuple(self.source if site.name == self.source.name else site for site in PUBLIC_SITES)
        self.enterContext(patch.object(parsers, "PUBLIC_SITES", inventory))
