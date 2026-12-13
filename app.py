from __future__ import annotations

import atexit
import codecs
import getpass
import hashlib
import hmac
import ipaddress
import json
import locale
import logging
import math
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlsplit, urlunsplit
import urllib.error
import urllib.request

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

try:
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None

APP_VERSION = "1.5.2"

FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = (
    Path(sys.executable).resolve().parent
    if FROZEN
    else Path(__file__).resolve().parent
)
RESOURCE_DIR = (
    Path(getattr(sys, "_MEIPASS", APP_DIR)) if FROZEN else APP_DIR
)
TEMPLATES_DIR = RESOURCE_DIR / "templates"

# Logger mínimo disponível antes da configuração completa de logging.
logger = logging.getLogger("central_cameras")


def _read_text_robust(path: Path) -> str:
    """Lê texto aceitando UTF-8, UTF-8 com BOM, UTF-16 (Notepad) e ANSI.

    Arquivos salvos pelo Notepad/VS Code/PowerShell às vezes ganham BOM ou
    são gravados em UTF-16. Sem esse tratamento, o login era desativado sem
    aviso (BOM na primeira chave) ou o app nem iniciava (UTF-16).
    """

    raw = path.read_bytes()

    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig")

    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return raw.decode("utf-16")

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        fallback = locale.getpreferredencoding(False) or "utf-8"
        logger.warning(
            "%s não está em UTF-8; lendo com a codificação local (%s).",
            path,
            fallback,
        )
        return raw.decode(fallback, errors="replace")


def _load_dotenv(path: Path) -> None:
    """Carrega um .env simples sem sobrescrever variáveis já definidas."""

    try:
        if not path.is_file():
            return

        content = _read_text_robust(path)

        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()

            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                continue

            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]

            os.environ.setdefault(key, value)
    except (OSError, UnicodeError) as exc:
        logger.warning("Não foi possível ler %s: %s", path, exc)


def _is_writable_directory(path: Path) -> bool:
    probe = None
    try:
        path.mkdir(parents=True, exist_ok=True)
        descriptor, probe = tempfile.mkstemp(prefix=".write-test-", dir=str(path))
        os.close(descriptor)
        return True
    except OSError:
        return False
    finally:
        if probe:
            try:
                os.unlink(probe)
            except OSError:
                pass


def _select_data_dir() -> Path:
    """Usa a pasta do app quando possível; senão, uma pasta de dados do usuário."""

    candidates = [APP_DIR]

    if FROZEN:
        if os.name == "nt":
            appdata = os.environ.get("APPDATA", "").strip()
            if appdata:
                candidates.append(Path(appdata) / "CentralCameras")
        else:
            xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
            base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
            candidates.append(base / "central_cameras")

    for candidate in candidates:
        if _is_writable_directory(candidate):
            return candidate

    fallback = Path(tempfile.gettempdir()) / "central_cameras"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


_load_dotenv(APP_DIR / ".env")
DATA_DIR = _select_data_dir()
if DATA_DIR != APP_DIR:
    _load_dotenv(DATA_DIR / ".env")

_config_env = os.environ.get("CAMERAS_CONFIG", "").strip()
if _config_env:
    CONFIG_FILE = Path(_config_env).expanduser()
    if not CONFIG_FILE.is_absolute():
        CONFIG_FILE = (APP_DIR / CONFIG_FILE).resolve()
else:
    CONFIG_FILE = DATA_DIR / "config.json"

CONFIG_LOCK_FILE = CONFIG_FILE.with_name(CONFIG_FILE.name + ".lock")
CONFIG_BACKUP_FILE = CONFIG_FILE.with_name(CONFIG_FILE.name + ".bak")
CLEANUP_LOCK_FILE = CONFIG_FILE.with_name(".cleanup.lock")
SECRET_FILE = DATA_DIR / ".secret_key"

DEFAULT_RETENTION_DAYS = 7
MIN_RETENTION_DAYS = 2
MAX_RETENTION_DAYS = 3650
MAX_ALIAS_LENGTH = 120

_log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
if not isinstance(getattr(logging, _log_level, None), int):
    _log_level = "INFO"

_log_format = "%(asctime)s %(levelname)s %(name)s: %(message)s"
logging.basicConfig(
    level=getattr(logging, _log_level),
    format=_log_format,
)
logger = logging.getLogger("central_cameras")

if os.environ.get("LOG_TO_FILE", "1").lower() not in {"0", "false", "no", "off"}:
    _log_file_env = os.environ.get("LOG_FILE", "").strip()
    _log_path = (
        Path(_log_file_env).expanduser()
        if _log_file_env
        else DATA_DIR / "central_cameras.log"
    )
    if not _log_path.is_absolute():
        _log_path = (APP_DIR / _log_path).resolve()

    try:
        _log_path.parent.mkdir(parents=True, exist_ok=True)
        if not any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
            _file_handler = RotatingFileHandler(
                _log_path,
                maxBytes=2_000_000,
                backupCount=3,
                encoding="utf-8",
            )
            _file_handler.setFormatter(logging.Formatter(_log_format))
            logger.addHandler(_file_handler)
        logger.info("Log de arquivo: %s", _log_path)
    except OSError as exc:
        logger.warning("Não foi possível gravar o log em %s: %s", _log_path, exc)


def _env_int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("Valor inválido para %s=%r; usando %s", name, raw, default)
        return default

    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _lock_file(handle: Any, *, exclusive: bool, blocking: bool) -> None:
    if _fcntl is not None:
        flags = _fcntl.LOCK_EX if exclusive else _fcntl.LOCK_SH
        if not blocking:
            flags |= _fcntl.LOCK_NB
        _fcntl.flock(handle.fileno(), flags)
        return

    import msvcrt

    handle.seek(0)
    mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
    msvcrt.locking(handle.fileno(), mode, 1)


def _unlock_file(handle: Any) -> None:
    if _fcntl is not None:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        return

    import msvcrt

    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _open_lock_file(path: Path) -> Any:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")

    if _fcntl is None:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())

    return handle


def _load_secret_key() -> str:
    env_secret = os.environ.get("SECRET_KEY", "").strip()
    if env_secret:
        return env_secret

    try:
        if SECRET_FILE.exists():
            stored = _read_text_robust(SECRET_FILE).strip()
            if stored:
                return stored

        generated = secrets.token_hex(32)

        try:
            fd = os.open(
                str(SECRET_FILE),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            # Outro processo criou a chave primeiro; reutiliza a dele.
            stored = _read_text_robust(SECRET_FILE).strip()
            if stored:
                return stored

            temporary = SECRET_FILE.with_name(
                SECRET_FILE.name + "." + secrets.token_hex(4) + ".tmp"
            )
            temporary.write_text(generated, encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, SECRET_FILE)
            return generated

        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(generated)
            handle.flush()
            os.fsync(handle.fileno())
        return generated
    except OSError:
        logger.warning(
            "Não foi possível persistir a chave de sessão em %s; "
            "usando chave temporária neste processo.",
            SECRET_FILE,
        )
        return secrets.token_hex(32)


app = Flask(
    __name__,
    template_folder=str(TEMPLATES_DIR),
    static_folder=str(RESOURCE_DIR / "static"),
    static_url_path="/static",
)
app.secret_key = _load_secret_key()
app.config.update(
    MAX_CONTENT_LENGTH=_env_int("MAX_CONTENT_LENGTH", 1024 * 1024, minimum=1024),
    MAX_FORM_MEMORY_SIZE=_env_int("MAX_FORM_MEMORY_SIZE", 1024 * 1024, minimum=1024),
    MAX_FORM_PARTS=100,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "0")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"},
)
app.config["NETWORK_URLS"] = []
app.config["NETWORK_ENABLED"] = False

_trusted_hosts = [
    host.strip()
    for host in os.environ.get("TRUSTED_HOSTS", "").split(",")
    if host.strip()
]
if _trusted_hosts:
    app.config["TRUSTED_HOSTS"] = _trusted_hosts

# --- Conta de acesso -------------------------------------------------------
#
# O login é obrigatório. Na primeira execução, o próprio navegador mostra a
# tela de criação da conta. As contas ficam em auth.json (somente hash da
# senha), com dois papéis:
#
#   admin  -> administrador: configura o sistema, gerencia usuários e senhas;
#   viewer -> convidado: somente visualiza e baixa gravações (e assiste ao vivo).
#
# O arquivo antigo de conta única continua sendo lido e vira o administrador.
# Compatibilidade legada: apenas APP_USERNAME + APP_PASSWORD_HASH (.env) são
# aceitos. APP_PASSWORD em texto puro não é mais suportado; use a interface
# (auth.json) ou APP_PASSWORD_HASH.
AUTH_FILE = DATA_DIR / "auth.json"
AUTH_LOCK = threading.RLock()
AUTH_MIN_PASSWORD_LENGTH = 8
AUTH_MAX_USERNAME_LENGTH = 64
AUTH_MAX_PASSWORD_LENGTH = 200
AUTH_ROLE_ADMIN = "admin"
AUTH_ROLE_VIEWER = "viewer"
AUTH_ROLES = {AUTH_ROLE_ADMIN, AUTH_ROLE_VIEWER}
AUTH_ROLE_LABELS = {
    AUTH_ROLE_ADMIN: "Administrador",
    AUTH_ROLE_VIEWER: "Convidado",
}

LEGACY_AUTH_USERNAME = os.environ.get("APP_USERNAME", "").strip()
_LEGACY_AUTH_PASSWORD_PLAINTEXT = os.environ.get("APP_PASSWORD", "")
LEGACY_AUTH_PASSWORD_HASH = os.environ.get("APP_PASSWORD_HASH", "").strip()
LEGACY_AUTH_ENABLED = bool(LEGACY_AUTH_USERNAME and LEGACY_AUTH_PASSWORD_HASH)

if _LEGACY_AUTH_PASSWORD_PLAINTEXT:
    logger.warning(
        "APP_PASSWORD (texto puro) não é mais suportado e foi ignorado. "
        "Defina APP_PASSWORD_HASH (hash) ou use a tela de contas (auth.json)."
    )

if LEGACY_AUTH_USERNAME and not LEGACY_AUTH_PASSWORD_HASH:
    logger.warning(
        "APP_USERNAME foi definido sem APP_PASSWORD_HASH; as credenciais "
        "antigas do .env serão ignoradas."
    )


def _normalize_user_record(
    raw: Any, *, default_role: str
) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None

    username = raw.get("username")
    password_hash = raw.get("password_hash")

    if (
        not isinstance(username, str)
        or not username.strip()
        or not isinstance(password_hash, str)
        or not password_hash.strip()
    ):
        return None

    role = raw.get("role")
    if role not in AUTH_ROLES:
        role = default_role

    return {
        "username": username.strip()[:AUTH_MAX_USERNAME_LENGTH],
        "password_hash": password_hash.strip(),
        "role": role,
    }


def _read_auth_file() -> list[dict[str, str]] | None:
    """Lê as contas salvas em auth.json, ignorando arquivos inválidos.

    O formato novo guarda uma lista de usuários com papel. O formato antigo
    (uma conta única no topo do arquivo) é convertido automaticamente em um
    administrador, sem perder a senha já cadastrada.
    """

    try:
        if not AUTH_FILE.is_file():
            return None
        data = json.loads(_read_text_robust(AUTH_FILE))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        logger.error("Falha ao ler %s: %s", AUTH_FILE, exc)
        return None

    if not isinstance(data, dict):
        logger.error("%s não contém um objeto JSON válido.", AUTH_FILE)
        return None

    raw_users = data.get("users")
    if isinstance(raw_users, list):
        users: list[dict[str, str]] = []
        seen: set[str] = set()

        for raw_user in raw_users:
            record = _normalize_user_record(
                raw_user, default_role=AUTH_ROLE_VIEWER
            )
            if record is None:
                continue

            key = record["username"].casefold()
            if key in seen:
                continue

            seen.add(key)
            users.append(record)

        if not users:
            logger.error("%s não contém usuários válidos.", AUTH_FILE)
            return None

        # Nunca deixa o sistema sem administrador.
        if not any(user["role"] == AUTH_ROLE_ADMIN for user in users):
            users[0]["role"] = AUTH_ROLE_ADMIN

        return users

    record = _normalize_user_record(data, default_role=AUTH_ROLE_ADMIN)
    if record is None:
        logger.error("%s não contém usuário e senha válidos.", AUTH_FILE)
        return None

    record["role"] = AUTH_ROLE_ADMIN
    return [record]


_auth_users: list[dict[str, str]] | None = _read_auth_file()


def _legacy_auth_user() -> dict[str, str] | None:
    if not LEGACY_AUTH_ENABLED:
        return None
    return {
        "username": LEGACY_AUTH_USERNAME,
        "password_hash": LEGACY_AUTH_PASSWORD_HASH,
        "password": "",
        "role": AUTH_ROLE_ADMIN,
    }


def _all_auth_users() -> list[dict[str, str]]:
    with AUTH_LOCK:
        if _auth_users is not None:
            return [dict(user) for user in _auth_users]

    legacy = _legacy_auth_user()
    return [legacy] if legacy else []


def auth_is_configured() -> bool:
    return bool(_all_auth_users())


def _primary_admin() -> dict[str, str] | None:
    users = _all_auth_users()
    for user in users:
        if user.get("role") == AUTH_ROLE_ADMIN:
            return user
    return users[0] if users else None


def _find_auth_user(username: str) -> dict[str, str] | None:
    key = username.strip().casefold()
    if not key:
        return None

    match = None
    for user in _all_auth_users():
        if _secure_compare(key, user["username"].casefold()):
            match = user
    return match


def _auth_version(record: dict[str, str]) -> str:
    secret = record.get("password_hash") or record.get("password") or ""
    role = record.get("role") or AUTH_ROLE_VIEWER
    return hashlib.sha256(
        f"{record['username']}\0{secret}\0{role}".encode("utf-8")
    ).hexdigest()


def _auth_password_matches(record: dict[str, str], password: str) -> bool:
    stored_hash = record.get("password_hash") or ""

    if stored_hash:
        try:
            return check_password_hash(stored_hash, password)
        except (TypeError, ValueError):
            logger.error("Hash de senha inválido em %s.", AUTH_FILE)
            return False

    plain = record.get("password") or ""
    return bool(plain) and _secure_compare(password, plain)


