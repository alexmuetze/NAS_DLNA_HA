#!/usr/bin/env python3
"""Unit tests for one-way OneDrive -> local disk backup (onedrive_backup.py)."""
import datetime
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

if "flask" not in sys.modules:
    try:
        import flask  # noqa: F401
    except ImportError:
        _flask = types.ModuleType("flask")

        class _Blueprint:
            def __init__(self, *a, **k):
                pass

            def route(self, *a, **k):
                return lambda fn: fn

        _flask.Blueprint = _Blueprint
        _flask.Response = object
        _flask.jsonify = lambda obj: obj
        _flask.request = types.SimpleNamespace(args={}, get_json=lambda **k: {})
        sys.modules["flask"] = _flask

import onedrive_backup as od  # noqa: E402


SAMPLE_CONF = """[onedrive]
type = onedrive
token = {"access_token":"abc","token_type":"Bearer","refresh_token":"ref1","expiry":"2026-12-22T20:00:00Z"}
drive_id = b!1234567890
drive_type = personal
"""


class OneDriveConfTest(unittest.TestCase):
    def test_parse_full_rclone_section(self):
        opts = od.parse_onedrive_conf(SAMPLE_CONF)
        d = dict(opts)
        self.assertEqual(d["type"], "onedrive")
        self.assertEqual(d["drive_id"], "b!1234567890")
        self.assertIn("refresh_token", d["token"])

    def test_parse_raw_json_token(self):
        raw = '{"access_token":"xyz","refresh_token":"ref2","token_type":"Bearer"}'
        opts = od.parse_onedrive_conf(raw)
        d = dict(opts)
        self.assertEqual(d["type"], "onedrive")
        self.assertEqual(json.loads(d["token"])["access_token"], "xyz")

    def test_rejects_non_onedrive_provider(self):
        with self.assertRaises(od.JobError):
            od.parse_onedrive_conf("[s3]\ntype = s3\ntoken = foo\n")

    def test_rejects_missing_token_and_multiple_sections(self):
        with self.assertRaises(od.JobError):
            od.parse_onedrive_conf("[onedrive]\ntype = onedrive\ndrive_id = 123\n")
        with self.assertRaises(od.JobError):
            od.parse_onedrive_conf(SAMPLE_CONF + "\n[second]\ntype = onedrive\ntoken = x\n")

    def test_rejects_path_traversal_in_remote_path(self):
        od.init("/tmp", lambda p: p)
        with self.assertRaises(od.JobError):
            od.normalize({
                "name": "Bad",
                "rclone_conf": SAMPLE_CONF,
                "remote_path": "../secret",
                "dest_path": "/media/usb/od",
            })


class OneDriveCommandSafetyTest(unittest.TestCase):
    def test_copy_command_is_strictly_onedrive_to_local(self):
        job = {
            "id": "abcd1234",
            "remote_path": "",
            "dest_path": "/media/Home/OneDriveBackup",
            "mode": "copy",
            "excludes": [".DS_Store"],
            "transfers": 4,
            "bwlimit_mbit": 0,
        }
        cmd = od.build_pull_cmd(job, "20261222_203000")
        # Strictly: rclone copy <onedrive_source> <local_dest>
        self.assertEqual(cmd[:4], ["rclone", "copy", "od_abcd1234:", "/media/Home/OneDriveBackup"])
        self.assertIn("--transfers", cmd)
        self.assertIn("--tpslimit", cmd)
        self.assertIn("--exclude", cmd)
        self.assertNotIn("--backup-dir", cmd)

    def test_sync_command_keeps_onedrive_as_source_and_uses_local_versions(self):
        job = {
            "id": "abcd1234",
            "remote_path": "Dokumente",
            "dest_path": "/media/Home/OneDriveBackup",
            "mode": "sync",
            "excludes": [],
            "transfers": 2,
            "bwlimit_mbit": 16,
        }
        cmd = od.build_pull_cmd(job, "20261222_203000")
        self.assertEqual(cmd[:4], ["rclone", "sync", "od_abcd1234:Dokumente", "/media/Home/OneDriveBackup"])
        bidx = cmd.index("--backup-dir")
        self.assertEqual(cmd[bidx + 1], os.path.join("/media/Home/OneDriveBackup", ".versions", "20261222_203000"))
        self.assertIn("--bwlimit", cmd)


