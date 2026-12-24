"""Testes de recorte 4:5, fallback, rosto pequeno e coleta do melhor frame.

Rode com:

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parent.parent
VIEWER_DIR = PROJECT / "live_viewer"
sys.path.insert(0, str(VIEWER_DIR))

from camera_manager import CameraSpec, DetectionConfig, load_config  # noqa: E402
from vision.crops import (  # noqa: E402
    FACE_CROP_ASPECT,
    FaceCropper,
    crop_face,
    face_crop_box,
    fallback_crop_box,
    fallback_person_crop,
    resize_keep_aspect,
)
from vision.detection_manager import DetectionManager  # noqa: E402

LOGGER = logging.getLogger("test-vision-crops")
LOGGER.addHandler(logging.NullHandler())
LOGGER.propagate = False


def _person(track_id: int, x: float = 40, y: float = 20,
            w: float = 40, h: float = 80, confidence: float = 0.9) -> dict:
    return {
        "x": x, "y": y, "w": w, "h": h,
        "nx": x / 160.0, "ny": y / 120.0,
        "nw": w / 160.0, "nh": h / 120.0,
        "label": "pessoa", "class_id": 0,
        "confidence": confidence, "track_id": track_id,
    }


def _face_row(x: float, y: float, w: float, h: float, score: float) -> list:
    row = [0.0] * 15
    row[0:4] = [x, y, w, h]
    row[14] = score
    return row


class _FakeYuNet:
    def __init__(self, faces):
        self.faces = faces
        self.images = []
        self.input_sizes = []

    def setInputSize(self, size) -> None:
        self.input_sizes.append(tuple(size))

    def detect(self, image):
        self.images.append(image.shape)
        return None, self.faces


class _FakeCropper:
    def __init__(self, responses=None, always=None):
        self.responses = list(responses or [])
        self.always = always
        self.calls = []

    def detect_in_box(self, frame, box):
        self.calls.append((frame.shape, tuple(box)))
        if self.always is not None:
            return self.always
        if not self.responses:
            return None
        response = self.responses.pop(0)
        if callable(response):
            return response(frame, box)
        return response


class CropGeometryTests(unittest.TestCase):
    @staticmethod
    def _contains(outer, inner) -> bool:
        x, y, w, h = outer
        ix, iy, iw, ih = inner
        return x <= ix and y <= iy and ix + iw <= x + w and iy + ih <= y + h

    def test_face_crop_box_is_4_5_and_keeps_whole_face(self) -> None:
        frame_shape = (406, 720, 3)
        faces = [
            (100, 100, 40, 52),
            (0, 0, 20, 26),
            (680, 0, 30, 40),
            (0, 370, 30, 36),
            (680, 370, 30, 36),
            (350, 0, 30, 40),
            (0, 200, 30, 40),
        ]
        for face in faces:
            with self.subTest(face=face):
                box = face_crop_box(frame_shape, face + (0.9,))
                self.assertIsNotNone(box)
                x, y, w, h = box
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)
                self.assertLessEqual(x + w, 720)
                self.assertLessEqual(y + h, 406)
                self.assertAlmostEqual(w / h, FACE_CROP_ASPECT, delta=0.03)
                self.assertTrue(self._contains(box, face))

    def test_face_crop_box_handles_face_clipped_by_frame_edge(self) -> None:
        face = (10, 380, 30, 40)
        box = face_crop_box((406, 720, 3), face + (0.85,))
        self.assertIsNotNone(box)
        x, y, w, h = box
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(x + w, 720)
        self.assertLessEqual(y + h, 406)
        self.assertAlmostEqual(w / h, FACE_CROP_ASPECT, delta=0.03)
        # Contém toda a parte visível do rosto (o resto fica fora do frame).
        self.assertTrue(self._contains(box, (10, 380, 30, 26)))

    def test_face_crop_box_rejects_invalid_input(self) -> None:
        import numpy as np

        self.assertIsNone(face_crop_box((100, 100, 3), (10, 10, 0, 20)))
        self.assertIsNone(face_crop_box((100, 100, 3), (10, 10, 20, 0)))
        self.assertIsNone(crop_face(
            np.zeros((20, 20, 3), dtype=np.uint8),
            (2, 2, 0, 0),
        ))

    def test_crop_face_keeps_all_face_pixels(self) -> None:
        import numpy as np

        frame = np.zeros((200, 300, 3), dtype=np.uint8)
        face = (120, 70, 30, 38, 0.9)
        fx, fy, fw, fh = (int(value) for value in face[:4])
        frame[fy:fy + fh, fx:fx + fw] = (0, 0, 255)
        box = face_crop_box(frame.shape, face)
        crop = crop_face(frame, face)
        self.assertIsNotNone(box)
        self.assertIsNotNone(crop)
        self.assertEqual(crop.shape[:2], (box[3], box[2]))
        ys, xs = np.where(crop[:, :, 2] > 100)
        self.assertEqual(xs.size, fw * fh)
        self.assertEqual(
            (xs.min(), xs.max() + 1, ys.min(), ys.max() + 1),
            (fx - box[0], fx - box[0] + fw, fy - box[1], fy - box[1] + fh),
        )

    def test_fallback_crop_box_is_4_5_and_covers_upper_person(self) -> None:
        frame_shape = (406, 720, 3)
        boxes = [
            (600, 50, 40, 200),
            (10, 10, 80, 150),
            (350, 0, 20, 60),
            (0, 200, 15, 80),
            (700, 300, 20, 100),
            (688, 350, 30, 56),
        ]
        for box in boxes:
            with self.subTest(box=box):
                crop_box = fallback_crop_box(frame_shape, box)
                self.assertIsNotNone(crop_box)
                x, y, w, h = box
                x1, y1, cw, ch = crop_box
                self.assertGreaterEqual(x1, 0)
                self.assertGreaterEqual(y1, 0)
                self.assertLessEqual(x1 + cw, 720)
                self.assertLessEqual(y1 + ch, 406)
                self.assertAlmostEqual(cw / ch, FACE_CROP_ASPECT, delta=0.06)
                top_y = max(0.0, y - 0.15 * h)
                bottom_y = min(406.0, y + 0.65 * h + 0.15 * h)
                self.assertLessEqual(y1, top_y)
                self.assertGreaterEqual(y1 + ch, bottom_y - 1e-6)
                center_x = x + w / 2.0
                self.assertLessEqual(x1, center_x)
                self.assertGreaterEqual(x1 + cw, center_x)

    def test_fallback_person_crop_and_resize(self) -> None:
        import numpy as np

        frame = np.zeros((406, 720, 3), dtype=np.uint8)
        box = (300, 80, 80, 200)
        frame[90:130, 320:360] = (0, 255, 0)
        crop = fallback_person_crop(frame, box)
        self.assertIsNotNone(crop)
        self.assertGreaterEqual(int(crop[:, :, 1].max()), 200)
        resized = resize_keep_aspect(crop, (320, 400))
        self.assertEqual(resized.shape, (400, 320, 3))
        self.assertIsNone(fallback_person_crop(frame, (10, 10, 0, 20)))


class FaceCropperTests(unittest.TestCase):
    def _cropper(self, detector) -> FaceCropper:
        cropper = object.__new__(FaceCropper)
        cropper.logger = LOGGER
        cropper.detector = detector
        cropper.error = ""
        cropper._lock = threading.Lock()
        return cropper

    def test_detect_in_box_uses_upper_roi_and_accepts_small_faces(self) -> None:
        import numpy as np

        frame = np.zeros((200, 300, 3), dtype=np.uint8)
        fake = _FakeYuNet([
            _face_row(60, 60, 72, 96, 0.95),
            _face_row(120, 120, 120, 160, 0.85),
            _face_row(270, 300, 120, 120, 0.99),
        ])
        cropper = self._cropper(fake)
        face = cropper.detect_in_box(frame, (100, 40, 40, 100))
        self.assertIsNotNone(face)
        fx, fy, fw, fh, score = face
        self.assertAlmostEqual(fx, 95 + 120 / 6, places=3)
        self.assertAlmostEqual(fy, 28 + 120 / 6, places=3)
        self.assertAlmostEqual(fw, 20.0, places=3)
        self.assertAlmostEqual(fh, 160 / 6, places=3)
        self.assertAlmostEqual(score, 0.85)
        # O piso antigo (24 px) descartava este rosto; agora ele é aceito.
        self.assertLess(min(fw, fh), 24)
        # A entrada do YuNet é só a parte superior (65%), ampliada até 320.
        self.assertEqual(fake.images, [(486, 294, 3)])
        self.assertEqual(fake.input_sizes[-1], (294, 486))

    def test_detect_in_box_without_detector_or_faces(self) -> None:
        import numpy as np

        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        self.assertIsNone(
            self._cropper(None).detect_in_box(frame, (40, 20, 40, 80))
        )
        self.assertIsNone(
            self._cropper(_FakeYuNet([])).detect_in_box(
                frame, (40, 20, 40, 80)
            )
        )
        self.assertIsNone(
            self._cropper(_FakeYuNet([])).detect_in_box(frame, (0, 0, 0, 0))
        )


class FaceConfidenceDefaultsTests(unittest.TestCase):
    def test_dataclass_and_config_default_to_half(self) -> None:
        self.assertEqual(DetectionConfig().face_confidence, 0.5)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"cameras": []}), encoding="utf-8")
            _server, _hls, detection, _cameras = load_config(path)
            self.assertEqual(detection.face_confidence, 0.5)
            path.write_text(
                json.dumps({
                    "detection": {"face_confidence": 0.7},
                    "cameras": [],
                }),
                encoding="utf-8",
            )
            _server, _hls, detection, _cameras = load_config(path)
            self.assertEqual(detection.face_confidence, 0.7)

    def test_example_and_ui_fallbacks_match(self) -> None:
        example = json.loads(
            (VIEWER_DIR / "config.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(example["detection"]["face_confidence"], 0.5)
        html = (VIEWER_DIR / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertRegex(
            html, r'name="face_confidence"[^>]*value="0\.5"'
        )
        script = (VIEWER_DIR / "static" / "cameras.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("face_confidence ?? 0.5", script)


class CaptureCollectionTests(unittest.TestCase):
    BASE = 1_700_000_000.0

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base_dir = Path(self.tmp.name)
        self.spec = SimpleNamespace(id="cam-1", name="Portão")

    def _camera_spec(self, **overrides) -> CameraSpec:
        values = {
            "id": "cam-1", "name": "Portão", "host": "10.0.0.10",
            "port": 554, "username": "admin", "secret": "segredo",
            "path": "/onvif1",
        }
        values.update(overrides)
        return CameraSpec(**values)

    def _manager(self, cameras=None, **overrides) -> DetectionManager:
        config = DetectionConfig(**overrides)
        manager = DetectionManager(
            config, cameras or [], self.base_dir, LOGGER
        )
        manager._pushed = []
        manager._events = []

        def fake_push(cam_id, image, track_id, now):
            manager._pushed.append((cam_id, image.copy(), track_id, now))
            return True

        def fake_save(spec, frame, event, detections, now, stop=None):
            if stop is not None and manager._stopped(stop):
                return
            manager._events.append({
                "spec": spec,
                "frame": frame.copy(),
                "event": dict(event),
                "detections": [dict(item) for item in detections],
                "now": now,
            })

        manager._push_crop = fake_push
        manager._save_event = fake_save
        return manager

    @staticmethod
    def _frame(fill: int):
        import numpy as np

        return np.full((120, 160, 3), fill, dtype=np.uint8)

    def test_waits_window_and_prefers_frame_with_face(self) -> None:
        import numpy as np

        manager = self._manager(crop_faces=True, snapshot=True)
        checker = np.indices((120, 160)).sum(axis=0) % 2
        sharp_frame = np.where(checker[:, :, None] > 0, 255, 0).astype(
            np.uint8
        )
        sharp_frame = np.repeat(sharp_frame, 3, axis=2)
        face_frame = self._frame(77)
        face = (60, 20, 10, 12, 0.8)
        manager._face_cropper = _FakeCropper(
            responses=[None, face, None]
        )
        people = [_person(1)]
        base = self.BASE

        manager._capture_crops(self.spec, sharp_frame, people, base)
        manager._capture_crops(self.spec, face_frame, people, base + 0.5)
        manager._capture_crops(self.spec, face_frame, people, base + 1.4)
        self.assertEqual(manager._pushed, [])
        self.assertEqual(manager._events, [])
        self.assertIn(1, manager._pending["cam-1"])

        manager._capture_crops(self.spec, face_frame, people, base + 1.5)
        self.assertEqual(len(manager._pushed), 1)
        self.assertEqual(len(manager._events), 1)
        cam_id, crop, track_id, now = manager._pushed[0]
        self.assertEqual((cam_id, track_id, now), ("cam-1", 1, base + 1.5))
        self.assertEqual(crop.shape, (400, 320, 3))
        # O frame salvo é o com rosto (fundo 77), não o xadrez sem rosto.
        # O letterbox do recorte 4:5 deixa bordas pretas, então olhamos o miolo.
        self.assertAlmostEqual(
            float(crop[150:250, 130:190].mean()), 77.0, delta=1.0
        )
        self.assertAlmostEqual(
            float(manager._events[0]["frame"].mean()), 77.0, delta=0.01
        )
        self.assertEqual(manager._pending["cam-1"], {})

    def test_track_disappearing_before_deadline_commits_best_frame(self) -> None:
        manager = self._manager(crop_faces=True, snapshot=True)
        frame_a = self._frame(30)
        frame_b = self._frame(90)
        people = [_person(4)]
        manager._face_cropper = _FakeCropper(
            responses=[
                (60, 20, 8, 10, 0.8),
                (60, 20, 16, 20, 0.9),
            ]
        )
        base = self.BASE
        manager._capture_crops(self.spec, frame_a, people, base)
        manager._capture_crops(self.spec, frame_b, people, base + 0.5)
        manager._capture_crops(
            self.spec, self._frame(0), [], base + 1.5
        )
        self.assertEqual(len(manager._pushed), 1)
        self.assertEqual(len(manager._events), 1)
        self.assertAlmostEqual(
            float(manager._events[0]["frame"].mean()), 90.0, delta=0.01
        )
        self.assertAlmostEqual(
            float(manager._pushed[0][1].mean()), 90.0, delta=1.0
        )
        self.assertEqual(manager._pending["cam-1"], {})

    def test_cooldown_dedupe_and_crop_queue_per_track(self) -> None:
        manager = self._manager(
            crop_faces=True,
            snapshot=True,
            event_cooldown_seconds=60,
            crop_refresh_seconds=20,
        )
        manager._face_cropper = _FakeCropper(always=(60, 20, 10, 12, 0.9))
        frame = self._frame(50)
        base = self.BASE

        for track_id, start in ((1, base), (2, base + 3.0), (3, base + 61.0)):
            people = [_person(track_id)]
            manager._capture_crops(self.spec, frame, people, start)
            manager._capture_crops(self.spec, frame, people, start + 1.5)

        self.assertEqual(
            [entry["event"]["track_id"] for entry in manager._events],
            [1, 3],
        )
        self.assertEqual(
            [entry[2] for entry in manager._pushed], [1, 2, 3]
        )

        # Mesmo track dentro do cooldown e já visto: não cria janela nem evento.
        people = [_person(1)]
        manager._capture_crops(self.spec, frame, people, base + 2.0)
        self.assertEqual(manager._pending["cam-1"], {})
        self.assertEqual(len(manager._events), 2)
        self.assertEqual(len(manager._pushed), 3)

        # Track já visto depois do cooldown renova o crop, mas não o evento.
        people = [_person(3)]
        manager._capture_crops(self.spec, frame, people, base + 200.0)
        manager._capture_crops(self.spec, frame, people, base + 201.5)
        self.assertEqual(
            [entry["event"]["track_id"] for entry in manager._events],
            [1, 3],
        )
        self.assertEqual(
            [entry[2] for entry in manager._pushed], [1, 2, 3, 3]
        )
        self.assertEqual(manager._pending["cam-1"], {})

    def test_disabling_faces_mid_window_cancels_crop_and_clears_queue(self) -> None:
        manager = self._manager(crop_faces=True, snapshot=True)
        manager._faces["cam-1"].append({"file": "face_antigo.jpg"})
        manager._face_cropper = _FakeCropper(always=(60, 20, 10, 12, 0.9))
        people = [_person(1)]
        frame = self._frame(60)
        base = self.BASE
        manager._capture_crops(self.spec, frame, people, base)
        pending = manager._pending["cam-1"][1]
        self.assertTrue(pending.crop_wanted)
        self.assertTrue(pending.event_wanted)

        manager.update_config(
            DetectionConfig(crop_faces=False, snapshot=False)
        )
        self.assertEqual(list(manager._faces["cam-1"]), [])
        self.assertFalse(pending.crop_wanted)
        self.assertNotIn(1, manager._face_attempts.get("cam-1", {}))
        self.assertNotIn(1, manager._face_last_attempt.get("cam-1", {}))

        manager._capture_crops(self.spec, frame, people, base + 1.5)
        self.assertEqual(manager._pushed, [])
        self.assertEqual(manager._events, [])
        self.assertEqual(manager._pending["cam-1"], {})

    def test_disable_camera_and_stop_discard_pending(self) -> None:
        manager = self._manager(
            cameras=[self._camera_spec()], crop_faces=True, snapshot=True
        )
        manager._face_cropper = _FakeCropper(always=(60, 20, 10, 12, 0.9))
        people = [_person(1)]
        frame = self._frame(60)
        base = self.BASE
        manager._capture_crops(self.spec, frame, people, base)
        self.assertIn(1, manager._pending["cam-1"])

        manager.add_camera(self._camera_spec(detection_enabled=False))
        self.assertEqual(manager._pending.get("cam-1", {}), {})
        self.assertEqual(manager._pushed, [])
        self.assertEqual(manager._events, [])

        manager2 = self._manager(crop_faces=True, snapshot=True)
        manager2._face_cropper = _FakeCropper(always=(60, 20, 10, 12, 0.9))
        manager2._capture_crops(self.spec, frame, people, base)
        self.assertIn(1, manager2._pending["cam-1"])
        manager2.stop()
        self.assertEqual(manager2._pending, {})
        self.assertEqual(manager2._pushed, [])
        self.assertEqual(manager2._events, [])

    def test_stopped_flag_prevents_commit(self) -> None:
        manager = self._manager(crop_faces=True, snapshot=True)
        manager._face_cropper = _FakeCropper(always=(60, 20, 10, 12, 0.9))
        people = [_person(1)]
        frame = self._frame(60)
        base = self.BASE
        stop = threading.Event()
        manager._capture_crops(self.spec, frame, people, base, stop)
        self.assertIn(1, manager._pending["cam-1"])
        stop.set()
        manager._capture_crops(
            self.spec, frame, people, base + 1.5, stop
        )
        self.assertEqual(manager._pushed, [])
        self.assertEqual(manager._events, [])
        manager._drop_pending("cam-1")
        self.assertEqual(manager._pending["cam-1"], {})

    def test_fallback_crop_when_face_cropper_is_missing(self) -> None:
        manager = self._manager(crop_faces=True, snapshot=True)
        self.assertIsNone(manager._face_cropper)
        frame = self._frame(0)
        frame[30:55, 50:70] = (0, 0, 255)
        people = [_person(9)]
        base = self.BASE
        manager._capture_crops(self.spec, frame, people, base)
        manager._capture_crops(self.spec, frame, people, base + 1.5)
        self.assertEqual(len(manager._pushed), 1)
        self.assertEqual(len(manager._events), 1)
        crop = manager._pushed[0][1]
        self.assertEqual(crop.shape, (400, 320, 3))
        self.assertGreater(int(crop[:, :, 2].max()), 200)
        self.assertEqual(manager._pending["cam-1"], {})

    def test_build_crop_uses_face_or_upper_person_fallback(self) -> None:
        import numpy as np

        frame = np.zeros((200, 300, 3), dtype=np.uint8)
        item = {
            "x": 100, "y": 40, "w": 80, "h": 140,
            "track_id": 1, "class_id": 0,
        }
        face = (125, 50, 30, 38, 0.9)
        frame[50:88, 125:155] = (0, 0, 255)
        # Torso abaixo do recorte do rosto, mas dentro do fallback da pessoa.
        frame[118:135, 120:160] = (0, 255, 0)
        with_face = DetectionManager._build_crop(frame, item, face)
        fallback = DetectionManager._build_crop(frame, item, None)
        self.assertEqual(with_face.shape, (400, 320, 3))
        self.assertEqual(fallback.shape, (400, 320, 3))
        self.assertGreater(int(with_face[:, :, 2].max()), 200)
        self.assertEqual(int(with_face[:, :, 1].max()), 0)
        self.assertGreater(int(fallback[:, :, 1].max()), 200)

    def test_real_crop_and_snapshot_are_saved_and_notified(self) -> None:
        import cv2

        manager = DetectionManager(
            DetectionConfig(crop_faces=True, snapshot=True),
            [self._camera_spec()],
            self.base_dir,
            LOGGER,
        )
        notified = []
        manager._notifier = SimpleNamespace(
            enqueue=lambda record, snapshot=None: notified.append(
                (record, snapshot)
            ) or True
        )
        manager._face_cropper = _FakeCropper(always=(60, 20, 10, 12, 0.85))
        frame = self._frame(180)
        people = [_person(1)]
        base = self.BASE
        manager._capture_crops(self.spec, frame, people, base)
        manager._capture_crops(self.spec, frame, people, base + 0.5)
        manager._capture_crops(self.spec, frame, people, base + 1.5)

        self.assertEqual(len(notified), 1)
        record, snapshot = notified[0]
        self.assertEqual(record["camera_id"], "cam-1")
        self.assertEqual(record["camera_name"], "Portão")
        self.assertEqual(record["track_id"], 1)
        self.assertEqual(record["label"], "pessoa")
        self.assertEqual(record["people"], 1)
        self.assertTrue(snapshot.is_file())
        self.assertEqual(snapshot.name, record["snapshot"])
        self.assertEqual(snapshot.parent, self.base_dir / "events" / "cam-1")
        saved_snapshot = cv2.imread(str(snapshot))
        self.assertEqual(saved_snapshot.shape, frame.shape)
        journal = snapshot.parent / "events.jsonl"
        lines = journal.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["snapshot"], snapshot.name)

        faces = manager._faces["cam-1"]
        self.assertEqual(len(faces), 1)
        crop_file = snapshot.parent / faces[0]["file"]
        self.assertTrue(crop_file.is_file())
        crop = cv2.imread(str(crop_file))
        self.assertEqual(crop.shape, (400, 320, 3))
        self.assertEqual(manager._states["cam-1"].events, 1)
        self.assertEqual(len(manager._states["cam-1"].faces), 1)
        self.assertEqual(len(manager.events("cam-1")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
