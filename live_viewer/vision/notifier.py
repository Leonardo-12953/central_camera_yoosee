"""Notificações assíncronas de detecção (webhook, ntfy e Telegram).

O objetivo é avisar sem atrasar a análise: o evento entra numa fila pequena e
uma thread própria faz as requisições HTTP. Se a fila encher (serviço externo
lento ou fora do ar), o evento mais novo é descartado com aviso no log em vez
de travar a câmera.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.request
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from camera_manager import NotificationConfig

USER_AGENT = "LYSec-Play/notifications"


def _event_message(record: dict) -> str:
    if record.get("test"):
        return "Teste de notificação do LYSec Play"
    name = str(
        record.get("camera_name")
        or record.get("camera_id")
        or "câmera"
    ).strip()
    people = record.get("people")
    if isinstance(people, int) and people > 1:
        return f"Pessoa detectada em {name} ({people} pessoas na cena)"
    return f"Pessoa detectada em {name}"


def _test_record() -> dict:
    return {
        "id": f"teste-{int(datetime.now().timestamp())}",
        "camera_id": "teste",
        "camera_name": "Teste",
        "timestamp": datetime.now().astimezone().isoformat(),
        "label": "teste",
        "track_id": 0,
        "people": 1,
        "test": True,
    }


def _event_time(record: dict) -> str:
    raw = str(record.get("timestamp") or "")
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw)
        if moment.tzinfo is not None:
            moment = moment.astimezone()
        return moment.strftime("%d/%m/%Y %H:%M:%S")
    except ValueError:
        return raw


def _snapshot_link(config: NotificationConfig, record: dict) -> str:
    snapshot = str(record.get("snapshot") or "").strip()
    camera_id = str(record.get("camera_id") or "").strip()
    if not snapshot or not camera_id:
        return ""
    path = f"/events/{quote(camera_id, safe='')}/{quote(snapshot, safe='')}"
    base = config.public_url.rstrip("/")
    return base + path if base else path


def _webhook_payload(
    config: NotificationConfig, record: dict, event_type: str = "detection"
) -> dict:
    payload = {
        "source": "lysec-play",
        "event": event_type,
        "message": _event_message(record),
        "detected_at": _event_time(record),
        "snapshot_url": _snapshot_link(config, record),
    }
    if record.get("test"):
        payload["test"] = True
    for key in (
        "id", "camera_id", "camera_name", "timestamp",
        "label", "track_id", "people", "snapshot", "bbox",
    ):
        if key in record:
            payload[key] = record[key]
    return payload


def _post(url: str, data: bytes, headers: dict[str, str], timeout: int) -> None:
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        # Consome uma resposta pequena para liberar a conexão.
        response.read(4096)


def _multipart(
    fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]
) -> tuple[bytes, str]:
    boundary = "----lysec" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for name, (filename, data, content_type) in files.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(data)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Notifier:
    """Fila de envio compartilhada por todas as câmeras."""

    def __init__(
        self,
        config: NotificationConfig,
        logger: logging.Logger,
        queue_size: int = 32,
    ) -> None:
        self._logger = logger
        self._config = config
        self._config_lock = threading.RLock()
        self._queue: queue.Queue[tuple[NotificationConfig, dict, Path | None]] = (
            queue.Queue(maxsize=max(1, int(queue_size)))
        )
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def config(self) -> NotificationConfig:
        with self._config_lock:
            return self._config

    def update_config(self, config: NotificationConfig) -> None:
        with self._config_lock:
            self._config = config

    @staticmethod
    def _has_target(config: NotificationConfig) -> bool:
        return bool(
            config.webhook_url
            or config.ntfy_topic
            or (config.telegram_bot_token and config.telegram_chat_id)
        )

    def enabled(self, config: NotificationConfig | None = None) -> bool:
        config = config or self.config
        return bool(config.enabled and self._has_target(config))

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="vision-notify", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        self._thread = None

    def enqueue(self, record: dict, snapshot: Path | None = None) -> bool:
        """Coloca o evento na fila; nunca bloqueia o chamador."""
        config = self.config
        if not self.enabled(config):
            return False
        try:
            self._queue.put_nowait((config, dict(record), snapshot))
        except queue.Full:
            self._logger.warning(
                "[notificações] fila cheia; alerta de %s descartado",
                record.get("camera_id") or "câmera",
            )
            return False
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                config, record, snapshot = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._deliver(config, record, snapshot)
            except Exception as exc:  # noqa: BLE001 - alerta nunca derruba a IA
                self._logger.warning(
                    "[notificações] falha ao enviar alerta de %s: %s",
                    record.get("camera_id") or "câmera",
                    exc,
                )
            finally:
                self._queue.task_done()

    def _deliver(
        self, config: NotificationConfig, record: dict, snapshot: Path | None
    ) -> None:
        errors: list[str] = []
        if config.webhook_url:
            try:
                self._send_webhook(config, record)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"webhook: {exc}")
        if config.ntfy_topic:
            try:
                self._send_ntfy(config, record)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"ntfy: {exc}")
        if config.telegram_bot_token and config.telegram_chat_id:
            try:
                self._send_telegram(config, record, snapshot)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Telegram: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def send_test(self, config: NotificationConfig) -> dict[str, dict]:
        """Envia um alerta de teste síncrono e devolve o resultado por canal."""
        record = _test_record()
        results: dict[str, dict] = {}

        def attempt(name: str, action: Callable[[], None]) -> None:
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - o teste reporta a falha
                results[name] = {"ok": False, "error": str(exc)}
            else:
                results[name] = {"ok": True}

        if config.webhook_url:
            attempt(
                "webhook",
                lambda: self._send_webhook(config, record, event_type="test"),
            )
        if config.ntfy_topic:
            attempt("ntfy", lambda: self._send_ntfy(config, record))
        if config.telegram_bot_token and config.telegram_chat_id:
            attempt(
                "telegram",
                lambda: self._send_telegram(config, record, None),
            )
        return results

    def _send_webhook(
        self,
        config: NotificationConfig,
        record: dict,
        event_type: str = "detection",
    ) -> None:
        payload = json.dumps(
            _webhook_payload(config, record, event_type), ensure_ascii=False
        ).encode("utf-8")
        _post(
            config.webhook_url,
            payload,
            {
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": USER_AGENT,
            },
            config.timeout_seconds,
        )

    def _send_ntfy(self, config: NotificationConfig, record: dict) -> None:
        message = _event_message(record)
        moment = _event_time(record)
        if moment:
            message += f"\n{moment}"
        link = _snapshot_link(config, record)
        if link.startswith(("http://", "https://")):
            message += f"\n{link}"
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "User-Agent": USER_AGENT,
            "Title": "LYSec Play - deteccao",
            "Tags": "video_camera",
            "Priority": "default",
        }
        _post(
            f"{config.ntfy_server.rstrip('/')}/{quote(config.ntfy_topic, safe='')}",
            message.encode("utf-8"),
            headers,
            config.timeout_seconds,
        )

    def _send_telegram(
        self, config: NotificationConfig, record: dict, snapshot: Path | None
    ) -> None:
        caption = _event_message(record)
        moment = _event_time(record)
        if moment:
            caption += f"\n{moment}"
        link = _snapshot_link(config, record)
        if link.startswith(("http://", "https://")):
            caption += f"\n{link}"
        caption = caption[:1024]
        base = f"https://api.telegram.org/bot{config.telegram_bot_token}"
        photo: bytes | None = None
        if snapshot is not None:
            try:
                photo = Path(snapshot).read_bytes()
            except OSError:
                photo = None
        if photo:
            body, content_type = _multipart(
                {"chat_id": config.telegram_chat_id, "caption": caption},
                {"photo": (Path(snapshot).name, photo, "image/jpeg")},
            )
            _post(
                base + "/sendPhoto",
                body,
                {
                    "Content-Type": content_type,
                    "User-Agent": USER_AGENT,
                },
                config.timeout_seconds,
            )
            return
        body = urlencode(
            {
                "chat_id": config.telegram_chat_id,
                "text": caption,
                "disable_web_page_preview": "true",
            }
        ).encode("utf-8")
        _post(
            base + "/sendMessage",
            body,
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            },
            config.timeout_seconds,
        )
