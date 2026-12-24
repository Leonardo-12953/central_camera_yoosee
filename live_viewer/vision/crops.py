"""Recortes de rosto e de placa usados nas faixas laterais do player.

OpenCV/numpy continuam sendo importados tarde: as funções aqui só entram em
ação quando a detecção está ativa. O modelo de rosto (YuNet) é baixado uma vez
para `live_viewer/models/`; a placa usa uma heurística local, sem modelo extra.
"""
from __future__ import annotations

import logging
import math
import os
import shutil
import threading
import urllib.request
from pathlib import Path

DEFAULT_FACE_MODEL = "face_detection_yunet_2023mar.onnx"
DEFAULT_FACE_MODEL_URL = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/"
    "face_detection_yunet/face_detection_yunet_2023mar.onnx"
)
# Recorte 4:5 com folga de 50% ao redor do rosto (entre 40% e 60%).
FACE_CROP_ASPECT = 4 / 5
FACE_CROP_PADDING = 0.50
# Fallback quando o YuNet não acha rosto: parte superior da pessoa, com
# margem generosa (topo +15% da altura, largura ~1.9x, até ~65% da altura).
FALLBACK_CROP_PADDING = 0.45
FALLBACK_TOP = 0.15
FALLBACK_BOTTOM = 0.65


def ensure_model(path: Path, url: str, logger: logging.Logger) -> Path:
    """Garante que o ONNX do YuNet exista, baixando-o apenas uma vez."""
    path = Path(path)
    if path.is_file() and path.stat().st_size > 1000:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    logger.info("[visão] baixando modelo de rosto de %s", url)
    try:
        with urllib.request.urlopen(url, timeout=45) as response, tmp.open("wb") as handle:
            shutil.copyfileobj(response, handle)
        if tmp.stat().st_size < 1000:
            raise RuntimeError("arquivo baixado está vazio")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


class FaceCropper:
    """Detects faces with YuNet e devolve caixas no espaço do frame.

    Um único detector é compartilhado por todas as câmeras, então o acesso ao
    YuNet é serializado com ``_lock``. Sem isso, duas câmeras com resoluções
    diferentes intercalavam ``setInputSize``/``detect`` e o OpenCV recusava o
    frame ("Size does not match"), derrubando a captura de rosto de forma
    aleatória.

    A busca acontece só na parte superior da caixa da pessoa (cabeça/torso),
    ampliada até ``TARGET_SIZE`` no menor lado. Não há piso artificial de
    tamanho: rostos pequenos (longe/IR) continuam válidos; a escolha do melhor
    frame da janela de coleta prioriza rosto encontrado, tamanho, confiança e
    nitidez.
    """

    TARGET_SIZE = 320
    # Limite de ampliação usada só para *detectar* rostos pequenos.
    MAX_UPSCALE = 6.0
    MAX_INPUT_SIDE = 1280.0
    # Só a parte superior da pessoa interessa para achar o rosto; evita
    # gastar CPU/ampliar pernas e roupa.
    UPPER_ROI_RATIO = 0.65

    def __init__(self, model_path: Path, model_url: str,
                 confidence: float, logger: logging.Logger):
        self.logger = logger
        self.detector = None
        self.error = ""
        self._lock = threading.Lock()
        try:
            import cv2

            resolved = ensure_model(Path(model_path), model_url, logger)
            self.detector = cv2.FaceDetectorYN.create(
                str(resolved), "", (320, 320), float(confidence), 0.3, 5000
            )
        except Exception as exc:  # noqa: BLE001 - sem rosto, o resto continua
            self.error = str(exc)
            logger.warning("[visão] detector de rosto indisponível (%s)", exc)

    def _detect_array(self, image):
        """Roda o YuNet com exclusão mútua e devolve as caixas cruas."""
        if self.detector is None or image is None or getattr(image, "size", 0) == 0:
            return []
        height, width = image.shape[:2]
        if width < 16 or height < 16:
            return []
        with self._lock:
            try:
                self.detector.setInputSize((width, height))
                _, faces = self.detector.detect(image)
            except Exception as exc:  # noqa: BLE001
                self.logger.debug("[visão] falha ao detectar rosto: %s", exc)
                return []
        if faces is None:
            return []
        found = []
        for face in faces:
            try:
                x, y, w, h = (float(face[i]) for i in range(4))
                score = float(face[14])
            except (IndexError, TypeError, ValueError):
                continue
            if w > 4 and h > 4:
                found.append((x, y, w, h, score))
        return found

    def detect(self, frame):
        """Lista de (x, y, w, h, score) para os rostos encontrados no frame."""
        return self._detect_array(frame)

    def detect_in_box(self, frame, box, margin: float = 0.12):
        """Detecta o melhor rosto na parte superior da caixa da pessoa.

        Em vez de procurar rostos no frame inteiro (onde pessoas afastadas
        viram poucos pixels), recorta a pessoa com uma pequena margem, limita à
        região superior (65%) e amplia antes do YuNet. As coordenadas
        retornadas ficam no espaço do frame original.
        """
        import cv2

        if self.detector is None:
            return None
        height, width = frame.shape[:2]
        if width < 32 or height < 32:
            return None
        try:
            x, y, w, h = (float(value) for value in box[:4])
        except (TypeError, ValueError):
            return None
        if w <= 1 or h <= 1:
            return None

        margin_x, margin_y = w * margin, h * margin
        x1 = max(0, int(x - margin_x))
        y1 = max(0, int(y - margin_y))
        x2 = min(width, int(x + w + margin_x))
        y2 = min(height, int(y + h + margin_y))
        if x2 - x1 < 16 or y2 - y1 < 16:
            return None

        region = frame[y1:y2, x1:x2]
        upper_h = max(16, int(round(region.shape[0] * self.UPPER_ROI_RATIO)))
        region = region[:upper_h]
        rh, rw = region.shape[:2]
        scale = 1.0
        if min(rw, rh) < self.TARGET_SIZE:
            # não estoura memória/tempo em caixas muito alongadas
            scale = min(
                self.MAX_UPSCALE,
                self.TARGET_SIZE / min(rw, rh),
                self.MAX_INPUT_SIDE / max(rw, rh),
            )
            scale = max(1.0, scale)
        if scale > 1.01:
            region = cv2.resize(
                region,
                (max(1, int(rw * scale)), max(1, int(rh * scale))),
                interpolation=cv2.INTER_LINEAR,
            )

        faces = self._detect_array(region)
        if not faces:
            return None

        bx1, by1 = x - margin_x, y - margin_y
        bx2, by2 = x + w + margin_x, y + h + margin_y
        best = None
        for fx, fy, fw, fh, score in faces:
            ax, ay = x1 + fx / scale, y1 + fy / scale
            aw, ah = fw / scale, fh / scale
            cx, cy = ax + aw / 2.0, ay + ah / 2.0
            if not (bx1 <= cx <= bx2 and by1 <= cy <= by2):
                continue
            # prefere o rosto maior e com maior confiança
            rank = min(aw, ah) * max(0.01, score)
            if best is None or rank > best[0]:
                best = (rank, (ax, ay, aw, ah, score))
        return None if best is None else best[1]


