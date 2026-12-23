"""
Self-contained test: a settings save never replaces a user's unreadable config.json
(data/{username}/config.json) with a near-empty one.

load_user_config() gives {} (or the last good copy) for a file it can't read, and its
callers add one changed key and save. save_user_config() now writes atomically and,
when the file on disk can't be read, moves it aside first (config.json.corrupt-<time>)
or, under --tmp or when it can't be opened, refuses with core.config.UserConfigError.

Uses the REAL core.config, like tests/test_config_retired_keys.py.

Run:  venv\\Scripts\\python tests\\test_user_config_save.py
"""
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core  # noqa: E402
import core.config  # noqa: E402
import core.storage  # noqa: E402

GOOD = {"api": {"url": "http://example:5002/v1", "key": "secret"}, "model": {"name": "m"}}


class UserConfigSaveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_user_config_")
        self.user_dir = os.path.join(self.tmp, "alice")
        os.makedirs(self.user_dir)
        self.path = os.path.join(self.user_dir, "config.json")
        patcher = mock.patch.object(core, "get_data_path", side_effect=self._fake_data_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = []
        log_patcher = mock.patch.object(core, "log", side_effect=lambda cat, msg: self.logs.append(msg))
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
        self._reset_state()
        self.addCleanup(self._reset_state)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _reset_state(self):
        if hasattr(core.config.load_user_config, "_cache"):
            core.config.load_user_config._cache.clear()
        core.config._unreadable_user_configs.clear()

    def _fake_data_path(self, subpath=None, user=None):
        base = os.path.join(self.tmp, user) if user else self.tmp
        return os.path.join(base, subpath) if subpath else base

    def _write_raw(self, data: bytes):
        with open(self.path, "wb") as f:
            f.write(data)

    def _read_raw(self, path=None):
        with open(path or self.path, "rb") as f:
            return f.read()

    def _backups(self):
        return sorted(glob.glob(self.path + ".corrupt-*"))

    def _route_style_save(self, key_path, value, username="alice"):
        """what the settings routes and set_user_or_global do: load, change one key, save"""
        with mock.patch.object(core, "current_user") as current:
            current.get.return_value = username
            core.config.set_user_or_global(key_path, value)

    # -- the bug ---------------------------------------------------------------------------

    def test_invalid_json_is_moved_aside_not_overwritten(self):
        broken = b'{"api": {"url": "http://example:5002/v1", "key": "secret"'  # cut short
        self._write_raw(broken)

        self.assertEqual(core.config.load_user_config("alice"), {})
        self._route_style_save(["appearance", "theme"], "dark")

        backups = self._backups()
        self.assertEqual(len(backups), 1, "the unreadable file is kept, moved aside")
        self.assertEqual(self._read_raw(backups[0]), broken)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"appearance": {"theme": "dark"}})
        self.assertTrue(any("moved it to config.json.corrupt-" in m for m in self.logs), self.logs)

    def test_two_backups_in_the_same_second_both_survive(self):
        with mock.patch.object(core.config.datetime, "datetime") as fake_dt:
            fake_dt.now.return_value.strftime.return_value = "20261222-120000"
            self._write_raw(b"{not json")
            core.config.save_user_config("alice", {"a": 1})
            self._write_raw(b"{also not json")
            core.config.save_user_config("alice", {"a": 2})
        backups = self._backups()
        self.assertEqual(len(backups), 2)
        self.assertEqual({self._read_raw(b) for b in backups}, {b"{not json", b"{also not json"})

    def test_a_json_value_that_is_not_an_object_is_moved_aside(self):
        self._write_raw(b'["not", "a", "config"]')
        self.assertEqual(core.config.load_user_config("alice"), {})
        core.config.save_user_config("alice", {"model": {"name": "x"}})
        self.assertEqual(len(self._backups()), 1)

    def test_a_file_that_is_not_utf8_is_moved_aside_on_save(self):
        latin1 = b'{"api": {"url": "caf\xe9"}}'
        self._write_raw(latin1)
        with self.assertRaises(UnicodeDecodeError):
            core.config.load_user_config("alice")  # unchanged: never read as empty
        core.config.save_user_config("alice", {"model": {"name": "x"}})
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(self._read_raw(backups[0]), latin1)

    def test_temporary_mode_refuses_instead_of_moving_the_file(self):
        broken = b'{"api": {"key": "secret"'
        self._write_raw(broken)
        with mock.patch.object(core.storage, "TEMPORARY", True):
            with self.assertRaises(core.config.UserConfigError):
                self._route_style_save(["appearance", "theme"], "dark")
        self.assertEqual(self._read_raw(), broken, "left exactly as it was")
        self.assertEqual(self._backups(), [])

    def test_a_file_that_cannot_be_opened_is_never_written_over(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(GOOD, f)
        real_open = open

        def flaky_open(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if os.path.abspath(path) == os.path.abspath(self.path) and "r" in mode:
                raise PermissionError(13, "locked")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=flaky_open):
            self.assertEqual(core.config.load_user_config("alice"), {})
            with self.assertRaises(core.config.UserConfigError):
                core.config.save_user_config("alice", {"appearance": {"theme": "dark"}})
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), GOOD)

    def test_a_dict_built_from_a_failed_read_is_not_saved_once_the_file_reads_again(self):
        # the read failed (locked for a moment, or caught mid-write by another program),
        # the save's own check then finds the file fine: the dict is still near-empty
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(GOOD, f)
        real_open = open

        def locked_open(path, *args, **kwargs):
            if os.path.abspath(path) == os.path.abspath(self.path):
                raise PermissionError(13, "locked")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=locked_open):
            near_empty = core.config.load_user_config("alice")
        self.assertEqual(near_empty, {})
        near_empty["appearance"] = {"theme": "dark"}
        with self.assertRaises(core.config.UserConfigError):
            core.config.save_user_config("alice", near_empty)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), GOOD)

        # the user tries again: the load reads the real file, and the save keeps everything
        self._route_style_save(["appearance", "theme"], "dark")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), dict(GOOD, appearance={"theme": "dark"}))

    def test_the_last_good_copy_is_used_when_the_file_goes_bad(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(GOOD, f)
        self.assertEqual(core.config.load_user_config("alice"), GOOD)
        self._write_raw(b'{"api": ')
        os.utime(self.path, (2000000000, 2000000000))  # a new mtime, so the cache is checked again

        self.assertEqual(core.config.load_user_config("alice"), GOOD)
        self._route_style_save(["appearance", "theme"], "dark")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), dict(GOOD, appearance={"theme": "dark"}))
        self.assertEqual(len(self._backups()), 1, "the bad file is still kept")

    # -- the write itself ----------------------------------------------------------------

    def test_save_writes_atomically(self):
        with mock.patch.object(core.storage, "atomic_write", wraps=core.storage.atomic_write) as writer:
            core.config.save_user_config("alice", GOOD)
        writer.assert_called_once()
        self.assertEqual(os.path.abspath(writer.call_args[0][0]), os.path.abspath(self.path))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), GOOD)
        self.assertEqual(os.listdir(self.user_dir), ["config.json"], "no temp file left behind")

    def test_a_failed_write_raises_and_leaves_the_file(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(GOOD, f)
        with mock.patch.object(core.storage, "atomic_write", side_effect=OSError(28, "disk full")):
            with self.assertRaises(core.config.UserConfigError):
                core.config.save_user_config("alice", {"a": 1})
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), GOOD)

    def test_a_failed_save_does_not_change_the_cached_config(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(GOOD, f)
        self.assertEqual(core.config.load_user_config("alice"), GOOD)
        with mock.patch.object(core.storage, "atomic_write", side_effect=OSError(28, "disk full")):
            with self.assertRaises(core.config.UserConfigError):
                self._route_style_save(["model", "name"], "other")
        self.assertEqual(core.config.load_user_config("alice"), GOOD)

    def test_a_good_file_is_saved_over_as_before(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(GOOD, f)
        self._route_style_save(["model", "name"], "other")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), dict(GOOD, model={"name": "other"}))
        self.assertEqual(self._backups(), [])

    def test_a_new_user_gets_a_file(self):
        shutil.rmtree(self.user_dir)
        self.assertTrue(core.config.save_user_config("alice", GOOD))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), GOOD)


if __name__ == "__main__":
    unittest.main()