def _validate_new_username(username: str) -> str | None:
    if len(username) < 3 or len(username) > AUTH_MAX_USERNAME_LENGTH:
        return (
            "O usuário deve ter entre 3 e "
            f"{AUTH_MAX_USERNAME_LENGTH} caracteres."
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in username):
        return "O usuário contém caracteres inválidos."
    return None


def _validate_new_password(password: str) -> str | None:
    if len(password) < AUTH_MIN_PASSWORD_LENGTH:
        return (
            "A senha deve ter pelo menos "
            f"{AUTH_MIN_PASSWORD_LENGTH} caracteres."
        )
    if len(password) > AUTH_MAX_PASSWORD_LENGTH:
        return "A senha é muito longa."
    return None


def _persist_auth_users(users: list[dict[str, str]]) -> list[dict[str, str]]:
    """Grava todas as contas de forma atômica e atualiza o estado em memória."""

    global _auth_users

    serialized: list[dict[str, str]] = []
    seen: set[str] = set()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for raw in users:
        username = str(raw.get("username") or "").strip()[:AUTH_MAX_USERNAME_LENGTH]
        password_hash = str(raw.get("password_hash") or "").strip()
        plain_password = str(raw.get("password") or "")

        if not password_hash and plain_password:
            password_hash = generate_password_hash(plain_password)

        if not username or not password_hash:
            continue

        key = username.casefold()
        if key in seen:
            continue
        seen.add(key)

        role = raw.get("role")
        if role not in AUTH_ROLES:
            role = AUTH_ROLE_VIEWER

        serialized.append(
            {
                "username": username,
                "password_hash": password_hash,
                "role": role,
                "updated_at": now,
            }
        )

    if not serialized:
        raise ValueError("Nenhuma conta válida para salvar.")

    if not any(user["role"] == AUTH_ROLE_ADMIN for user in serialized):
        serialized[0]["role"] = AUTH_ROLE_ADMIN

    payload = {
        "version": 2,
        "users": serialized,
        "updated_at": now,
    }

    with AUTH_LOCK:
        _write_text_atomic(
            AUTH_FILE,
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            0o600,
        )
        _auth_users = [
            {
                "username": user["username"],
                "password_hash": user["password_hash"],
                "role": user["role"],
            }
            for user in serialized
        ]
        return [dict(user) for user in _auth_users]


def _create_initial_admin(username: str, password: str) -> dict[str, str]:
    _persist_auth_users(
        [
            {
                "username": username.strip(),
                "password_hash": generate_password_hash(password),
                "role": AUTH_ROLE_ADMIN,
            }
        ]
    )
    record = _find_auth_user(username)
    if record is None:  # pragma: no cover - proteção defensiva
        raise RuntimeError("Não foi possível criar a conta de administrador.")
    return record


def _create_auth_user(
    username: str, password: str, *, role: str = AUTH_ROLE_VIEWER
) -> dict[str, str] | None:
    if role not in AUTH_ROLES:
        role = AUTH_ROLE_VIEWER

    with AUTH_LOCK:
        users = _all_auth_users()
        key = username.strip().casefold()
        if any(user["username"].casefold() == key for user in users):
            return None

        users.append(
            {
                "username": username.strip(),
                "password_hash": generate_password_hash(password),
                "role": role,
            }
        )
        _persist_auth_users(users)

    return _find_auth_user(username)


def _update_auth_user_password(
    username: str, password: str
) -> dict[str, str] | None:
    with AUTH_LOCK:
        users = _all_auth_users()
        key = username.strip().casefold()
        found = False

        for user in users:
            if user["username"].casefold() == key:
                user["password_hash"] = generate_password_hash(password)
                user.pop("password", None)
                found = True
                break

        if not found:
            return None

        _persist_auth_users(users)

    return _find_auth_user(username)


def _delete_auth_user(username: str) -> tuple[bool, str | None]:
    with AUTH_LOCK:
        users = _all_auth_users()
        key = username.strip().casefold()
        target = next(
            (user for user in users if user["username"].casefold() == key),
            None,
        )
        if target is None:
            return False, "Usuário não encontrado."

        remaining = [
            user for user in users if user["username"].casefold() != key
        ]
        if not any(
            user.get("role") == AUTH_ROLE_ADMIN for user in remaining
        ):
            return False, "Não é possível remover o único administrador."

        _persist_auth_users(remaining)

    return True, None


def _start_session(record: dict[str, str]) -> None:
    session.clear()
    session.permanent = True
    session["_auth_user"] = record["username"]
    session["_auth_version"] = _auth_version(record)
    session["_csrf_token"] = secrets.token_urlsafe(32)


def _is_local_request() -> bool:
    """Confirma que a requisição veio do próprio computador.

    Além do IP de origem, verificamos o host usado no navegador. Assim, a
    recuperação de senha também não fica exposta quando o programa é colocado
    atrás de um proxy reverso com domínio público.
    """

    remote = (request.remote_addr or "").strip()
    if remote.startswith("::ffff:"):
        remote = remote[7:]

    try:
        if not ipaddress.ip_address(remote).is_loopback:
            return False
    except ValueError:
        if remote.lower() not in {"localhost", ""}:
            return False

    host = (request.host or "").strip().lower()
    if host.startswith("["):
        host = host.split("]", 1)[0][1:]
    else:
        host = host.split(":", 1)[0]

    if host in {"localhost", "127.0.0.1", "::1"}:
        return True

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False

    return address.is_private or address.is_loopback


LOGIN_MAX_ATTEMPTS = _env_int("LOGIN_MAX_ATTEMPTS", 5, minimum=1, maximum=100)
LOGIN_ATTEMPT_WINDOW_SECONDS = _env_int(
    "LOGIN_ATTEMPT_WINDOW_SECONDS",
    300,
    minimum=30,
    maximum=86400,
)

app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
    minutes=_env_int(
        "AUTH_SESSION_LIFETIME_MINUTES",
        720,
        minimum=5,
        maximum=43200,
    )
)

_login_failures: dict[str, list[float]] = {}
_login_failures_lock = threading.Lock()

DEFAULT_LIVE_VIEWER_URL = "http://127.0.0.1:8088"

DEFAULT_MIN_FREE_GB = 20.0
DEFAULT_MIN_FREE_PERCENT = 10.0
DEFAULT_STALE_AFTER_HOURS = 6.0

DEFAULT_CONFIG: dict[str, Any] = {
    "system": {
        "record_root": "",
        "retention_days": DEFAULT_RETENTION_DAYS,
        "min_free_gb": DEFAULT_MIN_FREE_GB,
        "min_free_percent": DEFAULT_MIN_FREE_PERCENT,
        "space_cleanup_enabled": True,
        "stale_after_hours": DEFAULT_STALE_AFTER_HOURS,
    },
    "cameras": {},
    "live_viewer": {
        "enabled": True,
        "base_url": DEFAULT_LIVE_VIEWER_URL,
        "auto_start": True,
        "viewer_dir": "",
    },
}

DANGEROUS_ROOTS = {
    "/",
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/home",
    "/lib",
    "/lib64",
    "/media",
    "/mnt",
    "/opt",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/snap",
    "/sys",
    "/tmp",
    "/usr",
    "/var",
}

# Subárvores de sistema que nunca devem ser usadas como raiz de gravações.
# /home, /mnt, /media, /root e /tmp ficam de fora de propósito: é comum ter
# gravações em subpastas desses locais (ex.: /mnt/gigastorage/record).
DANGEROUS_SUBTREES = {
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/proc",
    "/run",
    "/sbin",
    "/snap",
    "/sys",
    "/usr",
    "/var",
}


def _path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _same_path(left: Path, right: Path) -> bool:
    return _path_key(left) == _path_key(right)


def _is_within(path: Path, parent: Path) -> bool:
    child_key = _path_key(path)
    parent_key = _path_key(parent)
    try:
        return os.path.commonpath([child_key, parent_key]) == parent_key
    except ValueError:
        return False


def _windows_protected_subtrees() -> set[Path]:
    """Pastas de sistema do Windows que não podem ser raiz de gravações."""

    protected: set[Path] = set()

    for name in (
        "SystemRoot",
        "windir",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramW6432",
        "ProgramData",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
    ):
        value = os.environ.get(name, "").strip()
        if value:
            protected.add(Path(value))

    try:
        home = Path.home()
        protected.add(home / "AppData")
        for name in ("Public", "Default", "All Users", "Default User"):
            protected.add(home.parent / name)
    except (OSError, RuntimeError):
        pass

    system_drive = os.environ.get("SystemDrive", "").strip()
    if system_drive:
        drive = Path(system_drive + "\\")
        for name in (
            "$Recycle.Bin",
            "System Volume Information",
            "Recovery",
            "PerfLogs",
            "Boot",
            "EFI",
        ):
            protected.add(drive / name)

    return protected


def _coerce_retention(value: Any) -> int:
    try:
        retention = int(value)
    except (TypeError, ValueError):
        logger.warning(
            "retention_days inválido (%r); usando %s.",
            value,
            DEFAULT_RETENTION_DAYS,
        )
        return DEFAULT_RETENTION_DAYS

    if retention < MIN_RETENTION_DAYS:
        logger.warning(
            "retention_days=%s é menor que o mínimo; ajustando para %s.",
            retention,
            MIN_RETENTION_DAYS,
        )
        return MIN_RETENTION_DAYS

    if retention > MAX_RETENTION_DAYS:
        logger.warning(
            "retention_days=%s é maior que o máximo; ajustando para %s.",
            retention,
            MAX_RETENTION_DAYS,
        )
        return MAX_RETENTION_DAYS

    return retention


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "sim"}
    return default


def _coerce_number(
    value: Any,
    default: float,
    minimum: float,
    maximum: float,
    label: str,
) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        logger.warning("%s inválido (%r); usando %s.", label, value, default)
        return default

    if not math.isfinite(number) or number < minimum or number > maximum:
        logger.warning("%s fora do intervalo (%r); usando %s.", label, value, default)
        return default

    return number


def _normalize_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        logger.warning("Configuração não é um objeto JSON; usando defaults.")
        raw = {}

    system = raw.get("system", {})
    if not isinstance(system, dict):
        logger.warning("Seção 'system' inválida; usando defaults.")
        system = {}

    record_root = system.get("record_root", "")
    if not isinstance(record_root, str):
        logger.warning("record_root inválido; usando vazio.")
        record_root = ""

    cameras_raw = raw.get("cameras", {})
    cameras: dict[str, str] = {}
    if isinstance(cameras_raw, dict):
        for key, value in cameras_raw.items():
            if isinstance(key, str) and isinstance(value, str):
                cameras[key] = value
            else:
                logger.warning("Alias de câmera inválido ignorado: %r=%r", key, value)
    else:
        logger.warning("Seção 'cameras' inválida; usando objeto vazio.")

    live_raw = raw.get("live_viewer", {})
    if not isinstance(live_raw, dict):
        live_raw = {}
    live_enabled = live_raw.get("enabled", True)
    if not isinstance(live_enabled, bool):
        live_enabled = True
    live_auto_start = live_raw.get("auto_start", True)
    if not isinstance(live_auto_start, bool):
        live_auto_start = True
    live_viewer_dir = live_raw.get("viewer_dir", "")
    if not isinstance(live_viewer_dir, str):
        live_viewer_dir = ""
    live_viewer_dir = live_viewer_dir.strip()
    live_base = live_raw.get("base_url", DEFAULT_LIVE_VIEWER_URL)
    if not isinstance(live_base, str) or not live_base.strip():
        live_base = DEFAULT_LIVE_VIEWER_URL
    live_base = live_base.strip().rstrip("/")
    parsed_live = urlsplit(live_base)
    if parsed_live.scheme not in {"http", "https"} or not parsed_live.netloc:
        logger.warning("live_viewer.base_url inválido (%r); usando padrão.", live_base)
        live_base = DEFAULT_LIVE_VIEWER_URL

    min_free_gb = _coerce_number(
        system.get("min_free_gb", DEFAULT_MIN_FREE_GB),
        DEFAULT_MIN_FREE_GB,
        0.0,
        1_000_000.0,
        "min_free_gb",
    )
    min_free_percent = _coerce_number(
        system.get("min_free_percent", DEFAULT_MIN_FREE_PERCENT),
        DEFAULT_MIN_FREE_PERCENT,
        0.0,
        99.0,
        "min_free_percent",
    )
    stale_after_hours = _coerce_number(
        system.get("stale_after_hours", DEFAULT_STALE_AFTER_HOURS),
        DEFAULT_STALE_AFTER_HOURS,
        0.0,
        24.0 * 365.0,
        "stale_after_hours",
    )
    space_cleanup_enabled = _coerce_bool(
        system.get("space_cleanup_enabled", True),
        True,
    )

    return {
        "system": {
            "record_root": record_root.strip(),
            "retention_days": _coerce_retention(
                system.get("retention_days", DEFAULT_RETENTION_DAYS)
            ),
            "min_free_gb": min_free_gb,
            "min_free_percent": min_free_percent,
            "space_cleanup_enabled": space_cleanup_enabled,
            "stale_after_hours": stale_after_hours,
        },
        "cameras": cameras,
        "live_viewer": {
            "enabled": live_enabled,
            "base_url": live_base,
            "auto_start": live_auto_start,
            "viewer_dir": live_viewer_dir,
        },
    }


@contextmanager
def config_lock(exclusive: bool = True) -> Iterator[None]:
    try:
        lock_handle = _open_lock_file(CONFIG_LOCK_FILE)
    except OSError as exc:
        logger.warning("Não foi possível abrir o lock de configuração: %s", exc)
        yield
        return

    acquired = False
    try:
        try:
            _lock_file(lock_handle, exclusive=exclusive, blocking=True)
            acquired = True
        except OSError as exc:
            logger.warning("Não foi possível obter o lock de configuração: %s", exc)

        yield
    finally:
        if acquired:
            try:
                _unlock_file(lock_handle)
            except OSError:
                pass
        lock_handle.close()


def _read_json_file(path: Path) -> Any:
    return json.loads(_read_text_robust(path))


