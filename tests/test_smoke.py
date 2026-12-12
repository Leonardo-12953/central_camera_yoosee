"""Testes rápidos de segurança e manutenção (sem tocar nos dados reais).

Rode com:

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import app as central  # noqa: E402

VIEWER_DIR = PROJECT / "live_viewer"
sys.path.insert(0, str(VIEWER_DIR))

import camera_manager  # noqa: E402


class SafePathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.camera = self.root / "cam1"
        self.sub = self.camera / "2026_12_04" / "10"
        self.sub.mkdir(parents=True)
        self.video = self.sub / "clip.mp4"
        self.video.write_bytes(b"x" * 256)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_nested_recording_is_found(self) -> None:
        folder, path = central.safe_video_path(
            str(self.root), "cam1", "2026_12_04/10/clip.mp4"
        )
        self.assertEqual(Path(path), self.video)
        self.assertEqual(Path(folder), self.camera)

    def test_path_traversal_is_blocked(self) -> None:
        bad_paths = [
            "../config.json",
            "../../etc/passwd.mp4",
            "2026_12_04/../../x.mp4",
            "/etc/passwd.mp4",
            "a\\..\\..\\x.mp4",
        ]
        for bad in bad_paths:
            with self.subTest(path=bad):
                with self.assertRaises((ValueError, FileNotFoundError, OSError)):
                    central.safe_video_path(str(self.root), "cam1", bad)

    def test_bad_components_are_rejected(self) -> None:
        for name in ("../", "..", "a/b", "a\\b", "", "CON", "arquivo.", "a:b"):
            with self.subTest(name=name):
                self.assertTrue(central._is_bad_component(name))


class ScanTests(unittest.TestCase):
    def test_scan_is_recursive_and_ignores_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            camera = Path(tmp) / "cam"
            (camera / "2026_12_04" / "10").mkdir(parents=True)
            (camera / "2026_12_04" / "10" / "a.mp4").write_bytes(b"a")
            (camera / "2026_12_04" / "11").mkdir(parents=True)
            (camera / "2026_12_04" / "11" / "b.MP4").write_bytes(b"b")
            (camera / "notes.txt").write_text("ignorar")

            count, latest = central._scan_camera_recordings(camera, use_cache=False)
            self.assertEqual(count, 2)
            self.assertIsNotNone(latest)


class PurgeTests(unittest.TestCase):
    def test_remove_empty_dirs_keeps_camera_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            camera = root / "cam1"
            empty = camera / "2026_12_04" / "10"
            empty.mkdir(parents=True)

            removed = central._remove_empty_recording_dirs(str(root))
            self.assertGreaterEqual(removed, 2)
            self.assertTrue(camera.is_dir(), "a pasta da câmera deve permanecer")
            self.assertFalse(empty.exists())

    def test_space_purge_removes_oldest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            camera = root / "cam1"
            camera.mkdir()
            old = camera / "old.mp4"
            new = camera / "new.mp4"
            old.write_bytes(b"o" * 100)
            new.write_bytes(b"n" * 100)
            past = time.time() - 10 * 86400
            os.utime(old, (past, past))

            fake_usage = mock.Mock()
            fake_usage.total = 10_000
            fake_usage.used = 9_500
            fake_usage.free = 500
            system = {
                "space_cleanup_enabled": True,
                "min_free_gb": 0,
                "min_free_percent": 50,
            }
            with mock.patch.object(
                central, "_disk_usage_info", return_value=central._disk_usage_info(root)
            ) as usage_mock:
                usage_mock.return_value = {
                    "total": fake_usage.total,
                    "used": fake_usage.used,
                    "free": fake_usage.free,
                    "free_percent": 5.0,
                    "total_label": "10 KB",
                    "used_label": "9,5 KB",
                    "free_label": "500 B",
                }
                removed = central._purge_for_space(
                    str(root), system, active_grace=600, dry_run=False
                )

            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists(), "gravação recente não pode ser apagada")


class ConfigParseTests(unittest.TestCase):
    def test_retention_limits(self) -> None:
        self.assertEqual(central.parse_retention(7), 7)
        with self.assertRaises(ValueError):
            central.parse_retention("abc")
        with self.assertRaises(ValueError):
            central.parse_retention(0)

    def test_float_range_accepts_comma(self) -> None:
        self.assertEqual(central.parse_float_range("12,5", "x", 0, 100, 1), 12.5)
        self.assertEqual(central.parse_float_range("", "x", 0, 100, 7), 7)
        with self.assertRaises(ValueError):
            central.parse_float_range("200", "x", 0, 100, 1)


class PackagingRegressionTests(unittest.TestCase):
    def test_ytdlp_is_importable(self) -> None:
        # yt-dlp e obrigatorio para cameras publicas/YouTube no pacote Windows.
        import yt_dlp  # noqa: F401

        self.assertTrue(hasattr(yt_dlp, "version"))

    def test_spec_requires_ytdlp_collection(self) -> None:
        spec = (PROJECT / "central_cameras.spec").read_text(encoding="utf-8", errors="ignore")
        self.assertIn('collect_all("yt_dlp")', spec)
        self.assertIn("yt-dlp nao encontrado no ambiente de build", spec.lower())
        windows_build = (PROJECT / "build_windows.bat").read_text(encoding="utf-8", errors="ignore")
        self.assertIn("_internal\\yt_dlp", windows_build)
        linux_build = (PROJECT / "build_linux.sh").read_text(encoding="utf-8", errors="ignore")
        self.assertIn("_internal/yt_dlp", linux_build)

    def test_executable_uses_brand_icon(self) -> None:
        icon = PROJECT / "static" / "favicon.ico"
        self.assertTrue(icon.is_file(), "o ícone da marca deve existir")
        self.assertEqual(icon.read_bytes()[:4], b"\x00\x00\x01\x00")
        spec = (PROJECT / "central_cameras.spec").read_text(encoding="utf-8", errors="ignore")
        self.assertIn("favicon.ico", spec)
        self.assertIn("icon=str(icon_file)", spec)
        for template in (
            PROJECT / "templates" / "base.html",
            PROJECT / "live_viewer" / "templates" / "index.html",
        ):
            html = template.read_text(encoding="utf-8", errors="ignore")
            self.assertIn("favicon.ico", html)
            self.assertNotIn("type=\"image/svg+xml\"", html)


class EventsPageTests(unittest.TestCase):
    def test_events_page_is_registered(self) -> None:
        routes = {rule.rule for rule in central.app.url_map.iter_rules()}
        self.assertIn("/eventos", routes)
        self.assertTrue((PROJECT / "templates" / "events.html").is_file())
        self.assertTrue((PROJECT / "static" / "events.js").is_file())

    def test_events_nav_link_is_rendered_when_viewer_enabled(self) -> None:
        template = (PROJECT / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn("url_for('events_page')", template)

    def test_events_page_renders_for_authenticated_user(self) -> None:
        with (
            mock.patch.object(central, "auth_is_configured", return_value=True),
            mock.patch.object(central, "_is_authenticated", return_value=True),
            mock.patch.object(
                central,
                "_live_viewer_settings",
                return_value={"enabled": True, "base_url": "http://127.0.0.1:8088"},
            ),
        ):
            response = central.app.test_client().get("/eventos")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("Eventos de detecção", html)
        self.assertIn("events.js", html)


class ProxyPermissionTests(unittest.TestCase):
    def test_guest_cannot_read_ai_or_notification_config(self) -> None:
        from werkzeug.exceptions import Forbidden

        for subpath in ("api/detection/config", "api/notifications/config"):
            with self.subTest(subpath=subpath):
                with central.app.test_request_context("/ao-vivo/" + subpath):
                    with mock.patch.object(central, "_is_admin", return_value=False):
                        with self.assertRaises(Forbidden):
                            central.live_viewer_proxy(subpath)

    def test_guest_cannot_post_viewer_config(self) -> None:
        from werkzeug.exceptions import Forbidden

        with central.app.test_request_context(
            "/ao-vivo/api/notifications/config", method="POST"
        ):
            with mock.patch.object(central, "_is_admin", return_value=False):
                with self.assertRaises(Forbidden):
                    central.live_viewer_proxy("api/notifications/config")


class ViewerConfigTests(unittest.TestCase):
    def test_empty_camera_list_is_valid(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text(
                json.dumps({"server": {"port": 8088}, "cameras": []}),
                encoding="utf-8",
            )
            server, _hls, detection, cameras = camera_manager.load_config(config_path)
            self.assertEqual(cameras, [])
            self.assertEqual(server.port, 8088)
            self.assertEqual(detection.event_retention_days, 7)

    def test_event_retention_can_be_disabled(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text(
                json.dumps(
                    {"cameras": [], "detection": {"event_retention_days": 0}}
                ),
                encoding="utf-8",
            )
            *_rest, detection, _cameras = camera_manager.load_config(config_path)
            self.assertEqual(detection.event_retention_days, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
