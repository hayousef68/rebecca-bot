#!/usr/bin/env python3
"""رمزگذاری Secretهای داخل config.json (AES-256-GCM) با کلید جدا از داده.

• کلید: متغیر محیطی REBECCA_MASTER_KEY (۶۴ نویسه‌ی hex) یا فایل `secret.key` کنار config.json (دسترسی ۶۰۰).
• هر مقدار رمزشده: `enc:v1:<نسخه‌ی کلید>:<base64(nonce+ciphertext)>` و مسیر فیلد در AAD است؛ یعنی مقدار رمزشده‌ی یک
  فیلد را نمی‌شود در فیلد دیگری جا زد.
• خواندن «تحمل‌پذیر» است: مقدار متن‌ساده را همان‌طور برمی‌گرداند؛ پس آپدیت روی نصب‌های فعلی بدون مهاجرت دستی کار می‌کند
  و اولین ذخیره‌ی کانفیگ فیلدها را رمز می‌کند.
• چرخش کلید: `rotate()` نسخه‌ی جدید می‌سازد (نسخه‌های قدیمی برای خواندن می‌مانند)؛ بعد از آن یک بار ذخیره‌ی کانفیگ
  همه‌چیز را با کلید جدید رمز می‌کند (`python3 common.py rotate-keys` هر دو کار را می‌کند).
• خاموش کردن اضطراری: REBECCA_SECRETS=off (ذخیره‌ها متن‌ساده می‌شوند؛ خواندن رمزشده‌ها همچنان لازم به کلید است).
"""
from __future__ import annotations

import base64
import json
import os
import secrets as _secrets
import threading

PREFIX = "enc:v1:"

# مسیر فیلدهای حساس؛ "*" = همه‌ی عضوهای لیست
SECRET_PATHS: tuple[tuple[str, ...], ...] = (
    ("bot_token",),
    ("panels", "*", "password"),
    ("backup", "password"),
    ("backup", "bot_token"),
    ("web", "secret"),
    ("web", "totp"),
    ("web", "totp_pending"),
    ("shop", "token"),
    ("shop", "auto", "secret"),
    ("shop", "zp", "merchant"),
    ("sales", "db", "password"),
    ("staff", "*", "totp"),
)

_mu = threading.RLock()
_ring_cache: dict = {"path": None, "mtime": None, "ring": None}


class SecretError(Exception):
    pass


def enabled() -> bool:
    return os.environ.get("REBECCA_SECRETS", "on").lower() not in ("off", "0", "false", "no")


def key_path(config_file: str) -> str:
    return os.environ.get("REBECCA_KEY_FILE") or os.path.join(os.path.dirname(os.path.abspath(config_file)), "secret.key")


# ───────────────────────────── حلقه‌ی کلید ─────────────────────────────
def _env_key() -> dict | None:
    v = (os.environ.get("REBECCA_MASTER_KEY") or "").strip()
    if not v:
        return None
    try:
        raw = bytes.fromhex(v)
    except ValueError:
        raise SecretError("REBECCA_MASTER_KEY باید ۶۴ نویسه‌ی hex باشد.")
    if len(raw) != 32:
        raise SecretError("REBECCA_MASTER_KEY باید ۶۴ نویسه‌ی hex باشد.")
    return {"current": 1, "keys": {"1": v}}


def _write_ring(path: str, ring: dict) -> None:
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{_secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(ring))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_ring(config_file: str, create: bool = True) -> dict | None:
    env = _env_key()
    if env:
        return env
    path = key_path(config_file)
    with _mu:
        try:
            st = os.stat(path)
        except OSError:
            st = None
        if st is None:
            if not create:
                return None
            ring = {"current": 1, "keys": {"1": _secrets.token_hex(32)}}
            try:                                   # دو پروسه هم‌زمان: فقط یکی می‌سازد
                fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(json.dumps(ring))
                    f.flush()
                    os.fsync(f.fileno())
                try:
                    os.link(path + ".new", path)       # اتمیک: اگر وجود داشته باشد خطا می‌دهد
                except FileExistsError:
                    pass
                finally:
                    os.unlink(path + ".new")
            except FileExistsError:
                pass
            st = os.stat(path)
        if _ring_cache["path"] == path and _ring_cache["mtime"] == st.st_mtime_ns:
            return _ring_cache["ring"]
        with open(path, "r") as f:
            ring = json.load(f)
        if not isinstance(ring, dict) or str(ring.get("current")) not in ring.get("keys", {}):
            raise SecretError(f"فایل کلید خراب است: {path}")
        _ring_cache.update(path=path, mtime=st.st_mtime_ns, ring=ring)
        return ring


