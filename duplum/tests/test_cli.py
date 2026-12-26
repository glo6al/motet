"""Setup modules import with Duplum alone, without the host source tree."""
import unittest
from duplum.cli import (watch_peer, watch_peer_credential, watch_bridge_clear,
                        watch_bridge_preflight, watch_bridge_recover,
                        install_antigravity_bridge, setup_antigravity_inbox)


class CliImportTests(unittest.TestCase):
    def test_setup_commands_need_only_duplum_and_standard_library(self):
        for module in (watch_peer, watch_peer_credential, watch_bridge_clear,
                       watch_bridge_preflight, watch_bridge_recover,
                       install_antigravity_bridge, setup_antigravity_inbox):
            with self.subTest(name=module.__name__):
                self.assertTrue(callable(module.main))


if __name__ == '__main__':
    unittest.main()
