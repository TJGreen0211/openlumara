"""The address the login rate limit counts attempts against
(channels/webui/utils.py trusted_client_ip).

Behind a reverse proxy on the same machine, the proxy appends the real client to
X-Forwarded-For. Entries before it are whatever the client sent, so they can't key
the rate limit, or every attempt could claim a new address.

Run: venv\\Scripts\\python tests\\test_client_ip.py
"""
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import channels.webui.utils as utils  # noqa: E402


def _conn(peer, forwarded=None):
    headers = {"x-forwarded-for": forwarded} if forwarded is not None else {}
    return types.SimpleNamespace(client=types.SimpleNamespace(host=peer), headers=headers)


class TrustedClientIpTest(unittest.TestCase):
    def test_a_direct_client_is_its_own_address(self):
        self.assertEqual(utils.trusted_client_ip(_conn("203.0.113.7")), "203.0.113.7")

    def test_a_remote_client_cannot_claim_another_address(self):
        conn = _conn("203.0.113.7", "198.51.100.1")
        self.assertEqual(utils.trusted_client_ip(conn), "203.0.113.7")

    def test_behind_a_local_proxy_the_proxy_added_entry_counts(self):
        self.assertEqual(utils.trusted_client_ip(_conn("127.0.0.1", "203.0.113.7")), "203.0.113.7")
        self.assertEqual(utils.trusted_client_ip(_conn("::1", "203.0.113.7")), "203.0.113.7")

    def test_a_client_supplied_entry_does_not_change_the_key(self):
        # the client sent "X-Forwarded-For: 1.2.3.4"; the proxy appended the real address
        keys = {
            utils.trusted_client_ip(_conn("127.0.0.1", f"10.0.0.{n}, 203.0.113.7"))
            for n in range(5)
        }
        self.assertEqual(keys, {"203.0.113.7"})

    def test_an_empty_header_falls_back_to_the_peer(self):
        self.assertEqual(utils.trusted_client_ip(_conn("127.0.0.1", "")), "127.0.0.1")
        self.assertEqual(utils.trusted_client_ip(_conn("127.0.0.1", " , ")), "127.0.0.1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