def _read_config_unlocked() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return _normalize_config(DEFAULT_CONFIG)

    try:
        return _normalize_config(_read_json_file(CONFIG_FILE))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        logger.error("Falha ao ler %s: %s", CONFIG_FILE, exc)

        if CONFIG_BACKUP_FILE.exists():
            try:
                config = _normalize_config(_read_json_file(CONFIG_BACKUP_FILE))
                logger.warning("Usando backup de configuração: %s", CONFIG_BACKUP_FILE)
                return config
            except (OSError, UnicodeError, json.JSONDecodeError) as backup_exc:
                logger.error("Backup de configuração também inválido: %s", backup_exc)

        logger.error("Usando configuração padrão segura.")
        return _normalize_config(DEFAULT_CONFIG)


def _atomic_write_config_unlocked(config: dict[str, Any]) -> None:
    config = _normalize_config(config)
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)

    existing_mode = None
    try:
        existing_mode = stat.S_IMODE(CONFIG_FILE.stat().st_mode)
    except OSError:
        pass

    if CONFIG_FILE.exists():
        try:
            _read_json_file(CONFIG_FILE)
            shutil.copy2(CONFIG_FILE, CONFIG_BACKUP_FILE)
            os.chmod(CONFIG_BACKUP_FILE, 0o600)
        except (OSError, UnicodeError, json.JSONDecodeError):
            logger.warning("Configuração atual inválida; backup não foi atualizado.")

    fd, temporary_name = tempfile.mkstemp(
        prefix=CONFIG_FILE.name + ".",
        suffix=".tmp",
        dir=str(CONFIG_FILE.parent),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=4, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.chmod(temporary_name, existing_mode or 0o600)
        os.replace(temporary_name, CONFIG_FILE)

        try:
            directory_fd = os.open(
                str(CONFIG_FILE.parent),
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def load_config() -> dict[str, Any]:
    with config_lock(exclusive=False):
        return _read_config_unlocked()


def update_config(mutator: Callable[[dict[str, Any]], Any]) -> tuple[dict[str, Any], Any]:
    with config_lock(exclusive=True):
        config = _read_config_unlocked()
        result = mutator(config)
        _atomic_write_config_unlocked(config)
        return config, result


def _is_dangerous_root(path: Path) -> bool:
    # Raiz de volume (C:\, D:\ ou /) nunca pode ser usada.
    if path.parent == path:
        return True

    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None

    if os.name == "nt":
        # A própria pasta do usuário e a pasta que contém todos os perfis.
        if home is not None and (_same_path(path, home) or _same_path(path, home.parent)):
            return True

        # Windows, Program Files, ProgramData, AppData, Temp etc.
        for protected in _windows_protected_subtrees():
            if _is_within(path, protected):
                return True

        return False

    resolved = str(path)
    if resolved in DANGEROUS_ROOTS:
        return True

    if home is not None and resolved == str(home):
        return True

    for protected in DANGEROUS_SUBTREES:
        if _is_within(path, Path(protected)):
            return True

    return False


def _normalize_user_path(raw_root: str) -> str:
    """Aceita caminho colado do Explorer, com %VAR% e com ~."""

    value = raw_root.strip()

    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip()

    value = os.path.expandvars(value)
    return value


def check_record_root(raw_root: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_root, str) or not raw_root.strip():
        return None, "Caminho das gravações não configurado."

    value = _normalize_user_path(raw_root)
    path = Path(value).expanduser()

    if not path.is_absolute():
        return None, "O caminho das gravações precisa ser absoluto."

    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, "O caminho das gravações não existe ou não pode ser acessado."

    if not resolved.is_dir():
        return None, "O caminho das gravações não é um diretório."

    if _is_dangerous_root(resolved):
        return None, "Por segurança, este caminho não pode ser usado como raiz de gravações."

    if not os.access(resolved, os.R_OK | os.X_OK):
        return None, "Sem permissão de leitura/execução no caminho das gravações."

    return str(resolved), None


def validate_record_root(raw_root: Any) -> str:
    root, error = check_record_root(raw_root)
    if error or root is None:
        raise ValueError(error or "Caminho das gravações inválido.")

    if not os.access(root, os.W_OK):
        logger.warning(
            "O caminho %s não tem permissão de escrita; a limpeza pode falhar.",
            root,
        )

    return root


def parse_retention(value: Any) -> int:
    if isinstance(value, str):
        value = value.strip()

    try:
        retention = int(value)
    except (TypeError, ValueError):
        raise ValueError("Dias de retenção deve ser um número inteiro.") from None

    if retention < MIN_RETENTION_DAYS or retention > MAX_RETENTION_DAYS:
        raise ValueError(
            f"Dias de retenção deve estar entre {MIN_RETENTION_DAYS} e {MAX_RETENTION_DAYS}."
        )

    return retention


def parse_float_range(
    value: Any,
    label: str,
    minimum: float,
    maximum: float,
    default: float,
) -> float:
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    if value in {None, ""}:
        return default

    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} deve ser um número.") from None

    if not math.isfinite(number) or number < minimum or number > maximum:
        raise ValueError(
            f"{label} deve estar entre {minimum:g} e {maximum:g}."
        )
    return number


def _is_bad_component(name: Any) -> bool:
    if not isinstance(name, str) or name in {"", ".", ".."}:
        return True
    if "\x00" in name or "/" in name or "\\" in name or ":" in name:
        return True
    if name.endswith((" ", ".")):
        return True
    if any(ord(character) < 32 for character in name):
        return True

    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }
    return name.split(".", 1)[0].upper() in reserved


def safe_child_path(root: str, name: str) -> str:
    if _is_bad_component(name):
        raise ValueError("Nome de caminho inválido.")

    root_real = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(root_real, name))

    try:
        common = os.path.commonpath([root_real, candidate])
    except ValueError:
        raise ValueError("Caminho fora do diretório permitido.") from None

    if common != root_real:
        raise ValueError("Caminho fora do diretório permitido.")

    return candidate


def safe_video_path(root: str, folder_name: str, filename: str) -> tuple[str, str]:
    if not filename.lower().endswith(".mp4"):
        raise ValueError("Extensão de vídeo não permitida.")

    # As gravações podem ficar em subpastas de data/hora dentro da câmera
    # (ex.: 2026_12_04/17/20261204_173610_00.mp4). Aceita apenas caminhos
    # relativos que continuem dentro da pasta da câmera.
    normalized = filename.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError("Caminho de vídeo inválido.")
    if any("\x00" in part for part in parts):
        raise ValueError("Caminho de vídeo inválido.")

    folder_path = safe_child_path(root, folder_name)
    if not os.path.isdir(folder_path):
        raise FileNotFoundError("Câmera não encontrada.")

    raw_file_path = os.path.join(folder_path, *parts)
    if os.path.islink(raw_file_path):
        raise ValueError("Symlinks de vídeo não são permitidos.")

    folder_real = os.path.realpath(folder_path)
    file_path = os.path.realpath(raw_file_path)
    try:
        common = os.path.commonpath([folder_real, file_path])
    except ValueError:
        raise ValueError("Caminho fora do diretório permitido.") from None
    if common != folder_real:
        raise ValueError("Caminho fora do diretório permitido.")

    if not os.path.isfile(file_path):
        raise FileNotFoundError("Vídeo não encontrado.")

    return folder_path, file_path


def _entry_is_safe_dir(entry: os.DirEntry[str], root: str) -> bool:
    try:
        if entry.is_symlink():
            target = os.path.realpath(entry.path)
            if os.path.commonpath([root, target]) != root:
                return False
        return entry.is_dir(follow_symlinks=True)
    except (OSError, ValueError):
        return False


def _list_recording_files(folder_path: str) -> list[tuple[str, str]]:
    """Lista os .mp4 da câmera, inclusive dentro de subpastas de data/hora.

    Devolve pares (caminho relativo com "/", nome do arquivo). Pastas que são
    symlinks não são percorridas para manter as gravações dentro da raiz.
    """

    recordings: list[tuple[str, str]] = []

    for current_dir, dirnames, filenames in os.walk(
        folder_path,
        topdown=True,
        followlinks=False,
    ):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not os.path.islink(os.path.join(current_dir, name))
        )

        for name in filenames:
            if not name.lower().endswith(".mp4"):
                continue

            full_path = os.path.join(current_dir, name)
            if os.path.islink(full_path):
                continue

            relative = os.path.relpath(full_path, folder_path)
            relative = relative.replace(os.sep, "/")
            recordings.append((relative, name))

    return recordings


def parse_filename(filename: str) -> str:
    """Converte YYYYMMDD_HHMMSS para DD/MM/YYYY - HH:MM:SS."""

    match = re.match(r"^(\d{8})_(\d{6})", os.path.basename(filename))
    if not match:
        return filename

    try:
        parsed = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return filename

    return parsed.strftime("%d/%m/%Y - %H:%M:%S")


@contextmanager
def cleanup_lock() -> Iterator[bool]:
    try:
        lock_handle = _open_lock_file(CLEANUP_LOCK_FILE)
    except OSError as exc:
        logger.warning("Não foi possível abrir o lock de limpeza: %s", exc)
        yield False
        return

    acquired = False
    try:
        try:
            _lock_file(lock_handle, exclusive=True, blocking=False)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                _unlock_file(lock_handle)
            except OSError:
                pass
        lock_handle.close()


_camera_scan_cache_lock = threading.Lock()
_camera_scan_cache: dict[str, tuple[float, int, float | None]] = {}
_CAMERA_SCAN_TTL_SECONDS = 20.0


def _format_bytes(value: float | int) -> str:
    """Formata bytes em uma unidade legível (ex.: 1,6 TB)."""

    number = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(number) < 1024.0 or unit == "PB":
            if unit == "B":
                return f"{int(number)} {unit}"
            text = f"{number:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
            return f"{text} {unit}"
        number /= 1024.0
    return f"{number:.1f} PB"


def _disk_usage_info(path: str | Path) -> dict[str, Any] | None:
    """Espaço do disco onde as gravações estão, sem falhar se indisponível."""

    try:
        usage = shutil.disk_usage(str(path))
    except (OSError, ValueError):
        return None

    free_percent = (usage.free / usage.total * 100.0) if usage.total else 0.0
    return {
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "free_percent": free_percent,
        "total_label": _format_bytes(usage.total),
        "used_label": _format_bytes(usage.used),
        "free_label": _format_bytes(usage.free),
    }


def _disk_warning(info: dict[str, Any] | None, system: dict[str, Any]) -> str | None:
    if not info:
        return None

    minimum_gb = float(system.get("min_free_gb", 0) or 0)
    minimum_percent = float(system.get("min_free_percent", 0) or 0)
    free_gb = info["free"] / (1024.0 ** 3)

    reasons: list[str] = []
    if minimum_gb > 0 and free_gb < minimum_gb:
        reasons.append(
            f"menos de {minimum_gb:g} GB livres ({info['free_label']} disponíveis)"
        )
    if minimum_percent > 0 and info["free_percent"] < minimum_percent:
        reasons.append(
            f"menos de {minimum_percent:g}% livres ({info['free_percent']:.1f}% disponíveis)"
        )

    if not reasons:
        return None

    return (
        "Pouco espaço em disco: " + " e ".join(reasons) + ". "
        "As gravações mais antigas podem ser apagadas automaticamente. "
        "Confira o disco ou reduza os dias de retenção."
    )


def _invalidate_camera_scan(folder_path: str | Path | None = None) -> None:
    with _camera_scan_cache_lock:
        if folder_path is None:
            _camera_scan_cache.clear()
            return
        try:
            key = os.path.realpath(str(folder_path))
        except OSError:
            key = str(folder_path)
        _camera_scan_cache.pop(key, None)


def _scan_camera_recordings(
    folder_path: str | Path,
    use_cache: bool = True,
) -> tuple[int, float | None]:
    """Conta gravações e descobre o mtime da mais recente (com cache curto)."""

    try:
        key = os.path.realpath(str(folder_path))
    except OSError:
        key = str(folder_path)

    now = time.monotonic()
    if use_cache:
        with _camera_scan_cache_lock:
            cached = _camera_scan_cache.get(key)
        if cached is not None and now - cached[0] < _CAMERA_SCAN_TTL_SECONDS:
            return cached[1], cached[2]

    count = 0
    latest: float | None = None
    for current_dir, dirnames, filenames in os.walk(
        str(folder_path),
        topdown=True,
        followlinks=False,
    ):
        dirnames[:] = [
            name
            for name in dirnames
            if not os.path.islink(os.path.join(current_dir, name))
        ]
        for name in filenames:
            if not name.lower().endswith(".mp4"):
                continue
            file_path = os.path.join(current_dir, name)
            try:
                file_stat = os.lstat(file_path)
            except OSError:
                continue
            if stat.S_ISLNK(file_stat.st_mode) or not stat.S_ISREG(file_stat.st_mode):
                continue
            count += 1
            if latest is None or file_stat.st_mtime > latest:
                latest = file_stat.st_mtime

    if use_cache:
        with _camera_scan_cache_lock:
            _camera_scan_cache[key] = (now, count, latest)
    return count, latest


def _iter_recording_files(root: str | Path) -> Iterator[str]:
    for current_dir, dirnames, filenames in os.walk(
        str(root),
        topdown=True,
        followlinks=False,
    ):
        dirnames[:] = [
            name
            for name in dirnames
            if not os.path.islink(os.path.join(current_dir, name))
        ]
        for name in filenames:
            if name.lower().endswith(".mp4"):
                yield os.path.join(current_dir, name)


