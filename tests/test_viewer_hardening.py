"""Testes das proteções recentes do viewer (cache, prefixo e privacidade).

Rode com:

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT = Path(__file__).resolve().parent.parent
VIEWER_DIR = PROJECT / "live_viewer"
sys.path.insert(0, str(VIEWER_DIR))

from camera_manager import (  # noqa: E402
    CameraSpec,
    ConfigError,
    DetectionConfig,
    NotificationConfig,
    load_config,
    load_notification_config,
    notification_config,
)
from camera_store import update_camera_detection  # noqa: E402
from vision.detection_manager import (  # noqa: E402
    DetectionManager,
    _MotionGate,
    _cv_thread_limit,
)
from vision.notifier import (  # noqa: E402
    Notifier,
    _event_message,
    _snapshot_link,
    _webhook_payload,
)


def _load_viewer_app():
    spec = importlib.util.spec_from_file_location(
        "viewer_app_under_test", VIEWER_DIR / "app.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class AssetVersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.viewer = _load_viewer_app()

    def test_asset_version_is_short_and_stable(self) -> None:
        first = self.viewer._asset_version()
        second = self.viewer._asset_version()
        self.assertEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{10}$")


class CameraCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.viewer = _load_viewer_app()
        cls.spec = CameraSpec(
            id="cam-1", name="Portão", host="192.168.0.10", port=554,
            username="admin", secret="segredo", path="/onvif1",
        )

    def test_toggle_starts_on_when_detection_is_enabled(self) -> None:
        html = self.viewer._camera_card(
            self.spec, "/ao-vivo", {"enabled": True}
        )
        self.assertIn('class="ai-toggle"', html)
        self.assertIn('aria-pressed="true"', html)
        self.assertIn("IA ligada", html)

    def test_toggle_starts_off_when_detection_is_disabled(self) -> None:
        html = self.viewer._camera_card(
            self.spec, "/ao-vivo", {"enabled": False}
        )
        self.assertIn('class="ai-toggle off"', html)
        self.assertIn('aria-pressed="false"', html)
        self.assertIn("IA desligada", html)


class PlayerRestartCsrfTests(unittest.TestCase):
    def test_restart_post_uses_csrf_header(self) -> None:
        source = (VIEWER_DIR / "static" / "player.js").read_text(encoding="utf-8")
        marker = "/restart`), {"
        self.assertIn(marker, source)
        options = source.split(marker, 1)[1].split("});", 1)[0]
        self.assertIn("headers: withCsrf({}),", options)


class PrefixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.viewer = _load_viewer_app()

    def test_accepts_simple_prefixes(self) -> None:
        cases = {
            None: "",
            "": "",
            "/": "",
            "/ao-vivo": "/ao-vivo",
            "ao-vivo/": "/ao-vivo",
            "/ao-vivo/": "/ao-vivo",
            "/ao-vivo, /outro": "/ao-vivo",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.viewer._sanitize_prefix(raw), expected)

    def test_rejects_traversal_and_odd_prefixes(self) -> None:
        for raw in ["/../etc", "/a//b", "/a b", "/a\\b", "/a?x=1"]:
            with self.subTest(raw=raw):
                self.assertEqual(self.viewer._sanitize_prefix(raw), "")


class ConfigValidationTests(unittest.TestCase):
    def _load(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            if isinstance(payload, str):
                path.write_text(payload, encoding="utf-8")
            else:
                path.write_text(json.dumps(payload), encoding="utf-8")
            return load_config(path)

    def test_invalid_json_raises_friendly_error(self) -> None:
        with self.assertRaises(ConfigError):
            self._load("{")

    def test_cameras_must_be_a_list(self) -> None:
        with self.assertRaises(ConfigError):
            self._load({"cameras": "cam-1"})

    def test_invalid_port_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            self._load({"server": {"port": 0}, "cameras": []})

    def test_negative_queue_size_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            self._load({"detection": {"crop_queue_size": -1}, "cameras": []})

    def test_motion_gate_defaults_to_true(self) -> None:
        _server, _hls, detection, _cameras = self._load({"cameras": []})
        self.assertTrue(detection.motion_gate)

    def test_motion_gate_can_be_disabled(self) -> None:
        _server, _hls, detection, _cameras = self._load(
            {"detection": {"motion_gate": False}, "cameras": []}
        )
        self.assertFalse(detection.motion_gate)


class PerformanceTests(unittest.TestCase):
    def test_cv_threads_are_capped(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LYSEC_CV_THREADS", None)
            with mock.patch("os.cpu_count", return_value=32):
                self.assertEqual(_cv_thread_limit(), 4)
            with mock.patch("os.cpu_count", return_value=2):
                self.assertEqual(_cv_thread_limit(), 2)
            with mock.patch("os.cpu_count", return_value=1):
                self.assertEqual(_cv_thread_limit(), 1)

    def test_cv_threads_env_override(self) -> None:
        with mock.patch.dict(os.environ, {"LYSEC_CV_THREADS": "6"}):
            self.assertEqual(_cv_thread_limit(), 6)
        with mock.patch.dict(os.environ, {"LYSEC_CV_THREADS": "abc"}):
            with mock.patch("os.cpu_count", return_value=8):
                self.assertEqual(_cv_thread_limit(), 4)


class MotionGateTests(unittest.TestCase):
    def setUp(self) -> None:
        import numpy as np

        self.frame = np.zeros((180, 320, 3), dtype=np.uint8)
        self.other = np.full((180, 320, 3), 255, dtype=np.uint8)
        self.gate = _MotionGate()

    def test_warmup_then_skips_static_scene(self) -> None:
        self.assertTrue(self.gate.should_analyze(self.frame, 0.0, False))
        self.assertTrue(self.gate.should_analyze(self.frame, 0.5, False))
        self.assertTrue(self.gate.should_analyze(self.frame, 1.0, False))
        self.assertFalse(self.gate.should_analyze(self.frame, 1.5, False))

    def test_motion_reopens_immediately(self) -> None:
        for now in (0.0, 0.5, 1.0):
            self.gate.should_analyze(self.frame, now, False)
        self.assertFalse(self.gate.should_analyze(self.frame, 1.5, False))
        self.assertTrue(self.gate.should_analyze(self.other, 2.0, False))

    def test_people_keep_analysis_running(self) -> None:
        for now in (0.0, 0.5, 1.0):
            self.gate.should_analyze(self.frame, now, False)
        self.assertTrue(self.gate.should_analyze(self.frame, 1.5, True))

    def test_forced_analysis_after_timeout(self) -> None:
        for now in (0.0, 0.5, 1.0):
            self.gate.should_analyze(self.frame, now, False)
        self.assertFalse(self.gate.should_analyze(self.frame, 1.5, False))
        self.assertTrue(self.gate.should_analyze(self.frame, 4.6, False))

    def test_disabled_gate_always_analyzes(self) -> None:
        for now in (0.0, 0.5, 1.0, 1.5):
            self.assertTrue(
                self.gate.should_analyze(self.frame, now, False, enabled=False)
            )


class ProcessFrameReturnTests(unittest.TestCase):
    """O portão de movimento depende deste retorno: True = continua aberto."""

    def _manager(self, items):
        manager = object.__new__(DetectionManager)
        manager.config = SimpleNamespace(confidence=0.25, snapshot=False)
        manager._detector = SimpleNamespace(detect=lambda frame: object())
        manager._detector_lock = threading.RLock()
        manager._state_lock = threading.RLock()
        manager._states = {}
        manager._stopped = lambda stop: False
        manager._set_state = lambda *args, **kwargs: None
        manager._capture_crops = lambda *args, **kwargs: None
        manager._track_items = lambda tracks, width, height: list(items)
        return manager

    def test_returns_true_when_people_are_detected(self) -> None:
        manager = self._manager([
            {"class_id": 0, "track_id": 1, "x": 10, "y": 10, "w": 40, "h": 80,
             "nx": 0.1, "ny": 0.1, "nw": 0.2, "nh": 0.3, "label": "pessoa",
             "confidence": 0.9},
        ])
        tracker = SimpleNamespace(update=lambda preds, conf: [])
        result = manager._process_frame(
            SimpleNamespace(id="cam-1"), object(), tracker, 640, 360,
            threading.Event(),
        )
        self.assertTrue(result)

    def test_returns_false_when_scene_is_empty(self) -> None:
        manager = self._manager([])
        tracker = SimpleNamespace(update=lambda preds, conf: [])
        result = manager._process_frame(
            SimpleNamespace(id="cam-1"), object(), tracker, 640, 360,
            threading.Event(),
        )
        self.assertFalse(result)


class ProcessFrameStopTests(unittest.TestCase):
    """Desligar a IA no meio da inferência não pode salvar mais nada."""

    def test_stop_during_inference_skips_crops_and_snapshot(self) -> None:
        manager = object.__new__(DetectionManager)
        manager.config = SimpleNamespace(
            confidence=0.25, snapshot=True, event_cooldown_seconds=0
        )
        manager._detector_lock = threading.RLock()
        manager._state_lock = threading.RLock()
        manager._states = {}
        manager._seen_tracks = defaultdict(set)
        manager._last_event = defaultdict(float)
        manager._stopped = lambda stop: stop.is_set()
        manager._set_state = lambda *args, **kwargs: None
        crops: list[int] = []
        saved: list[int] = []
        manager._capture_crops = lambda *args, **kwargs: crops.append(1)
        manager._save_event = lambda *args, **kwargs: saved.append(1)
        manager._track_items = lambda tracks, width, height: [{
            "class_id": 0, "track_id": 1, "x": 10, "y": 10, "w": 40, "h": 80,
            "nx": 0.1, "ny": 0.1, "nw": 0.2, "nh": 0.3, "label": "pessoa",
        }]
        stop = threading.Event()

        def detect(_frame):
            stop.set()  # o usuário desligou enquanto o modelo processava
            return object()

        manager._detector = SimpleNamespace(detect=detect)
        tracker = SimpleNamespace(update=lambda preds, conf: [])
        result = manager._process_frame(
            SimpleNamespace(id="cam-1"), object(), tracker, 640, 360, stop,
        )
        self.assertFalse(result)
        self.assertEqual(crops, [])
        self.assertEqual(saved, [])


class DetectionToggleTests(unittest.TestCase):
    """O liga/desliga vale só para a câmera escolhida e encerra o worker."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        logger = logging.getLogger("test-detection-toggle")
        logger.addHandler(logging.NullHandler())
        self.manager = DetectionManager(
            DetectionConfig(), [], Path(self.tmp.name), logger
        )
        self.manager._detector = SimpleNamespace()
        self.started = threading.Event()
        self.workers: list[str] = []
        manager = self.manager

        def fake_worker(spec, stop):
            self.workers.append(spec.id)
            self.started.set()
            while not manager._stopped(stop):
                stop.wait(0.02)

        self.manager._worker = fake_worker

    def tearDown(self) -> None:
        self.manager.stop()
        self.tmp.cleanup()

    @staticmethod
    def spec(camera_id: str, enabled: bool | None = None) -> CameraSpec:
        return CameraSpec(
            id=camera_id,
            name=f"Câmera {camera_id}",
            host="192.168.0.10",
            port=554,
            username="admin",
            secret=f"segredo-{camera_id}",
            path="/onvif1",
            detection_enabled=enabled,
        )

    def test_disable_stops_only_the_selected_camera(self) -> None:
        self.manager.add_camera(self.spec("cam-1"))
        self.manager.add_camera(self.spec("cam-2"))
        first = self.manager._threads["cam-1"]
        second = self.manager._threads["cam-2"]
        self.assertTrue(self.started.wait(2))

        self.manager.add_camera(self.spec("cam-1", False))

        self.assertFalse(first.is_alive())
        self.assertNotIn("cam-1", self.manager._threads)
        self.assertTrue(second.is_alive())
        self.assertIs(self.manager._threads["cam-2"], second)
        state = self.manager.camera_state("cam-1")
        self.assertFalse(state["enabled"])
        self.assertEqual(state["status"], "disabled")
        self.assertEqual(state["detections"], [])
        self.assertEqual(state["faces"], [])

    def test_enable_after_disable_starts_a_fresh_worker(self) -> None:
        self.manager.add_camera(self.spec("cam-1"))
        first = self.manager._threads["cam-1"]
        self.assertTrue(self.started.wait(2))
        self.manager.add_camera(self.spec("cam-1", False))
        self.assertFalse(first.is_alive())

        self.started.clear()
        self.manager.add_camera(self.spec("cam-1", True))
        second = self.manager._threads.get("cam-1")
        self.assertIsNotNone(second)
        self.assertIsNot(second, first)
        self.assertTrue(self.started.wait(2))
        self.assertTrue(second.is_alive())
        self.assertTrue(self.manager.camera_state("cam-1")["enabled"])

    def test_camera_disabled_from_start_has_no_worker(self) -> None:
        self.manager.add_camera(self.spec("cam-1", False))
        self.assertNotIn("cam-1", self.manager._threads)
        self.assertEqual(
            self.manager.camera_state("cam-1")["status"], "disabled"
        )