def crop_with_padding(frame, box, pad_x: float = 0.25, pad_y: float = 0.30):
    """Recorta `box` com uma margem proporcional; devolve None se vazio."""
    x, y, w, h = (float(value) for value in box[:4])
    if w <= 1 or h <= 1:
        return None
    px, py = w * pad_x, h * pad_y
    height, width = frame.shape[:2]
    x1 = max(0, int(x - px))
    y1 = max(0, int(y - py))
    x2 = min(width, int(x + w + px))
    y2 = min(height, int(y + h + py))
    if x2 <= x1 or y2 <= y1:
        return None
    crop = frame[y1:y2, x1:x2]
    return crop if crop.size else None


def _fit_aspect_size(cw: float, ch: float, aspect: float,
                     width: int, height: int) -> tuple[float, float]:
    """Ajusta (cw, ch) para a proporção pedida sem passar do frame."""
    if cw / ch > aspect:
        ch = cw / aspect
    else:
        cw = ch * aspect
    if cw > width:
        cw = float(width)
        ch = cw / aspect
    if ch > height:
        ch = float(height)
        cw = ch * aspect
    return cw, ch


def face_crop_box(frame_shape, face, padding: float = FACE_CROP_PADDING,
                  aspect: float = FACE_CROP_ASPECT):
    """Caixa 4:5 que contém o rosto inteiro com padding (padrão 50%).

    O tamanho é calculado a partir do rosto e depois deslocado para dentro do
    frame, sem nunca cortar o rosto mesmo quando ele está perto da borda.
    Devolve ``(x, y, w, h)`` em pixels inteiros ou ``None``.
    """
    height, width = frame_shape[:2]
    try:
        fx, fy, fw, fh = (float(value) for value in face[:4])
    except (TypeError, ValueError, IndexError):
        return None
    if width < 2 or height < 2 or fw <= 1 or fh <= 1:
        return None
    pad = max(0.0, float(padding))
    base_w = fw * (1.0 + 2.0 * pad)
    base_h = fh * (1.0 + 2.0 * pad)
    cw, ch = _fit_aspect_size(base_w, base_h, aspect, width, height)
    if cw < 1.0 or ch < 1.0:
        return None

    fx1 = max(0.0, fx)
    fy1 = max(0.0, fy)
    fx2 = min(float(width), fx + fw)
    fy2 = min(float(height), fy + fh)
    cx, cy = fx + fw / 2.0, fy + fh / 2.0
    x1 = cx - cw / 2.0
    y1 = cy - ch / 2.0
    x1 = max(0.0, min(x1, width - cw))
    y1 = max(0.0, min(y1, height - ch))
    # Garante que o retângulo do rosto fique inteiro dentro do crop.
    if fx1 < x1:
        x1 = max(0.0, min(fx1, width - cw))
    if fx2 > x1 + cw:
        x1 = max(0.0, min(fx2 - cw, width - cw))
    if fy1 < y1:
        y1 = max(0.0, min(fy1, height - ch))
    if fy2 > y1 + ch:
        y1 = max(0.0, min(fy2 - ch, height - ch))

    ix1 = max(0, int(math.floor(x1)))
    iy1 = max(0, int(math.floor(y1)))
    ix2 = min(width, int(math.ceil(x1 + cw)))
    iy2 = min(height, int(math.ceil(y1 + ch)))
    # Arredondar para fora pode comer 1 px do rosto; expande se preciso.
    if int(math.floor(fx1)) < ix1:
        ix1 = max(0, int(math.floor(fx1)))
    if int(math.floor(fy1)) < iy1:
        iy1 = max(0, int(math.floor(fy1)))
    if int(math.ceil(fx2)) > ix2:
        ix2 = min(width, int(math.ceil(fx2)))
    if int(math.ceil(fy2)) > iy2:
        iy2 = min(height, int(math.ceil(fy2)))
    if ix2 - ix1 < 2 or iy2 - iy1 < 2:
        return None
    return (ix1, iy1, ix2 - ix1, iy2 - iy1)