def _purge_for_space(
    root: str,
    system: dict[str, Any],
    active_grace: int,
    dry_run: bool,
) -> int:
    """Apaga as gravações mais antigas quando o disco está abaixo do limite."""

    if not system.get("space_cleanup_enabled", True):
        return 0

    info = _disk_usage_info(root)
    if info is None:
        return 0

    minimum_gb = float(system.get("min_free_gb", 0) or 0)
    minimum_percent = float(system.get("min_free_percent", 0) or 0)
    if minimum_gb <= 0 and minimum_percent <= 0:
        return 0

    free_gb = info["free"] / (1024.0 ** 3)
    if free_gb >= minimum_gb and info["free_percent"] >= minimum_percent:
        return 0

    target_free = max(minimum_gb * (1024.0 ** 3), info["total"] * minimum_percent / 100.0)
    # Uma pequena folga evita ligar a limpeza de novo no minuto seguinte.
    target_free *= 1.05

    logger.warning(
        "Pouco espaço em %s: %s livres (%.1f%%). Limite: %g GB / %g%%. "
        "Buscando %s livres.",
        root,
        info["free_label"],
        info["free_percent"],
        minimum_gb,
        minimum_percent,
        _format_bytes(target_free),
    )

    candidates: list[tuple[float, str, int]] = []
    for file_path in _iter_recording_files(root):
        try:
            file_stat = os.lstat(file_path)
        except OSError:
            continue
        if stat.S_ISLNK(file_stat.st_mode) or not stat.S_ISREG(file_stat.st_mode):
            continue
        if time.time() - file_stat.st_mtime < active_grace:
            continue
        candidates.append((file_stat.st_mtime, file_path, int(file_stat.st_size)))

    candidates.sort(key=lambda item: item[0])
    current_free = float(info["free"])
    removed = 0

    for mtime, file_path, size in candidates:
        if current_free >= target_free:
            break
        if dry_run:
            logger.info(
                "[DRY-RUN] Removeria por espaço (%s): %s",
                datetime.fromtimestamp(mtime).strftime("%d/%m/%Y %H:%M:%S"),
                file_path,
            )
            removed += 1
            current_free += size
            continue
        try:
            os.remove(file_path)
            removed += 1
            current_free += size
            logger.info("Gravação removida por falta de espaço: %s", file_path)
        except OSError as exc:
            logger.warning("Falha ao remover %s por falta de espaço: %s", file_path, exc)

    if removed:
        with _camera_scan_cache_lock:
            _camera_scan_cache.clear()
    return removed


def _remove_empty_recording_dirs(root: str) -> int:
    """Remove subpastas de data/hora vazias, preservando as pastas das câmeras."""

    root_real = os.path.realpath(root)
    removed = 0
    for current_dir, _dirnames, _filenames in os.walk(
        root,
        topdown=False,
        followlinks=False,
    ):
        try:
            current_real = os.path.realpath(current_dir)
        except OSError:
            continue
        if current_real == root_real:
            continue
        # Não apaga a pasta de nível 1 (a pasta da câmera), só as subpastas.
        if os.path.dirname(current_real) == root_real:
            continue
        try:
            os.rmdir(current_dir)
            removed += 1
        except OSError:
            pass
    if removed:
        with _camera_scan_cache_lock:
            _camera_scan_cache.clear()
    return removed


def limpar_gravacoes_antigas(dry_run: bool = False) -> int:
    active_grace = _env_int("ACTIVE_FILE_GRACE_SECONDS", 600, minimum=0)

    try:
        with cleanup_lock() as acquired:
            if not acquired:
                logger.info("Outra limpeza já está em execução; ignorando esta rodada.")
                return 0

            config = load_config()
            root, root_error = check_record_root(config["system"]["record_root"])
            if root is None:
                logger.warning(
                    "Limpeza ignorada: %s",
                    root_error or "raiz de gravações não configurada",
                )
                return 0

            retention_days = max(
                MIN_RETENTION_DAYS,
                int(config["system"]["retention_days"]),
            )
            cutoff = time.time() - (retention_days * 86400)
            removed = 0
            errors = 0
            skipped = 0

            logger.info(
                "%s em %s: retenção de %d dias (corta antes de %s).",
                "Simulação de limpeza (nada será apagado)" if dry_run else "Limpeza",
                root,
                retention_days,
                datetime.fromtimestamp(cutoff).strftime("%d/%m/%Y %H:%M:%S"),
            )

            def on_walk_error(exc: OSError) -> None:
                nonlocal errors
                errors += 1
                logger.warning("Erro ao percorrer diretório na limpeza: %s", exc)

            for current_dir, dirnames, filenames in os.walk(
                root,
                topdown=True,
                onerror=on_walk_error,
                followlinks=False,
            ):
                dirnames[:] = [
                    name
                    for name in dirnames
                    if not os.path.islink(os.path.join(current_dir, name))
                ]

                for name in filenames:
                    if not name.lower().endswith(".mp4"):
                        continue

                    file_path = os.path.join(current_dir, name)

                    try:
                        file_stat = os.lstat(file_path)
                        if stat.S_ISLNK(file_stat.st_mode):
                            skipped += 1
                            continue
                        if not stat.S_ISREG(file_stat.st_mode):
                            skipped += 1
                            continue
                        if time.time() - file_stat.st_mtime < active_grace:
                            skipped += 1
                            continue
                        if file_stat.st_mtime >= cutoff:
                            continue

                        if dry_run:
                            removed += 1
                            logger.info(
                                "[DRY-RUN] Removeria (%s dias de retenção): %s",
                                retention_days,
                                file_path,
                            )
                            continue

                        os.remove(file_path)
                        removed += 1
                        logger.debug(
                            "Gravação removida (%s dias de retenção): %s",
                            retention_days,
                            file_path,
                        )
                    except OSError as exc:
                        errors += 1
                        logger.warning("Falha ao remover %s: %s", file_path, exc)

            space_removed = _purge_for_space(
                root,
                config["system"],
                active_grace,
                dry_run,
            )
            removed += space_removed
            if removed and not dry_run:
                _remove_empty_recording_dirs(root)
                _invalidate_camera_scan()

            logger.info(
                "%s concluída em %s: %d %s (%d por retenção, %d por espaço), "
                "%d erros, %d ignorados, %d dias de retenção.",
                "Simulação" if dry_run else "Limpeza",
                root,
                removed,
                "seriam removidos" if dry_run else "removidos",
                removed - space_removed,
                space_removed,
                errors,
                skipped,
                retention_days,
            )
            return removed
    except Exception:
        logger.exception("Falha inesperada durante a limpeza de gravações.")
        return 0


def start_cleanup_scheduler() -> None:
    interval = _env_int("CLEANUP_INTERVAL_SECONDS", 3600, minimum=60)

    def cleanup_loop() -> None:
        # Pequena carência para o operador abrir as configurações e conferir
        # a pasta/retenção antes da primeira limpeza automática.
        time.sleep(30)
        while True:
            try:
                limpar_gravacoes_antigas()
            except Exception:
                logger.exception("Erro no agendador de limpeza.")
            time.sleep(interval)

    thread = threading.Thread(
        target=cleanup_loop,
        name="central-cameras-cleanup",
        daemon=True,
    )
    thread.start()
    logger.info("Agendador de limpeza iniciado (intervalo de %s segundos).", interval)


def _secure_compare(value: str, expected: str) -> bool:
    return hmac.compare_digest(
        value.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    )


def _write_text_atomic(path: Path, text: str, mode: int = 0o600) -> None:
    """Grava texto em UTF-8 sem BOM de forma atômica."""

    path.parent.mkdir(parents=True, exist_ok=True)

    fd, temporary_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            os.chmod(temporary_name, mode)
        except OSError:
            pass

        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def _safe_next_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None

    candidate = value.strip()
    if (
        not candidate
        or not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or any(ord(character) < 32 for character in candidate)
        or re.search(r"%2f|%5c", candidate, re.IGNORECASE)
    ):
        return None

    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return None

    if parsed.path.rstrip("/") in {
        "",
        "/login",
        "/logout",
        "/setup",
        "/recover",
        "/conta/senha",
    }:
        return None

    return candidate[:2048]


def _check_credentials(
    username: str, password: str
) -> dict[str, str] | None:
    record = _find_auth_user(username)
    if record is None:
        return None

    if not _auth_password_matches(record, password):
        return None

    return record


def _login_retry_after(ip: str) -> int:
    now = time.monotonic()
    window = float(LOGIN_ATTEMPT_WINDOW_SECONDS)

    with _login_failures_lock:
        attempts = [
            timestamp
            for timestamp in _login_failures.get(ip, [])
            if now - timestamp < window
        ]
        if attempts:
            _login_failures[ip] = attempts
        else:
            _login_failures.pop(ip, None)

        if len(attempts) < LOGIN_MAX_ATTEMPTS:
            return 0

        return max(1, math.ceil(window - (now - attempts[0])))


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    window = float(LOGIN_ATTEMPT_WINDOW_SECONDS)

    with _login_failures_lock:
        attempts = [
            timestamp
            for timestamp in _login_failures.get(ip, [])
            if now - timestamp < window
        ]
        attempts.append(now)
        _login_failures[ip] = attempts

        if len(_login_failures) > 2048:
            for key, values in list(_login_failures.items()):
                if not values or now - values[-1] >= window:
                    _login_failures.pop(key, None)

            if len(_login_failures) > 2048:
                excess = len(_login_failures) - 2048
                oldest = sorted(
                    _login_failures.items(),
                    key=lambda item: item[1][-1] if item[1] else 0,
                )
                for key, _ in oldest[:excess]:
                    _login_failures.pop(key, None)


def _clear_login_failures(ip: str) -> None:
    with _login_failures_lock:
        _login_failures.pop(ip, None)


def _current_user() -> dict[str, str] | None:
    user = session.get("_auth_user")
    version = session.get("_auth_version")

    if not isinstance(user, str) or not isinstance(version, str):
        return None

    record = _find_auth_user(user)
    if record is None:
        return None

    if not _secure_compare(version, _auth_version(record)):
        return None

    return record


def _is_authenticated() -> bool:
    return _current_user() is not None


def _is_admin() -> bool:
    record = _current_user()
    return bool(record and record.get("role") == AUTH_ROLE_ADMIN)


def admin_required(view: Callable[..., Any]) -> Callable[..., Any]:
    """Restringe a rota ao administrador já autenticado."""

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if not _is_authenticated():
            return redirect(
                url_for("login", next=request.full_path.rstrip("?"))
            )
        if not _is_admin():
            abort(
                403,
                description=(
                    "Apenas o administrador pode acessar esta área. "
                    "Peça a ele para fazer alterações."
                ),
            )
        return view(*args, **kwargs)

    return wrapped


def get_csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = get_csrf_token
app.jinja_env.filters["filesize"] = _format_bytes


def _live_viewer_settings() -> dict[str, Any]:
    try:
        config = load_config()
        live = config.get("live_viewer") or {}
    except Exception:  # noqa: BLE001
        live = {}
    enabled = bool(live.get("enabled", True))
    base_url = str(live.get("base_url") or DEFAULT_LIVE_VIEWER_URL).rstrip("/")
    return {"enabled": enabled, "base_url": base_url}


@app.context_processor
def inject_auth_state() -> dict[str, Any]:
    record = _current_user()
    primary = _primary_admin()
    live = _live_viewer_settings()
    role = record.get("role", "") if record else ""
    return {
        "auth_configured": auth_is_configured(),
        "auth_username": (
            record["username"]
            if record
            else (primary["username"] if primary else "")
        ),
        "auth_user": record["username"] if record else None,
        "auth_role": role,
        "auth_role_label": AUTH_ROLE_LABELS.get(role, ""),
        "auth_is_admin": role == AUTH_ROLE_ADMIN,
        "auth_local_recovery": _is_local_request(),
        "network_urls": app.config.get("NETWORK_URLS", []),
        "network_enabled": app.config.get("NETWORK_ENABLED", False),
        "live_viewer_enabled": live["enabled"],
        "app_version": APP_VERSION,
    }


@app.before_request
def require_authentication() -> Response | None:
    # A tela de boas-vindas, a de primeiro acesso, a de login e a recuperação
    # local são as únicas páginas abertas. Todo o resto exige sessão autenticada.
    if request.endpoint in {"welcome", "login", "setup", "recover", "static"}:
        return None

    if not auth_is_configured():
        return redirect(url_for("setup"))

    if _is_authenticated():
        return None

    if request.method in {"GET", "HEAD"}:
        return redirect(
            url_for("login", next=request.full_path.rstrip("?"))
        )

    flash("Faça login para continuar.", "warning")
    return redirect(url_for("login"))


@app.before_request
def verify_csrf() -> None:
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return

    expected = session.get("_csrf_token", "")
    provided = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")

    if not expected or not provided or not _secure_compare(provided, expected):
        abort(400, description="Token CSRF inválido ou expirado. Recarregue a página.")


@app.after_request
def add_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        "media-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'self'; "
        "base-uri 'self'; "
        "form-action 'self'",
    )
    return response


def _render_error(status_code: int, message: str) -> tuple[str, int]:
    return render_template("error.html", code=status_code, message=message), status_code


@app.errorhandler(400)
def handle_bad_request(error: Any) -> tuple[str, int]:
    return _render_error(400, getattr(error, "description", "Requisição inválida."))


@app.errorhandler(401)
def handle_unauthorized(error: Any) -> tuple[str, int]:
    return _render_error(401, "Autenticação necessária.")


@app.errorhandler(403)
def handle_forbidden(error: Any) -> tuple[str, int]:
    return _render_error(403, getattr(error, "description", "Acesso negado."))


@app.errorhandler(404)
def handle_not_found(error: Any) -> tuple[str, int]:
    return _render_error(404, "Recurso não encontrado.")


@app.errorhandler(413)
def handle_too_large(error: Any) -> tuple[str, int]:
    return _render_error(413, "Requisição muito grande.")


@app.errorhandler(500)
def handle_internal_error(error: Any) -> tuple[str, int]:
    logger.error("Erro interno não tratado.", exc_info=True)
    return _render_error(500, "Erro interno do servidor.")


@app.errorhandler(429)
def handle_rate_limited(error: Any) -> tuple[str, int]:
    return _render_error(
        429,
        getattr(
            error,
            "description",
            "Muitas tentativas. Aguarde alguns instantes e tente novamente.",
        ),
    )


@app.errorhandler(503)
def handle_unavailable(error: Any) -> tuple[str, int]:
    return _render_error(503, "Serviço temporariamente indisponível.")