class CameraStoreDetectionTests(unittest.TestCase):
    def test_toggle_persists_and_restores_inherit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            secrets_path = root / "secrets.json"
            config_path.write_text(json.dumps({
                "cameras": [{
                    "id": "cam-1",
                    "name": "Portão",
                    "host": "192.168.0.10",
                    "port": 554,
                    "username": "admin",
                    "secret": "camera_cam_1_password",
                    "path": "/onvif1",
                    "transport": "udp",
                    "enabled": True,
                }],
            }), encoding="utf-8")
            secrets_path.write_text(
                json.dumps({"camera_cam_1_password": "1234"}), encoding="utf-8"
            )

            spec = update_camera_detection(config_path, "cam-1", False)
            self.assertFalse(spec.detection_enabled)
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertIs(raw["cameras"][0]["detection_enabled"], False)

            spec = update_camera_detection(config_path, "cam-1", None)
            self.assertIsNone(spec.detection_enabled)
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertNotIn("detection_enabled", raw["cameras"][0])

            with self.assertRaises(ConfigError):
                update_camera_detection(config_path, "cam-2", True)


class FacePrivacyTests(unittest.TestCase):
    def _manager(self) -> DetectionManager:
        manager = object.__new__(DetectionManager)
        manager.config = SimpleNamespace(crop_queue_size=8, crop_faces=True)
        manager._events_lock = threading.RLock()
        manager._state_lock = threading.RLock()
        manager._faces = defaultdict(lambda: deque(maxlen=8))
        manager._states = {}
        manager._faces["cam-1"].append({"file": "face_1.jpg"})
        manager._states["cam-1"] = SimpleNamespace(faces=[{"file": "face_1.jpg"}])
        return manager

    def test_disabling_faces_clears_queue_and_state(self) -> None:
        manager = self._manager()
        manager.update_config(SimpleNamespace(crop_queue_size=8, crop_faces=False))
        self.assertEqual(list(manager._faces["cam-1"]), [])
        self.assertEqual(manager._states["cam-1"].faces, [])

    def test_unrelated_change_keeps_faces(self) -> None:
        manager = self._manager()
        manager.update_config(SimpleNamespace(crop_queue_size=8, crop_faces=True))
        self.assertEqual(
            list(manager._faces["cam-1"]), [{"file": "face_1.jpg"}]
        )
        self.assertEqual(
            manager._states["cam-1"].faces, [{"file": "face_1.jpg"}]
        )

    def test_queue_resize_keeps_newest_faces(self) -> None:
        manager = self._manager()
        for index in range(2, 5):
            manager._faces["cam-1"].append({"file": f"face_{index}.jpg"})
        manager.update_config(SimpleNamespace(crop_queue_size=2, crop_faces=True))
        self.assertEqual(
            list(manager._faces["cam-1"]),
            [{"file": "face_3.jpg"}, {"file": "face_4.jpg"}],
        )


