#!/usr/bin/env python3
"""نشست‌های سمت سرور برای وب‌پنل ادمین/همکار (لیست دستگاه‌ها، لغو تکی، خروج از همه، انقضای بی‌کاری).

توکن کوکی همچنان امضاشده است (HMAC) و فقط یک `sid` به آن اضافه شده؛ اعتبار واقعی از این فایل می‌آید.
فایل `sessions.json` بین ربات و وب‌پنل مشترک است (flock + نوشتن اتمیک).
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time

try:
    import fcntl
except ImportError:
    fcntl = None

TOUCH_EVERY = 60            # ثانیه؛ last_seen را بیشتر از این روی دیسک نمی‌نویسیم
MAX_SESSIONS = 200


class SessionStore:
    def __init__(self, path: str) -> None:
        self.path = path
        self._mu = threading.RLock()
        self._mem: dict | None = None
        self._sig = None

    # ---------------------------------------------------------- فایل
    def _lock(self):
        fh = open(self.path + ".lock", "a+")
        if fcntl is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
        return fh

    def _read(self) -> dict:
        try:
            st = os.stat(self.path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._mem, self._sig = {}, None
            return self._mem
        if self._mem is not None and self._sig == sig:
            return self._mem
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._mem = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self._mem = {}
        self._sig = sig
        return self._mem

    def _write(self, data: dict) -> None:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".sess-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        st = os.stat(self.path)
        self._mem, self._sig = data, (st.st_mtime_ns, st.st_size)

    @staticmethod
    def _alive(s: dict, now: float, idle: int) -> bool:
        if s.get("revoked") or s.get("exp", 0) < now:
            return False
        if idle and not s.get("long") and now - s.get("seen", s.get("created", 0)) > idle:
            return False
        return True

    # ---------------------------------------------------------- عملیات
    def create(self, user: str, role: str, ttl: int, long: bool = False, ip: str = "", ua: str = "") -> str:
        now = time.time()
        sid = secrets.token_urlsafe(18)
        with self._mu:
            fh = self._lock()
            try:
                data = dict(self._read())
                data = {k: v for k, v in data.items() if v.get("exp", 0) > now and not v.get("revoked")}
                if len(data) >= MAX_SESSIONS:                         # قدیمی‌ترین‌ها کنار می‌روند
                    for k in sorted(data, key=lambda k: data[k].get("seen", 0))[:len(data) - MAX_SESSIONS + 1]:
                        data.pop(k)
                data[sid] = {"user": user, "role": role, "created": now, "seen": now, "exp": now + ttl,
                             "long": bool(long), "ip": ip[:64], "ua": ua[:160]}
                self._write(data)
            finally:
                fh.close()
        return sid

    def check(self, sid: str, idle: int = 0) -> dict | None:
        """رکورد نشست را برمی‌گرداند اگر معتبر باشد (و last_seen را به‌روز می‌کند)."""
        now = time.time()
        with self._mu:
            s = self._read().get(sid)
            if not s or not self._alive(s, now, idle):
                return None
            if now - s.get("seen", 0) > TOUCH_EVERY:
                fh = self._lock()
                try:
                    data = dict(self._read())
                    cur = data.get(sid)
                    if not cur or not self._alive(cur, now, idle):
                        return None
                    cur = dict(cur, seen=now)
                    data[sid] = cur
                    self._write(data)
                    s = cur
                finally:
                    fh.close()
            return dict(s, sid=sid)

    def revoke(self, sid: str) -> bool:
        with self._mu:
            fh = self._lock()
            try:
                data = dict(self._read())
                if sid not in data:
                    return False
                data.pop(sid)
                self._write(data)
                return True
            finally:
                fh.close()

    def revoke_all(self, keep: str = "", user: str | None = None) -> int:
        with self._mu:
            fh = self._lock()
            try:
                data = dict(self._read())
                gone = [k for k, v in data.items() if k != keep and (user is None or v.get("user") == user)]
                for k in gone:
                    data.pop(k)
                if gone:
                    self._write(data)
                return len(gone)
            finally:
                fh.close()

    def list(self, idle: int = 0) -> list[dict]:
        now = time.time()
        with self._mu:
            rows = [dict(v, sid=k) for k, v in self._read().items() if self._alive(v, now, idle)]
        return sorted(rows, key=lambda r: -r.get("seen", 0))