@app.route("/setup", methods=["GET", "POST"])
def setup() -> str | Response:
    """Cria a conta de acesso no primeiro uso, direto pelo navegador."""

    if auth_is_configured():
        return redirect(url_for("cameras") if _is_authenticated() else url_for("login"))

    error_message = None
    username = "admin"

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirmation = request.form.get("confirmation") or ""

        error_message = _validate_new_username(username)
        if error_message is None:
            error_message = _validate_new_password(password)
        if error_message is None and not _secure_compare(password, confirmation):
            error_message = "As senhas não coincidem."

        if error_message is None:
            record = _create_initial_admin(username, password)
            _start_session(record)
            logger.info(
                "Conta de administrador criada para %s.", record["username"]
            )
            flash(
                "Conta de administrador criada. Agora configure a pasta das "
                "gravações.",
                "success",
            )
            return redirect(url_for("config_page"))

        return (
            render_template(
                "setup.html",
                error_message=error_message,
                username=username,
            ),
            400,
        )

    return render_template("setup.html", error_message=None, username=username)


@app.route("/login", methods=["GET", "POST"])
def login() -> str | Response:
    if not auth_is_configured():
        return redirect(url_for("setup"))

    next_url = _safe_next_url(request.values.get("next"))

    if _is_authenticated():
        return redirect(next_url or url_for("cameras"))

    error_message = None
    username = ""

    if request.method == "POST":
        client_ip = request.remote_addr or "desconhecido"
        retry_after = _login_retry_after(client_ip)

        if retry_after:
            abort(
                429,
                description=(
                    "Muitas tentativas de login. "
                    f"Tente novamente em {retry_after} segundo(s)."
                ),
            )

        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        record = _check_credentials(username, password)
        if record is not None:
            _clear_login_failures(client_ip)
            _start_session(record)
            logger.info(
                "Login bem-sucedido de %s (%s).",
                record["username"],
                AUTH_ROLE_LABELS.get(record.get("role"), record.get("role")),
            )
            return redirect(next_url or url_for("cameras"))

        _record_login_failure(client_ip)
        logger.warning("Tentativa de login inválida de %s.", client_ip)
        error_message = "Usuário ou senha inválidos."
        return (
            render_template(
                "login.html",
                error_message=error_message,
                next_url=next_url or "",
                username=username[:120],
            ),
            401,
        )

    return render_template(
        "login.html",
        error_message=None,
        next_url=next_url or "",
        username="",
    )


@app.route("/recover", methods=["GET", "POST"])
def recover() -> str | Response:
    """Recuperação local de senha, sem precisar usar o terminal.

    Só funciona no próprio computador (loopback). Quem tem acesso físico à
    máquina já poderia alterar os arquivos do programa; usuários da rede não
    podem redefinir a senha.
    """

    if not auth_is_configured():
        return redirect(url_for("setup"))

    if not _is_local_request():
        abort(
            403,
            description=(
                "A recuperação de senha só pode ser feita no computador onde "
                "a Central de Câmeras está rodando."
            ),
        )

    record = _primary_admin()
    error_message = None

    if request.method == "POST":
        password = request.form.get("password") or ""
        confirmation = request.form.get("confirmation") or ""

        error_message = _validate_new_password(password)
        if error_message is None and not _secure_compare(password, confirmation):
            error_message = "As senhas não coincidem."

        if error_message is None and record is not None:
            updated = _update_auth_user_password(record["username"], password)
            if updated is None:  # pragma: no cover - proteção defensiva
                error_message = "Não foi possível atualizar a senha."
            else:
                record = updated
                _start_session(record)
                _clear_login_failures(
                    request.remote_addr or "desconhecido"
                )
                logger.info(
                    "Senha do administrador %s redefinida localmente.",
                    record["username"],
                )
                flash("Senha alterada com sucesso.", "success")
                return redirect(url_for("cameras"))

        return (
            render_template(
                "recover.html",
                error_message=error_message,
                username=record["username"] if record else "",
            ),
            400,
        )

    return render_template(
        "recover.html",
        error_message=None,
        username=record["username"] if record else "",
    )


@app.route("/conta/senha", methods=["GET", "POST"])
@admin_required
def change_password() -> str | Response:
    record = _current_user()
    if record is None:
        return redirect(url_for("login"))

    error_message = None

    if request.method == "POST":
        current = request.form.get("current_password") or ""
        password = request.form.get("password") or ""
        confirmation = request.form.get("confirmation") or ""

        if not _auth_password_matches(record, current):
            error_message = "A senha atual está incorreta."
        else:
            error_message = _validate_new_password(password)
            if error_message is None and not _secure_compare(password, confirmation):
                error_message = "As senhas não coincidem."

        if error_message is None:
            updated = _update_auth_user_password(record["username"], password)
            if updated is None:  # pragma: no cover - proteção defensiva
                error_message = "Não foi possível atualizar a senha."
            else:
                record = updated
                _start_session(record)
                logger.info("Senha alterada por %s.", record["username"])
                flash("Senha alterada com sucesso.", "success")
                return redirect(url_for("cameras"))

        return (
            render_template("password.html", error_message=error_message),
            400,
        )

    return render_template("password.html", error_message=None)


@app.route("/usuarios")
@admin_required
def users_page() -> str:
    users = sorted(
        _all_auth_users(),
        key=lambda user: (
            0 if user.get("role") == AUTH_ROLE_ADMIN else 1,
            user["username"].casefold(),
        ),
    )
    return render_template(
        "users.html",
        users=users,
        current_username=session.get("_auth_user"),
    )


@app.route("/usuarios/adicionar", methods=["POST"])
@admin_required
def add_user() -> Response:
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    confirmation = request.form.get("confirmation") or ""

    error_message = _validate_new_username(username)
    if error_message is None:
        error_message = _validate_new_password(password)
    if error_message is None and not _secure_compare(password, confirmation):
        error_message = "As senhas não coincidem."
    if error_message is None and _find_auth_user(username) is not None:
        error_message = "Já existe uma conta com esse usuário."

    if error_message is not None:
        flash(error_message, "danger")
        return redirect(url_for("users_page"))

    record = _create_auth_user(username, password)
    if record is None:
        flash("Não foi possível criar a conta.", "danger")
        return redirect(url_for("users_page"))

    logger.info("Conta de convidado criada: %s.", record["username"])
    flash(
        f"Conta '{record['username']}' criada. Ela já pode entrar como convidado.",
        "success",
    )
    return redirect(url_for("users_page"))


@app.route("/usuarios/senha", methods=["POST"])
@admin_required
def reset_user_password() -> Response:
    target = _find_auth_user((request.form.get("username") or "").strip())
    password = request.form.get("password") or ""
    confirmation = request.form.get("confirmation") or ""

    if target is None:
        flash("Usuário não encontrado.", "danger")
        return redirect(url_for("users_page"))

    if target.get("role") == AUTH_ROLE_ADMIN:
        flash(
            "Para a conta de administrador, use a opção 'Alterar senha'.",
            "warning",
        )
        return redirect(url_for("users_page"))

    error_message = _validate_new_password(password)
    if error_message is None and not _secure_compare(password, confirmation):
        error_message = "As senhas não coincidem."

    if error_message is not None:
        flash(error_message, "danger")
        return redirect(url_for("users_page"))

    updated = _update_auth_user_password(target["username"], password)
    if updated is None:
        flash("Não foi possível atualizar a senha.", "danger")
        return redirect(url_for("users_page"))

    logger.info("Senha redefinida pelo administrador para %s.", updated["username"])
    flash(
        f"Senha de '{updated['username']}' atualizada. As sessões abertas "
        "dessa conta serão encerradas.",
        "success",
    )
    return redirect(url_for("users_page"))


@app.route("/usuarios/remover", methods=["POST"])
@admin_required
def remove_user() -> Response:
    target = _find_auth_user((request.form.get("username") or "").strip())

    if target is None:
        flash("Usuário não encontrado.", "danger")
        return redirect(url_for("users_page"))

    if target.get("role") == AUTH_ROLE_ADMIN:
        flash("A conta de administrador não pode ser removida.", "warning")
        return redirect(url_for("users_page"))

    removed, error_message = _delete_auth_user(target["username"])
    if not removed:
        flash(error_message or "Não foi possível remover a conta.", "danger")
        return redirect(url_for("users_page"))

    logger.info("Conta removida: %s.", target["username"])
    flash(f"Conta '{target['username']}' removida.", "success")
    return redirect(url_for("users_page"))


@app.route("/logout", methods=["POST"])
def logout() -> Response:
    user = session.get("_auth_user")
    session.clear()

    if user:
        logger.info("Logout de %s.", user)

    flash("Sessão encerrada com sucesso.", "success")
    return redirect(url_for("login"))


@app.route("/")
def welcome() -> str | Response:
    """Tela pública de boas-vindas, antes do login."""

    if _is_authenticated():
        return redirect(url_for("cameras"))

    return render_template("welcome.html")


@app.route("/cameras")
def cameras() -> str:
    config = load_config()
    system = config["system"]
    aliases = config["cameras"]

    record_root, root_error = check_record_root(system["record_root"])
    root_warning = None
    if record_root and not os.access(record_root, os.W_OK):
        root_warning = "Sem permissão de escrita no diretório de gravações; a limpeza pode falhar."

    disk = _disk_usage_info(record_root) if record_root else None
    disk_warning = _disk_warning(disk, system)
    stale_after_hours = float(system.get("stale_after_hours", 0) or 0)

    cameras = []
    if record_root:
        try:
            with os.scandir(record_root) as entries:
                folders = [
                    entry
                    for entry in entries
                    if _entry_is_safe_dir(entry, record_root)
                ]

            for entry in sorted(
                folders,
                key=lambda item: aliases.get(item.name, item.name).lower(),
            ):
                try:
                    recording_count, latest = _scan_camera_recordings(entry.path)
                except OSError:
                    recording_count, latest = 0, None

                status = "empty"
                status_label = "Sem gravações"
                last_recording = None
                if latest is not None:
                    last_recording = datetime.fromtimestamp(latest)
                    age_hours = max(0.0, (time.time() - latest) / 3600.0)
                    if stale_after_hours > 0 and age_hours > stale_after_hours:
                        status = "stale"
                        status_label = f"Sem gravação há {age_hours:.0f} h"
                    else:
                        status = "ok"
                        status_label = "Gravando"

                cameras.append(
                    {
                        "original_name": entry.name,
                        "friendly_name": aliases.get(entry.name, entry.name),
                        "recording_count": recording_count,
                        "last_recording": last_recording,
                        "status": status,
                        "status_label": status_label,
                    }
                )
        except OSError as exc:
            logger.warning("Falha ao listar o diretório de gravações %s: %s", record_root, exc)
            root_error = "Não foi possível ler o diretório de gravações."

    return render_template(
        "index.html",
        cameras=cameras,
        retention_days=system["retention_days"],
        record_root=system["record_root"],
        root_error=root_error,
        root_warning=root_warning,
        root_configured=bool(system["record_root"].strip()),
        disk=disk,
        disk_warning=disk_warning,
    )


@app.route("/eventos")
def events_page() -> str:
    """Eventos de detecção do Live Viewer, com snapshots e filtro por câmera."""

    return render_template("events.html")


@app.route("/camera/<folder_name>")
def view_camera(folder_name: str) -> str:
    config = load_config()
    system = config["system"]
    aliases = config["cameras"]

    record_root, root_error = check_record_root(system["record_root"])
    if record_root is None:
        abort(503, description=root_error or "Diretório de gravações indisponível.")

    try:
        folder_path = safe_child_path(record_root, folder_name)
    except ValueError:
        abort(404)

    if not os.path.isdir(folder_path):
        abort(404)

    try:
        recordings = _list_recording_files(folder_path)
    except OSError as exc:
        logger.warning("Falha ao listar a câmera %s: %s", folder_path, exc)
        abort(503, description="Não foi possível ler as gravações desta câmera.")

    search = request.args.get("search", "").lower().strip()

    # Ordena por caminho relativo (mais recente primeiro) e materializa
    # apenas a página atual, evitando montar a lista completa de dicts.
    ordered = sorted(recordings, key=lambda item: item[0], reverse=True)

    page = request.args.get("page", 1, type=int)
    per_page = 12
    page = max(1, page)
    start = (page - 1) * per_page
    end = start + per_page

    total_videos = 0
    page_videos: list[dict[str, str]] = []
    for relative, display_name in ordered:
        dt = parse_filename(display_name)
        if search:
            haystack = f"{relative.lower()} {display_name.lower()} {dt.lower()}"
            if search not in haystack:
                continue
        if start <= total_videos < end:
            page_videos.append({
                "filename": relative,
                "display_name": display_name,
                "datetime": dt,
            })
        total_videos += 1

    total_pages = math.ceil(total_videos / per_page) if total_videos > 0 else 1
    if page > total_pages:
        page = total_pages
        start = (page - 1) * per_page
        end = start + per_page
        page_videos = []
        idx = 0
        for relative, display_name in ordered:
            dt = parse_filename(display_name)
            if search:
                haystack = f"{relative.lower()} {display_name.lower()} {dt.lower()}"
                if search not in haystack:
                    continue
            if start <= idx < end:
                page_videos.append({
                    "filename": relative,
                    "display_name": display_name,
                    "datetime": dt,
                })
            idx += 1

    return render_template(
        "camera.html",
        folder_name=folder_name,
        friendly_folder=aliases.get(folder_name, folder_name),
        videos=page_videos,
        total_videos=total_videos,
        page=page,
        total_pages=total_pages,
        search=search,
    )


@app.route("/video/<folder_name>/<path:filename>")
def stream_video(folder_name: str, filename: str) -> Response:
    config = load_config()
    record_root, _ = check_record_root(config["system"]["record_root"])
    if record_root is None:
        abort(404)

    try:
        _, file_path = safe_video_path(record_root, folder_name, filename)
    except (ValueError, FileNotFoundError, OSError):
        abort(404)

    try:
        return send_file(
            file_path,
            mimetype="video/mp4",
            conditional=True,
            etag=True,
            max_age=0,
        )
    except OSError:
        abort(404)


@app.route("/download/<folder_name>/<path:filename>")
def download_video(folder_name: str, filename: str) -> Response:
    """Baixa o vídeo original, útil quando o navegador não abre o codec."""

    config = load_config()
    record_root, _ = check_record_root(config["system"]["record_root"])
    if record_root is None:
        abort(404)

    try:
        _, file_path = safe_video_path(record_root, folder_name, filename)
    except (ValueError, FileNotFoundError, OSError):
        abort(404)

    try:
        return send_file(
            file_path,
            mimetype="video/mp4",
            as_attachment=True,
            download_name=os.path.basename(filename.replace("\\", "/")),
            conditional=True,
            max_age=0,
        )
    except OSError:
        abort(404)