class NotificationConfigTests(unittest.TestCase):
    def _load_notifications(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            return load_notification_config(path)

    def test_defaults_to_disabled(self) -> None:
        cfg = notification_config(None)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.ntfy_server, "https://ntfy.sh")
        self.assertEqual(cfg.timeout_seconds, 8)

    def test_valid_channels_are_parsed(self) -> None:
        cfg = notification_config(
            {
                "enabled": True,
                "webhook_url": "https://example.com/hook",
                "ntfy_topic": "minha-casa",
                "telegram_bot_token": "123456789:abcdefghij",
                "telegram_chat_id": "-100123",
                "public_url": "http://192.168.0.10:5000/ao-vivo/",
            }
        )
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.ntfy_topic, "minha-casa")
        self.assertEqual(cfg.public_url, "http://192.168.0.10:5000/ao-vivo")

    def test_invalid_webhook_is_rejected(self) -> None:
        for value in ("ftp://example.com", "example.com/hook", "http://"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    notification_config({"webhook_url": value})

    def test_invalid_ntfy_topic_is_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            notification_config({"ntfy_topic": "com espaço"})

    def test_line_breaks_are_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            notification_config({"telegram_chat_id": "123\n456"})

    def test_missing_section_uses_defaults(self) -> None:
        cfg = self._load_notifications({"cameras": []})
        self.assertFalse(cfg.enabled)

    def test_section_is_read_from_file(self) -> None:
        cfg = self._load_notifications(
            {"notifications": {"enabled": True, "ntfy_topic": "alertas"}}
        )
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.ntfy_topic, "alertas")


