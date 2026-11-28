"""可选单用户口令登录（与 LinkSeed 一致的极简会话模型）。"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time

from . import config

COOKIE_NAME = "comicbox_session"
_SESSIONS_PATH = os.path.join(config.DATA_DIR, "sessions.json")
_lock = threading.Lock()
_failures: dict[str, tuple[int, float]] = {}


def enabled() -> bool:
    return bool(config.PASSWORD)


def _load() -> dict:
    try:
        with open(_SESSIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    config.ensure_dirs()
    tmp = _SESSIONS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, _SESSIONS_PATH)


def check_password(password: str) -> bool:
    return hmac.compare_digest(password or "", config.PASSWORD or "")


def rate_limited(ip: str) -> bool:
    fails, until = _failures.get(ip, (0, 0.0))
    return fails >= 5 and time.time() < until


def record_failure(ip: str) -> None:
    fails, _ = _failures.get(ip, (0, 0.0))
    fails += 1
    _failures[ip] = (fails, time.time() + 600 if fails >= 5 else 0.0)


def clear_failures(ip: str) -> None:
    _failures.pop(ip, None)


def issue(remember: bool = True) -> str:
    token = secrets.token_urlsafe(32)
    ttl = config.SESSION_DAYS * 86400 if remember else 12 * 3600
    with _lock:
        data = _load()
        now = time.time()
        data = {k: v for k, v in data.items() if v > now}
        data[token] = now + ttl
        _save(data)
    return token


def valid(token: str) -> bool:
    if not token:
        return False
    with _lock:
        data = _load()
        exp = data.get(token)
        if exp is None:
            return False
        if exp < time.time():
            data.pop(token, None)
            _save(data)
            return False
        return True


def revoke(token: str) -> None:
    with _lock:
        data = _load()
        data.pop(token, None)
        _save(data)