@app.route("/delete_recording", methods=["POST"])
@admin_required
def delete_recording() -> Response:
    """Exclui uma gravação específica pela interface (somente administrador)."""

    folder_name = (request.form.get("folder_name") or "").strip()
    filename = (request.form.get("filename") or "").strip()
    search = (request.form.get("search") or "").strip()

    if _is_bad_component(folder_name) or not filename:
        abort(400, description="Gravação inválida.")

    config = load_config()
    record_root, root_error = check_record_root(config["system"]["record_root"])
    if record_root is None:
        abort(503, description=root_error or "Diretório de gravações indisponível.")

    try:
        folder_path, file_path = safe_video_path(record_root, folder_name, filename)
    except (ValueError, FileNotFoundError, OSError):
        abort(404, description="Gravação não encontrada.")

    active_grace = _env_int("ACTIVE_FILE_GRACE_SECONDS", 600, minimum=0)
    try:
        file_stat = os.lstat(file_path)
    except OSError:
        abort(404, description="Gravação não encontrada.")

    if not stat.S_ISREG(file_stat.st_mode) or stat.S_ISLNK(file_stat.st_mode):
        abort(400, description="Arquivo inválido.")

    if time.time() - file_stat.st_mtime < active_grace:
        flash(
            "Essa gravação foi modificada há menos de 10 minutos e ainda pode "
            "estar sendo finalizada. Tente novamente mais tarde.",
            "warning",
        )
        return redirect(url_for("view_camera", folder_name=folder_name, search=search))

    try:
        os.remove(file_path)
    except OSError as exc:
        logger.warning("Falha ao excluir gravação %s: %s", file_path, exc)
        flash("Não foi possível excluir a gravação.", "danger")
        return redirect(url_for("view_camera", folder_name=folder_name, search=search))

    _remove_empty_recording_dirs(record_root)
    _invalidate_camera_scan(folder_path)
    logger.info("Gravação excluída pelo administrador: %s", file_path)
    flash("Gravação excluída.", "success")
    return redirect(url_for("view_camera", folder_name=folder_name, search=search))


def _browse_roots() -> list[dict[str, str]]:
    """Lista as unidades/raízes exibidas ao abrir o seletor de pastas."""

    roots: list[dict[str, str]] = []

    def add(name: str, path: Path) -> None:
        try:
            if not path.is_dir():
                return
        except OSError:
            return

        entry = {"name": name, "path": str(path)}
        if entry not in roots:
            roots.append(entry)

    if os.name == "nt":
        for letter in string.ascii_uppercase:
            add(f"{letter}:", Path(f"{letter}:\\"))
        return roots

    add("Raiz do sistema (/)", Path("/"))
    add("Minha pasta pessoal", Path.home())
    for mount in (Path("/media"), Path("/mnt"), Path("/run/media")):
        add(str(mount), mount)
    return roots


@app.route("/browse_folders")
@admin_required
def browse_folders() -> Response | tuple[Response, int]:
    """Lista pastas do computador para o seletor da tela de configurações."""

    raw_path = (request.args.get("path") or "").strip()
    roots = _browse_roots()

    if not raw_path:
        return jsonify(
            {
                "path": "",
                "parent": None,
                "roots": roots,
                "entries": roots,
                "is_root_list": True,
            }
        )

    candidate = Path(os.path.expanduser(raw_path))
    if not candidate.is_absolute():
        return jsonify({"error": "O caminho precisa ser absoluto."}), 400

    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return jsonify({"error": "Pasta não encontrada ou sem acesso."}), 404

    if not resolved.is_dir():
        return jsonify({"error": "O caminho informado não é uma pasta."}), 400

    if not os.access(resolved, os.R_OK | os.X_OK):
        return jsonify({"error": "Sem permissão para abrir esta pasta."}), 403

    entries: list[dict[str, str]] = []
    try:
        with os.scandir(resolved) as iterator:
            for entry in iterator:
                try:
                    if entry.is_dir(follow_symlinks=True):
                        entries.append(
                            {"name": entry.name, "path": entry.path}
                        )
                except OSError:
                    continue
    except OSError:
        return jsonify({"error": "Não foi possível ler esta pasta."}), 403

    entries.sort(key=lambda item: item["name"].casefold())

    parent = None
    try:
        if resolved.parent != resolved:
            parent = str(resolved.parent)
    except OSError:
        parent = None

    return jsonify(
        {
            "path": str(resolved),
            "parent": parent,
            "roots": roots,
            "entries": entries,
            "is_root_list": False,
        }
    )


@app.route("/config", methods=["GET", "POST"])
@admin_required
def config_page() -> str | Response:
    config = load_config()
    system = config["system"]
    live = config.get("live_viewer") or {
        "enabled": True,
        "base_url": DEFAULT_LIVE_VIEWER_URL,
        "auto_start": True,
        "viewer_dir": "",
    }

    def form_config(**overrides: Any) -> dict[str, Any]:
        values: dict[str, Any] = {
            "record_root": system["record_root"],
            "retention_days": system["retention_days"],
            "min_free_gb": system.get("min_free_gb", DEFAULT_MIN_FREE_GB),
            "min_free_percent": system.get(
                "min_free_percent", DEFAULT_MIN_FREE_PERCENT
            ),
            "space_cleanup_enabled": bool(
                system.get("space_cleanup_enabled", True)
            ),
            "stale_after_hours": system.get(
                "stale_after_hours", DEFAULT_STALE_AFTER_HOURS
            ),
            "live_viewer_enabled": bool(live.get("enabled", True)),
            "live_viewer_base_url": str(live.get("base_url") or DEFAULT_LIVE_VIEWER_URL),
            "live_viewer_auto_start": bool(live.get("auto_start", True)),
            "live_viewer_viewer_dir": str(live.get("viewer_dir") or ""),
            "live_viewer_detected_dir": str(
                _find_viewer_dir(str(live.get("viewer_dir") or "")) or ""
            ),
        }
        values.update(overrides)
        return values

    if request.method == "POST":
        raw_root = request.form.get("record_root", "") or ""
        raw_retention = request.form.get("retention_days", "") or ""
        raw_min_free_gb = request.form.get("min_free_gb", "") or ""
        raw_min_free_percent = request.form.get("min_free_percent", "") or ""
        raw_stale_after_hours = request.form.get("stale_after_hours", "") or ""
        space_cleanup_enabled = request.form.get("space_cleanup_enabled") == "on"
        live_enabled = request.form.get("live_viewer_enabled") == "on"
        live_auto_start = request.form.get("live_viewer_auto_start") == "on"
        raw_viewer_dir = (request.form.get("live_viewer_viewer_dir", "") or "").strip()
        raw_live_url = (request.form.get("live_viewer_base_url", "") or "").strip().rstrip("/")

        form_values = {
            "record_root": raw_root,
            "retention_days": raw_retention,
            "min_free_gb": raw_min_free_gb,
            "min_free_percent": raw_min_free_percent,
            "space_cleanup_enabled": space_cleanup_enabled,
            "stale_after_hours": raw_stale_after_hours,
            "live_viewer_enabled": live_enabled,
            "live_viewer_auto_start": live_auto_start,
            "live_viewer_base_url": raw_live_url or DEFAULT_LIVE_VIEWER_URL,
            "live_viewer_viewer_dir": raw_viewer_dir,
        }

        def render_error(message: str) -> tuple[str, int]:
            return (
                render_template(
                    "config.html",
                    config=form_config(**form_values),
                    error_message=message,
                    record_root_error=None,
                    record_root_warning=None,
                ),
                400,
            )

        try:
            record_root = validate_record_root(raw_root)
            retention_days = parse_retention(raw_retention)
            min_free_gb = parse_float_range(
                raw_min_free_gb,
                "Espaço livre mínimo (GB)",
                0.0,
                1_000_000.0,
                DEFAULT_MIN_FREE_GB,
            )
            min_free_percent = parse_float_range(
                raw_min_free_percent,
                "Percentual livre mínimo",
                0.0,
                99.0,
                DEFAULT_MIN_FREE_PERCENT,
            )
            stale_after_hours = parse_float_range(
                raw_stale_after_hours,
                "Horas sem gravação para alertar",
                0.0,
                24.0 * 365.0,
                DEFAULT_STALE_AFTER_HOURS,
            )
        except ValueError as exc:
            return render_error(str(exc))

        if raw_live_url:
            parsed_live = urlsplit(raw_live_url)
            if parsed_live.scheme not in {"http", "https"} or not parsed_live.netloc:
                return render_error(
                    "URL do visualizador ao vivo inválida. Use http:// ou https://"
                )
        else:
            raw_live_url = DEFAULT_LIVE_VIEWER_URL

        if raw_viewer_dir:
            viewer_path = Path(os.path.expanduser(raw_viewer_dir))
            try:
                viewer_path = viewer_path.resolve()
            except OSError:
                pass
            if not (viewer_path / "app.py").is_file():
                return render_error(
                    "Pasta do Live Viewer inválida: app.py não encontrado em "
                    f"{viewer_path}."
                )
            raw_viewer_dir = str(viewer_path)

        def mutate(current: dict[str, Any]) -> None:
            current["system"]["record_root"] = record_root
            current["system"]["retention_days"] = retention_days
            current["system"]["min_free_gb"] = min_free_gb
            current["system"]["min_free_percent"] = min_free_percent
            current["system"]["space_cleanup_enabled"] = space_cleanup_enabled
            current["system"]["stale_after_hours"] = stale_after_hours
            current.setdefault("live_viewer", {})
            current["live_viewer"]["enabled"] = live_enabled
            current["live_viewer"]["base_url"] = raw_live_url
            current["live_viewer"]["auto_start"] = live_auto_start
            current["live_viewer"]["viewer_dir"] = raw_viewer_dir

        update_config(mutate)
        logger.info(
            "Configuração atualizada: record_root=%s, retention_days=%s, "
            "min_free_gb=%s, min_free_percent=%s, space_cleanup=%s, "
            "stale_after_hours=%s, live_viewer_enabled=%s, "
            "live_viewer_auto_start=%s",
            record_root,
            retention_days,
            min_free_gb,
            min_free_percent,
            space_cleanup_enabled,
            stale_after_hours,
            live_enabled,
            live_auto_start,
        )
        threading.Thread(
            target=_reconcile_live_viewer,
            name="live-viewer-reconcile",
            daemon=True,
        ).start()
        flash("Configuração salva com sucesso.", "success")
        return redirect(url_for("cameras"))

    record_root_path, root_error = check_record_root(system["record_root"])
    root_warning = None
    if record_root_path and not os.access(record_root_path, os.W_OK):
        root_warning = "Sem permissão de escrita no diretório de gravações; a limpeza pode falhar."

    disk = _disk_usage_info(record_root_path) if record_root_path else None
    disk_warning = _disk_warning(disk, system)

    return render_template(
        "config.html",
        config=form_config(),
        record_root_error=root_error,
        record_root_warning=root_warning,
        disk=disk,
        disk_warning=disk_warning,
        error_message=None,
    )


@app.route("/rename_folder", methods=["POST"])
@admin_required
def rename_folder() -> Response:
    folder_name = (request.form.get("folder_name") or "").strip()
    new_friendly = (request.form.get("new_name") or "").strip()

    if _is_bad_component(folder_name):
        abort(400, description="Nome de câmera inválido.")

    if not new_friendly:
        abort(400, description="O novo nome amigável não pode ficar vazio.")

    if len(new_friendly) > MAX_ALIAS_LENGTH:
        abort(400, description="O novo nome amigável é muito longo.")

    config = load_config()
    record_root, root_error = check_record_root(config["system"]["record_root"])
    if record_root is None:
        abort(503, description=root_error or "Diretório de gravações indisponível.")

    try:
        folder_path = safe_child_path(record_root, folder_name)
    except ValueError:
        abort(400, description="Nome de câmera inválido.")

    if not os.path.isdir(folder_path):
        abort(404, description="Câmera não encontrada.")

    def mutate(current: dict[str, Any]) -> None:
        current["cameras"][folder_name] = new_friendly

    update_config(mutate)
    logger.info("Alias atualizado: %s -> %s", folder_name, new_friendly)
    flash("Nome da câmera atualizado.", "success")
    return redirect(url_for("cameras"))


# ---------------------------------------------------------------------------
# Integração: LYSec Play | Live Viewer (sidecar RTSP->HLS)
# ---------------------------------------------------------------------------

_LIVE_PROXY_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