def rotate(config_file: str) -> int:
    """نسخه‌ی جدید کلید می‌سازد و شماره‌اش را برمی‌گرداند (کلیدهای قبلی برای خواندن می‌مانند)."""
    if _env_key():
        raise SecretError("کلید از متغیر محیطی می‌آید؛ چرخش خودکار ممکن نیست.")
    ring = load_ring(config_file)
    new_v = max(int(v) for v in ring["keys"]) + 1
    ring = {"current": new_v, "keys": {**ring["keys"], str(new_v): _secrets.token_hex(32)}}
    _write_ring(key_path(config_file), ring)
    _ring_cache["path"] = None
    return new_v


# ───────────────────────────── رمز/رمزگشایی مقدار ─────────────────────────────
def is_encrypted(v) -> bool:
    return isinstance(v, str) and v.startswith(PREFIX)


def encrypt_value(config_file: str, plain: str, aad: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ring = load_ring(config_file)
    ver = str(ring["current"])
    nonce = os.urandom(12)
    ct = AESGCM(bytes.fromhex(ring["keys"][ver])).encrypt(nonce, plain.encode(), aad.encode())
    return f"{PREFIX}{ver}:{base64.b64encode(nonce + ct).decode()}"


def decrypt_value(config_file: str, token: str, aad: str) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        ver, blob = token[len(PREFIX):].split(":", 1)
        raw = base64.b64decode(blob)
    except ValueError:
        raise SecretError("مقدار رمزشده خراب است.")
    ring = load_ring(config_file, create=False)
    if not ring or ver not in ring["keys"]:
        raise SecretError("کلید رمزگشایی پیدا نشد (secret.key گم شده یا REBECCA_MASTER_KEY عوض شده است).")
    try:
        return AESGCM(bytes.fromhex(ring["keys"][ver])).decrypt(raw[:12], raw[12:], aad.encode()).decode()
    except InvalidTag:
        raise SecretError(f"رمزگشایی «{aad}» ناموفق بود (کلید اشتباه یا داده دست‌کاری‌شده).")


# ───────────────────────────── اعمال روی کانفیگ ─────────────────────────────
def _walk(node, path: tuple[str, ...], fn, trail: str):
    """نسخه‌ی کپی‌-هنگام-نوشتن: فقط ظرف‌های روی مسیر کپی می‌شوند؛ ورودی تغییر نمی‌کند."""
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(node, dict) and rest:
            return {k: _walk(v, rest, fn, f"{trail}[{k}]") for k, v in node.items()}
        if not isinstance(node, list):
            return node
        out = []
        for item in node:
            out.append(_walk(item, rest, fn, f"{trail}[]") if rest else fn(item, f"{trail}[]"))
        return out
    if not isinstance(node, dict) or head not in node:
        return node
    t = f"{trail}.{head}" if trail else head
    new = dict(node)
    new[head] = _walk(node[head], rest, fn, t) if rest else fn(node[head], t)
    return new


def _apply(cfg: dict, fn) -> dict:
    out = cfg
    for p in SECRET_PATHS:
        out = _walk(out, p, fn, "")
    return out


def protect(cfg: dict, config_file: str) -> dict:
    """نسخه‌ای از cfg که فیلدهای حساسش رمز شده است (cfg اصلی دست‌نخورده می‌ماند)."""
    if not enabled():
        return cfg

    def enc(v, aad):
        if isinstance(v, str) and v and not is_encrypted(v):
            return encrypt_value(config_file, v, aad)
        return v
    return _apply(cfg, enc)


def reveal(cfg: dict, config_file: str) -> dict:
    """فیلدهای رمزشده را باز می‌کند؛ متن‌ساده را همان‌طور می‌گذارد (سازگار با نصب‌های قبلی)."""
    def dec(v, aad):
        if is_encrypted(v):
            return decrypt_value(config_file, v, aad)
        return v
    return _apply(cfg, dec)


def count_plain(cfg: dict) -> tuple[int, int]:
    """(تعداد فیلد رمزشده، تعداد فیلد پرمقدارِ متن‌ساده) روی کانفیگ خام؛ برای doctor."""
    n = {"enc": 0, "plain": 0}

    def cnt(v, aad):
        if is_encrypted(v):
            n["enc"] += 1
        elif isinstance(v, str) and v:
            n["plain"] += 1
        return v
    _apply(cfg, cnt)
    return n["enc"], n["plain"]
