"""Tests for the real UserManager password verifier.

Run:  venv\\Scripts\\python tests\\test_auth.py
"""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.auth import UserManager  # noqa: E402


class PasswordVerificationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_auth_test_")
        self.manager = UserManager(self.tmp)
        self.manager.create_user("alice", "old secret")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_verify_password_does_not_record_a_login(self):
        self.assertTrue(self.manager.verify_password("alice", "old secret"))
        self.assertFalse(self.manager.verify_password("alice", "wrong"))
        self.assertIsNone(self.manager.get_user("alice")["last_login"])

    def test_changed_password_replaces_the_old_one(self):
        self.assertTrue(self.manager.change_password("alice", "new secret"))
        self.assertFalse(self.manager.verify_password("alice", "old secret"))
        self.assertTrue(self.manager.verify_password("alice", "new secret"))

    def test_unknown_users_are_refused(self):
        self.assertFalse(self.manager.verify_password("nobody", "old secret"))

    def test_password_change_invalidates_existing_sessions(self):
        self.assertTrue(self.manager.is_session_valid("alice", 0))
        self.assertTrue(self.manager.change_password("alice", "new secret"))
        self.assertFalse(self.manager.is_session_valid("alice", 0))
        self.assertTrue(self.manager.is_session_valid("alice", 1))

    def test_failed_save_keeps_the_old_hash_and_epoch(self):
        self.manager._save = lambda data: False
        self.assertFalse(self.manager.change_password("alice", "new secret"))
        self.assertTrue(self.manager.verify_password("alice", "old secret"))
        self.assertFalse(self.manager.verify_password("alice", "new secret"))
        self.assertTrue(self.manager.is_session_valid("alice", 0))


if __name__ == "__main__":
    unittest.main()
