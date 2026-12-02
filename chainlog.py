#!/usr/bin/env python3
"""لاگ فقط‌افزودنی با زنجیره‌ی هش (JSONL).

هر رکورد شامل `seq`، `prev` (هش رکورد قبلی) و `hash` است؛ تغییر، حذف یا جابه‌جایی هر رکورد قدیمی
در `verify()` پیدا می‌شود. دو استفاده:
  • دفتر کل کیف پول  (ledger.jsonl)  ← کلید یکتا = شناسه‌ی تراکنش (ثبت تکراری بی‌اثر است)
  • لاگ فعالیت ادمین (audit.jsonl)

ربات و وب‌پنل دو پروسه‌ی جدا هستند؛ برای همین هر افزودن زیر flock انجام می‌شود و انتهای فایل
(نه حافظه) مرجع است.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time

try:
    import fcntl
except ImportError:          # ویندوز
    fcntl = None

GENESIS = "0" * 64


def _digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "hash"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class ChainLog:
    def __init__(self, path: str) -> None:
        self.path = path
        self._mu = threading.RLock()
        self._offset = 0            # تا کجای فایل خوانده و در فهرست کلیدها ثبت شده
        self._seq = 0
        self._last = GENESIS
        self._keys: dict[str, int] = {}        # key -> seq

    # ------------------------------------------------------------ داخلی
    def _catch_up(self) -> None:
        """رکوردهای اضافه‌شده توسط پروسه‌ی دیگر را تا انتهای فایل می‌خواند."""
        try:
            size = os.path.getsize(self.path)
        except OSError:                         # فایل نیست (حذف/بازیابی) ← حالت درون‌حافظه هم از نو
            self._offset, self._seq, self._last, self._keys = 0, 0, GENESIS, {}
            return
        if size < self._offset:                 # فایل کوتاه شده (بازیابی/چرخش) ← از اول
            self._offset, self._seq, self._last, self._keys = 0, 0, GENESIS, {}
        if size == self._offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self._offset)
            data = f.read()
        end = data.rfind(b"\n")
        if end < 0:
            return                              # خط نیمه‌نوشته؛ بعداً
        for line in data[:end + 1].splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            self._seq = int(rec.get("seq", self._seq))
            self._last = rec.get("hash", self._last)
            if rec.get("key"):
                self._keys.setdefault(str(rec["key"]), self._seq)
        self._offset += end + 1

    # ------------------------------------------------------------ عمومی
    def append(self, fields: dict, key: str | None = None) -> tuple[dict, bool]:
        """رکورد را اضافه می‌کند. خروجی: (رکورد، تکراری؟). اگر key قبلاً ثبت شده باشد چیزی نوشته نمی‌شود."""
        with self._mu:
            d = os.path.dirname(self.path) or "."
            os.makedirs(d, exist_ok=True)
            lock_fh = open(self.path + ".lock", "a+")
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fh, fcntl.LOCK_EX)
                self._catch_up()
                if key and str(key) in self._keys:
                    return self.get_seq(self._keys[str(key)]) or {}, True
                rec = {"seq": self._seq + 1, "ts": round(time.time(), 3), **fields, "prev": self._last}
                if key:
                    rec["key"] = str(key)
                rec["hash"] = _digest(rec)
                line = (json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
                new = not os.path.exists(self.path)
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, line)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if new:
                    os.chmod(self.path, 0o600)
                self._catch_up()
                return rec, False
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_fh, fcntl.LOCK_UN)
                    except OSError:
                        pass
                lock_fh.close()

    def missing(self, keys) -> set:
        """کلیدهایی از `keys` که هنوز ثبت نشده‌اند (بدون قفل نوشتن؛ برای عبور سریع از حالت عادی)."""
        with self._mu:
            self._catch_up()
            return {k for k in keys if k not in self._keys}

    def iter_records(self):
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    yield {"_corrupt": line[:80]}

    def get_seq(self, seq: int) -> dict | None:
        for r in self.iter_records():
            if r.get("seq") == seq:
                return r
        return None

    def tail(self, n: int = 50) -> list[dict]:
        rows = [r for r in self.iter_records() if "_corrupt" not in r]
        return rows[-n:]

    def verify(self) -> dict:
        """زنجیره را از ابتدا بررسی می‌کند. خروجی: {ok, count, broken_at, reason}."""
        prev, count = GENESIS, 0
        for r in self.iter_records():
            count += 1
            if "_corrupt" in r:
                return {"ok": False, "count": count, "broken_at": count, "reason": "خط خراب (JSON نامعتبر)"}
            if r.get("seq") != count:
                return {"ok": False, "count": count, "broken_at": r.get("seq"), "reason": "ردیف حذف یا جابه‌جا شده"}
            if r.get("prev") != prev:
                return {"ok": False, "count": count, "broken_at": r["seq"], "reason": "پیوند به رکورد قبلی شکسته است"}
            if _digest(r) != r.get("hash"):
                return {"ok": False, "count": count, "broken_at": r["seq"], "reason": "محتوای رکورد تغییر کرده است"}
            prev = r["hash"]
        return {"ok": True, "count": count, "broken_at": None, "reason": ""}
