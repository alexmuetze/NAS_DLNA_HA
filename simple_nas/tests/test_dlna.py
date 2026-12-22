#!/usr/bin/env python3
"""Unit tests for MiniDLNA (ReadyMedia) integration."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import dlna  # noqa: E402


SAMPLE_STATUS_HTML = """
<html><head><title>MiniDLNA 1.3.3</title></head><body>
<h3>Media library</h3>
<table border="0">
<tr><td>Audio files</td><td>142</td></tr>
<tr><td>Video files</td><td>37</td></tr>
<tr><td>Image files</td><td>512</td></tr>
</table>
<h3>Connected clients</h3>
<table border="1">
<tr><th>ID</th><th>Type</th><th>IP Address</th><th>HW Address</th><th>Connections</th></tr>
<tr><td>0</td><td>LG TV</td><td>192.168.1.42</td><td>AA:BB:CC:DD:EE:FF</td><td>2</td></tr>
<tr><td>1</td><td>Generic DLNA 1.5</td><td>192.168.1.55</td><td>11:22:33:44:55:66</td><td>1</td></tr>
</table>
</body></html>
"""


class DlnaHelpersTest(unittest.TestCase):
    def test_clean_media_type(self):
        self.assertEqual(dlna.clean_media_type(""), "")
        self.assertEqual(dlna.clean_media_type("all"), "")
        self.assertEqual(dlna.clean_media_type("v"), "V")
        self.assertEqual(dlna.clean_media_type("a"), "A")
        self.assertEqual(dlna.clean_media_type("p"), "P")
        self.assertEqual(dlna.clean_media_type("pv"), "PV")
        self.assertEqual(dlna.clean_media_type("INVALID\nport=1"), "")

    def test_clean_root_container(self):
        for valid in (".", "B", "M", "V", "P"):
            self.assertEqual(dlna.clean_root_container(valid), valid)
        self.assertEqual(dlna.clean_root_container("X"), ".")
        self.assertEqual(dlna.clean_root_container(None), ".")

    def test_clean_friendly_name_strips_control_chars(self):
        self.assertEqual(dlna.clean_friendly_name("My\nNAS\r\tBox"), "My NAS  Box")
        self.assertEqual(dlna.clean_friendly_name("", fallback="FallbackNAS"), "FallbackNAS")

    def test_clean_interface(self):
        self.assertEqual(dlna.clean_interface("eth0"), "eth0")
        self.assertEqual(dlna.clean_interface("eth0, wlan0"), "eth0,wlan0")
        self.assertEqual(dlna.clean_interface("eth0\nwide_links=yes"), "")

    def test_parse_extra_dir(self):
        self.assertEqual(dlna.parse_extra_dir("/media/movies/"), ("", "/media/movies"))
        self.assertEqual(dlna.parse_extra_dir("V,/media/movies/"), ("V", "/media/movies"))
        self.assertEqual(dlna.parse_extra_dir("PV,/share/camera"), ("PV", "/share/camera"))
        self.assertIsNone(dlna.parse_extra_dir("relative/path"))
        self.assertIsNone(dlna.parse_extra_dir(""))
        self.assertIsNone(dlna.parse_extra_dir(123))

    def test_parse_status_html(self):
        parsed = dlna.parse_status_html(SAMPLE_STATUS_HTML)
        self.assertEqual(parsed["audio"], 142)
        self.assertEqual(parsed["video"], 37)
        self.assertEqual(parsed["image"], 512)
        self.assertEqual(len(parsed["clients"]), 2)
        self.assertEqual(parsed["clients"][0]["type"], "LG TV")
        self.assertEqual(parsed["clients"][0]["ip"], "192.168.1.42")
        self.assertEqual(parsed["clients"][0]["connections"], 2)


class DlnaConfigTest(unittest.TestCase):
    def test_collect_media_dirs_filters_services_and_deduplicates(self):
        shares = [
            {"name": "Movies", "path": "/media/usb/movies", "services": {"smb": True, "dlna": True}, "dlna_type": "V"},
            {"name": "Docs", "path": "/media/usb/docs", "services": {"smb": True, "dlna": False}},
            {"name": "Music", "path": "/share/music", "services": {"dlna": True}, "dlna_type": "A"},
        ]
        dirs = dlna.collect_media_dirs(
            shares,
            extra_dirs=["V,/media/usb/movies", "P,/share/photos"],
            check_available=False,
        )
        self.assertEqual(len(dirs), 3)
        self.assertEqual([(d["type"], d["path"], d["source"]) for d in dirs], [
            ("V", "/media/usb/movies", "share"),
            ("A", "/share/music", "share"),
            ("P", "/share/photos", "extra"),
        ])

    def test_render_config_with_active_dirs(self):
        conf = dlna.render_config(
            port=8201,
            friendly_name="LivingRoom NAS",
            interface="end0",
            media_dirs=[
                {"path": "/media/movies", "type": "V", "available": True},
                {"path": "/media/all", "type": "", "available": True},
                {"path": "/media/unmounted", "type": "A", "available": False},
            ],
            root_container="B",
            inotify=False,
            log_level="debug",
            server_uuid="12345678-1234-5678-1234-567812345678",
        )
        self.assertIn("user=root", conf)
        self.assertIn("port=8201", conf)
        self.assertIn("friendly_name=LivingRoom NAS", conf)
        self.assertIn("network_interface=end0", conf)
        self.assertIn("root_container=B", conf)
        self.assertIn("inotify=no", conf)
        self.assertIn("wide_links=no", conf)
        self.assertIn("uuid=12345678-1234-5678-1234-567812345678", conf)
        self.assertIn("media_dir=V,/media/movies", conf)
        self.assertIn("media_dir=/media/all", conf)
        self.assertNotIn("/media/unmounted", conf)
        self.assertNotIn(dlna.EMPTY_DIR, conf)

    def test_render_config_falls_back_to_empty_dir(self):
        conf = dlna.render_config(media_dirs=[], empty_dir="/run/empty-test")
        self.assertIn("media_dir=/run/empty-test", conf)

    def test_uuid_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            uf = os.path.join(tmp, "minidlna", "uuid")
            u1 = dlna.load_or_create_uuid(uf)
            u2 = dlna.load_or_create_uuid(uf)
            self.assertEqual(u1, u2)
            self.assertEqual(len(u1), 36)


class DlnaManagerTest(unittest.TestCase):
    def test_missing_binary_sets_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = dlna.MiniDLNAManager(
                load_shares=lambda: [],
                get_opt=lambda k, d=None: {"dlna_enabled": True}.get(k, d),
                data_dir=tmp,
                conf_path=os.path.join(tmp, "minidlna.conf"),
                pid_path=os.path.join(tmp, "minidlna.pid"),
                db_dir=os.path.join(tmp, "db"),
                log_dir=os.path.join(tmp, "log"),
                log_file=os.path.join(tmp, "log", "minidlna.log"),
                empty_dir=os.path.join(tmp, "empty"),
                binary="",
            )
            self.assertFalse(mgr.start())
            st = mgr.status(fetch_stats=False)
            self.assertTrue(st["enabled"])
            self.assertFalse(st["running"])
            self.assertFalse(st["binary_found"])
            self.assertIn("minidlnad", st["error"])

    def test_reload_skips_restart_when_config_unchanged_and_restarts_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            shares = [{"name": "Videos", "path": "/media/videos", "services": {"dlna": True}, "dlna_type": "V"}]
            opts = {"dlna_enabled": True, "dlna_port": 8200, "nas_name": "TestNAS"}

            fake_procs = []

            class FakeProc:
                def __init__(self, cmd):
                    self.cmd = cmd
                    self.terminated = False
                    self.returncode = None

                def poll(self):
                    return self.returncode

                def terminate(self):
                    self.terminated = True
                    self.returncode = 0

                def wait(self, timeout=None):
                    self.returncode = 0
                    return 0

            def fake_popen(cmd, **kwargs):
                p = FakeProc(cmd)
                fake_procs.append(p)
                return p

            with mock.patch("dlna.subprocess.Popen", side_effect=fake_popen), \
                 mock.patch("dlna.time.sleep", return_value=None), \
                 mock.patch("dlna.detect_lan_interface", return_value="eth0"), \
                 mock.patch("mountcheck.available", return_value=True):
                mgr = dlna.MiniDLNAManager(
                    load_shares=lambda: list(shares),
                    get_opt=lambda k, d=None: opts.get(k, d),
                    data_dir=tmp,
                    conf_path=os.path.join(tmp, "minidlna.conf"),
                    pid_path=os.path.join(tmp, "minidlna.pid"),
                    db_dir=os.path.join(tmp, "db"),
                    log_dir=os.path.join(tmp, "log"),
                    log_file=os.path.join(tmp, "log", "minidlna.log"),
                    empty_dir=os.path.join(tmp, "empty"),
                    binary="/usr/sbin/minidlnad",
                )
                try:
                    self.assertTrue(mgr.start())
                    self.assertEqual(len(fake_procs), 1)
                    self.assertNotIn("-R", fake_procs[0].cmd)

                    # Unchanged config -> no restart
                    self.assertTrue(mgr.reload())
                    self.assertEqual(len(fake_procs), 1)

                    # Share changed -> restart with updated config
                    shares[0]["dlna_type"] = "A"
                    self.assertTrue(mgr.reload())
                    self.assertEqual(len(fake_procs), 2)
                    self.assertTrue(fake_procs[0].terminated)

                    # Explicit rescan passes -R
                    self.assertTrue(mgr.rescan())
                    self.assertEqual(len(fake_procs), 3)
                    self.assertIn("-R", fake_procs[2].cmd)
                finally:
                    mgr.stop()
                self.assertFalse(mgr.is_running())


if __name__ == "__main__":
    unittest.main()