class _FakeResponse:
    def read(self, _size: int = -1) -> bytes:
        return b"ok"

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False


class NotifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test-notifier")
        self.logger.addHandler(logging.NullHandler())
        self.record = {
            "id": "20261210_120000-cam-1-7",
            "camera_id": "cam-1",
            "camera_name": "Portão",
            "timestamp": "2026-12-10T15:00:00+00:00",
            "label": "pessoa",
            "track_id": 7,
            "people": 2,
            "snapshot": "foto do portao.jpg",
        }

    def test_disabled_notifier_ignores_event(self) -> None:
        notifier = Notifier(
            NotificationConfig(
                enabled=False, webhook_url="https://example.com/hook"
            ),
            self.logger,
        )
        self.assertFalse(notifier.enqueue(self.record))
        self.assertTrue(notifier._queue.empty())

    def test_enabled_without_channel_ignores_event(self) -> None:
        notifier = Notifier(NotificationConfig(enabled=True), self.logger)
        self.assertFalse(notifier.enqueue(self.record))

    def test_message_and_snapshot_link(self) -> None:
        cfg = NotificationConfig(public_url="http://host:5000/ao-vivo")
        self.assertIn("Portão", _event_message(self.record))
        self.assertIn("2 pessoas", _event_message(self.record))
        self.assertEqual(
            _snapshot_link(cfg, self.record),
            "http://host:5000/ao-vivo/events/cam-1/foto%20do%20portao.jpg",
        )
        payload = _webhook_payload(cfg, self.record)
        self.assertEqual(payload["event"], "detection")
        self.assertEqual(payload["camera_id"], "cam-1")
        self.assertEqual(payload["snapshot_url"], _snapshot_link(cfg, self.record))

    def test_webhook_posts_json(self) -> None:
        cfg = NotificationConfig(
            enabled=True,
            webhook_url="https://example.com/hook",
            timeout_seconds=2,
        )
        notifier = Notifier(cfg, self.logger)
        with mock.patch(
            "vision.notifier.urllib.request.urlopen",
            return_value=_FakeResponse(),
        ) as urlopen:
            notifier._send_webhook(cfg, self.record)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.com/hook")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["track_id"], 7)
        self.assertEqual(payload["snapshot"], "foto do portao.jpg")

    def test_ntfy_posts_to_topic(self) -> None:
        cfg = NotificationConfig(
            enabled=True, ntfy_topic="alertas", timeout_seconds=2
        )
        notifier = Notifier(cfg, self.logger)
        with mock.patch(
            "vision.notifier.urllib.request.urlopen",
            return_value=_FakeResponse(),
        ) as urlopen:
            notifier._send_ntfy(cfg, self.record)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://ntfy.sh/alertas")
        self.assertEqual(request.get_header("Title"), "LYSec Play - deteccao")
        self.assertIn("Portão", request.data.decode("utf-8"))

    def test_telegram_sends_snapshot_as_photo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "snap.jpg"
            snapshot.write_bytes(b"\xff\xd8fake-jpeg")
            cfg = NotificationConfig(
                enabled=True,
                telegram_bot_token="123456:abcdef",
                telegram_chat_id="42",
                timeout_seconds=2,
            )
            notifier = Notifier(cfg, self.logger)
            with mock.patch(
                "vision.notifier.urllib.request.urlopen",
                return_value=_FakeResponse(),
            ) as urlopen:
                notifier._send_telegram(cfg, self.record, snapshot)
        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/sendPhoto"))
        self.assertIn(b'filename="snap.jpg"', request.data)
        self.assertIn("Portão".encode("utf-8"), request.data)

    def test_send_test_reports_each_channel(self) -> None:
        cfg = NotificationConfig(
            enabled=True,
            webhook_url="https://example.com/hook",
            ntfy_topic="alertas",
            timeout_seconds=2,
        )
        notifier = Notifier(cfg, self.logger)
        with mock.patch(
            "vision.notifier.urllib.request.urlopen",
            return_value=_FakeResponse(),
        ) as urlopen:
            results = notifier.send_test(cfg)
        self.assertTrue(results["webhook"]["ok"])
        self.assertTrue(results["ntfy"]["ok"])
        self.assertNotIn("telegram", results)
        requests = [call.args[0] for call in urlopen.call_args_list]
        urls = [request.full_url for request in requests]
        self.assertIn("https://example.com/hook", urls)
        self.assertIn("https://ntfy.sh/alertas", urls)
        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(payload["event"], "test")
        self.assertTrue(payload["test"])
        self.assertIn("Teste de notificação", payload["message"])

    def test_send_test_reports_failure(self) -> None:
        cfg = NotificationConfig(
            enabled=True,
            webhook_url="https://example.com/hook",
            timeout_seconds=2,
        )
        notifier = Notifier(cfg, self.logger)
        with mock.patch(
            "vision.notifier.urllib.request.urlopen",
            side_effect=OSError("sem rede"),
        ):
            results = notifier.send_test(cfg)
        self.assertFalse(results["webhook"]["ok"])
        self.assertIn("sem rede", results["webhook"]["error"])

    def test_send_test_without_channels_is_empty(self) -> None:
        cfg = NotificationConfig(enabled=True)
        self.assertEqual(Notifier(cfg, self.logger).send_test(cfg), {})

    def test_worker_delivers_queued_event(self) -> None:
        cfg = NotificationConfig(
            enabled=True,
            webhook_url="https://example.com/hook",
            timeout_seconds=2,
        )
        delivered = threading.Event()

        def fake_urlopen(*_args, **_kwargs):
            delivered.set()
            return _FakeResponse()

        notifier = Notifier(cfg, self.logger)
        with mock.patch(
            "vision.notifier.urllib.request.urlopen", side_effect=fake_urlopen
        ):
            notifier.start()
            try:
                self.assertTrue(notifier.enqueue(self.record))
                self.assertTrue(delivered.wait(2), "webhook não foi entregue")
            finally:
                notifier.stop()