def crop_face(frame, face, padding: float = FACE_CROP_PADDING,
              aspect: float = FACE_CROP_ASPECT):
    """Recorte 4:5 do rosto com padding, nunca cortando o rosto."""
    box = face_crop_box(frame.shape, face, padding, aspect)
    if box is None:
        return None
    x, y, w, h = box
    crop = frame[y:y + h, x:x + w]
    return crop if crop.size else None


def fallback_crop_box(frame_shape, box, padding: float = FALLBACK_CROP_PADDING,
                      top: float = FALLBACK_TOP, bottom: float = FALLBACK_BOTTOM,
                      aspect: float = FACE_CROP_ASPECT):
    """Caixa 4:5 da parte superior da pessoa, usada quando não há rosto."""
    height, width = frame_shape[:2]
    try:
        x, y, w, h = (float(value) for value in box[:4])
    except (TypeError, ValueError, IndexError):
        return None
    if width < 2 or height < 2 or w <= 1 or h <= 1:
        return None
    top_y = max(0.0, y - max(0.0, top) * h)
    bottom_y = min(float(height), y + max(0.0, bottom) * h + max(0.0, top) * h)
    desired_w = max(w * (1.0 + 2.0 * max(0.0, padding)), 32.0)
    desired_h = max(bottom_y - top_y, 32.0)
    cw, ch = _fit_aspect_size(desired_w, desired_h, aspect, width, height)
    if cw < 1.0 or ch < 1.0:
        return None

    y1 = top_y
    if y1 + ch > height:
        y1 = max(0.0, float(height) - ch)
    y1 = max(0.0, min(y1, height - ch))
    x1 = x + w / 2.0 - cw / 2.0
    x1 = max(0.0, min(x1, width - cw))

    ix1 = max(0, int(math.floor(x1)))
    iy1 = max(0, int(math.floor(y1)))
    ix2 = min(width, int(math.ceil(x1 + cw)))
    iy2 = min(height, int(math.ceil(y1 + ch)))
    if ix2 - ix1 < 2 or iy2 - iy1 < 2:
        return None
    return (ix1, iy1, ix2 - ix1, iy2 - iy1)