class OneDriveScheduleAndRuntimeTest(unittest.TestCase):
    def test_schedule_slots(self):
        now = datetime.datetime(2026, 12, 22, 10, 15)
        self.assertEqual(od.last_slot({"type": "daily", "time": "03:30"}, now),
                         datetime.datetime(2026, 12, 22, 3, 30))
        self.assertEqual(od.next_slot({"type": "daily", "time": "03:30"}, now),
                         datetime.datetime(2026, 12, 23, 3, 30))
        self.assertIsNone(od.last_slot({"type": "manual"}, now))
        iv_last = od.last_slot({"type": "interval", "interval_hours": 6}, now)
        iv_next = od.next_slot({"type": "interval", "interval_hours": 6}, now)
        self.assertEqual(iv_next - iv_last, datetime.timedelta(hours=6))

    def test_token_refresh_persisted_back_to_jobs_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            od.init(tmp, lambda p: p)
            job = od.normalize({
                "name": "MyOneDrive",
                "rclone_conf": SAMPLE_CONF,
                "dest_path": os.path.join(tmp, "dest"),
                "mode": "copy",
            })
            job["id"] = "11223344"
            od.save_jobs([job])

            conf_path = os.path.join(tmp, "od_11223344.conf")
            with open(conf_path, "w", encoding="utf-8") as f:
                f.write("[od_11223344]\n"
                        "type = onedrive\n"
                        "token = {\"access_token\":\"NEW_TOK\",\"refresh_token\":\"NEW_REF\"}\n"
                        "drive_id = b!1234567890\n"
                        "drive_type = personal\n")

            od._sync_refreshed_conf("11223344", conf_path, "od_11223344")
            reloaded = od.get_job("11223344")
            self.assertIn("NEW_TOK", reloaded["rclone_conf"])
            self.assertIn("NEW_REF", reloaded["rclone_conf"])
            # Public representation never leaks the secret config
            pub = od.public(reloaded)
            self.assertTrue(pub["has_rclone_conf"])
            self.assertEqual(pub["rclone_conf"], "")

    def test_aborts_when_destination_usb_drive_is_unmounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            od.init(tmp, lambda p: p)
            with mock.patch("mountcheck.known_mountpoints", return_value=["/media/usb1"]), \
                 mock.patch("mountcheck.under_missing_mount", return_value="/media/usb1"), \
                 mock.patch("shutil.which", return_value="/usr/bin/rclone"):
                job = {"id": "a1b2c3d4", "name": "OD", "rclone_conf": SAMPLE_CONF,
                       "remote_path": "", "dest_path": "/media/usb1/OneDrive", "mode": "copy"}
                with self.assertRaises(od.RunError) as ctx:
                    od.test_connection(job)
                self.assertIn("nicht eingebunden", str(ctx.exception))

    def test_prune_local_versions_deletes_only_old_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            vroot = os.path.join(tmp, ".versions")
            old_dir = os.path.join(vroot, "20200101_030000")
            new_stamp = datetime.datetime.now().strftime(od.TS_FMT)
            new_dir = os.path.join(vroot, new_stamp)
            other_dir = os.path.join(vroot, "keep_me")
            for d in (old_dir, new_dir, other_dir):
                os.makedirs(d, exist_ok=True)
            removed = od.prune_local_versions(tmp, 30)
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(old_dir))
            self.assertTrue(os.path.exists(new_dir))
            self.assertTrue(os.path.exists(other_dir))


if __name__ == "__main__":
    unittest.main()