class EventNotificationTests(unittest.TestCase):
    def test_save_event_enqueues_snapshot(self) -> None:
        import numpy as np

        with tempfile.TemporaryDirectory() as tmp:
            manager = DetectionManager(
                DetectionConfig(),
                [],
                Path(tmp),
                logging.getLogger("test-notifier-manager"),
            )
            sent = []
            manager._notifier = SimpleNamespace(
                enqueue=lambda record, snapshot=None: sent.append(
                    (record, snapshot)
                )
            )
            spec = SimpleNamespace(id="cam-1", name="Portão")
            frame = np.zeros((90, 160, 3), dtype=np.uint8)
            event = {
                "track_id": 7, "class_id": 0,
                "x": 10, "y": 10, "w": 40, "h": 50,
                "nx": 0.1, "ny": 0.1, "nw": 0.2, "nh": 0.3,
            }
            manager._save_event(spec, frame, event, [event], 1_700_000_000.0)

            self.assertEqual(len(sent), 1)
            record, snapshot = sent[0]
            self.assertEqual(record["camera_id"], "cam-1")
            self.assertTrue(snapshot.is_file())
            journal = Path(tmp) / "events" / "cam-1" / "events.jsonl"
            self.assertTrue(journal.is_file())

    def test_update_notifications_applies_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = DetectionManager(
                DetectionConfig(),
                [],
                Path(tmp),
                logging.getLogger("test-notifier-manager"),
            )
            new = NotificationConfig(enabled=True, ntfy_topic="alertas")
            manager.update_notifications(new)
            self.assertTrue(manager.notifications.enabled)
            self.assertEqual(manager.notifications.ntfy_topic, "alertas")


if __name__ == "__main__":
    unittest.main(verbosity=2)