def fallback_person_crop(frame, box, padding: float = FALLBACK_CROP_PADDING,
                         top: float = FALLBACK_TOP, bottom: float = FALLBACK_BOTTOM,
                         aspect: float = FACE_CROP_ASPECT):
    """Recorte 4:5 da parte superior da pessoa (fallback sem rosto)."""
    crop_box = fallback_crop_box(
        frame.shape, box, padding=padding, top=top, bottom=bottom, aspect=aspect
    )
    if crop_box is None:
        return None
    x, y, w, h = crop_box
    crop = frame[y:y + h, x:x + w]
    return crop if crop.size else None


def resize_keep_aspect(image, size=(160, 200)):
    """Redimensiona sem distorcer, preenchendo o resto com preto."""
    import cv2
    import numpy as np

    if image is None or not getattr(image, "size", 0):
        return None
    target_w, target_h = size
    height, width = image.shape[:2]
    scale = min(target_w / width, target_h / height)
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    # Reduzir com INTER_AREA evita serrilhado; ampliar com CUBIC é mais suave.
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    resized = cv2.resize(image, (new_w, new_h), interpolation=interpolation)
    out = np.zeros((target_h, target_w, 3), dtype=np.uint8)
    x = (target_w - new_w) // 2
    y = (target_h - new_h) // 2
    out[y:y + new_h, x:x + new_w] = resized
    return out


def find_plate(frame, box):
    """Tenta localizar uma placa dentro da caixa de um veículo.

    Heurística leve: contornos horizontais na metade inferior do veículo,
    proporção de placa e presença de caracteres. Não faz OCR — o recorte é
    guardado para a faixa lateral e para uso futuro.
    """
    import cv2
    import numpy as np

    height, width = frame.shape[:2]
    x, y, w, h = (float(value) for value in box[:4])
    x1, y1 = max(0, int(x)), max(0, int(y))
    x2, y2 = min(width, int(x + w)), min(height, int(y + h))
    if x2 - x1 < 24 or y2 - y1 < 20:
        return None
    crop = frame[y1:y2, x1:x2]
    if not crop.size:
        return None

    ch, cw = crop.shape[:2]
    scale = max(1.0, 180.0 / cw, 110.0 / ch)
    if scale > 1.01:
        crop = cv2.resize(crop, (int(cw * scale), int(ch * scale)),
                          interpolation=cv2.INTER_CUBIC)
    ch, cw = crop.shape[:2]

    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    gray = cv2.bilateralFilter(gray, 5, 45, 45)
    edges = cv2.Canny(gray, 55, 155)
    kernel_w = max(9, cw // 18)
    if kernel_w % 2 == 0:
        kernel_w += 1
    closed = cv2.morphologyEx(
        edges, cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 3)),
    )
    closed = cv2.morphologyEx(closed, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    contours = cv2.findContours(closed, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[0]

    candidates = []
    for contour in contours:
        rx, ry, rw, rh = cv2.boundingRect(contour)
        area = float(rw * rh)
        if rw < max(26, cw * 0.16) or rh < max(9, ch * 0.05):
            continue
        ratio = rw / float(rh)
        if not 1.8 <= ratio <= 8.0:
            continue
        if area < 0.003 * cw * ch or area > 0.42 * cw * ch:
            continue
        center_y = (ry + rh / 2.0) / ch
        if center_y < 0.42 or center_y > 0.95:
            continue

        roi = gray[ry:ry + rh, rx:rx + rw]
        if roi.size == 0:
            continue
        block = (min(rw, rh) // 2) * 2 + 1
        if block < 11:
            continue
        block = min(block, 31)
        if block % 2 == 0:
            block -= 1
        binary = cv2.adaptiveThreshold(
            roi, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV, block, 7,
        )
        chars = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
        glyphs = 0
        for char in chars:
            cx, _, cw_ch, ch_ch = cv2.boundingRect(char)
            if (4 <= cw_ch <= rw * 0.35 and 5 <= ch_ch <= rh * 0.9
                    and cv2.contourArea(char) >= 5):
                glyphs += 1
        if glyphs < 2:
            continue

        score = (glyphs * 10
                 - abs(ratio - 3.2) * 9
                 - abs(center_y - 0.76) * 14
                 + (area / (cw * ch)) * 25)
        candidates.append((score, rx, ry, rw, rh))

    if not candidates:
        return None
    _, rx, ry, rw, rh = max(candidates, key=lambda item: item[0])
    pad_x = max(2, int(rh * 0.30))
    pad_y = max(2, int(rh * 0.40))
    px1, py1 = max(0, rx - pad_x), max(0, ry - pad_y)
    px2, py2 = min(cw, rx + rw + pad_x), min(ch, ry + rh + pad_y)
    plate = crop[py1:py2, px1:px2]
    return resize_keep_aspect(plate, (240, 80))