def _proxy_live_viewer(subpath: str = "") -> Response:
    live = _live_viewer_settings()
    if not live["enabled"]:
        abort(404)

    upstream_base = live["base_url"]
    path = "/" + subpath.lstrip("/")
    if subpath == "":
        path = "/"
    # Preserva query string
    qs = request.query_string.decode("utf-8", errors="ignore")
    upstream_url = upstream_base + path + (("?" + qs) if qs else "")

    data = None
    if request.method in {"POST", "PUT", "PATCH"}:
        data = request.get_data(cache=False)

    headers = {}
    for key, value in request.headers.items():
        lk = key.lower()
        if lk in _LIVE_PROXY_HOP_BY_HOP:
            continue
        if lk == "accept-encoding":
            # Evita gzip/br que exigiriam descompressão/re-escrita
            headers[key] = "identity"
            continue
        headers[key] = value
    headers["X-Forwarded-Prefix"] = "/ao-vivo"
    headers["X-Forwarded-Host"] = request.host
    headers["X-Forwarded-Proto"] = request.scheme

    upstream_parsed = urlsplit(upstream_base)

    def rewrite_location(value: str) -> str:
        value = value.strip()
        if value.startswith("/"):
            if value == "/ao-vivo" or value.startswith("/ao-vivo/"):
                return value
            return "/ao-vivo" + value
        parsed = urlsplit(value)
        if (
            parsed.scheme == upstream_parsed.scheme
            and parsed.netloc == upstream_parsed.netloc
        ):
            target = "/ao-vivo" + (parsed.path or "/")
            if parsed.query:
                target += "?" + parsed.query
            return target
        return value

    req = urllib.request.Request(upstream_url, data=data, headers=headers, method=request.method)

    try:
        upstream = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as exc:
        body = exc.read() or b""
        resp = Response(body, status=exc.code)
        for key, value in exc.headers.items():
            if key.lower() in _LIVE_PROXY_HOP_BY_HOP:
                continue
            if key.lower() == "location":
                value = rewrite_location(value)
            resp.headers[key] = value
        return resp
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Live viewer indisponível (%s): %s", upstream_url, exc)
        abort(503, description="Visualizador ao vivo indisponível. Verifique se o LYSec Play | Live Viewer está em execução.")

    status = getattr(upstream, "status", 200)

    passthrough = {}
    excluded = _LIVE_PROXY_HOP_BY_HOP | {"content-encoding", "content-length"}
    for key, value in upstream.headers.items():
        if key.lower() in excluded:
            continue
        if key.lower() == "location":
            value = rewrite_location(value)
        passthrough[key] = value

    content_type = str(upstream.headers.get("Content-Type") or "").lower()

    # Injeta CSRF para os POSTs do viewer funcionarem pelo proxy do Central,
    # e esconde controles de edição para convidados (autorização real é server-side).
    if request.method == "GET" and content_type.startswith("text/html"):
        try:
            body = upstream.read()
        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass

        text = body.decode("utf-8", errors="replace")
        token = get_csrf_token()
        inject = (
            f'<meta name="csrf-token" content="{token}">'
            f'<script>window.__LYSEC_CSRF__={json.dumps(token)};</script>'
        )
        if not _is_admin():
            inject += (
                "<style>"
                "#add-camera-btn,#ai-settings-btn,"
                ".settings-gear,"
                ".ai-toggle,"
                '[data-role="rename"],'
                '[data-role="remove"],'
                '[data-role="retry"]'
                "{display:none !important;}"
                "</style>"
            )
        if "</head>" in text:
            text = text.replace("</head>", inject + "</head>", 1)
        else:
            text = inject + text

        resp = Response(text, status=status, headers=passthrough)
        resp.headers.pop("Content-Length", None)
        return resp

    def generate():
        try:
            while True:
                chunk = upstream.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                upstream.close()
            except Exception:  # noqa: BLE001
                pass

    resp = Response(generate(), status=status, headers=passthrough)
    resp.headers.pop("Content-Length", None)
    return resp


@app.route("/ao-vivo", defaults={"subpath": ""}, methods=["GET", "POST"])
@app.route("/ao-vivo/", defaults={"subpath": ""}, methods=["GET", "POST"])
@app.route("/ao-vivo/<path:subpath>", methods=["GET", "POST"])
def live_viewer_proxy(subpath: str) -> Response:
    if not _is_admin():
        if request.method not in {"GET", "HEAD"}:
            abort(
                403,
                description=(
                    "Apenas o administrador pode alterar as câmeras ao vivo."
                ),
            )
        # A ficha completa da câmera inclui a senha salva e as configurações
        # de IA/notificação podem conter tokens; só o administrador pode vê-las
        # (o player usa /api/status, que não expõe segredo).
        if re.fullmatch(
            r"api/(?:cameras/[^/]+|detection/config|notifications/config)/?",
            subpath.strip("/"),
        ):
            abort(
                403,
                description=(
                    "Apenas o administrador pode ver as configurações "
                    "das câmeras, da IA e das notificações."
                ),
            )
    return _proxy_live_viewer(subpath)


def _find_available_port(host: str, preferred: int, attempts: int = 20) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET

    for port in range(preferred, min(65535, preferred + attempts) + 1):
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            # Um restart imediato deixa conexões em TIME_WAIT na porta antiga.
            # Sem SO_REUSEADDR o teste considera a porta ocupada e o painel
            # sobe em 5001 sem necessidade.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, port))
            except OSError:
                continue
            return port

    raise OSError(
        f"Nenhuma porta livre encontrada entre {preferred} e "
        f"{min(65535, preferred + attempts)}."
    )


# ---------------------------------------------------------------------------
# Supervisor do LYSec Play | Live Viewer (serviço complementar)
# ---------------------------------------------------------------------------

_LIVE_VIEWER_START_TIMEOUT = 25.0
_live_viewer_process: subprocess.Popen | None = None
_live_viewer_log_handle = None
_live_viewer_control_lock = threading.RLock()
_live_viewer_watchdog_stop = threading.Event()


def _live_viewer_health(base_url: str, timeout: float = 1.0) -> bool:
    """Verifica se o viewer responde, sem passar por proxies do sistema."""
    url = base_url.rstrip("/") + "/healthz"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return 200 <= getattr(response, "status", 200) < 300
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _live_viewer_local_endpoint(base_url: str) -> tuple[str, int] | None:
    """Retorna (host, porta) quando o viewer pode ser gerenciado localmente."""
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http":
        if parsed.scheme == "https":
            logger.warning(
                "live_viewer.base_url usa https; o início automático local "
                "não é suportado. Inicie o viewer manualmente."
            )
        return None
    host = (parsed.hostname or "").strip().lower()
    if host not in {"127.0.0.1", "localhost"}:
        return None
    if parsed.path not in {"", "/"}:
        logger.warning(
            "live_viewer.base_url tem caminho %r; o início automático local "
            "não é suportado.",
            parsed.path,
        )
        return None
    return "127.0.0.1", port or 80


def _viewer_dir_candidates(configured: str = "") -> list[Path]:
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(os.path.expanduser(configured)))
    env_dir = os.environ.get("LIVE_VIEWER_DIR", "").strip()
    if env_dir:
        candidates.append(Path(os.path.expanduser(env_dir)))
    candidates.extend(
        [
            APP_DIR / "live_viewer",
            RESOURCE_DIR / "live_viewer",
            APP_DIR.parent / "yoosee_viewer",
            Path.cwd() / "yoosee_viewer",
        ]
    )

    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        unique.append(resolved)
    return unique


def _is_viewer_dir(candidate: Path) -> bool:
    return (candidate / "app.py").is_file() and (
        candidate / "camera_manager.py"
    ).is_file()


def _find_viewer_dir(configured: str = "") -> Path | None:
    if configured:
        try:
            candidate = Path(os.path.expanduser(configured)).resolve()
        except OSError:
            candidate = Path(os.path.expanduser(configured))
        return candidate if _is_viewer_dir(candidate) else None

    for candidate in _viewer_dir_candidates():
        if _is_viewer_dir(candidate):
            return candidate
    return None


def _viewer_python() -> str | None:
    override = os.environ.get("LIVE_VIEWER_PYTHON", "").strip()
    if override:
        return override
    if not FROZEN:
        return sys.executable
    return shutil.which("python3") or shutil.which("python")


def _bundled_ffmpeg() -> str | None:
    """Procura um FFmpeg junto ao executável/pacote antes de usar o PATH."""
    exe_names = ("ffmpeg.exe", "ffmpeg") if os.name == "nt" else ("ffmpeg", "ffmpeg.exe")
    candidates: list[Path] = []
    for base in (APP_DIR, RESOURCE_DIR):
        for folder in ("bin", "vendor/ffmpeg", "ffmpeg"):
            for exe_name in exe_names:
                candidates.append(base / folder / exe_name)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _run_live_viewer(argv: list[str]) -> int:
    """Executa o Live Viewer no mesmo processo (usado pelo executável único)."""
    import runpy

    live = {}
    try:
        live = load_config().get("live_viewer") or {}
    except Exception:  # noqa: BLE001
        live = {}

    viewer_dir = _find_viewer_dir(str(live.get("viewer_dir") or ""))
    if viewer_dir is None:
        print(
            "Pasta do Live Viewer não encontrada no pacote (live_viewer/app.py).",
            file=sys.stderr,
        )
        return 2

    data_dir = _viewer_data_dir(viewer_dir)
    os.environ.setdefault("LYSEC_VIEWER_DATA", str(data_dir))
    bundled = _bundled_ffmpeg()
    if bundled:
        os.environ.setdefault("LYSEC_FFMPEG", bundled)

    viewer_app = viewer_dir / "app.py"
    if not viewer_app.is_file():
        print(f"Live Viewer não encontrado em {viewer_app}.", file=sys.stderr)
        return 2

    sys.path.insert(0, str(viewer_dir))
    saved_argv = sys.argv
    sys.argv = [str(viewer_app), *argv]
    try:
        runpy.run_path(str(viewer_app), run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    finally:
        sys.argv = saved_argv
    return 0


def _viewer_data_dir(viewer_dir: Path) -> Path:
    """Pasta gravável do viewer (config, senhas, streams, logs, eventos)."""
    env = os.environ.get("LYSEC_VIEWER_DATA", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if FROZEN:
        return (DATA_DIR / "live_viewer").resolve()
    # Em desenvolvimento, mantém tudo dentro de live_viewer/ como antes.
    return viewer_dir.resolve()


def _ensure_viewer_data(viewer_dir: Path, data_dir: Path) -> None:
    """Cria a pasta de dados e um config inicial sem câmeras, se necessário."""
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "config.json"
    if config_path.exists():
        return
    example = viewer_dir / "config.example.json"
    try:
        if example.is_file():
            shutil.copyfile(example, config_path)
        else:
            config_path.write_text(
                '{\n  "server": {"host": "127.0.0.1", "port": 8088},\n'
                '  "cameras": []\n}\n',
                encoding="utf-8",
            )
        logger.info("Configuração inicial do Live Viewer criada em %s", config_path)
    except OSError as exc:
        logger.warning("Não foi possível criar %s: %s", config_path, exc)


def _open_viewer_log(data_dir: Path):
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "central_sidecar.log"
    fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    return log_path, os.fdopen(fd, "ab", buffering=0)


def _terminate_live_viewer_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    logger.info("Encerrando LYSec Play | Live Viewer (pid=%s)...", proc.pid)
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, OSError):
        return

    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass

    logger.warning("Live Viewer não encerrou em 10s; forçando encerramento.")
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, OSError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _stop_live_viewer() -> None:
    global _live_viewer_process, _live_viewer_log_handle

    with _live_viewer_control_lock:
        proc = _live_viewer_process
        _live_viewer_process = None
        if proc is not None:
            _terminate_live_viewer_process(proc)
        if _live_viewer_log_handle is not None:
            try:
                _live_viewer_log_handle.close()
            except OSError:
                pass
            _live_viewer_log_handle = None


def _ensure_live_viewer() -> bool:
    """Sobe o viewer local quando necessário; True se ele estiver saudável."""
    global _live_viewer_process, _live_viewer_log_handle

    if os.environ.get("DISABLE_LIVE_VIEWER_AUTOSTART", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        logger.info(
            "Início automático do Live Viewer desativado por variável de ambiente."
        )
        return False

    live = load_config().get("live_viewer") or {}
    if not live.get("enabled", True) or not live.get("auto_start", True):
        return False

    base_url = str(live.get("base_url") or DEFAULT_LIVE_VIEWER_URL)
    if _live_viewer_health(base_url):
        logger.info("LYSec Play | Live Viewer já está em execução em %s.", base_url)
        return True

    endpoint = _live_viewer_local_endpoint(base_url)
    if endpoint is None:
        logger.warning(
            "Live Viewer configurado em %s não é um serviço local gerenciável; "
            "inicie-o manualmente.",
            base_url,
        )
        return False
    host, port = endpoint

    viewer_dir = _find_viewer_dir(str(live.get("viewer_dir") or ""))
    if viewer_dir is None:
        logger.warning(
            "Pasta do Live Viewer não encontrada. Defina live_viewer.viewer_dir, "
            "a variável LIVE_VIEWER_DIR ou mantenha a pasta 'live_viewer' dentro "
            "do Central (%s).",
            APP_DIR / "live_viewer",
        )
        return False

    data_dir = _viewer_data_dir(viewer_dir)
    try:
        _ensure_viewer_data(viewer_dir, data_dir)
    except OSError as exc:
        logger.warning("Não foi possível preparar a pasta do Live Viewer: %s", exc)
        return False

    # Em modo empacotado não dependemos de um Python instalado: o próprio
    # executável roda o viewer com --live-viewer.
    if FROZEN:
        runner = [sys.executable, "--live-viewer"]
    else:
        python = _viewer_python()
        if not python:
            logger.warning(
                "Não encontrei um interpretador Python para iniciar o Live Viewer. "
                "Defina LIVE_VIEWER_PYTHON."
            )
            return False
        runner = [python, str(viewer_dir / "app.py")]
    command = [
        *runner,
        "--config",
        str(data_dir / "config.json"),
        "--secrets",
        str(data_dir / "secrets.json"),
        "--host",
        host,
        "--port",
        str(port),
    ]
    try:
        log_path, log_handle = _open_viewer_log(data_dir)
    except OSError as exc:
        logger.warning("Não foi possível abrir o log do Live Viewer: %s", exc)
        return False

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["LIVE_VIEWER_PARENT_PID"] = str(os.getpid())
    env["LYSEC_VIEWER_DATA"] = str(data_dir)
    bundled_ffmpeg = _bundled_ffmpeg()
    if bundled_ffmpeg and not env.get("LYSEC_FFMPEG"):
        env["LYSEC_FFMPEG"] = bundled_ffmpeg
    kwargs: dict[str, Any] = {
        "cwd": str(viewer_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": log_handle,
        "stderr": subprocess.STDOUT,
        "env": env,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    with _live_viewer_control_lock:
        current = _live_viewer_process
        if current is not None and current.poll() is None:
            log_handle.close()
            return _live_viewer_health(base_url)
        try:
            proc = subprocess.Popen(command, **kwargs)
        except OSError as exc:
            log_handle.close()
            logger.warning("Não foi possível iniciar o Live Viewer: %s", exc)
            return False
        _live_viewer_process = proc
        _live_viewer_log_handle = log_handle

    logger.info(
        "LYSec Play | Live Viewer iniciado automaticamente (pid=%s): %s",
        proc.pid,
        base_url,
    )

    deadline = time.monotonic() + _LIVE_VIEWER_START_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            logger.warning(
                "Live Viewer encerrou durante a inicialização (código %s). "
                "Consulte %s.",
                proc.returncode,
                log_path,
            )
            _stop_live_viewer()
            return False
        if _live_viewer_health(base_url, timeout=0.8):
            logger.info("Live Viewer pronto em %s.", base_url)
            return True
        time.sleep(0.4)

    logger.warning(
        "Live Viewer ainda não respondeu após %.0fs; o Central continuará "
        "funcionando. Consulte %s.",
        _LIVE_VIEWER_START_TIMEOUT,
        log_path,
    )
    return False


def _reconcile_live_viewer() -> None:
    """Aplica mudanças de configuração do viewer sem reiniciar o Central."""
    with _live_viewer_control_lock:
        try:
            live = load_config().get("live_viewer") or {}
        except Exception:  # noqa: BLE001
            logger.exception("Falha ao recarregar a configuração do Live Viewer.")
            return

        if not live.get("enabled", True) or not live.get("auto_start", True):
            _stop_live_viewer()
            return

        base_url = str(live.get("base_url") or DEFAULT_LIVE_VIEWER_URL)
        if _live_viewer_health(base_url):
            return

        current = _live_viewer_process
        if current is not None and current.poll() is None:
            _stop_live_viewer()
        _ensure_live_viewer()


def _live_viewer_watchdog() -> None:
    """Recoloca o viewer no ar se ele cair (com intervalo mínimo entre tentativas)."""
    next_attempt = 0.0
    while not _live_viewer_watchdog_stop.wait(5.0):
        try:
            live = load_config().get("live_viewer") or {}
        except Exception:  # noqa: BLE001
            continue
        if not live.get("enabled", True) or not live.get("auto_start", True):
            continue
        base_url = str(live.get("base_url") or DEFAULT_LIVE_VIEWER_URL)
        if _live_viewer_local_endpoint(base_url) is None:
            continue
        if _live_viewer_health(base_url, timeout=1.0):
            continue
        now = time.monotonic()
        if now < next_attempt:
            continue
        next_attempt = now + 15.0
        logger.warning("Live Viewer não respondeu; tentando reiniciar.")
        _reconcile_live_viewer()


def _run_waitress(application, host: str, port: int) -> None:
    """Serve com Waitress e encerra o sidecar também em SIGINT/SIGTERM."""
    from waitress import create_server

    server = create_server(
        application,
        host=host,
        port=port,
        threads=_env_int("SERVER_THREADS", 8, minimum=2, maximum=64),
        ident="CentralCameras",
    )
    closing = threading.Event()
    installed: dict[int, Any] = {}

    def shutdown(signum, _frame) -> None:
        if closing.is_set():
            raise KeyboardInterrupt
        closing.set()
        logger.info("Recebido sinal %s; encerrando o Central...", signum)
        # O sinal chega na thread principal, que está dentro de server.run().
        # Waitress trata KeyboardInterrupt e encerra o loop com segurança.
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            installed[sig] = signal.signal(sig, shutdown)
        except (ValueError, OSError):
            pass

    try:
        server.run()
    finally:
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass
        for sig, previous in installed.items():
            try:
                signal.signal(sig, previous or signal.SIG_DFL)
            except (ValueError, OSError):
                pass


atexit.register(_stop_live_viewer)


def _browser_url(host: str, port: int) -> str:
    display_host = "127.0.0.1" if host in {"", "0.0.0.0", "::"} else host
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    return f"http://{display_host}:{port}/"


def _local_ipv4_addresses() -> list[str]:
    """Descobre os IPv4 desta máquina na rede local, sem depender de DNS."""

    addresses: set[str] = set()

    # Truque do socket UDP: não envia pacotes, apenas descobre a interface
    # usada para chegar à internet (funciona mesmo sem internet disponível).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.settimeout(0.5)
            probe.connect(("8.8.8.8", 80))
            addresses.add(probe.getsockname()[0])
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM
        ):
            addresses.add(info[4][0])
    except OSError:
        pass

    valid: list[str] = []
    for address in addresses:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.version != 4 or parsed.is_loopback or parsed.is_link_local:
            continue
        valid.append(str(parsed))

    # IPv4 privados (192.168.x.x, 10.x.x.x, 172.16-31.x.x) primeiro.
    def sort_key(value: str) -> tuple[int, tuple[int, ...]]:
        address = ipaddress.ip_address(value)
        return (0 if address.is_private else 1, tuple(int(part) for part in value.split(".")))

    return sorted(set(valid), key=sort_key)


def _network_urls(host: str, port: int) -> list[str]:
    if host in {"", "0.0.0.0", "::"}:
        ips = _local_ipv4_addresses()
    elif host.startswith("127.") or host == "localhost":
        ips = []
    else:
        ips = [host]

    urls: list[str] = []
    for address in ips:
        if ":" in address:
            address = f"[{address}]"
        urls.append(f"http://{address}:{port}/")
    return urls


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        logger.warning("Não foi possível abrir o navegador automaticamente.")


def _open_browser_when_ready(url: str, timeout: float = 45.0) -> None:
    """Abre o navegador só quando o servidor começa a responder."""

    parsed = urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    port = parsed.port or 80

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                _open_browser(url)
                return
        except OSError:
            time.sleep(0.5)

    logger.warning(
        "O servidor não respondeu em %s; abra o endereço manualmente no navegador.",
        url,
    )


def _pause_if_frozen() -> None:
    if not FROZEN:
        return
    try:
        input("\nPressione Enter para fechar...")
    except (EOFError, OSError):
        pass


def _read_redirected_line() -> str:
    """Lê uma linha do stdin redirecionado tentando UTF-8 e depois o locale."""

    if sys.stdin is None:
        return ""

    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        try:
            raw = buffer.readline()
        except (OSError, ValueError):
            return ""

        if not raw:
            return ""

        encodings = ["utf-8"]
        fallback = locale.getpreferredencoding(False)
        if fallback and fallback.lower() not in {"utf-8", "utf8"}:
            encodings.append(fallback)

        for encoding in encodings:
            try:
                return raw.decode(encoding).rstrip("\r\n")
            except (UnicodeDecodeError, LookupError):
                continue

        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    try:
        return sys.stdin.readline().rstrip("\r\n")
    except (EOFError, OSError):
        return ""


def _prompt_line(prompt: str, secret: bool = False) -> str:
    """Lê uma linha do usuário sem travar quando o stdin está redirecionado.

    O getpass do Windows usa a API do console e trava se a entrada vier de um
    pipe (script, CI, redirecionamento). Nesse caso lemos direto do stdin.
    """

    if sys.stdin is not None and not sys.stdin.isatty():
        return _read_redirected_line()

    if secret:
        try:
            return getpass.getpass(prompt)
        except (EOFError, OSError):
            pass

    try:
        return input(prompt)
    except (EOFError, OSError):
        return ""


def cmd_set_password() -> int:
    """Recuperação opcional por terminal: cria/atualiza a conta de acesso.

    O caminho normal é pela tela de primeiro acesso no navegador. Este comando
    serve apenas como alternativa para quem não consegue abrir a interface.
    Se o usuário informado já existir, mantém o papel atual; se for novo, cria
    um administrador.
    """

    current = _primary_admin()
    default_user = current["username"] if current else "admin"

    print("=== Configuração de acesso da Central de Câmeras ===")
    print(f"Arquivo: {AUTH_FILE}")
    print(f"Pressione Enter para usar o usuário atual ({default_user}).\n")

    username = _prompt_line(f"Usuário [{default_user}]: ").strip() or default_user
    error = _validate_new_username(username)
    if error:
        print(error, file=sys.stderr)
        return 1

    password = _prompt_line(
        f"Nova senha (mínimo {AUTH_MIN_PASSWORD_LENGTH} caracteres): ",
        secret=True,
    )
    error = _validate_new_password(password)
    if error:
        print(error, file=sys.stderr)
        return 1

    confirmation = _prompt_line("Confirme a senha: ", secret=True)
    if not _secure_compare(password, confirmation):
        print("As senhas não coincidem.", file=sys.stderr)
        return 1

    try:
        existing = _find_auth_user(username)
        if existing is not None:
            record = _update_auth_user_password(existing["username"], password)
            if record is None:
                print("Não foi possível atualizar a senha.", file=sys.stderr)
                return 1
        else:
            record = _create_auth_user(
                username, password, role=AUTH_ROLE_ADMIN
            )
            if record is None:
                print("Não foi possível criar a conta.", file=sys.stderr)
                return 1
    except OSError as exc:
        print(f"Não foi possível gravar {AUTH_FILE}: {exc}", file=sys.stderr)
        return 1

    print(f"\nAcesso configurado com sucesso em {AUTH_FILE}.")
    print(
        f"Usuário: {record['username']} "
        f"({AUTH_ROLE_LABELS.get(record.get('role'), '')})."
    )
    print("Reinicie a Central de Câmeras para aplicar.")
    return 0


def ensure_config_file() -> None:
    """Cria o config.json inicial para o cliente já encontrar o arquivo."""

    if CONFIG_FILE.exists():
        return

    try:
        with config_lock(exclusive=True):
            if not CONFIG_FILE.exists():
                _atomic_write_config_unlocked(DEFAULT_CONFIG)
                logger.info("Configuração inicial criada em %s", CONFIG_FILE)
    except OSError as exc:
        logger.warning("Não foi possível criar a configuração inicial: %s", exc)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1].lower() == "--live-viewer":
        raise SystemExit(_run_live_viewer(sys.argv[2:]))

    if (
        len(sys.argv) > 1
        and sys.argv[1].lower() in {"hash-password", "hash_password"}
    ):
        password = _prompt_line("Nova senha: ", secret=True)
        if len(password) < 8:
            print("A senha deve ter pelo menos 8 caracteres.", file=sys.stderr)
            raise SystemExit(1)

        confirmation = _prompt_line("Confirme a senha: ", secret=True)
        if not _secure_compare(password, confirmation):
            print("As senhas não coincidem.", file=sys.stderr)
            raise SystemExit(1)

        print(generate_password_hash(password))
        print(
            "\nUso avançado: defina APP_PASSWORD_HASH (e APP_USERNAME) no .env\n"
            "ou use o comando 'set-password' para criar a conta diretamente.",
            file=sys.stderr,
        )
        return

    if len(sys.argv) > 1 and sys.argv[1].lower() in {
        "set-password",
        "set_password",
    }:
        raise SystemExit(cmd_set_password())

    if len(sys.argv) > 1 and sys.argv[1].lower() in {"purge", "cleanup"}:
        options = {argument.lower() for argument in sys.argv[2:]}
        dry_run = "--dry-run" in options or "-n" in options
        removed = limpar_gravacoes_antigas(dry_run=dry_run)

        if dry_run:
            logger.info(
                "Simulação de purge finalizada: %d arquivo(s) seriam removidos.",
                removed,
            )
        else:
            logger.info("Purge manual finalizado: %d arquivo(s) removido(s).", removed)
        return

    debug = os.environ.get("FLASK_DEBUG", "0").lower() in {"1", "true", "yes", "on"}
    scheduler_disabled = os.environ.get("DISABLE_CLEANUP_SCHEDULER", "0") == "1"
    running_from_reloader = os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    main_process = not debug or running_from_reloader

    logger.info(
        "Central de Câmeras iniciando (%s).",
        "executável" if FROZEN else "código-fonte",
    )
    logger.info("Pasta de dados: %s", DATA_DIR)
    logger.info("Templates: %s", TEMPLATES_DIR)

    if main_process:
        ensure_config_file()
        try:
            _ensure_live_viewer()
        except Exception:  # noqa: BLE001 - o Central nunca deve cair por causa do sidecar
            logger.exception("Falha no início automático do LYSec Play | Live Viewer.")
        _live_viewer_watchdog_stop.clear()
        threading.Thread(
            target=_live_viewer_watchdog,
            name="live-viewer-watchdog",
            daemon=True,
        ).start()

    if not scheduler_disabled and main_process:
        start_cleanup_scheduler()

    # 0.0.0.0 permite abrir o painel pelo celular ou por outro computador da
    # mesma rede. O login obrigatório protege o acesso.
    host = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    preferred_port = _env_int("PORT", 5000, minimum=1, maximum=65535)

    try:
        port = _find_available_port(host, preferred_port)
    except OSError as exc:
        logger.error("Não foi possível iniciar o servidor: %s", exc)
        _pause_if_frozen()
        raise SystemExit(1) from None

    if port != preferred_port:
        logger.warning(
            "A porta %s já está em uso; usando a porta %s.",
            preferred_port,
            port,
        )

    url = _browser_url(host, port)
    network_urls = _network_urls(host, port)
    app.config["NETWORK_URLS"] = network_urls
    app.config["NETWORK_ENABLED"] = bool(network_urls)
    open_browser = os.environ.get("OPEN_BROWSER")
    if open_browser is None:
        open_browser = "1" if FROZEN else "0"

    if (
        open_browser.lower() in {"1", "true", "yes", "on"}
        and main_process
    ):
        threading.Thread(
            target=_open_browser_when_ready,
            args=(url,),
            name="central-cameras-browser",
            daemon=True,
        ).start()

    logger.info("Painel neste computador: %s", url)
    for network_url in network_urls:
        logger.info("Painel na rede local: %s", network_url)
    if not network_urls:
        logger.info(
            "Acesso pela rede desativado (HOST=%s). Use HOST=0.0.0.0 para "
            "abrir pelo celular ou por outro computador.",
            host,
        )
    logger.info("Para encerrar, feche esta janela ou pressione Ctrl+C.")

    try:
        if debug:
            app.run(
                host=host,
                port=port,
                debug=True,
                use_reloader=True,
                threaded=True,
            )
            return

        try:
            from waitress import create_server  # noqa: F401
        except ImportError:
            logger.warning(
                "Waitress não está instalado; usando o servidor embutido do Flask."
            )
            app.run(
                host=host,
                port=port,
                debug=False,
                use_reloader=False,
                threaded=True,
            )
            return

        _run_waitress(app, host, port)
    finally:
        _live_viewer_watchdog_stop.set()
        _stop_live_viewer()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Central de Câmeras encerrada pelo usuário.")
    except SystemExit:
        raise
    except Exception:
        logger.exception("Erro fatal ao iniciar a Central de Câmeras.")
        _pause_if_frozen()
        raise SystemExit(1) from None
