#!/usr/bin/env python3
"""هسته مشترک ربات تلگرام و وب‌پنل ربکا: کانفیگ، کلاینت API، ساخت گروهی، QR و ارسال به تلگرام."""
from __future__ import annotations

import asyncio
import contextvars
import copy
import hashlib
import html
import io
import json
import logging
import os
import pickle
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

try:                                  # قفل فایل بین پروسه‌ها (ربات و وب‌پنل دو سرویس جدا هستند)
    import fcntl
except ImportError:                   # ویندوز
    fcntl = None
from urllib.parse import unquote, quote, urlsplit

import httpx

import secretbox
from store import LIST_SECTIONS, Store, StoreError, dumps as _dumps, ledger_rows

log = logging.getLogger("rebecca")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("REBECCA_CONFIG") or os.path.join(BASE_DIR, "config.json")
# پایگاه داده کنار config.json می‌نشیند؛ CONFIG_FILE فقط مسیر مرجع (پوشه، قفل، نقاط بازیابی) و مبدأ مهاجرت نسخه‌ی قبلی است
DB_FILE = os.environ.get("REBECCA_DB") or (
    os.path.join(os.path.dirname(os.path.abspath(CONFIG_FILE)), "rebecca.db") if os.path.basename(CONFIG_FILE) == "config.json"
    else os.path.splitext(os.path.abspath(CONFIG_FILE))[0] + ".db")
GB = 1024 ** 3
REP_NOTE_MAX = 100
WALLET_LOG_MAX = 100
TOPUP_MAX = 300
WALLET_INCOME_MAX = 20000
WALLET_TX_MAX = 5000
REP_SALES_MAX = 50000
STAFF_PREFIX = "staff:"          # «:» در نام کاربری مجاز نیست؛ با نام مالک یا نماینده تداخل ندارد
STAFF_ROLES = ("finance", "support", "viewer")
REP_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{3,32}")
ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar("actor", default="")      # همکاری که درخواست جاری را فرستاده؛ برای لاگ فعالیت
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")

DEFAULT_TEMPLATES = {
    "پیش‌فرض (30 گیگ - 30 روز)": {"gb": 30, "days": 30, "mode": "on_hold", "kind": "single"},
    "تست (5 گیگ - 3 روز)": {"gb": 5, "days": 3, "mode": "active", "kind": "single"},
}
AUDIT_MAX = 3000          # سقف رویدادهای لاگ فعالیت (قدیمی‌ترها حذف می‌شوند)
AUDIT_CATS = ("wallet", "rep", "user", "del", "sys")
# لیست سرویس‌های پنل فقط این‌قدر کش می‌شود؛ سرویس جدید حداکثر چند ثانیه بعد خودکار دیده می‌شود
SERVICES_TTL = 15
DEFAULT_SERVICES = [{"id": 6, "name": "Hamkari"}, {"id": 1, "name": "ms"}, {"id": 5, "name": "Tes"}]

DEFAULT_CFG = {
    "bot_token": "",
    "admin_ids": [],
    "panels": [],
    "active_panel": "",
    "templates": DEFAULT_TEMPLATES,
    "active_template": "",
    "default_prefix": "MS_",
    "max_batch": 200,
    "max_qr": 100,
    "web_port": 8686,
    "sales": {
        "enabled": True,
        "poll_seconds": 120,
        "hamkari_per_gb": 3000,
        "buy_per_tb": 750000,
        "tb_gb": 1000,
        "hamkari_usage_multiplier": 1.5,
        "hamkari_multiplier_enabled": True,
        "attach_extra_mode": "skip",
        "db_tz_offset_minutes": 0,
        "db": {},
        "schema": {},
        "hamkari_service_ids": [],
        "hamkari_service_names": ["hamkari"],
        "ignore_service_names": ["tes", "test"],
        "fallback_plan_gb": 30,
        "single_prices": [
            {"gb": 30, "months": 1, "price": 150000},
            {"gb": 60, "months": 1, "price": 250000},
            {"gb": 90, "months": 1, "price": 350000},
            {"gb": 60, "months": 2, "price": 290000},
            {"gb": 90, "months": 2, "price": 390000},
        ],
    },
    # پلن بعدی: chain (پیش‌فرض) = N روز بعد از پایان اشتراک فعلی (پلن وقتی حجم/زمان تمام شد شروع می‌شود؛ پنل: روز باقی‌مانده + N) | duration = N روز از لحظه‌ی ذخیره
    "next_plan_mode": "chain",
    # برگشت تمدید/ریست اشتباهی: فقط یک فایل محلی کوچک (renew_undo.json)، بدون هیچ درخواست اضافه به پنل؛ ریست دسته‌ای بزرگ‌تر از bulk_max عکس‌برداری نمی‌شود
    "undo": {"enabled": True, "keep": 300, "days": 14, "bulk_max": 30},
    "backup": {"enabled": True, "interval_min": 1440, "password": "", "live": False, "live_chat": "", "bot_token": ""},   # interval_min: ۱۴۴۰ = روزانه ساعت ۱۲:۰۰؛ کمتر از آن = هر N دقیقه (فقط وقتی چیزی عوض شده)
    "monitor": {"enabled": True, "interval": 300},
    "smart_alerts": {"low_rep_wallet": True, "panel_down": True, "backup_failed": True, "topup_request": True, "low_wallet_threshold": 100000},
    "audit_log": [],
    # پیش‌فرضِ تیک‌های فرم‌های وب‌پنل (قابل تغییر از تنظیمات ← پیش‌فرض‌ها)
    "defaults": {"create_send_link_single": False, "create_send_qr_single": False, "create_send_link_group": False, "create_send_qr_group": False, "create_unpaid": False,
                 "renew_reset_usage": True, "renew_unpaid": False, "next_add_remaining": False,
                 "activate_unpaid": False, "rep_buy_paid": False, "top_alerts": True,
                 # نمایش یا پنهان بودن قابلیت‌ها (تنظیمات ← قابلیت‌ها و منو)
                 "ui_tools": True, "ui_strip": True, "ui_pause": True, "ui_reps": True, "ui_log": True, "ui_staff": True, "ui_allowip": True, "bot_extra": True},
    "debt_feature": False,        # کلید کلی «بدهی» برای پنل نماینده (ادمین روشن/خاموش می‌کند)
    "reminders": {"enabled": True, "hour": 10, "days": 3, "low_pct": 10},
    "unpaid": {"hours": 24, "pending": {}},   # تمدیدهای «واریز نشده»: pending = {panel_id: {username: {"due": ts, "set": ts}}}
    "web": {"user": "admin", "salt": "", "hash": "", "secret": "", "totp": "", "totp_pending": "", "totp_last": 0, "recovery": [], "known_ips": []},
    "security": {"wallet_code_threshold": 2000000},   # شارژ/کسر/تأییدِ بالاتر از این مبلغ (تومان) با ورود دومرحله‌ای، کد 2FA جداگانه می‌خواهد
    "login_log": [],     # تلاش‌های ورود (موفق/ناموفق) با IP: [{ts, ip, user, ok, why}]
    "reps": {},          # نمایندگان: {id: {name, label, salt, hash, blocked, created}}
    "rep_users": {},     # کاربرهای هر نماینده: {panel_id: {username: rep_id}}
    "rep_paid": {},      # کاربرهایی که نماینده «پرداخت شد» زده: {panel_id: {username: timestamp}}
    "wallet_income": [],  # شارژهای کیف پول نماینده‌ها (تأیید درخواست یا شارژ دستی ادمین) که جزو فروش همان روز حساب می‌شوند: [{ts, rid, amount}]
    "wallet_tx": [],     # دفتر تراکنش‌های کیف پول برای جلوگیری از ثبت/کسر تکراری: [{id, ts, rid, kind, amount, balance, state, user}]
    "rep_sales": [],     # خرید/تمدید نماینده‌ها با کیف پول (برای «فروش روزانه» در پنل نماینده؛ بازگشت وجه با مبلغ منفی): [{ts, rid, amount}]
    "topups": [],        # درخواست‌های افزایش موجودی نماینده‌ها: [{id, rid, amount, note, ts, status: pending|approved|rejected, done}]
    "rep_notes": {},     # اسم/یادداشت نماینده برای هر کاربرش: {panel_id: {username: note}}
    "user_labels": {},   # برچسب‌های کاربر (VIP، بدهکار، تست و…): {panel_id: {username: ["برچسب", ...]}}
    # فروشگاه (ربات فروش مشتری): توکن ربات جدا، کارت، پلن‌ها، مشتری‌ها با کیف پول، سفارش‌ها (خرید/تمدید/شارژ با رسید) و دفتر تراکنش
    "shop": {"enabled": True, "token": "", "panel": "", "card": {"number": "", "holder": "", "bank": ""}, "plans": [], "welcome": "", "support": "",
             "min_topup": 10000, "max_topup": 50000000, "receipt_hours": 24, "customers": {}, "orders": [], "tx": [],
             "test": {"enabled": False, "template": "", "prefix": "test", "hours": 24}, "cards": [],
             "force": {"enabled": False, "channels": []},
             "codes": {}, "remind": {"enabled": True, "days": [3, 1], "usage": 85, "winback": {"enabled": False, "after_days": 3, "percent": 15, "hours": 48}}, "bcast": {},
             # تأیید خودکار کارت‌به‌کارت با پیامک واریز بانک (وب‌هوک). seen = هش پیامک‌های مصرف‌شده، log = آخرین رویدادها
             "auto": {"enabled": False, "secret": "", "unit": "rial", "minutes": 30, "max_amount": 5000000, "daily_max": 50000000,
                      "must": "", "seen": [], "log": []},
             # درگاه پرداخت آنلاین زرین‌پال: shop_on = ربات فروش، rep_on = پنل نماینده‌ها (هر دو جدا قابل روشن/خاموش‌اند)؛ pays = دفتر پرداخت‌ها
             "zp": {"merchant": "", "shop_on": False, "rep_on": False, "sandbox": False, "api_base": "", "proxy": "", "base_url": "", "minutes": 30,
                    "max_amount": 50000000, "pays": []},
             # رزرو اشتراک توسط مشتری (پلن بعدی با پرداخت): max = سقف پلن‌های صف‌شده برای هر سرویس
             "reserve": {"enabled": True, "max": 2}},      # عضویت اجباری: channels=[{chat: "@name"|"-100…", link: "https://t.me/…"}]      # تست رایگان: هر مشتری فقط یک‌بار
    "ssl": {"enabled": False, "cert": "", "key": "", "domain": "", "error": ""},
}


# ───────────────────────────── کانفیگ ─────────────────────────────
_lock = threading.RLock()
_cache = {"rev": None, "data": None, "raw": {}}
_store = Store(DB_FILE)
_flock_depth = 0


class _CfgLock:
    """قفل هم‌زمان برای نخ‌ها (RLock) و پروسه‌ها (flock). بدون آن، ربات و وب‌پنل می‌توانستند هم‌زمان تنظیمات را بخوانند-تغییر دهند-بنویسند
    و یکی تغییر دیگری (مثلاً موجودی کیف پول) را ناخواسته برگردانَد. قفل تودرتو (re-entrant) است."""

    def __enter__(self):
        global _flock_depth
        _lock.acquire()
        try:
            if _flock_depth == 0 and fcntl is not None:
                self.fh = open(CONFIG_FILE + ".lock", "a+")
                try:
                    os.chmod(CONFIG_FILE + ".lock", 0o600)
                except OSError:
                    pass
                fcntl.flock(self.fh, fcntl.LOCK_EX)
            _flock_depth += 1
        except BaseException:
            _lock.release()
            raise
        return self

    def __exit__(self, *exc):
        global _flock_depth
        try:
            _flock_depth -= 1
            if _flock_depth == 0 and fcntl is not None:
                try:
                    fcntl.flock(self.fh, fcntl.LOCK_UN)
                finally:
                    self.fh.close()
        finally:
            _lock.release()
        return False


def _num(x):
    v = float(x)
    return int(v) if v.is_integer() else v


def _normalize_panels(cfg: dict, raw: dict) -> list[dict]:
    panels, seen = [], set()
    src = raw.get("panels") if isinstance(raw.get("panels"), list) else []
    if not src and (raw.get("panel_url") or raw.get("username")):  # مهاجرت از نسخه تک‌پنلی
        src = [{"id": "p1", "name": "پنل ۱", "panel_url": raw.get("panel_url", ""), "sub_url": raw.get("sub_url", ""),
                "username": raw.get("username", ""), "password": raw.get("password", ""),
                "verify_ssl": raw.get("verify_ssl", False), "services": raw.get("services") or DEFAULT_SERVICES}]
    for i, p in enumerate(src):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or f"p{i + 1}")
        if pid in seen:
            continue
        seen.add(pid)
        svc = [s for s in (p.get("services") or []) if isinstance(s, dict) and "id" in s]
        panels.append({
            "id": pid, "name": str(p.get("name") or f"پنل {i + 1}")[:40],
            "panel_url": str(p.get("panel_url") or "").strip(), "sub_url": str(p.get("sub_url") or "").strip(),
            "username": str(p.get("username") or "").strip(), "password": str(p.get("password") or ""),
            "verify_ssl": bool(p.get("verify_ssl", False)), "services": svc,
        })
    return panels


def get_panel(cfg: dict, pid: str | None) -> dict | None:
    return next((p for p in cfg["panels"] if p["id"] == pid), None)


def new_panel_id(cfg: dict) -> str:
    nums = [int(p["id"][1:]) for p in cfg["panels"] if p["id"][1:].isdigit()]
    return f"p{max(nums, default=0) + 1}"


SHOP_ORDER_MAX = 3000
SHOP_TX_MAX = 5000
SHOP_LOG_MAX = 50
SHOP_BAL_MAX = 10 ** 10
SHOP_CARDS_MAX = 5
SHOP_AUTO_SEEN_MAX = 3000
SHOP_AUTO_LOG_MAX = 50
SHOP_ZP_PAYS_MAX = 2000
_ZP_MERCHANT_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def parse_force_channels(text: str) -> list[dict]:
    """هر خط یک کانال: «@name» یا «https://t.me/name» یا «-100123… لینک‌دعوت» (برای کانال خصوصی). خطای قالب: ValueError."""
    out = []
    for ln in str(text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        parts = ln.split()
        first, link = parts[0], (parts[1] if len(parts) > 1 else "")
        m = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,64})/?", first)
        if m:
            first = "@" + m.group(1)
        elif re.fullmatch(r"[A-Za-z0-9_]{4,64}", first) and not first.isdigit():
            first = "@" + first
        if not re.fullmatch(r"@[A-Za-z0-9_]{4,64}|-100\d{5,15}", first):
            raise ValueError(f"کانال «{ln[:40]}» معتبر نیست؛ مثل @mychannel یا شناسه -100… بنویسید.")
        if first.startswith("-") and not link:
            raise ValueError("برای کانال خصوصی (شناسه -100…) لینک دعوت را بعد از شناسه بنویسید.")
        if link and not re.fullmatch(r"https://t\.me/\S+", link):
            raise ValueError("لینک دعوت باید با https://t.me/ شروع شود.")
        if all(x["chat"] != first for x in out):
            out.append({"chat": first, "link": link})
    if len(out) > 5:
        raise ValueError("حداکثر ۵ کانال.")
    return out


def _normalize_shop_auto(raw) -> dict:
    """تنظیمات تأیید خودکار کارت‌به‌کارت (پیامک بانک). مقدارهای نامعتبر به پیش‌فرض امن برمی‌گردند."""
    a = copy.deepcopy(DEFAULT_CFG["shop"]["auto"])
    raw = raw if isinstance(raw, dict) else {}
    a["secret"] = re.sub(r"[^A-Za-z0-9_-]", "", str(raw.get("secret") or ""))[:128]
    a["enabled"] = bool(raw.get("enabled")) and len(a["secret"]) >= 24          # بدون رمز وب‌هوک هیچ‌وقت روشن نمی‌شود
    a["unit"] = "toman" if raw.get("unit") == "toman" else "rial"
    for k, lo, hi in (("minutes", 5, 240), ("max_amount", 1000, 10 ** 9), ("daily_max", 1000, 10 ** 10)):
        try:
            a[k] = min(hi, max(lo, int(raw.get(k, a[k]))))
        except (TypeError, ValueError):
            pass
    a["must"] = str(raw.get("must") or "").strip()[:120]
    a["seen"] = [x for x in (raw.get("seen") if isinstance(raw.get("seen"), list) else [])
                 if isinstance(x, dict) and re.fullmatch(r"[0-9a-f]{16,64}", str(x.get("h") or ""))][-SHOP_AUTO_SEEN_MAX:]
    a["log"] = [x for x in (raw.get("log") if isinstance(raw.get("log"), list) else []) if isinstance(x, dict)][-SHOP_AUTO_LOG_MAX:]
    return a


def _normalize_shop_zp(raw) -> dict:
    """تنظیمات و دفتر پرداخت‌های زرین‌پال. بدون مرچنت‌کد معتبر هیچ‌وقت روشن نمی‌شود."""
    z = copy.deepcopy(DEFAULT_CFG["shop"]["zp"])
    raw = raw if isinstance(raw, dict) else {}
    m = str(raw.get("merchant") or "").strip().lower()
    z["merchant"] = m if _ZP_MERCHANT_RE.fullmatch(m) else ""
    z["shop_on"] = bool(raw.get("shop_on")) and bool(z["merchant"])
    z["rep_on"] = bool(raw.get("rep_on")) and bool(z["merchant"])
    z["sandbox"] = bool(raw.get("sandbox"))
    base = str(raw.get("api_base") or "").strip().rstrip("/")
    z["api_base"] = base if re.fullmatch(r"https?://[A-Za-z0-9.\-_:/]{3,200}", base) else ""
    px = str(raw.get("proxy") or "").strip()
    z["proxy"] = px if re.fullmatch(r"(https?|socks5h?)://[^\s]{3,200}", px) else ""
    bu = str(raw.get("base_url") or "").strip().rstrip("/")
    z["base_url"] = bu if re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d{2,5})?", bu) else ""
    for k, lo, hi in (("minutes", 5, 180), ("max_amount", 1000, 10 ** 9)):
        try:
            z[k] = min(hi, max(lo, int(raw.get(k, z[k]))))
        except (TypeError, ValueError):
            pass
    pays = []
    for x in (raw.get("pays") if isinstance(raw.get("pays"), list) else []):
        try:
            if isinstance(x, dict) and x.get("id") and x.get("kind") in ("order", "rep"):
                pays.append({"id": str(x["id"])[:24], "kind": x["kind"], "ref": str(x.get("ref") or "")[:40], "uid": int(x.get("uid") or 0),
                             "amount": max(0, int(x.get("amount") or 0)), "auth": str(x.get("auth") or "")[:64],
                             "status": x.get("status") if x.get("status") in ("created", "paid", "failed", "expired") else "created",
                             "ts": int(x.get("ts") or 0), "chk": int(x.get("chk") or 0), "pts": int(x.get("pts") or 0),
                             "ref_id": str(x.get("ref_id") or "")[:32], "card": str(x.get("card") or "")[:24], "msg": str(x.get("msg") or "")[:160],
                             "fx": str(x.get("fx") or "")[:24]})
        except (TypeError, ValueError):
            continue
    z["pays"] = pays[-SHOP_ZP_PAYS_MAX:]
    return z


def _normalize_shop(raw) -> dict:
    """تنظیمات و داده‌ی فروشگاه را به ساختار معتبر برمی‌گرداند (کلیدهای ناشناخته حذف می‌شوند)."""
    s = copy.deepcopy(DEFAULT_CFG["shop"])
    raw = raw if isinstance(raw, dict) else {}
    s["enabled"] = bool(raw.get("enabled", True))
    s["token"] = str(raw.get("token") or "").strip()
    s["panel"] = str(raw.get("panel") or "").strip()[:40]
    card = raw.get("card") if isinstance(raw.get("card"), dict) else {}
    s["card"] = {k: str(card.get(k) or "").strip()[:60] for k in ("number", "holder", "bank")}
    cards = []
    for x in (raw.get("cards") if isinstance(raw.get("cards"), list) else [])[:SHOP_CARDS_MAX]:
        if isinstance(x, dict):
            num = re.sub(r"\D", "", str(x.get("number") or ""))[:24]
            if num:
                cards.append({"number": num, "holder": str(x.get("holder") or "").strip()[:60], "bank": str(x.get("bank") or "").strip()[:60]})
    if not cards and "cards" not in raw and s["card"]["number"]:          # مهاجرت از نسخه‌ی تک‌کارت
        cards = [dict(s["card"])]
    s["cards"] = cards
    s["card"] = dict(cards[0]) if cards else {"number": "", "holder": "", "bank": ""}          # سازگاری: «کارت اول»
    for k in ("welcome", "support"):
        s[k] = str(raw.get(k) or "").strip()[:1000]
    for k, lo, hi in (("min_topup", 1000, 10 ** 9), ("max_topup", 1000, 10 ** 10), ("receipt_hours", 1, 720)):
        try:
            s[k] = min(hi, max(lo, int(raw.get(k, s[k]))))
        except (TypeError, ValueError):
            pass
    t = raw.get("test") if isinstance(raw.get("test"), dict) else {}
    pre = re.sub(r"[^A-Za-z0-9_]", "", str(t.get("prefix") or "test"))[:16] or "test"
    try:
        th = min(720, max(1, int(t.get("hours", 24))))
    except (TypeError, ValueError):
        th = 24
    s["test"] = {"enabled": bool(t.get("enabled")), "template": str(t.get("template") or "")[:80], "prefix": pre, "hours": th}
    f = raw.get("force") if isinstance(raw.get("force"), dict) else {}
    chans = []
    for x in (f.get("channels") if isinstance(f.get("channels"), list) else [])[:5]:
        if isinstance(x, dict) and re.fullmatch(r"@[A-Za-z0-9_]{4,64}|-100\d{5,15}", str(x.get("chat") or "")):
            chans.append({"chat": str(x["chat"]), "link": str(x.get("link") or "")[:200]})
    s["force"] = {"enabled": bool(f.get("enabled")) and bool(chans), "channels": chans}
    codes = {}
    for k, v in (raw.get("codes") if isinstance(raw.get("codes"), dict) else {}).items():
        k = str(k).strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,20}", k) or not isinstance(v, dict) or v.get("kind") not in ("percent", "amount"):
            continue
        try:
            val = int(v.get("value") or 0)
            val = min(100, val) if v["kind"] == "percent" else min(10 ** 9, val)
            if val <= 0:
                continue
            codes[k] = {"kind": v["kind"], "value": val, "max": max(0, int(v.get("max") or 0)), "per_user": max(1, int(v.get("per_user") or 1)),
                        "exp": max(0, int(v.get("exp") or 0)), "active": bool(v.get("active", True)),
                        "plans": [str(x)[:12] for x in (v.get("plans") if isinstance(v.get("plans"), list) else [])][:50], "note": str(v.get("note") or "")[:80],
                        "created": int(v.get("created") or 0), "uid": max(0, int(v.get("uid") or 0)), "auto": bool(v.get("auto"))}
        except (TypeError, ValueError):
            continue
    s["codes"] = codes
    rm = raw.get("remind") if isinstance(raw.get("remind"), dict) else {}
    try:
        days = sorted({min(30, max(1, int(x))) for x in (rm.get("days") if isinstance(rm.get("days"), list) else [3, 1])}, reverse=True)[:4]
        usage = min(99, max(50, int(rm.get("usage", 85))))
    except (TypeError, ValueError):
        days, usage = [3, 1], 85
    wb = rm.get("winback") if isinstance(rm.get("winback"), dict) else {}
    try:                                                          # بازگشت مشتری: پیش‌فرض خاموش (پیام تبلیغاتی است؛ ادمین خودش روشن می‌کند)
        wb = {"enabled": bool(wb.get("enabled", False)), "after_days": min(60, max(1, int(wb.get("after_days", 3)))),
              "percent": min(90, max(1, int(wb.get("percent", 15)))), "hours": min(168, max(6, int(wb.get("hours", 48))))}
    except (TypeError, ValueError):
        wb = {"enabled": False, "after_days": 3, "percent": 15, "hours": 48}
    s["remind"] = {"enabled": bool(rm.get("enabled", True)), "days": days or [3, 1], "usage": usage, "winback": wb}
    bc = raw.get("bcast") if isinstance(raw.get("bcast"), dict) else {}
    s["bcast"] = {k: bc[k] for k in ("id", "ts", "audience", "text", "total", "sent", "failed", "running", "done_ts") if k in bc}
    s["auto"] = _normalize_shop_auto(raw.get("auto"))
    s["zp"] = _normalize_shop_zp(raw.get("zp"))
    rs = raw.get("reserve") if isinstance(raw.get("reserve"), dict) else {}
    try:
        rmax = min(3, max(1, int(rs.get("max", 2))))
    except (TypeError, ValueError):
        rmax = 2
    s["reserve"] = {"enabled": bool(rs.get("enabled", True)), "max": rmax}
    plans, seen = [], set()
    for p in raw.get("plans") if isinstance(raw.get("plans"), list) else []:
        try:
            pid = str(p["id"]).strip()[:12]
            if not pid or pid in seen or not str(p.get("template") or ""):
                continue
            seen.add(pid)
            plans.append({"id": pid, "name": str(p.get("name") or p["template"]).strip()[:60], "template": str(p["template"]),
                          "price": max(0, int(p.get("price") or 0)), "active": bool(p.get("active", True))})
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
    s["plans"] = plans
    cust = {}
    for uid, r in (raw.get("customers") if isinstance(raw.get("customers"), dict) else {}).items():
        if not isinstance(r, dict) or not str(uid).lstrip("-").isdigit():
            continue
        try:
            svcs = [{"pid": str(x.get("pid") or ""), "u": str(x["u"])[:64], "ts": int(x.get("ts") or 0),
                     **({"rem": {str(k): int(v) for k, v in x["rem"].items()}} if isinstance(x.get("rem"), dict) else {})}
                    for x in (r.get("services") if isinstance(r.get("services"), list) else []) if isinstance(x, dict) and x.get("u")]
            cust[str(uid)] = {"balance": min(SHOP_BAL_MAX, max(0, int(r.get("balance") or 0))), "name": str(r.get("name") or "")[:60],
                              "username": str(r.get("username") or "")[:40], "joined": int(r.get("joined") or 0), "banned": bool(r.get("banned")),
                              "test": int(r.get("test") or 0), "test_user": str(r.get("test_user") or "")[:64],
                              "test_exp": int(r.get("test_exp") or 0), "test_pid": str(r.get("test_pid") or "")[:40], "test_del": int(r.get("test_del") or 0),
                              "services": svcs, "log": [x for x in (r.get("log") if isinstance(r.get("log"), list) else []) if isinstance(x, dict)][-SHOP_LOG_MAX:]}
        except (TypeError, ValueError):
            continue
    s["customers"] = cust
    s["orders"] = [o for o in (raw.get("orders") if isinstance(raw.get("orders"), list) else []) if isinstance(o, dict) and o.get("id")][-SHOP_ORDER_MAX:]
    s["tx"] = [t for t in (raw.get("tx") if isinstance(raw.get("tx"), list) else []) if isinstance(t, dict) and t.get("id")][-SHOP_TX_MAX:]
    return s


def _clean_nets(v) -> list[str]:
    import ipaddress
    out = []
    for x in v if isinstance(v, (list, tuple)) else []:
        try:
            out.append(str(ipaddress.ip_network(str(x).strip(), strict=False)))
        except ValueError:
            continue
    return list(dict.fromkeys(out))[:50]


def ip_allowed(ip: str) -> bool:
    """فهرست خالی = همه مجازند. خود سرور (loopback) همیشه مجاز است."""
    import ipaddress
    nets = load_config_ro()["security"]["allow_ips"]
    if not nets:
        return True
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    a = getattr(a, "ipv4_mapped", None) or a
    return a.is_loopback or any(a in ipaddress.ip_network(n) for n in nets)


# ───────────────────────────── توقف موقت فروش ─────────────────────────────
def paused(kind: str, cfg: dict | None = None) -> str:
    """متن توقف برای مشتری/نماینده؛ خالی = فروش باز است. kind: shop | rep"""
    p = (cfg or load_config_ro())["pause"]
    return (p["note"] or "فروش موقتاً متوقف است؛ لطفاً کمی بعد دوباره امتحان کنید.") if p[kind] else ""


def set_pause(shop: bool | None = None, rep: bool | None = None, note: str | None = None) -> dict:
    def mut(c):
        for k, v in (("shop", shop), ("rep", rep), ("note", note)):
            if v is not None:
                c["pause"][k] = v
    return update_config(mut)["pause"]


def _normalize(data: dict) -> dict:
    cfg = copy.deepcopy(DEFAULT_CFG)
    if isinstance(data, dict):
        cfg.update(data)
    tpls = {}
    for name, t in (cfg.get("templates") or {}).items():
        try:
            mode = t.get("mode") if t.get("mode") in ("on_hold", "active") else "on_hold"
            kind = t.get("kind")
            if kind not in ("single", "group"):   # مهاجرت: نام‌های همکاری ← گروهی، بقیه ← تکی
                kind = "group" if re.search(r"hamkari|همکار", str(name), re.I) else "single"
            tpls[str(name)] = {"gb": max(0, _num(t.get("gb", 0))), "days": max(0, int(t.get("days", 0))), "mode": mode, "kind": kind,
                          "price": max(0, int(_num(t.get("price", 0))))}
        except (TypeError, ValueError, AttributeError):
            continue
    if not tpls:
        tpls = copy.deepcopy(DEFAULT_TEMPLATES)
    cfg["templates"] = tpls
    if cfg.get("active_template") not in tpls:
        cfg["active_template"] = next(iter(tpls))
    if cfg.get("active_group_template") not in tpls:
        cfg["active_group_template"] = next((n for n, t in tpls.items() if t["kind"] == "group"), "")
    ids = []
    for x in cfg.get("admin_ids") or []:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            pass
    cfg["admin_ids"] = ids
    cfg["panels"] = _normalize_panels(cfg, data if isinstance(data, dict) else {})
    for k in ("panel_url", "sub_url", "username", "password", "verify_ssl", "services"):
        cfg.pop(k, None)
    ids = [p["id"] for p in cfg["panels"]]
    if cfg.get("active_panel") not in ids:
        cfg["active_panel"] = ids[0] if ids else ""
    if not isinstance(cfg.get("web"), dict):
        cfg["web"] = {}
    for k, v in DEFAULT_CFG["web"].items():
        cfg["web"].setdefault(k, v)
    w_ = cfg["web"]
    w_["recovery"] = [str(x) for x in w_["recovery"]][:12] if isinstance(w_.get("recovery"), list) else []
    w_["known_ips"] = [str(x)[:64] for x in w_["known_ips"]][-30:] if isinstance(w_.get("known_ips"), list) else []
    w_["totp"] = str(w_.get("totp") or "")
    w_["totp_pending"] = str(w_.get("totp_pending") or "")
    try:
        w_["totp_last"] = int(w_.get("totp_last") or 0)
    except (TypeError, ValueError):
        w_["totp_last"] = 0
    sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
    try:
        thr = max(0, int(sec.get("wallet_code_threshold", 2000000)))
    except (TypeError, ValueError):
        thr = 2000000
    cfg["security"] = {"wallet_code_threshold": thr, "allow_ips": _clean_nets(sec.get("allow_ips"))}
    ps = cfg.get("pause") if isinstance(cfg.get("pause"), dict) else {}
    cfg["pause"] = {"shop": bool(ps.get("shop")), "rep": bool(ps.get("rep")), "note": str(ps.get("note") or "")[:200]}
    cfg["staff"] = {str(k): {"label": str(v.get("label") or "")[:40], "role": v["role"], "salt": str(v.get("salt") or ""), "hash": str(v["hash"]),
                             **({"iter": v["iter"]} if v.get("iter") else {}), "totp": str(v.get("totp") or ""), "totp_last": int(v.get("totp_last") or 0),
                             "blocked": bool(v.get("blocked")), "created": int(v.get("created") or 0)}
                    for k, v in (cfg.get("staff") if isinstance(cfg.get("staff"), dict) else {}).items()
                    if isinstance(v, dict) and v.get("role") in STAFF_ROLES and v.get("hash") and REP_NAME_RE.fullmatch(str(k))}
    cfg["login_log"] = [{"ts": float(x.get("ts") or 0), "ip": str(x.get("ip") or "")[:64], "user": str(x.get("user") or "")[:60], "ok": bool(x.get("ok")), "why": str(x.get("why") or "")[:60]}
                        for x in (cfg.get("login_log") if isinstance(cfg.get("login_log"), list) else []) if isinstance(x, dict)][-300:]
    ssl_cfg = copy.deepcopy(DEFAULT_CFG["ssl"])
    if isinstance(cfg.get("ssl"), dict):
        ssl_cfg.update({k: v for k, v in cfg["ssl"].items() if k in ssl_cfg})
    ssl_cfg["enabled"] = bool(ssl_cfg["enabled"])
    for k in ("cert", "key", "domain", "error"):
        ssl_cfg[k] = str(ssl_cfg.get(k) or "").strip()
    cfg["ssl"] = ssl_cfg
    sales = copy.deepcopy(DEFAULT_CFG["sales"])
    if isinstance(cfg.get("sales"), dict):
        sales.update(cfg["sales"])
    for k in ("hamkari_service_ids", "hamkari_service_names", "ignore_service_names", "single_prices"):
        if not isinstance(sales.get(k), list):
            sales[k] = copy.deepcopy(DEFAULT_CFG["sales"][k])
    sales["single_prices"] = [p for p in sales["single_prices"] if isinstance(p, dict) and {"gb", "months", "price"} <= p.keys()]
    for k in ("poll_seconds", "hamkari_per_gb"):
        try:
            sales[k] = int(sales[k])
        except (TypeError, ValueError):
            sales[k] = DEFAULT_CFG["sales"][k]
    cfg["sales"] = sales
    pre = str(cfg.get("default_prefix") or "")
    cfg["default_prefix"] = pre if re.fullmatch(r"[A-Za-z0-9_]{0,28}", pre) else DEFAULT_CFG["default_prefix"]
    alerts = copy.deepcopy(DEFAULT_CFG["smart_alerts"])
    if isinstance(cfg.get("smart_alerts"), dict):
        alerts.update({k: v for k, v in cfg["smart_alerts"].items() if k in alerts})
    for k in ("low_rep_wallet", "panel_down", "backup_failed", "topup_request"):
        alerts[k] = bool(alerts[k])
    try:
        alerts["low_wallet_threshold"] = max(0, int(alerts["low_wallet_threshold"]))
    except (TypeError, ValueError):
        alerts["low_wallet_threshold"] = DEFAULT_CFG["smart_alerts"]["low_wallet_threshold"]
    cfg["smart_alerts"] = alerts
    dfl = copy.deepcopy(DEFAULT_CFG["defaults"])
    if isinstance(cfg.get("defaults"), dict):
        for old in ("create_send_link", "create_send_qr"):        # مهاجرت: قبلاً مشترک بود؛ حالا برای تکی و گروهی جدا
            if old in cfg["defaults"]:
                for m in ("single", "group"):
                    cfg["defaults"].setdefault(f"{old}_{m}", cfg["defaults"][old])
        dfl.update({k: bool(v) for k, v in cfg["defaults"].items() if k in dfl})
    cfg["defaults"] = dfl
    cfg["audit_log"] = [x for x in cfg.get("audit_log", []) if isinstance(x, dict)][-AUDIT_MAX:] if isinstance(cfg.get("audit_log"), list) else []
    for key in ("monitor", "reminders", "backup"):
        sec = copy.deepcopy(DEFAULT_CFG[key])
        if isinstance(cfg.get(key), dict):
            sec.update(cfg[key])
        for k, dv in DEFAULT_CFG[key].items():
            if isinstance(dv, bool):
                sec[k] = bool(sec[k])
            elif isinstance(dv, str):
                sec[k] = str(sec[k] or "")[:128]
            else:
                try:
                    sec[k] = max(1, int(sec[k]))
                    if key == "backup" and k == "interval_min":
                        sec[k] = min(1440, max(5, sec[k]))
                except (TypeError, ValueError):
                    sec[k] = dv
        cfg[key] = sec
    if cfg.get("next_plan_mode") not in ("duration", "chain"):
        cfg["next_plan_mode"] = DEFAULT_CFG["next_plan_mode"]
    und = copy.deepcopy(DEFAULT_CFG["undo"])
    if isinstance(cfg.get("undo"), dict):
        und.update({k: v for k, v in cfg["undo"].items() if k in und})
    und["enabled"] = bool(und["enabled"])
    for k in ("keep", "days", "bulk_max"):
        try:
            und[k] = max(1, int(und[k]))
        except (TypeError, ValueError):
            und[k] = DEFAULT_CFG["undo"][k]
    cfg["undo"] = und
    un = cfg.get("unpaid") if isinstance(cfg.get("unpaid"), dict) else {}
    try:
        hrs = min(24 * 365, max(1, int(un.get("hours", DEFAULT_CFG["unpaid"]["hours"]))))
    except (TypeError, ValueError):
        hrs = DEFAULT_CFG["unpaid"]["hours"]
    pend = {}
    for pid, m in (un.get("pending") if isinstance(un.get("pending"), dict) else {}).items():
        if not isinstance(m, dict):
            continue
        for uname, rec in m.items():
            try:
                pend.setdefault(str(pid), {})[str(uname)] = {"due": int(rec["due"]), "set": int(rec.get("set") or 0)}
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
    cfg["unpaid"] = {"hours": hrs, "pending": pend}
    reps = {}
    for rid, r in (cfg.get("reps") if isinstance(cfg.get("reps"), dict) else {}).items():
        if isinstance(r, dict) and r.get("name") and r.get("salt") and r.get("hash"):
            reps[str(rid)] = {"name": str(r["name"]), "label": str(r.get("label") or "")[:60], "salt": str(r["salt"]), "hash": str(r["hash"]), "iter": max(0, int(r.get("iter") or 0)),
                              "blocked": bool(r.get("blocked")), "created": int(r.get("created") or 0),
                              "locked": bool(r.get("locked")), "fails": max(0, int(r.get("fails") or 0)), "locked_at": int(r.get("locked_at") or 0),
                              "balance": int(r.get("balance") or 0), "panel": str(r.get("panel") or ""), "next_plan": bool(r.get("next_plan")),
                              "debt_on": bool(r.get("debt_on")), "debt": max(0, int(r.get("debt") or 0)), "debt_req": _debt_req_clean(r.get("debt_req")), "debt_pay": _debt_req_clean(r.get("debt_pay")), "debt_log": _debt_log_clean(r.get("debt_log")),
                              "tpls": [str(x) for x in (r.get("tpls") if isinstance(r.get("tpls"), list) else []) if str(x) in tpls],
                              "log": [e for e in (r.get("log") if isinstance(r.get("log"), list) else []) if isinstance(e, dict)][-WALLET_LOG_MAX:]}
    cfg["reps"] = reps
    cfg["debt_feature"] = bool(cfg.get("debt_feature"))
    tu = []
    for t in (cfg.get("topups") if isinstance(cfg.get("topups"), list) else []):
        try:
            if isinstance(t, dict) and str(t.get("rid")) in reps:
                _tr = {"id": str(t["id"]), "rid": str(t["rid"]), "amount": max(0, int(t.get("amount") or 0)), "note": str(t.get("note") or "")[:200],
                       "ts": int(t.get("ts") or 0), "status": t.get("status") if t.get("status") in ("pending", "approved", "rejected") else "pending",
                       "done": int(t.get("done") or 0)}
                if t.get("mode") == "auto":                       # شارژ خودکار با پیامک بانک
                    _tr.update(mode="auto", base=max(0, int(t.get("base") or 0)), pay_amount=max(0, int(t.get("pay_amount") or 0)),
                               exp=int(t.get("exp") or 0), hold=str(t.get("hold") or "")[:120], auto_ok=bool(t.get("auto_ok")), cts=int(t.get("cts") or 0))
                tu.append(_tr)
        except (TypeError, ValueError, KeyError):
            continue
    cfg["topups"] = tu[-TOPUP_MAX:]
    wi = []
    for x in (cfg.get("wallet_income") if isinstance(cfg.get("wallet_income"), list) else []):
        try:
            if isinstance(x, dict) and int(x.get("amount") or 0) != 0:      # منفی = کسر ادمین (اصلاح شارژ)
                wi.append({"ts": float(x["ts"]), "rid": str(x.get("rid") or ""), "amount": int(x["amount"])})
        except (TypeError, ValueError, KeyError):
            continue
    cfg["wallet_income"] = wi[-WALLET_INCOME_MAX:]
    wt = []
    for x in (cfg.get("wallet_tx") if isinstance(cfg.get("wallet_tx"), list) else []):
        try:
            if isinstance(x, dict) and str(x.get("id") or ""):
                wt.append({"id": str(x["id"])[:80], "ts": float(x.get("ts") or 0), "rid": str(x.get("rid") or ""), "kind": str(x.get("kind") or ""),
                           "amount": int(x.get("amount") or 0), "balance": int(x.get("balance") or 0),
                           "state": str(x.get("state") or "done")[:12], "user": str(x.get("user") or "")[:128], "alerted": bool(x.get("alerted"))})
        except (TypeError, ValueError):
            continue
    cfg["wallet_tx"] = wt[-WALLET_TX_MAX:]
    rs = []
    for x in (cfg.get("rep_sales") if isinstance(cfg.get("rep_sales"), list) else []):
        try:
            if isinstance(x, dict) and int(x.get("amount") or 0) != 0:
                rec = {"ts": float(x["ts"]), "rid": str(x.get("rid") or ""), "amount": int(x["amount"])}
                # Keep sale metadata so the representative dashboard can group
                # successful creations/renewals by GB, duration and template.
                meta = x.get("meta")
                if isinstance(meta, dict):
                    action = str(meta.get("action") or "new")
                    if action not in ("new", "renew", "next"):
                        action = "new"
                    try:
                        gb = max(0, int(meta.get("gb") or 0))
                        days = max(0, int(meta.get("days") or 0))
                    except (TypeError, ValueError):
                        gb, days = 0, 0
                    clean_meta = {"action": action, "gb": gb, "days": days}
                    if meta.get("template") is not None:
                        clean_meta["template"] = str(meta.get("template"))[:80]
                    if meta.get("username") is not None:
                        clean_meta["username"] = str(meta.get("username"))[:128]
                    rec["meta"] = clean_meta
                rs.append(rec)
        except (TypeError, ValueError, KeyError):
            continue
    cfg["rep_sales"] = rs[-REP_SALES_MAX:]
    ru = {}
    for pid, m in (cfg.get("rep_users") if isinstance(cfg.get("rep_users"), dict) else {}).items():
        if isinstance(m, dict):
            ru[str(pid)] = {str(u): str(r) for u, r in m.items() if str(r) in reps}
    cfg["rep_users"] = ru
    rn = {}
    for pid, m in (cfg.get("rep_notes") if isinstance(cfg.get("rep_notes"), dict) else {}).items():
        if isinstance(m, dict):
            v = {str(u): str(n).strip()[:REP_NOTE_MAX] for u, n in m.items() if str(u) in ru.get(str(pid), {}) and str(n).strip()}
            if v:
                rn[str(pid)] = v
    cfg["rep_notes"] = rn
    rp = {}
    for pid, m in (cfg.get("rep_paid") if isinstance(cfg.get("rep_paid"), dict) else {}).items():
        if isinstance(m, dict):
            v = {}
            for u, ts in m.items():
                if str(u) in ru.get(str(pid), {}):
                    try:
                        v[str(u)] = int(ts) or 1
                    except (TypeError, ValueError):
                        v[str(u)] = 1
            if v:
                rp[str(pid)] = v
    cfg["rep_paid"] = rp
    cfg["shop"] = _normalize_shop(cfg.get("shop"))
    for k in ("max_batch", "max_qr", "web_port"):
        try:
            cfg[k] = int(cfg[k])
        except (TypeError, ValueError):
            cfg[k] = DEFAULT_CFG[k]
    return cfg


# لیست‌های سنگینِ فقط‌افزودنی: عنصرهایشان هیچ‌جا درجا تغییر نمی‌کند (فقط append یا جایگزینی کل لیست)، پس در کپی فقط خودِ لیست
# کپی می‌شود. کپی عمیقِ ده‌ها هزار رکورد در هر درخواست باعث می‌شد وب‌پنل (به‌خصوص صفحه‌ی تنظیمات و لیست کاربران) کند شود.
_HEAVY_LISTS = ("rep_sales", "wallet_income", "audit_log", "login_log")


def _copy_cfg(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if k in _HEAVY_LISTS and isinstance(v, list):
            out[k] = list(v)
        else:
            out[k] = pickle.loads(pickle.dumps(v, pickle.HIGHEST_PROTOCOL))      # چندین برابر سریع‌تر از copy.deepcopy روی داده‌ی JSON
    return out


def _parse_sections(raw: dict[str, str]) -> dict:
    return secretbox.reveal({k: json.loads(v) for k, v in raw.items()}, CONFIG_FILE)


def _assemble(raw: dict[str, str], lists: dict[str, list]) -> dict:
    """لیست‌های بزرگ قبلاً پاک‌سازی شده‌اند و دوباره پیمایش نمی‌شوند؛ فقط بخش‌های کوچک نرمال می‌شوند."""
    return {**_normalize({k: json.loads(v) for k, v in raw.items()}), **lists}


_LIST_CAPS = {"rep_sales": REP_SALES_MAX, "wallet_income": WALLET_INCOME_MAX, "wallet_tx": WALLET_TX_MAX, "audit_log": AUDIT_MAX, "login_log": 300}


def _list_patch(name: str, cur: list, new: list) -> dict:
    """تفاوت دو لیست: حذف از ابتدا (drop)، تغییر درجا (edits) و افزودن به انتها (tail)؛ اگر شباهتی نبود کل لیست (full)."""
    full = _normalize({name: new})[name] if not cur or not new else None
    if full is None:
        try:
            i = cur.index(new[0])
        except ValueError:
            i = 0
        n = len(cur) - i
        ed = [j for j in range(min(n, len(new))) if cur[i + j] is not new[j] and cur[i + j] != new[j]]
        if n > len(new) or len(ed) > 200:
            full = _normalize({name: new})[name]
        else:
            fixed, tail = _normalize({name: [new[j] for j in ed]})[name], _normalize({name: new[n:]})[name]
            if len(fixed) != len(ed):                                # نرمال‌سازی رکوردی را رد کرد
                full = _normalize({name: new})[name]
            else:
                val = cur[i:]
                for j, x in zip(ed, fixed):
                    val[j] = x
                extra = max(0, len(val) + len(tail) - _LIST_CAPS[name])
                if extra <= len(val):
                    edits = {j - extra: x for j, x in zip(ed, fixed) if j >= extra}
                    return {"value": val[extra:] + tail, "was": len(cur), "drop": i + extra, "edits": edits, "tail": tail}
                full = (val + tail)[-_LIST_CAPS[name]:]
    return {"value": full}


def _migrate_json() -> None:
    """اولین اجرای نسخه‌ی جدید: config.json موجود یک‌بار وارد پایگاه داده و سپس کنار گذاشته می‌شود (حذف نمی‌شود).
    فایل خراب باعث توقف می‌شود؛ هیچ‌وقت با تنظیمات خالی جایگزین نمی‌شود."""
    if not os.path.exists(CONFIG_FILE) or _store.rev():
        return
    with _CfgLock():
        if _store.rev() or not os.path.exists(CONFIG_FILE):          # پروسه‌ی دیگر زودتر انجام داد
            return
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("ساختار فایل درست نیست")
        except (OSError, ValueError) as e:
            raise StoreError(f"config.json خوانده نشد و مهاجرت انجام نشد؛ فایل دست‌نخورده ماند: {e}") from e
        cfg = _normalize(data)
        _store.write(secretbox.protect(cfg, CONFIG_FILE), ledger=ledger_rows({}, cfg))
        kept = f"{CONFIG_FILE}.migrated-{time.strftime('%Y%m%d-%H%M%S')}"
        os.replace(CONFIG_FILE, kept)
        os.chmod(kept, 0o600)
        log.info("مهاجرت به پایگاه داده انجام شد؛ فایل قبلی: %s", kept)


def _cached_cfg() -> dict:
    """کش را (در صورت تغییر نسخه‌ی پایگاه داده) تازه می‌کند و خودِ شیء کش را برمی‌گرداند (بدون کپی)."""
    data = _cache["data"]
    if data is not None and _cache["rev"] == _store.rev():
        return data
    with _lock:
        if _cache["data"] is None:
            _migrate_json()
        if _cache["data"] is None or _cache["rev"] != _store.rev():
            since = _cache["rev"] or 0
            rev, ch = _store.changes(since if since <= _store.rev() else 0)
            keep = 0 < since <= rev
            raw = dict(_cache["raw"]) if keep else {}
            lists = {k: _cache["data"][k] for k in LIST_SECTIONS} if keep else dict.fromkeys(LIST_SECTIONS, [])
            for k, v in ch.items():
                if k in LIST_SECTIONS:
                    lists[k] = _normalize({k: json.loads(v) if v else []})[k]
                elif v is None:
                    raw.pop(k, None)
                else:                                                # متن باز (رمزگشایی‌شده) نگه داشته می‌شود تا مقایسه‌ی تغییر درست باشد
                    raw[k] = _dumps(_parse_sections({k: v})[k])
            _cache.update(data=_assemble(raw, lists), raw=raw, rev=rev)
        return _cache["data"]


def load_config_ro() -> dict:
    """نسخه‌ی فقط‌خواندنی (بدون کپی). نتیجه (و زیرمجموعه‌هایش) را هرگز تغییر ندهید؛ فقط برای خواندن یا ساختن پاسخ."""
    return _cached_cfg()


def load_config() -> dict:
    """کانفیگ را می‌خواند؛ تا وقتی فایل تغییر نکرده از کش استفاده می‌کند (بدون I/O اضافه). خروجی کپیِ قابل‌تغییر است."""
    with _lock:
        return _copy_cfg(_cached_cfg())


def save_config(cfg: dict, force: bool = False) -> None:
    """ذخیره‌ی اتمیک در پایگاه داده؛ فقط بخش‌های تغییرکرده نوشته می‌شوند. force: بازنویسی همه (برای چرخش کلید)."""
    with _CfgLock():
        old = _cached_cfg()
        raw = _cache["raw"]
        txt = {k: _dumps(v) for k, v in cfg.items() if k not in LIST_SECTIONS}
        changed = {k: cfg[k] for k, t in txt.items() if force or raw.get(k) != t}
        patches = {k: _list_patch(k, old[k], cfg.get(k) or []) for k in LIST_SECTIONS if old[k] != (cfg.get(k) or [])}
        removed = [k for k in raw if k not in txt]
        if not changed and not removed and not patches:
            return
        led = ledger_rows(old, cfg) if "reps" in changed or "shop" in changed else []
        rev = _store.write(secretbox.protect(changed, CONFIG_FILE), removed, led, patches)
        fresh = {k: (t if k in changed else raw[k]) for k, t in txt.items()}
        _cache.update(data=_assemble(fresh, {k: patches[k]["value"] if k in patches else old[k] for k in LIST_SECTIONS}), raw=fresh, rev=rev)


def config_backup_bytes() -> bytes:
    """همه‌ی تنظیمات و داده به شکل JSON قابل‌حمل (سازگار با بکاپ‌های نسخه‌ی قبل). رازها رمزگشایی‌شده‌اند تا روی سرور دیگر هم بازیابی شود."""
    return _dumps(load_config_ro()).encode("utf-8")


def export_config(path: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".cfg-")
    try:
        with os.fdopen(fd, "wb") as f:                               # mkstemp دسترسی 600 می‌دهد
            f.write(config_backup_bytes())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def ledger_check(cfg: dict | None = None) -> dict:
    """زنجیره‌ی دفتر کل را از اول بررسی و آخرین موجودی‌اش را با موجودی فعلی نماینده‌ها و مشتری‌ها مقایسه می‌کند."""
    cfg = cfg or load_config_ro()
    r = _store.verify_chain("ledger")
    last = _store.last_balances() if r["ok"] else {}
    now = {**{f"rep:{k}": int(v["balance"]) for k, v in cfg["reps"].items()},
           **{f"cust:{k}": int(v.get("balance") or 0) for k, v in cfg["shop"]["customers"].items()}}
    r["mismatch"] = [{"rid": k, "balance": b, "ledger": last.get(k, 0)} for k, b in now.items() if b != last.get(k, 0)] if r["ok"] else []
    return r


class _AuditChain:
    @staticmethod
    def verify() -> dict:
        return _store.verify_chain("audit")


_auditlog = _AuditChain()


# ───────────────────────────── رمزنگاری بکاپ ─────────────────────────────
ENC_BACKUP_FORMAT = "rebecca-encrypted-backup"
_ENC_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}


def _enc_key(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password.encode("utf-8"))


def encrypt_backup(data: bytes, password: str) -> bytes:
    """بکاپ را با رمز رمزنگاری می‌کند (AES-256-GCM + کلید مشتق‌شده با scrypt). خروجی یک JSON کوچک است."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _enc_key(password, salt, **_ENC_SCRYPT)
    ct = AESGCM(key).encrypt(nonce, data, ENC_BACKUP_FORMAT.encode())
    env = {"format": ENC_BACKUP_FORMAT, "version": 1, "kdf": "scrypt", **_ENC_SCRYPT,
           "salt": base64.b64encode(salt).decode(), "nonce": base64.b64encode(nonce).decode(),
           "data": base64.b64encode(ct).decode()}
    return json.dumps(env).encode("utf-8")


def is_encrypted_backup(text: str) -> bool:
    try:
        d = json.loads(text)
    except ValueError:
        return False
    return isinstance(d, dict) and d.get("format") == ENC_BACKUP_FORMAT


def decrypt_backup(text: str, password: str) -> bytes:
    """بکاپ رمزنگاری‌شده ← محتوای اصلی. رمز اشتباه یا فایل خراب: ValueError."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        env = json.loads(text)
        if env.get("format") != ENC_BACKUP_FORMAT or env.get("kdf") != "scrypt":
            raise ValueError
        n, r, p = int(env["n"]), int(env["r"]), int(env["p"])
        if not (2 ** 10 <= n <= 2 ** 20 and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4):
            raise ValueError
        salt, nonce, ct = (base64.b64decode(env[k]) for k in ("salt", "nonce", "data"))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("فایل بکاپ رمزنگاری‌شده خراب یا ناقص است.")
    try:
        return AESGCM(_enc_key(password, salt, n, r, p)).decrypt(nonce, ct, ENC_BACKUP_FORMAT.encode())
    except InvalidTag:
        raise ValueError("رمز بکاپ اشتباه است (یا فایل دستکاری شده).")


def update_config(mutator) -> dict:
    with _CfgLock():
        cfg = load_config()
        mutator(cfg)
        save_config(cfg)
        return cfg          # همان نسخه‌ی تغییرداده‌شده؛ خواندن دوباره‌ی کل فایل (و نرمال‌سازی آن) لازم نیست


# ───────────────────────────── تمدید «واریز نشده» ─────────────────────────────
def unpaid_mark(pid: str, username: str, hours: int | None = None) -> int:
    """کاربر را «واریز نشده» ثبت می‌کند؛ بعد از `hours` ساعت (پیش‌فرض از تنظیمات) خودکار غیرفعال می‌شود. زمان سررسید را برمی‌گرداند."""
    due = 0

    def mut(c):
        nonlocal due
        h = int(hours) if hours else c["unpaid"]["hours"]
        h = min(24 * 365, max(1, h))
        now = int(time.time())
        due = now + h * 3600
        c["unpaid"]["pending"].setdefault(pid, {})[username] = {"due": due, "set": now}
    update_config(mut)
    return due


def unpaid_clear(pid: str, usernames) -> int:
    """«واریز شد» یا حذف از صف؛ تعداد ردیف‌های پاک‌شده را برمی‌گرداند."""
    names = [usernames] if isinstance(usernames, str) else list(usernames)
    n = 0

    def mut(c):
        nonlocal n
        m = c["unpaid"]["pending"].get(pid) or {}
        for u in names:
            if m.pop(u, None) is not None:
                n += 1
        if not m:
            c["unpaid"]["pending"].pop(pid, None)
    if names and any(u in (load_config()["unpaid"]["pending"].get(pid) or {}) for u in names):
        update_config(mut)
    return n


def unpaid_map(pid: str) -> dict:
    return load_config()["unpaid"]["pending"].get(pid, {})


def is_admin(uid: int) -> bool:
    return uid in load_config_ro()["admin_ids"]


# ─────────────────────── رمز وب‌پنل (PBKDF2 + کش) ───────────────────────
PBKDF2_ITERS = 600_000          # توصیه‌ی OWASP برای PBKDF2-HMAC-SHA256
_LEGACY_ITERS = 200_000          # رکوردهای قدیمی فیلد iter ندارند


def hash_password(pw: str, salt: str | None = None, iters: int | None = None) -> dict:
    salt = salt or secrets.token_hex(16)
    iters = int(iters or PBKDF2_ITERS)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), iters).hex()
    return {"salt": salt, "hash": h, "iter": iters}


def verify_password(pw: str, rec: dict) -> bool:
    """مقایسه‌ی زمان‌ثابت با همان تعداد تکراری که رکورد با آن ساخته شده (رکورد قدیمی = ۲۰۰هزار)."""
    try:
        iters = int(rec.get("iter") or _LEGACY_ITERS)
        got = hash_password(pw, rec["salt"], iters)["hash"]
    except (KeyError, ValueError, TypeError):
        return False
    return secrets.compare_digest(got, str(rec.get("hash") or ""))


def needs_rehash(rec: dict) -> bool:
    try:
        return int(rec.get("iter") or _LEGACY_ITERS) < PBKDF2_ITERS
    except (TypeError, ValueError):
        return True


def prune_attempts(d: dict, now: float, window: float, cap: int = 2000) -> None:
    """پاک‌کردن IPهایی که همه‌ی تلاش‌های ناموفقشان از پنجره‌ی زمانی گذشته (سقف حافظه).
    بدون این، هر IP که یک بار اشتباه بزند و دیگر برنگردد برای همیشه در دیکشنری می‌ماند و با اسکن/چرخش IP حافظه بی‌سقف رشد می‌کند.
    فقط وقتی اندازه از cap گذشت اجرا می‌شود تا در حالت عادی هزینه‌ای نداشته باشد؛ اگر بعد از پاک‌سازی هم پر بود، قدیمی‌ترین‌ها حذف می‌شوند."""
    if len(d) <= cap:
        return
    for k in [k for k, v in d.items() if not any(now - t < window for t in v)]:
        d.pop(k, None)
    if len(d) > cap:
        for k in sorted(d, key=lambda k: max(d[k]) if d[k] else 0)[: len(d) - cap]:
            d.pop(k, None)


_auth_ok: dict[str, float] = {}


def web_configured() -> bool:
    return bool(load_config_ro()["web"].get("hash"))


def check_web_login(user: str, pw: str) -> bool:
    w = load_config_ro()["web"]
    if not w.get("hash"):
        return False
    key = hashlib.sha256(f"{user}\0{pw}\0{w['hash']}".encode()).hexdigest()
    now = time.time()
    if _auth_ok.get(key, 0) > now:
        return True
    ok_user = secrets.compare_digest(user.encode(), str(w.get("user", "admin")).encode())
    ok_pass = verify_password(pw, w)
    if ok_user and ok_pass:
        if needs_rehash(w):                      # ارتقای بی‌صدای هش قدیمی (۲۰۰هزار) به ۶۰۰هزار با اولین ورود موفق
            def _up(c):
                if c["web"].get("hash") == w["hash"]:
                    c["web"].update(hash_password(pw))
            update_config(_up)
        if len(_auth_ok) > 50:
            _auth_ok.clear()
        _auth_ok[key] = now + 300
        return True
    return False


# ─────────────────────── ورود دومرحله‌ای (TOTP، RFC 6238) ───────────────────────
import base64
import hmac as _hmac
import struct


def totp_new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    mac = _hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    return f"{(struct.unpack('>I', mac[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_match(secret: str, code: str) -> int | None:
    """شماره‌ی گامِ منطبق (با ±۱ گام تحمل ساعت) یا None."""
    code = re.sub(r"\D", "", str(code or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")))
    if len(code) != 6 or not secret:
        return None
    now = int(time.time()) // 30
    for st in (now, now - 1, now + 1):
        if secrets.compare_digest(_totp_at(secret, st), code):
            return st
    return None


def totp_uri(secret: str, user: str) -> str:
    return f"otpauth://totp/Rebecca:{quote(user)}?secret={secret}&issuer=Rebecca&digits=6&period=30"


def _rec_hash(code: str) -> str:
    return hashlib.sha256(re.sub(r"[^a-z0-9]", "", code.lower()).encode()).hexdigest()


def totp_enabled() -> bool:
    return bool(load_config_ro()["web"].get("totp"))


def totp_verify_use(code: str) -> bool:
    """کد ۶ رقمی یا یکی از کدهای بازیابی را می‌پذیرد. هر کد فقط یک‌بار قابل استفاده است (ضد تکرار)."""
    ok = {"v": False}

    def mut(c):
        w = c["web"]
        if not w.get("totp"):
            return
        st = totp_match(w["totp"], code)
        if st is not None and st > int(w.get("totp_last") or 0):
            w["totp_last"] = st
            ok["v"] = True
            return
        if st is None:
            h = _rec_hash(str(code or ""))
            if len(re.sub(r"[^a-z0-9]", "", str(code or "").lower())) >= 8 and h in w["recovery"]:
                w["recovery"] = [x for x in w["recovery"] if x != h]
                ok["v"] = True
    update_config(mut)
    return ok["v"]


def totp_begin() -> dict:
    """ساخت راز جدید (هنوز فعال نیست تا کاربر با یک کد درست تأیید کند)."""
    sec = totp_new_secret()
    update_config(lambda c: c["web"].__setitem__("totp_pending", sec))
    return {"secret": sec, "uri": totp_uri(sec, load_config()["web"].get("user", "admin"))}


def totp_confirm(code: str) -> list[str]:
    """با کد درست، 2FA فعال می‌شود و ۸ کد بازیابی (فقط همین یک‌بار نمایش) برمی‌گردد."""
    codes: list[str] = []

    def mut(c):
        w = c["web"]
        sec = w.get("totp_pending")
        if not sec:
            raise ValueError("ابتدا «فعال‌سازی» را بزنید.")
        st = totp_match(sec, code)
        if st is None:
            raise ValueError("کد اشتباه است؛ کد فعلیِ اپلیکیشن را وارد کنید.")
        w["totp"], w["totp_pending"], w["totp_last"] = sec, "", st
        for _ in range(8):
            codes.append(secrets.token_hex(3) + "-" + secrets.token_hex(3))
        w["recovery"] = [_rec_hash(x) for x in codes]
        w["secret"] = secrets.token_hex(32)           # نشست‌های قبلی (بدون 2FA) باطل شوند
    update_config(mut)
    return codes


def totp_disable() -> None:
    def mut(c):
        c["web"].update(totp="", totp_pending="", totp_last=0, recovery=[])
    update_config(mut)


# ─────────────────────── مرحله‌ی دوم ورود، کد برای عملیات مالی بزرگ، بازیابی امن ───────────────────────
PRE_TTL = 300


def make_pre_token(user: str, remember: bool) -> str:
    """توکن کوتاه‌مدت بین «رمز درست» و «کد 2FA». کوکی نشست نیست و فقط برای /api/login/2fa قابل استفاده است."""
    import hmac
    key = _session_key()
    if key is None:
        raise ValueError("رمز وب‌پنل تنظیم نشده است.")
    body = f"2fa|{user}|{int(bool(remember))}|{int(time.time()) + PRE_TTL}"
    return body + "|" + hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def check_pre_token(tok: str) -> tuple[str, bool] | None:
    import hmac
    try:
        body, sig = str(tok).rsplit("|", 1)
        tag, user, rem, exp = body.split("|")
        key = _session_key()
        if tag != "2fa" or key is None or int(exp) < time.time():
            return None
        if hmac.compare_digest(sig, hmac.new(key, body.encode(), hashlib.sha256).hexdigest()):
            return user, rem == "1"
    except (ValueError, AttributeError):
        pass
    return None


def wallet_code_threshold() -> int:
    return int(load_config_ro()["security"].get("wallet_code_threshold", 2000000))


def code_needed_for(amount: int) -> bool:
    """عملیات مالی با مبلغِ ≥ آستانه، وقتی 2FA روشن است، کد تازه می‌خواهد. آستانه‌ی ۰ = خاموش."""
    thr = wallet_code_threshold()
    return totp_enabled() and thr > 0 and abs(int(amount)) >= thr


_WALLET_KEYS = ("wallet_tx", "wallet_income", "rep_sales", "topups", "audit_log", "login_log")


def restore_diff(cur: dict, new: dict) -> dict:
    """مقایسه‌ی وضعیت فعلی با بکاپ، قبل از بازیابی: کدام موجودی‌ها عوض می‌شود و چه تراکنش‌هایی از بین می‌رود."""
    rows = []
    for rid in set(cur["reps"]) | set(new["reps"]):
        a, b = cur["reps"].get(rid), new["reps"].get(rid)
        ref = a or b
        rows.append({"id": rid, "name": ref.get("label") or ref["name"], "now": a["balance"] if a else None, "backup": b["balance"] if b else None})
    changed = [r for r in rows if r["now"] != r["backup"]]
    changed.sort(key=lambda r: -abs((r["backup"] or 0) - (r["now"] or 0)))
    latest = 0.0
    for r in new["reps"].values():
        latest = max([latest] + [float(e.get("ts") or 0) for e in r.get("log", [])])
    for t in new.get("wallet_tx", []):
        latest = max(latest, float(t.get("ts") or 0))
    lost = sum(1 for r in cur["reps"].values() for e in r.get("log", []) if float(e.get("ts") or 0) > latest)
    return {"changed": changed[:40], "changed_n": len(changed),
            "total_now": sum(r["balance"] for r in cur["reps"].values()), "total_backup": sum(r["balance"] for r in new["reps"].values()),
            "only_now": [r["name"] for r in rows if r["backup"] is None], "only_backup": [r["name"] for r in rows if r["now"] is None],
            "lost_tx": lost, "backup_latest_ts": latest, "pending_topups_now": sum(1 for t in cur["topups"] if t.get("status") == "pending"),
            "shop_now": shop_totals(cur), "shop_backup": shop_totals(new)}


def restore_keep_wallet(new: dict, cur: dict) -> None:
    """بازیابی «فقط تنظیمات»: موجودی، تراکنش‌ها و لاگ‌های فعلی دست‌نخورده می‌مانند. نماینده‌ی فقط-در-فعلی حذف نمی‌شود،
    نماینده‌ی فقط-در-بکاپ با موجودی صفر اضافه می‌شود."""
    only_cur = set(cur["reps"]) - set(new["reps"])
    for rid, r in cur["reps"].items():
        if rid in new["reps"]:
            new["reps"][rid]["balance"], new["reps"][rid]["log"] = r["balance"], r["log"]
        else:
            new["reps"][rid] = r
    for rid, r in new["reps"].items():
        if rid not in cur["reps"]:
            r["balance"], r["log"] = 0, []
    for pid, m in cur["rep_users"].items():
        for u, rid in m.items():
            if rid in only_cur:
                new["rep_users"].setdefault(pid, {})[u] = rid
    for k in _WALLET_KEYS:
        new[k] = cur[k]
    # فروشگاه: تنظیمات از بکاپ می‌آید ولی موجودی مشتری‌ها، سفارش‌ها و دفتر تراکنش فعلی دست‌نخورده می‌ماند
    new["shop"] = {**new["shop"], "customers": cur["shop"]["customers"], "orders": cur["shop"]["orders"], "tx": cur["shop"]["tx"]}
    new["shop"]["zp"] = {**new["shop"]["zp"], "pays": cur["shop"]["zp"]["pays"]}          # دفتر پرداخت‌های زرین‌پال هم مثل سفارش‌ها دست‌نخورده می‌ماند


def preserve_security(new: dict, cur: dict) -> None:
    """بازیابی هرگز ورود دومرحله‌ای را خاموش یا عوض نمی‌کند (بکاپ قدیمی ممکن است قبل از فعال‌شدن 2FA باشد)."""
    if cur["web"].get("totp"):
        for k in ("totp", "totp_pending", "totp_last", "recovery"):
            new["web"][k] = cur["web"][k]
    new["web"]["known_ips"] = cur["web"]["known_ips"]
    new["security"] = cur["security"]
    new["staff"] = cur["staff"]                    # بکاپ قدیمی نباید همکار حذف‌شده یا مسدود را برگرداند


# ─────────────────────── لاگ تلاش‌های ورود ───────────────────────
_login_last: dict[str, float] = {}


def login_log_add(ip: str, user: str, ok: bool, why: str = "") -> bool:
    """ثبت تلاش ورود. ناموفق‌ها برای هر IP حداکثر هر ۱۰ ثانیه یک‌بار ثبت می‌شوند (ضد پر کردن لاگ). خروجی: True اگر ورود موفق از IP جدید بود."""
    now = time.time()
    if not ok:
        if now - _login_last.get(ip, 0) < 10:
            return False
        _login_last[ip] = now
        if len(_login_last) > 500:
            _login_last.clear()
    new_ip = {"v": False}

    def mut(c):
        c["login_log"].append({"ts": now, "ip": ip, "user": str(user)[:60], "ok": bool(ok), "why": why})
        c["login_log"] = c["login_log"][-300:]
        if ok and why == "admin":
            kn = c["web"]["known_ips"]
            if ip not in kn:
                new_ip["v"] = bool(kn)               # اولین ورود بعد از نصب «جدید» حساب نمی‌شود
                kn.append(ip)
                c["web"]["known_ips"] = kn[-30:]
    update_config(mut)
    return new_ip["v"]


# ─────────────────────── نشست ورود (کوکی امضاشده) ───────────────────────
SESSION_SHORT = 12 * 3600
SESSION_LONG = 30 * 86400


def _session_key() -> bytes | None:
    """کلید امضا = راز تصادفی + هش رمز؛ با عوض شدن رمز همه‌ی نشست‌های قبلی باطل می‌شوند."""
    cfg = load_config_ro()
    w = cfg["web"]
    if not w.get("hash"):
        return None
    if not w.get("secret"):
        def mut(c):
            if not c["web"].get("secret"):
                c["web"]["secret"] = secrets.token_hex(32)
        cfg = update_config(mut)
        w = cfg["web"]
    return f"{w['secret']}|{w['hash']}".encode()


def make_session(user: str, long: bool = False, sid: str = "") -> tuple[str, int]:
    """توکن امضاشده‌ی نشست: user|exp|sid|sig — sid شناسه‌ی نشست سمت سرور است (sessions.json) تا بشود فوری ابطالش کرد."""
    key = _session_key()
    if key is None:
        raise ValueError("رمز وب‌پنل تنظیم نشده است.")
    ttl = SESSION_LONG if long else SESSION_SHORT
    exp = int(time.time()) + ttl
    body = f"{user}|{exp}|{sid}"
    import hmac
    sig = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}|{sig}", ttl


def parse_session(token: str) -> dict | None:
    """اگر امضای توکن معتبر و منقضی نشده باشد {"user", "exp", "sid"} برمی‌گرداند (بدون بررسی sessions.json)."""
    import hmac
    try:
        user, exp, sid, sig = str(token).rsplit("|", 3)
        key = _session_key()
        if key is None or int(exp) < time.time():
            return None
        good = hmac.new(key, f"{user}|{exp}|{sid}".encode(), hashlib.sha256).hexdigest()
        cfg = load_config_ro()
        known = secrets.compare_digest(user.encode(), str(cfg["web"].get("user", "admin")).encode())
        if user.startswith(STAFF_PREFIX):
            st = cfg["staff"].get(user[len(STAFF_PREFIX):])
            known = bool(st and not st["blocked"])
        if hmac.compare_digest(sig, good) and known:
            return {"user": user, "exp": int(exp), "sid": sid}
    except (ValueError, AttributeError):
        pass
    return None


def check_session(token: str) -> str | None:
    """نام کاربر را برمی‌گرداند اگر نشست معتبر باشد."""
    s = parse_session(token)
    return s["user"] if s else None


# ───────────────────────────── نمایندگان ─────────────────────────────
REP_COOKIE_TTL = 12 * 3600


def _rep_find(cfg: dict, name: str) -> tuple[str, dict] | None:
    n = (name or "").strip().lower()
    return next(((rid, r) for rid, r in cfg["reps"].items() if r["name"].lower() == n), None)


def create_rep(name: str, password: str = "", label: str = "") -> dict:
    """نماینده‌ی جدید؛ اگر رمز خالی باشد تصادفی ساخته می‌شود. رمز فقط همین یک بار برگردانده می‌شود."""
    name = (name or "").strip()
    if not REP_NAME_RE.fullmatch(name):
        raise ValueError("نام کاربری نماینده: ۳ تا ۳۲ حرف انگلیسی، عدد، _ . -")
    password = password or secrets.token_urlsafe(9)
    if len(password) < 8:
        raise ValueError("رمز نماینده حداقل ۸ کاراکتر باشد.")
    out = {}

    def mut(c):
        if name.lower() == str(c["web"].get("user", "admin")).lower() or _rep_find(c, name):
            raise ValueError("این نام کاربری قبلاً استفاده شده است.")
        rid = "r" + secrets.token_hex(4)
        c["reps"][rid] = {"name": name, "label": (label or "").strip()[:60], **hash_password(password), "blocked": False, "created": int(time.time()),
                          "locked": False, "fails": 0, "locked_at": 0,
                          "balance": 0, "panel": "", "next_plan": False, "debt_on": False, "debt": 0, "debt_req": None, "debt_pay": None, "debt_log": [], "tpls": [], "log": []}
        out.update(id=rid, name=name)
    update_config(mut)
    return {**out, "password": password}


def reset_rep_password(rid: str, password: str = "") -> str:
    password = password or secrets.token_urlsafe(9)
    if len(password) < 8:
        raise ValueError("رمز نماینده حداقل ۸ کاراکتر باشد.")

    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        c["reps"][rid].update(hash_password(password))
        c["reps"][rid].update(locked=False, fails=0, locked_at=0)      # رمز جدید = شروع تازه
    update_config(mut)
    return password


def set_rep_blocked(rid: str, blocked: bool) -> None:
    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        c["reps"][rid]["blocked"] = bool(blocked)
    update_config(mut)


def delete_rep(rid: str) -> None:
    def mut(c):
        c["reps"].pop(rid, None)
        for m in c["rep_users"].values():
            for u in [u for u, r in m.items() if r == rid]:
                del m[u]
        # یادداشت‌های کاربرهای حذف‌شده در نرمال‌سازی پاک می‌شود
    update_config(mut)


def check_rep_login(name: str, pw: str) -> tuple[str, bool] | None:
    """(rep_id, blocked) اگر نام و رمز درست باشد، وگرنه None."""
    f = _rep_find(load_config(), name)
    if not f:
        hash_password(pw or "x", "00" * 16)          # زمان پاسخ برای نام ناموجود هم مشابه باشد
        return None
    rid, r = f
    if verify_password(pw, r):
        return rid, r["blocked"]
    return None


REP_MAX_FAILS = 5


def rep_login(name: str, pw: str) -> tuple[str, str | None]:
    """ورود نماینده با قفل حساب: ("ok"|"bad"|"blocked"|"locked"|"locked_now"|"none", rep_id).

    ۵ رمز اشتباه پیاپی روی یک نماینده، همان حساب را موقتاً غیرفعال می‌کند ("locked_now" فقط در همان لحظه‌ی قفل شدن)؛
    تا وقتی مدیر دستی آزادش نکند، حتی با رمز درست هم وارد نمی‌شود. ورود موفق شمارنده را صفر می‌کند.
    """
    f = _rep_find(load_config(), name)
    if not f:
        hash_password(pw or "x", "00" * 16)          # زمان پاسخ برای نام ناموجود هم مشابه باشد
        return "none", None
    rid, r = f
    if r.get("locked"):
        return "locked", rid                          # رمز بررسی نمی‌شود تا حدس‌زدن روی حساب قفل‌شده ممکن نباشد
    if verify_password(pw, r):
        if r.get("fails") or needs_rehash(r):
            def ok(c):
                rr = c["reps"].get(rid)
                if rr:
                    rr["fails"] = 0
                    if needs_rehash(rr):         # ارتقای بی‌صدای هش قدیمی نماینده
                        rr.update(hash_password(pw))
            update_config(ok)
        return ("blocked" if r["blocked"] else "ok"), rid
    state = {"v": "bad"}

    def bad(c):
        rr = c["reps"].get(rid)
        if not rr or rr.get("locked"):
            return
        rr["fails"] = int(rr.get("fails") or 0) + 1
        if rr["fails"] >= REP_MAX_FAILS:
            rr["locked"], rr["locked_at"] = True, int(time.time())
            state["v"] = "locked_now"
    update_config(bad)
    return state["v"], rid


def unlock_rep(rid: str) -> None:
    """فعال‌سازی مجدد نماینده‌ای که به‌خاطر رمز اشتباه قفل شده."""
    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        c["reps"][rid].update(locked=False, fails=0, locked_at=0)
    update_config(mut)


def backup_summary(cfg: dict | None = None) -> dict:
    """شمارش نماینده‌ها و کاربرهای تخصیص‌یافته (برای نمایش در بکاپ/بازیابی)."""
    cfg = cfg or load_config()
    sh = shop_totals(cfg)
    return {"panels": len(cfg["panels"]), "reps": len(cfg["reps"]),
            "rep_users": sum(len(m) for m in cfg["rep_users"].values()),
            "shop_customers": sh["customers"], "shop_balance": sh["balance"], "shop_orders": sh["orders"],
            "shop_services": sh["services"]}


def shop_totals(cfg: dict) -> dict:
    """شمارش کاربران، جمع موجودی، سفارش‌ها و سرویس‌های فروشگاه (برای کپشن بکاپ و پیش‌نمایش بازیابی)."""
    sh = cfg.get("shop") or {}
    cu = sh.get("customers") or {}
    return {"customers": len(cu), "balance": sum(int(r.get("balance") or 0) for r in cu.values()),
            "orders": len(sh.get("orders") or []), "services": sum(len(r.get("services") or []) for r in cu.values())}


def _rep_key(rep: dict) -> bytes | None:
    k = _session_key()
    return None if k is None else k + b"|rep|" + rep["hash"].encode()      # با عوض شدن رمز نماینده، نشست‌هایش باطل می‌شود


def make_rep_session(rid: str) -> tuple[str, int]:
    import hmac
    rep = load_config()["reps"][rid]
    exp = int(time.time()) + REP_COOKIE_TTL
    body = f"{rid}|{exp}"
    return f"{body}|{hmac.new(_rep_key(rep), body.encode(), hashlib.sha256).hexdigest()}", REP_COOKIE_TTL


def check_rep_session(token: str) -> tuple[str, dict] | None:
    """(rep_id, rep) اگر نشست معتبر و نماینده مسدود نباشد."""
    import hmac
    try:
        rid, exp, sig = token.rsplit("|", 2)
        rep = load_config()["reps"].get(rid)
        key = _rep_key(rep) if rep else None
        if key is None or rep["blocked"] or rep.get("locked") or int(exp) < time.time():
            return None
        if hmac.compare_digest(sig, hmac.new(key, f"{rid}|{exp}".encode(), hashlib.sha256).hexdigest()):
            return rid, rep
    except (ValueError, AttributeError, TypeError):
        pass
    return None


def _natkey(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def parse_user_spec(prefix: str = "", start: int | None = None, end: int | None = None, names: str = "") -> list[str]:
    """ورودی ادمین ← فهرست نام کاربری: بازه (پیشوند + از + تا) یا فهرست جداشده با فاصله/کاما/خط."""
    out: list[str] = []
    if names and names.strip():
        out = [x for x in re.split(r"[\s,;،]+", names.strip()) if x]
    elif prefix and start is not None and end is not None:
        if end < start or end - start > 4999:
            raise ValueError("بازه نامعتبر است (حداکثر ۵۰۰۰ کاربر).")
        out = [f"{prefix}{n}" for n in range(start, end + 1)]
    bad = [u for u in out if not USERNAME_RE.fullmatch(u)]
    if bad:
        raise ValueError(f"نام کاربری نامعتبر: {bad[0]}")
    return list(dict.fromkeys(out))


def assign_users(rid: str, pid: str, names: list[str]) -> int:
    """کاربرها را به نماینده نسبت می‌دهد (اگر قبلاً مال نماینده‌ی دیگری بود، منتقل می‌شود). تعداد را برمی‌گرداند."""
    pins_clear(pid, names)

    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        m = c["rep_users"].setdefault(pid, {})
        notes = c["rep_notes"].get(pid, {})
        for u in names:
            if m.get(u) != rid:
                notes.pop(u, None)            # کاربر از نماینده‌ی دیگری منتقل شد: یادداشت و «پرداخت شد»ِ قبلی مال او بود
                c["rep_paid"].get(pid, {}).pop(u, None)
            m[u] = rid
    update_config(mut)
    return len(names)


def unassign_users(rid: str, pid: str, names: list[str]) -> int:
    n = []

    def mut(c):
        m = c["rep_users"].get(pid, {})
        for u in names:
            if m.get(u) == rid:
                del m[u]
                c["rep_notes"].get(pid, {}).pop(u, None)
                c["rep_paid"].get(pid, {}).pop(u, None)
                n.append(u)
    update_config(mut)
    return len(n)


def set_rep_note(rid: str, pid: str, username: str, note: str) -> str:
    """یادداشت نماینده برای یکی از کاربرهای خودش را ذخیره می‌کند (خالی = حذف). متن ذخیره‌شده را برمی‌گرداند."""
    note = " ".join(str(note).split())[:REP_NOTE_MAX]

    def mut(c):
        if c["rep_users"].get(pid, {}).get(username) != rid:
            raise ValueError("این کاربر در لیست شما نیست.")
        m = c["rep_notes"].setdefault(pid, {})
        if note:
            m[username] = note
        else:
            m.pop(username, None)
    update_config(mut)
    return note


LABEL_MAX_LEN = 24          # حداکثر طول یک برچسب
LABEL_MAX_COUNT = 10         # حداکثر تعداد برچسب برای هر کاربر
LABEL_MAX_TOTAL = 60         # حداکثر تعداد برچسب‌های یکتا در کل پنل


def normalize_labels(labels) -> list[str]:
    """برچسب‌ها را تمیز و یکتا می‌کند (طول، تعداد و نویسه‌های کنترلی محدود می‌شود)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in (labels or []):
        s = " ".join(str(raw).replace("\u200c", " ").split())[:LABEL_MAX_LEN]
        if not s:
            continue
        key = s.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= LABEL_MAX_COUNT:
            break
    return out


def user_labels_of(cfg: dict, pid: str, username: str) -> list[str]:
    """برچسب‌های یک کاربر از روی کانفیگ (بدون تغییر آن)."""
    try:
        return list((cfg.get("user_labels") or {}).get(str(pid), {}).get(username, []) or [])
    except Exception:  # noqa: BLE001
        return []


def all_labels(cfg: dict, pid: str | None = None) -> list[str]:
    """همه‌ی برچسب‌های یکتا (و تعداد کاربران هرکدام)."""
    data = (cfg.get("user_labels") or {}) if isinstance(cfg, dict) else {}
    if pid is not None:
        data = {str(pid): data.get(str(pid), {})}
    counts: dict[str, int] = {}
    for m in data.values():
        for user, labels in (m or {}).items():
            for lb in (labels or []):
                counts[lb] = counts.get(lb, 0) + 1
    return [{"label": k, "count": v} for k, v in sorted(counts.items(), key=lambda x: (-x[1], x[0]))][:LABEL_MAX_TOTAL]


def set_user_labels(pid: str, username: str, labels) -> list[str]:
    """برچسب‌های کاربر را جایگزین می‌کند (لیست خالی = حذف همه). برچسب‌های نهایی برمی‌گردد."""
    pid, username = str(pid), str(username)
    clean = normalize_labels(labels)

    def mut(c):
        m = c.setdefault("user_labels", {})
        pm = m.setdefault(pid, {})
        if clean:
            pm[username] = clean
        else:
            pm.pop(username, None)
        if not pm:
            m.pop(pid, None)
    update_config(mut)
    return clean


def add_user_labels(pid: str, username: str, labels, remove: bool = False) -> list[str]:
    """برچسب‌ها را به کاربر اضافه (یا از او حذف) می‌کند و لیست نهایی را برمی‌گرداند."""
    pid, username = str(pid), str(username)
    cfg = load_config_ro()
    cur = user_labels_of(cfg, pid, username)
    add = normalize_labels(labels)
    if remove:
        drop = {x.casefold() for x in add}
        nxt = [x for x in cur if x.casefold() not in drop]
    else:
        nxt = normalize_labels(cur + add)
    set_user_labels(pid, username, nxt)
    return nxt


def _debt_req_clean(v) -> dict | None:
    """درخواست فعال‌سازی بدهی از طرف نماینده؛ فقط یک درخواست در انتظار نگه‌داری می‌شود."""
    if not isinstance(v, dict):
        return None
    try:
        return {"ts": int(v.get("ts") or 0), "amount": max(0, int(v.get("amount") or 0)), "note": str(v.get("note") or "")[:200]}
    except (TypeError, ValueError):
        return None


DEBT_MAX = 10 ** 10


def _debt_log_clean(v) -> list:
    out = []
    for x in (v if isinstance(v, list) else []):
        try:
            if isinstance(x, dict):
                out.append({"ts": int(x.get("ts") or 0), "type": str(x.get("type") or "")[:10], "amount": int(x.get("amount") or 0), "debt": int(x.get("debt") or 0)})
        except (TypeError, ValueError):
            continue
    return out[-30:]


def _debt_log_add(r: dict, kind: str, amount: int) -> None:
    r["debt_log"] = (_debt_log_clean(r.get("debt_log")) + [{"ts": int(time.time()), "type": kind, "amount": int(amount), "debt": int(r.get("debt") or 0)}])[-30:]


def report_rep_debt_payment(rid: str, amount: int, note: str) -> bool:
    """نماینده: اعلام واریز بخشی/تمام بدهی؛ تا ثبت ادمین از بدهی کم نمی‌شود."""
    def mut(c):
        r = c["reps"][rid]
        if int(r.get("debt") or 0) <= 0:
            raise ValueError("بدهی‌ای برای شما ثبت نشده است.")
        if r.get("debt_pay"):
            raise ValueError("اعلام واریز قبلی شما هنوز در انتظار بررسی است.")
        r["debt_pay"] = {"ts": int(time.time()), "amount": max(0, min(int(amount), DEBT_MAX)), "note": str(note or "")[:200]}
    update_config(mut)
    return True


def resolve_rep_debt_payment(rid: str, approve: bool, amount: int | None = None) -> dict:
    """ادمین: مبلغِ واقعاً واریزشده را ثبت می‌کند؛ همان مبلغ از بدهی کم می‌شود و باقی‌مانده به نماینده نشان داده می‌شود."""
    out: dict = {}

    def mut(c):
        r = c["reps"].get(rid)
        if not r:
            raise ValueError("نماینده پیدا نشد.")
        pay = r.get("debt_pay")
        if not pay:
            raise ValueError("اعلام واریزی در انتظار نیست.")
        if approve:
            amt = int(amount if amount is not None else pay.get("amount") or 0)
            if amt <= 0:
                raise ValueError("مبلغ واریزشده را وارد کنید.")
            debt = int(r.get("debt") or 0)
            if amt > debt:
                raise ValueError(f"مبلغ از کل بدهی ({debt:,} تومان) بیشتر است.")
            r["debt"] = debt - amt
            _debt_log_add(r, "paid", amt)
            out["paid"] = amt
        r["debt_pay"] = None
        out.update(debt=int(r.get("debt") or 0))
    update_config(mut)
    return out


def set_rep_debt(rid: str, enabled: bool | None = None, amount: int | None = None, delta: int | None = None) -> dict:
    """ادمین: فعال/غیرفعال کردن بدهی نماینده و ویرایش دستی مبلغ (amount = مقدار جدید، delta = افزودن/کاستن). فقط یک دفترِ ثبت است؛ به کیف پول دست نمی‌زند."""
    out: dict = {}

    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        r = c["reps"][rid]
        if enabled is not None:
            r["debt_on"] = bool(enabled)
            if enabled:
                r["debt_req"] = None            # با فعال‌سازی، درخواست در انتظار بسته می‌شود
        if amount is not None:
            if not (0 <= int(amount) <= DEBT_MAX):
                raise ValueError("مبلغ بدهی نامعتبر است.")
            r["debt"] = int(amount)
            _debt_log_add(r, "set", int(amount))
        elif delta is not None:
            nv = int(r.get("debt") or 0) + int(delta)
            if nv < 0:
                raise ValueError("بدهی نمی‌تواند منفی شود.")
            if nv > DEBT_MAX:
                raise ValueError("مبلغ بدهی نامعتبر است.")
            r["debt"] = nv
            _debt_log_add(r, "add" if delta > 0 else "sub", abs(int(delta)))
        out.update(debt_on=bool(r.get("debt_on")), debt=int(r.get("debt") or 0))
    update_config(mut)
    return out


def debt_adjust_in(c: dict, rid: str, delta: int, kind: str) -> int:
    """داخل update_config: بدهی نماینده را خودکار کم/زیاد می‌کند (شارژ دستی/تأیید درخواست ← +، کسر دستی ← −).
    کاهش هیچ‌وقت بدهی را منفی نمی‌کند (حداقل صفر). با اولین افزایش، بخش بدهی برای نماینده خودکار فعال می‌شود. مبلغ واقعاً اعمال‌شده را برمی‌گرداند."""
    r = c["reps"][rid]
    cur = int(r.get("debt") or 0)
    nv = max(0, cur + int(delta))
    if nv > DEBT_MAX:
        raise ValueError("مبلغ بدهی نامعتبر است.")
    applied = nv - cur
    if applied == 0:
        return 0
    r["debt"] = nv
    if applied > 0:
        r["debt_on"] = True
        r["debt_req"] = None
    _debt_log_add(r, kind, abs(applied))
    return applied


def rep_debt_adjust(rid: str, delta: int, kind: str) -> dict:
    out: dict = {}

    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        out["applied"] = debt_adjust_in(c, rid, delta, kind)
        out["debt"] = int(c["reps"][rid].get("debt") or 0)
    update_config(mut)
    return out


def request_rep_debt(rid: str, amount: int, note: str) -> bool:
    """نماینده: درخواست دستی فعال‌سازی بدهی (تا تأیید ادمین هیچ تغییری در بدهی ایجاد نمی‌شود)."""
    def mut(c):
        if not c.get("debt_feature"):
            raise ValueError("قابلیت بدهی فعال نیست.")
        r = c["reps"][rid]
        if r.get("debt_on"):
            raise ValueError("بدهی برای شما فعال است.")
        if r.get("debt_req"):
            raise ValueError("درخواست قبلی شما هنوز در انتظار بررسی است.")
        r["debt_req"] = {"ts": int(time.time()), "amount": max(0, min(int(amount), DEBT_MAX)), "note": str(note or "")[:200]}
    update_config(mut)
    return True


def resolve_rep_debt_req(rid: str, approve: bool) -> dict:
    """ادمین: تأیید (بدهی فعال می‌شود) یا رد درخواست نماینده."""
    out: dict = {}

    def mut(c):
        r = c["reps"].get(rid)
        if not r:
            raise ValueError("نماینده پیدا نشد.")
        if not r.get("debt_req"):
            raise ValueError("درخواستی در انتظار نیست.")
        if approve:
            r["debt_on"] = True
        r["debt_req"] = None
        out.update(debt_on=bool(r.get("debt_on")), debt=int(r.get("debt") or 0))
    update_config(mut)
    return out


def set_debt_feature(enabled: bool) -> bool:
    def mut(c):
        c["debt_feature"] = bool(enabled)
    update_config(mut)
    return bool(enabled)


def set_rep_next_plan(rid: str, enabled: bool) -> bool:
    """اجازه‌ی «افزودن پلن بعدی» برای کاربرهای خود نماینده (با کسر از کیف پول)."""
    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        c["reps"][rid]["next_plan"] = bool(enabled)
    update_config(mut)
    return bool(enabled)


def set_rep_paid(rid: str, pid: str, username: str, paid: bool) -> bool:
    """علامت «پرداخت شد» (مشتری پول را به نماینده داده) برای یکی از کاربرهای خود نماینده."""
    def mut(c):
        if c["rep_users"].get(pid, {}).get(username) != rid:
            raise ValueError("این کاربر در لیست شما نیست.")
        m = c["rep_paid"].setdefault(pid, {})
        if paid:
            m[username] = int(time.time())
        else:
            m.pop(username, None)
    update_config(mut)
    return bool(paid)


# ───────────────────────────── همکاران وب‌پنل ─────────────────────────────
def staff_list() -> list[dict]:
    return [{"name": k, "label": v["label"], "role": v["role"], "blocked": v["blocked"], "totp": bool(v["totp"]), "created": v["created"]}
            for k, v in load_config_ro()["staff"].items()]


def staff_save(name: str, role: str, label: str = "", password: str = "", totp: bool | None = None, blocked: bool | None = None) -> dict:
    """ساخت یا ویرایش همکار. رمز و کلید 2FA فقط در همین پاسخ برمی‌گردند."""
    name = str(name).strip()
    if not REP_NAME_RE.fullmatch(name):
        raise ValueError("نام کاربری ۳ تا ۳۲ حرف انگلیسی، عدد یا _.- باشد.")
    if role not in STAFF_ROLES:
        raise ValueError("نقش نامعتبر است.")
    if password and len(password) < 8:
        raise ValueError("رمز حداقل ۸ کاراکتر باشد.")
    out: dict = {"name": name}
    new = name not in load_config_ro()["staff"]
    if new and not password:
        password = secrets.token_urlsafe(12)
    hashed = hash_password(password) if password else {}

    def mut(c):
        if new and (name.lower() == str(c["web"].get("user", "admin")).lower() or _rep_find(c, name)
                    or name.lower() in {k.lower() for k in c["staff"]}):
            raise ValueError("این نام کاربری قبلاً استفاده شده است.")
        s = c["staff"].setdefault(name, {"created": int(time.time()), "totp": "", "totp_last": 0, "blocked": False, "label": ""})
        s.update(role=role, label=str(label).strip()[:40], **hashed)
        if blocked is not None:
            s["blocked"] = blocked
        if totp is not None and totp != bool(s["totp"]):
            s["totp"], s["totp_last"] = (totp_new_secret() if totp else ""), 0
            if totp:
                out.update(secret=s["totp"], uri=totp_uri(s["totp"], name))
    update_config(mut)
    if password:
        out["password"] = password
    return out


def staff_delete(name: str) -> None:
    def mut(c):
        if c["staff"].pop(name, None) is None:
            raise ValueError("همکار پیدا نشد.")
    update_config(mut)


def staff_login(name: str, pw: str) -> dict | None:
    s = load_config_ro()["staff"].get(name)
    if not s or not verify_password(pw, s):
        return None
    return {"name": name, **s}


def staff_totp_use(name: str, code: str) -> bool:
    """کد همکار؛ هر کد فقط یک‌بار پذیرفته می‌شود."""
    ok = False

    def mut(c):
        nonlocal ok
        s = c["staff"].get(name)
        step = totp_match(s["totp"], str(code).strip()) if s and s["totp"] and not s["blocked"] else None
        if step is not None and step > s["totp_last"]:
            s["totp_last"], ok = step, True
    update_config(mut)
    return ok


# ───────────────────────────── لاگ ممیزی ─────────────────────────────
def audit_event(actor: str, action: str, target: str = "", details: str = "", amount: int | None = None, balance: int | None = None,
                cat: str | None = None) -> None:
    """ثبت تغییرات مدیریتی و فعالیت‌های مهم؛ آخرین AUDIT_MAX رخداد نگه‌داری می‌شود.

    cat (اختیاری): wallet | rep | user | del | sys. اگر ندهید از روی نام عملیات حدس زده می‌شود.
    هیچ‌وقت خطا نمی‌دهد؛ شکست در ثبت لاگ نباید ساخت/تمدید/کیف پول را خراب کند.
    """
    try:
        actor = str(actor or "نامشخص")
        if actor == "ادمین وب‌پنل":
            actor = ACTOR.get() or f"ادمین وب‌پنل ({load_config_ro().get('web', {}).get('user', 'admin')})"
        elif actor in ("نماینده", "عملیات نماینده"):
            rep = load_config_ro().get("reps", {}).get(str(target), {})
            if rep:
                actor = f"نماینده: {rep.get('name', target)}"
        rec = {"ts": int(time.time()), "actor": actor[:80], "action": str(action or "تغییر")[:120],
               "target": str(target or "")[:120], "details": str(details or "")[:1500]}
        if cat in AUDIT_CATS:
            rec["cat"] = cat
        if amount is not None:                  # عملیات مالی: مبلغ (±) و موجودی بعد از آن جدا ذخیره می‌شود
            rec["amt"] = int(amount)
        if balance is not None:
            rec["bal"] = int(balance)

        def mut(c):
            c.setdefault("audit_log", []).append(rec)
            c["audit_log"] = c["audit_log"][-AUDIT_MAX:]
        update_config(mut)
    except Exception:  # noqa: BLE001
        log.exception("audit_event")


def audit_category(x: dict) -> str:
    """دسته‌ی رویداد برای فیلتر: wallet | rep | user | del | sys (اول مقدار ذخیره‌شده، برای رویدادهای قدیمی حدس از روی نام)."""
    if x.get("cat") in AUDIT_CATS:
        return x["cat"]
    a = str(x.get("action") or "")
    if "amt" in x or "کیف پول" in a or "موجودی" in a:
        return "wallet"
    if "حذف کاربر" in a and "از نماینده" not in a:
        return "del"
    if "نماینده" in a or "تمپلت" in a or "پنل نماینده" in a:
        return "rep"
    if "کاربر" in a or "اشتراک" in a or "یادداشت" in a or "پرداخت" in a:
        return "user"
    return "sys"


def user_brief(u: dict) -> str:
    """خلاصه‌ی کوتاه وضعیت کاربر برای لاگ (قبل از حذف و ...)."""
    try:
        st = str(u.get("status") or "؟")
        used = float(u.get("used_traffic") or 0) / GB
        lim = float(u.get("data_limit") or 0) / GB
        exp = u.get("expire")
        if isinstance(exp, (int, float)) and exp > 0:
            exp = datetime.fromtimestamp(int(exp), timezone.utc).strftime("%Y-%m-%d")
        elif not exp:
            exp = "نامحدود"
        return f"وضعیت: {st}؛ مصرف: {used:.1f}/{(str(round(lim, 1)) if lim else 'نامحدود')} گیگ؛ انقضا: {str(exp)[:10]}"
    except Exception:  # noqa: BLE001
        return ""


# ───────────────────────────── کیف پول نماینده ─────────────────────────────
def _wlog(c: dict, rid: str, kind: str, amount: int, note: str = "") -> None:
    r = c["reps"][rid]
    r["log"] = (r.get("log", []) + [{"ts": int(time.time()), "type": kind, "amount": int(amount), "balance": r["balance"], "note": str(note)[:120]}])[-WALLET_LOG_MAX:]


WALLET_MAX = 10 ** 11
WALLET_KIND_FA = {"charge": "شارژ توسط ادمین", "deduct": "کسر توسط ادمین", "topup": "افزایش موجودی", "purchase": "خرید/تمدید", "refund": "بازگشت وجه"}


def _tx_find(c: dict, txid: str) -> dict | None:
    return next((t for t in reversed(c.get("wallet_tx", [])) if t["id"] == txid), None)


def wallet_adjust_ex(rid: str, amount: int = 0, kind: str = "charge", note: str = "", sale_meta: dict | None = None,
                     txid: str | None = None, refund_of: str | None = None) -> dict:
    """تغییر اتمیک موجودی نماینده. خروجی: {"balance", "dup", "txid"}.

    - amount مثبت = شارژ، منفی = کسر. موجودی منفی مجاز نیست.
    - txid: شناسه‌ی یکتای تراکنش. اگر قبلاً ثبت شده باشد هیچ تغییری نمی‌دهد و dup=True برمی‌گرداند (جلوگیری از کسر/شارژ تکراری با کلیک دوباره یا تلاش مجدد).
    - refund_of: شناسه‌ی خریدی که باید برگردد؛ مبلغ از خودِ تراکنش اصلی خوانده می‌شود و هر خرید فقط یک‌بار قابل بازگشت است.
    """
    out: dict = {}

    def mut(c):
        nonlocal amount, kind, txid
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        rep = c["reps"][rid]
        if refund_of:
            orig = _tx_find(c, refund_of)
            if not orig or orig["rid"] != rid or orig["kind"] != "purchase" or orig["amount"] >= 0:
                raise ValueError("تراکنش اصلی برای بازگشت وجه پیدا نشد.")
            txid = "refund:" + refund_of
            kind, amount = "refund", -int(orig["amount"])
        amount = int(amount)
        if txid:
            old = _tx_find(c, txid)
            if old:                                           # قبلاً انجام شده ← تکراری
                out.update(balance=rep["balance"], dup=True, txid=txid, tx=dict(old))
                return
        nb = rep["balance"] + amount
        if nb < 0:
            raise ValueError("موجودی کافی نیست.")
        if nb > WALLET_MAX:
            raise ValueError("سقف موجودی رد می‌شود.")
        rep["balance"] = nb
        _wlog(c, rid, kind, amount, note)
        if kind in ("purchase", "refund") and amount != 0:       # خرید/تمدید (منفی در کیف پول) ← فروش نماینده؛ بازگشت وجه از آن کم می‌شود
            c["rep_sales"].append({"ts": time.time(), "rid": rid, "amount": -amount, **({"meta": dict(sale_meta)} if sale_meta else {})})
        if kind == "charge" and amount > 0:                      # شارژ دستی ادمین ← فروش امروز
            c["wallet_income"].append({"ts": time.time(), "rid": rid, "amount": amount})
        if kind == "deduct" and amount < 0:                      # کسر ادمین (اصلاح شارژ اشتباه) ← از فروش همان روز کم می‌شود
            c["wallet_income"].append({"ts": time.time(), "rid": rid, "amount": amount})
        if txid:
            c["wallet_tx"].append({"id": txid, "ts": time.time(), "rid": rid, "kind": kind, "amount": amount, "balance": nb,
                                   "state": "pending" if kind == "purchase" else "done", "user": str((sale_meta or {}).get("username") or ""), "alerted": False})
            c["wallet_tx"] = c["wallet_tx"][-WALLET_TX_MAX:]
            if kind == "refund" and refund_of:
                o = _tx_find(c, refund_of)
                if o:
                    o["state"] = "refunded"
        out.update(balance=nb, dup=False, txid=txid, amount=amount)

    update_config(mut)
    if not out.get("dup"):
        try:                                                     # شکست لاگ ممیزی نباید عملیات مالیِ انجام‌شده را خراب کند
            audit_event("ادمین وب‌پنل" if kind in ("charge", "deduct") else "عملیات نماینده", "تغییر کیف پول", rid,
                        f"{WALLET_KIND_FA.get(kind, kind)}" + (f" — {note}" if note else ""), amount=out.get("amount", 0), balance=out["balance"])
        except Exception:  # noqa: BLE001
            log.exception("audit wallet")
    return out


def wallet_adjust(rid: str, amount: int, kind: str = "charge", note: str = "", sale_meta: dict | None = None, txid: str | None = None) -> int:
    """نسخه‌ی ساده: فقط موجودی جدید را برمی‌گرداند (سازگار با کد قبلی)."""
    return wallet_adjust_ex(rid, amount, kind, note, sale_meta, txid)["balance"]


def wallet_tx_get(txid: str) -> dict | None:
    t = _tx_find(load_config_ro(), txid)
    return dict(t) if t else None


def wallet_tx_mark(txid: str, state: str, user: str | None = None) -> None:
    """وضعیت تراکنش خرید را نهایی می‌کند: done (نتیجه ثبت شد) | refunded | failed."""
    def mut(c):
        t = _tx_find(c, txid)
        if t:
            t["state"] = state
            if user:
                t["user"] = str(user)[:128]
    update_config(mut)


def wallet_tx_stale(max_age: int = 600) -> list[dict]:
    """خریدهایی که بیش از max_age ثانیه «در حال انجام» مانده‌اند (کسر شده ولی نتیجه ثبت نشده، مثلاً قطع برق/کرش) و هنوز به ادمین گزارش نشده‌اند."""
    now = time.time()
    found: list[dict] = []
    if not any(t["state"] == "pending" and t["kind"] == "purchase" and now - t["ts"] > max_age and not t.get("alerted") for t in load_config()["wallet_tx"]):
        return found                                           # چیزی برای گزارش نیست؛ بی‌دلیل روی config.json ننویس

    def mut(c):
        for t in c["wallet_tx"]:
            if t["state"] == "pending" and t["kind"] == "purchase" and now - t["ts"] > max_age and not t.get("alerted"):
                t["alerted"] = True
                found.append(dict(t))
    update_config(mut)
    return found


def rename_template_refs(c: dict, old: str, new: str) -> None:
    """بعد از تغییر نام تمپلت، همه‌ی ارجاع‌ها به نام قبلی را به‌روز می‌کند. داخل update_config صدا زده شود."""
    if old == new:
        return
    for rp in c["reps"].values():
        rp["tpls"] = [new if x == old else x for x in rp.get("tpls", [])]
    shop = c["shop"]
    for p in shop["plans"]:
        if p.get("template") == old:
            p["template"] = new
    if shop["test"].get("template") == old:
        shop["test"]["template"] = new
    for o in shop["orders"]:                       # سفارش‌های هنوز انجام‌نشده هم نام تمپلت را نگه می‌دارند
        if o.get("tpl") == old:
            o["tpl"] = new
    for k in ("active_template", "active_group_template"):
        if c.get(k) == old:
            c[k] = new


def set_rep_templates(rid: str, names: list[str]) -> list[str]:
    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        c["reps"][rid]["tpls"] = [n for n in dict.fromkeys(names) if n in c["templates"]]
    return update_config(mut)["reps"][rid]["tpls"]


def topup_add(rid: str, amount: int, note: str = "") -> dict:
    rec = {}

    def mut(c):
        if rid not in c["reps"]:
            raise ValueError("نماینده پیدا نشد.")
        if sum(1 for t in c["topups"] if t["rid"] == rid and t["status"] == "pending") >= 5:
            raise ValueError("۵ درخواست در انتظار دارید؛ تا بررسی ادمین صبر کنید.")
        rec.update(id="t" + secrets.token_hex(4), rid=rid, amount=int(amount), note=str(note).strip()[:200], ts=int(time.time()), status="pending", done=0)
        c["topups"].append(dict(rec))
    update_config(mut)
    audit_event("نماینده", "درخواست افزایش موجودی", rid, f"مبلغ: {int(amount):,} تومان؛ {str(note).strip()[:200]}")
    return rec


def topup_resolve(tid: str, approve: bool, amount: int | None = None, as_debt: bool = True) -> dict:
    """تأیید (با شارژ کیف پول؛ مبلغ قابل اصلاح) یا رد درخواست. as_debt: همان مبلغ در دفتر بدهی نماینده هم ثبت می‌شود (تسویه بعداً)؛ موجودی کیف پول کامل شارژ می‌شود."""
    out = {}

    def mut(c):
        t = next((x for x in c["topups"] if x["id"] == tid), None)
        if not t or t["status"] != "pending":
            raise ValueError("این درخواست قبلاً بررسی شده یا وجود ندارد.")
        if approve:
            amt = int(amount if amount is not None else t["amount"])
            if amt <= 0:
                raise ValueError("مبلغ نامعتبر است.")
            if t["rid"] not in c["reps"]:
                raise ValueError("نماینده پیدا نشد.")
            if c["reps"][t["rid"]]["balance"] + amt > WALLET_MAX:
                raise ValueError("سقف موجودی رد می‌شود.")
            c["reps"][t["rid"]]["balance"] += amt
            _wlog(c, t["rid"], "topup", amt, "تأیید درخواست افزایش موجودی" + (" (به‌صورت بدهی)" if as_debt else ""))
            if as_debt:
                debt_adjust_in(c, t["rid"], amt, "topup")
            c["wallet_income"].append({"ts": time.time(), "rid": t["rid"], "amount": amt})     # تأیید درخواست ← فروش امروز
            c["wallet_tx"].append({"id": "topup:" + tid, "ts": time.time(), "rid": t["rid"], "kind": "topup", "amount": amt,
                                   "balance": c["reps"][t["rid"]]["balance"], "state": "done", "user": "", "alerted": False})
            t["amount"] = amt
        t["status"] = "approved" if approve else "rejected"
        t["done"] = int(time.time())
        out.update(t)
    update_config(mut)
    audit_event("ادمین وب‌پنل", "بررسی درخواست افزایش موجودی", out.get("rid", ""), ("تأیید شد" + (" — به‌صورت بدهی" if as_debt else "")) if out.get("status") == "approved" else "رد شد",
                amount=out.get("amount", 0) if out.get("status") == "approved" else None)
    return out


def topup_credit_in(c: dict, t: dict, amt: int, note: str = "شارژ خودکار") -> None:
    """داخل update_config: کیف پول نماینده را شارژ و درخواست را «تأیید» می‌کند (شارژ خودکار با پیامک بانک).
    بررسی سقف و وضعیت قبل از فراخوانی انجام شده؛ اینجا فقط اعمال می‌شود."""
    rid = t["rid"]
    c["reps"][rid]["balance"] += int(amt)
    _wlog(c, rid, "topup", int(amt), note)
    c["wallet_income"].append({"ts": time.time(), "rid": rid, "amount": int(amt)})
    c["wallet_tx"].append({"id": "topup:" + t["id"], "ts": time.time(), "rid": rid, "kind": "topup", "amount": int(amt),
                           "balance": c["reps"][rid]["balance"], "state": "done", "user": "", "alerted": False})
    t["amount"] = int(amt)
    t["status"] = "approved"
    t["done"] = int(time.time())


def rep_owner(cfg: dict, pid: str, username: str) -> str | None:
    return cfg["rep_users"].get(pid, {}).get(username)


# ───────────────────────────── کمکی‌ها ─────────────────────────────
def esc(s) -> str:
    return html.escape(str(s), quote=False)


def fmt_gb(size) -> str:
    return "نامحدود" if not size or size <= 0 else f"{size / GB:.2f} GB"


def fmt_bw(size) -> str:
    """فرمت فشرده‌ی حجم/پهنای باند: 23M ، 1.5G ، 512K (بدون فاصله و بدون اعشار اضافه)."""
    try:
        n = float(size or 0)
    except (TypeError, ValueError):
        n = 0.0
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            v = f"{n:.0f}" if n >= 10 or unit == "B" else f"{n:.1f}".rstrip("0").rstrip(".")
            return f"{v}{unit}"
        n /= 1024
    return "0B"


def pick_default_service(services: list[dict], group: bool) -> int | None:
    """سرویس پیش‌فرض: ساخت تکی ← «ms» ، ساخت گروهی ← «hamkari». اگر پیدا نشد None."""
    cfg = load_config_ro().get("sales", {})
    ham_ids = {int(x) for x in cfg.get("hamkari_service_ids", []) if str(x).lstrip("-").isdigit()}
    ham_names = [str(n).lower() for n in cfg.get("hamkari_service_names", ["hamkari"]) if n] or ["hamkari"]

    def is_ham(s: dict) -> bool:
        return s["id"] in ham_ids or any(n in s["name"].lower() for n in ham_names)

    if group:
        return next((s["id"] for s in services if is_ham(s)), None)
    cands = [s for s in services if not is_ham(s)]
    exact = next((s["id"] for s in cands if s["name"].strip().lower() == "ms"), None)
    if exact is not None:
        return exact
    return next((s["id"] for s in cands if re.search(r"(^|[^a-z0-9])ms([^a-z0-9]|$)", s["name"].lower())), None)


def fmt_expire(exp, status, on_hold_dur=None) -> str:
    if status == "on_hold":
        return f"{int((on_hold_dur or 0) // 86400)} روز (On-Hold)"
    if not exp:
        return "نامحدود"
    rem = int(exp) - int(time.time())
    return "منقضی شده" if rem <= 0 else f"{rem // 86400} روز و {(rem % 86400) // 3600} ساعت"


KIND_LABEL = {"single": "👤 تکی (ms)", "group": "👥 همکاری (hamkari)"}


def tpl_kind(t: dict) -> str:
    return "group" if t.get("kind") == "group" else "single"


def templates_of(cfg: dict, kind: str) -> dict:
    """تمپلت‌های یک نوع؛ اگر هیچ‌کدام نبود همه را برمی‌گرداند (تا فرم خالی نماند)."""
    sel = {n: t for n, t in cfg["templates"].items() if tpl_kind(t) == kind}
    return sel or dict(cfg["templates"])


def default_template(cfg: dict, kind: str) -> str:
    """تمپلت فعال هر نوع: تکی ← active_template ، گروهی ← active_group_template."""
    pool = templates_of(cfg, kind)
    key = "active_group_template" if kind == "group" else "active_template"
    return cfg.get(key) if cfg.get(key) in pool else next(iter(pool))


def tpl_summary(t: dict) -> str:
    gb = "نامحدود" if not t["gb"] else f"{t['gb']}GB"
    d = "نامحدود" if not t["days"] else f"{t['days']} روز"
    return f"{gb} | {d} | {t['mode']}"


def make_names(base: str, start, count: int, max_batch: int) -> list[str]:
    base = (base or "").strip()
    if start is None:
        names = [base]
    else:
        if not 1 <= count <= max_batch:
            raise ValueError(f"تعداد باید بین 1 و {max_batch} باشد.")
        if start < 0:
            raise ValueError("عدد شروع نباید منفی باشد.")
        names = [f"{base}{start + i}" for i in range(count)]
    for n in (names[0], names[-1]):
        if not USERNAME_RE.match(n):
            raise ValueError(f"نام «{n}» معتبر نیست؛ فقط حروف انگلیسی، عدد و _ (۳ تا ۳۲ کاراکتر).")
    return names


def build_payload(username: str, tpl: dict, service_id: int) -> dict:
    gb, days, mode = tpl["gb"], int(tpl["days"]), tpl.get("mode", "on_hold")
    p = {"username": username, "data_limit": int(gb * GB) if gb > 0 else 0, "service_id": int(service_id), "status": mode}
    if tpl.get("hours"):                                   # تست رایگان: مدت بر حسب ساعت، شروع از لحظه‌ی ساخت
        p["status"] = "active"
        p["expire"] = int(time.time()) + int(tpl["hours"]) * 3600
    elif mode == "on_hold":
        p["on_hold_expire_duration"] = days * 86400 if days > 0 else 30 * 86400
    else:
        p["expire"] = int(time.time()) + days * 86400 if days > 0 else 0
    return p


def build_renew_payload(tpl: dict) -> dict:
    """تمدید با تمپلت: حجم و مدت جدید، به حالت On-Hold (اولین اتصال) یا Active."""
    gb, days, mode = tpl["gb"], int(tpl["days"]), tpl.get("mode", "on_hold")
    p = {"data_limit": int(gb * GB) if gb > 0 else 0, "status": mode}
    if mode == "on_hold":
        p["on_hold_expire_duration"] = days * 86400 if days > 0 else 30 * 86400
        p["expire"] = 0
    else:
        p["expire"] = int(time.time()) + days * 86400 if days > 0 else 0
    return p


def make_qr_png(text: str) -> bytes:
    import qrcode
    from qrcode.constants import ERROR_CORRECT_M

    qr = qrcode.QRCode(box_size=8, border=2, error_correction=ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    bio = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(bio, "PNG")
    return bio.getvalue()


# ───────────────────────────── کلاینت ربکا ─────────────────────────────
class RebeccaError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _detail(resp: httpx.Response) -> str:
    try:
        d = resp.json()
    except ValueError:
        return (resp.text or "")[:200] or f"HTTP {resp.status_code}"
    if isinstance(d, dict):
        d = d.get("detail", d)
    if isinstance(d, list):
        return "; ".join(str(x.get("msg", x)) if isinstance(x, dict) else str(x) for x in d)
    if isinstance(d, dict):
        return "; ".join(f"{k}: {v}" for k, v in d.items())
    return str(d)


def default_verify_ssl(url: str) -> bool:
    """پیش‌فرض «بررسی گواهی SSL» برای پنل جدید: روشن فقط اگر آدرس https با دامنه‌ی واقعی باشد؛
    برای IP، localhost، دامنه‌های محلی و http خاموش می‌ماند (گواهی خودامضا روی IP رایج است). پنل‌های موجود تغییر نمی‌کنند."""
    import ipaddress
    u = (url or "").strip()
    if not u.lower().startswith("https://"):
        return False
    host = (urlsplit(u).hostname or "").lower()
    if not host or "." not in host or host.endswith((".local", ".lan", ".internal", ".localhost")):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def _strip_dashboard(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.endswith("/dashboard"):
        url = url[: -len("/dashboard")]
    return url.rstrip("/")


# رفع خطای 409 «Username has been reassigned» ربکا ۱.۱۱+ (کاربرِ هم‌نامِ کاربرِ حذف‌شده).
# فقط برای درخواست‌های پنل ادمین و نماینده روشن می‌شود؛ فروشگاه مشتری و کارهای خودکار همان خطا را می‌گیرند،
# چون رکوردشان فقط نام کاربری است و ممکن است مال صاحب قبلیِ آن نام باشد.
ALLOW_ID_FALLBACK = contextvars.ContextVar("allow_id_fallback", default=False)
# برای نماینده: اولین IDی که برای هر نام دیده شد ثبت می‌شود؛ اگر بعداً آن نام به اشتراک دیگری برسد، عملیات متوقف می‌شود
PIN_USER_ID = contextvars.ContextVar("pin_user_id", default=False)


def _pins(sql: str, args: tuple):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uid_pins.db")
    con = sqlite3.connect(path, timeout=10)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS pins(pid TEXT, name TEXT, uid INTEGER, PRIMARY KEY(pid, name))")
            return con.execute(sql, args).fetchone()
    finally:
        con.close()


def pins_clear(pid: str, names) -> None:
    """وقتی ادمین کاربر را دوباره اختصاص می‌دهد یا نامی تازه ساخته می‌شود، قفل قبلی برداشته می‌شود."""
    for n in names:
        _pins("DELETE FROM pins WHERE pid=? AND name=?", (str(pid), str(n).lower()))


_BY_NAME = re.compile(r"^/api/user/([^/]+)(/.*)?$")


class RebeccaClient:
    LOGIN_PATHS = ("/api/admin/token", "/dashboard/api/admin/token", "/api/v1/admin/token")
    SERVICE_PATHS = ("/api/services", "/api/service", "/api/v1/services")

    def __init__(self, pid: str = ""):
        self.pid = pid
        self.name = ""
        self._http: httpx.AsyncClient | None = None
        self._token: str | None = None
        self._sig = None
        self._lock: asyncio.Lock | None = None
        self._login_path: str | None = None
        self._svc = (0.0, [])
        self.base = self.sub_base = self.username = self.password = ""
        self.verify = False

    # تنظیمات هر بار از کانفیگ همگام می‌شود؛ با تغییر آن، نشست قبلی دور ریخته می‌شود
    def _sync(self):
        cfg = load_config()
        pn = get_panel(cfg, self.pid) or {}
        base = _strip_dashboard(pn.get("panel_url", ""))
        sig = (base, pn.get("username", ""), pn.get("password", ""), bool(pn.get("verify_ssl")))
        if sig != self._sig:
            old, self._http = self._http, None
            self._token = self._login_path = None
            self._svc = (0.0, [])
            self._sig = sig
            if old is not None:
                try:
                    asyncio.get_running_loop().create_task(old.aclose())
                except RuntimeError:
                    pass
        self.base, self.username, self.password = base, pn.get("username", ""), pn.get("password", "")
        self.verify = bool(pn.get("verify_ssl"))
        self.name = pn.get("name", "")
        self.sub_base = _strip_dashboard(pn.get("sub_url", "")) or base
        return cfg

    def is_configured(self) -> bool:
        self._sync()
        return bool(self.base and self.username and self.password)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                verify=self.verify,
                timeout=httpx.Timeout(25.0, connect=8.0),
                limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
                headers={"Accept": "application/json"},
            )
        return self._http

    async def aclose(self):
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def login(self, stale: str | None = None) -> str:
        self._sync()
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:  # فقط یک لاگین هم‌زمان؛ بقیه از توکن تازه استفاده می‌کنند
            if self._token and self._token != stale:
                return self._token
            if not (self.base and self.username and self.password):
                raise RebeccaError("اتصال به پنل تنظیم نشده است.")
            paths = list(self.LOGIN_PATHS)
            if self._login_path in paths:
                paths.remove(self._login_path)
                paths.insert(0, self._login_path)
            last = "ورود ناموفق"
            for p in paths:
                try:
                    r = await self._client().post(
                        self.base + p, data={"username": self.username, "password": self.password}
                    )
                except httpx.HTTPError as e:
                    last = f"اتصال به پنل ممکن نیست ({e.__class__.__name__})"
                    continue
                if r.status_code == 200:
                    try:
                        self._token = r.json()["access_token"]
                        self._login_path = p
                        return self._token
                    except (ValueError, KeyError):
                        last = "پاسخ نامعتبر از پنل"
                else:
                    last = _detail(r)
            raise RebeccaError(last, 401)

    async def request(self, method: str, path: str, *, retries: int = 2, **kw):
        self._sync()
        if not self._token:
            await self.login()
        refreshed, attempt = False, 0
        while True:
            tok = self._token
            try:
                r = await self._client().request(method, self.base + path, headers={"Authorization": f"Bearer {tok}"}, **kw)
            except httpx.HTTPError as e:
                # برای درخواست‌های نوشتنی فقط وقتی تکرار می‌کنیم که اصلاً به پنل نرسیده باشد
                safe = method in ("GET", "DELETE") or isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                if safe and attempt < retries:
                    attempt += 1
                    await asyncio.sleep(0.4 * attempt)
                    continue
                raise RebeccaError(f"اتصال به پنل ممکن نیست ({e.__class__.__name__})") from e
            if r.status_code == 401 and not refreshed:
                refreshed = True
                await self.login(stale=tok)
                continue
            if r.status_code in (502, 503, 504) and method == "GET" and attempt < retries:
                attempt += 1
                await asyncio.sleep(0.5 * attempt)
                continue
            if r.status_code == 409 and ALLOW_ID_FALLBACK.get() and "reassigned" in _detail(r):
                m = _BY_NAME.match(path)
                if m:
                    uid = await self._live_user_id(unquote(m.group(1)))
                    by_id = f"/api/users/by-id/{uid}{m.group(2) or ''}"
                    try:
                        return await self.request(method, by_id, retries=retries, **kw)
                    except RebeccaError as e:
                        if method == "PUT" and e.status == 405:
                            return await self.request("PATCH", by_id, retries=retries, **kw)
                        raise
            if r.status_code >= 400:
                raise RebeccaError(_detail(r), r.status_code)
            if not r.content:
                return {}
            try:
                return r.json()
            except ValueError:
                return {}

    async def _live_user_id(self, username: str) -> int:
        """شناسه‌ی تنها کاربرِ حذف‌نشده با دقیقاً همین نام؛ در حالت مبهم هیچ عملیاتی انجام نمی‌شود."""
        ids, off = set(), 0
        while off < 2000:
            res = await self.request("GET", "/api/users", params={"search": username, "offset": off, "limit": 200})
            users = res.get("users", [])
            ids.update(u["id"] for u in users if u.get("id") is not None and u.get("status") != "deleted"
                       and str(u.get("username") or "").lower() == username.lower())
            off += 200
            if len(users) < 200:
                break
        if len(ids) != 1:
            raise RebeccaError(f"کاربر فعالِ «{username}» به‌صورت یکتا پیدا نشد؛ از داشبورد ربکا اقدام کنید.", 409)
        uid = int(ids.pop())
        if PIN_USER_ID.get():
            key = (str(self.pid), username.lower())
            _pins("INSERT OR IGNORE INTO pins VALUES(?,?,?)", key + (uid,))
            if _pins("SELECT uid FROM pins WHERE pid=? AND name=?", key)[0] != uid:
                raise RebeccaError(f"نام «{username}» به اشتراک دیگری رسیده است؛ برای جلوگیری از اشتباه متوقف شد. به ادمین اطلاع دهید.", 409)
        return uid

    # ── توابع سطح بالا ──
    @staticmethod
    def upath(username: str) -> str:
        return f"/api/user/{quote(username, safe='')}"

    def full_sub(self, sub: str) -> str:
        """لینک ساب را روی دامنه‌ی سابسکریپشن تنظیم‌شده می‌سازد (query حفظ می‌شود)."""
        self._sync()
        if not sub:
            return ""
        if sub.startswith("http"):
            sp = urlsplit(sub)
            return f"{self.sub_base}{sp.path}" + (f"?{sp.query}" if sp.query else "")
        return f"{self.sub_base}/{sub.lstrip('/')}"

    async def list_services(self, force: bool = False) -> list[dict]:
        if not force and self._svc[1] and time.time() - self._svc[0] < SERVICES_TTL:
            return self._svc[1]
        if self.is_configured():
            for ep in self.SERVICE_PATHS:
                try:
                    data = await self.request("GET", ep, retries=1)
                except RebeccaError:
                    continue
                items = data
                if isinstance(data, dict):
                    items = next((data[k] for k in ("services", "items", "data", "results") if isinstance(data.get(k), list)), [])
                out = []
                for s in items if isinstance(items, list) else []:
                    if isinstance(s, dict) and s.get("id") is not None:
                        out.append({"id": int(s["id"]), "name": str(s.get("name") or s.get("title") or s["id"])})
                if out:
                    self._svc = (time.time(), out)
                    def save(c):
                        pn = get_panel(c, self.pid)
                        if pn is not None and pn["services"] != out:
                            pn["services"] = out
                    update_config(save)
                    return out
        return (get_panel(load_config(), self.pid) or {}).get("services", [])

    async def iter_users(self, status: str | None = None, page: int = 200) -> list[dict]:
        out, off = [], 0
        while off < 50000:
            params = {"offset": off, "limit": page}
            if status:
                params["status"] = status
            res = await self.request("GET", "/api/users", params=params)
            users = res.get("users", []) if isinstance(res, dict) else (res or [])
            out.extend(users)
            total = res.get("total") if isinstance(res, dict) else None
            if len(users) < page or (total is not None and len(out) >= total):
                break
            off += page
        return out


_clients: dict[str, RebeccaClient] = {}


def get_api(pid: str | None = None) -> RebeccaClient:
    """کلاینت مخصوص هر پنل (توکن و نشست جدا). بدون pid یعنی پنل فعال."""
    pid = pid or load_config_ro()["active_panel"]
    if pid not in _clients:
        _clients[pid] = RebeccaClient(pid)
    _clients[pid]._sync()  # نام و آدرس‌ها همیشه با config هماهنگ باشند
    return _clients[pid]


def drop_api(pid: str):
    c = _clients.pop(pid, None)
    return c


async def create_users(api, names, tpl, service_id, *, concurrency=1, on_progress=None):
    """ساخت کاربرها. پیش‌فرض یکی‌یکی و به ترتیب نام‌ها (concurrency=1) تا شماره‌ها در پنل پشت‌سرهم ساخته شوند؛
    با concurrency بالاتر درخواست‌ها هم‌زمان می‌روند و ترتیب ساخت در پنل به‌هم می‌ریزد. خروجی: (موفق‌ها به ترتیب، [(نام، دلیل خطا)])."""
    sem = asyncio.Semaphore(concurrency)
    ok, failed, done = {}, {}, 0

    async def one(n):
        nonlocal done
        async with sem:
            try:
                r = await api.request("POST", "/api/user", json=build_payload(n, tpl, service_id))
                ok[n] = {"username": n, "sub": api.full_sub((r or {}).get("subscription_url", ""))}
            except RebeccaError as e:
                failed[n] = "از قبل وجود دارد" if e.status == 409 else str(e)
            except Exception as e:  # noqa: BLE001
                log.exception("create %s", n)
                failed[n] = f"خطای غیرمنتظره: {e.__class__.__name__}"
            done += 1
            if on_progress:
                try:
                    await on_progress(done, len(names))
                except Exception:  # noqa: BLE001
                    pass

    await asyncio.gather(*(one(n) for n in names))
    if ok:
        await asyncio.to_thread(hist_add_many, [{"pid": getattr(api, "pid", ""), "u": n, "k": "new", "gb": tpl.get("gb") or 0, "days": tpl.get("days") or 0} for n in ok])
    return [ok[n] for n in names if n in ok], [(n, failed[n]) for n in names if n in failed]


async def apply_user_edit(api, username: str, gb, days, add_gb=None, add_days=None):
    """gb/days = مقدار جدید (None = بدون تغییر). add_gb/add_days = افزودن به مقدار فعلی (بدون صفر شدن مصرف)."""
    u = await api.request("GET", api.upath(username))
    p = {}
    if add_gb:
        cur = int(u.get("data_limit") or 0)
        if cur > 0:                      # نامحدود همان نامحدود می‌ماند
            p["data_limit"] = max(0, cur + int(add_gb * GB))
    elif gb is not None:
        p["data_limit"] = int(gb * GB) if gb > 0 else 0
    if add_days:
        if u.get("status") == "on_hold":
            cur = int(u.get("on_hold_expire_duration") or 0)
            p["on_hold_expire_duration"] = max(86400, cur + int(add_days) * 86400)
        else:
            exp = int(u.get("expire") or 0)
            if exp > 0:                  # منقضی‌شده از همین الان حساب می‌شود، فعال از تاریخ انقضای فعلی
                p["expire"] = max(exp, int(time.time())) + int(add_days) * 86400
    elif days is not None:
        if u.get("status") == "on_hold":
            p["on_hold_expire_duration"] = days * 86400 if days > 0 else 30 * 86400
        else:
            p["expire"] = int(time.time()) + days * 86400 if days > 0 else 0
    if not p:
        return u
    if u.get("status") in ("expired", "limited"):
        p["status"] = "active"
    res = await api.request("PUT", api.upath(username), json=p)
    if "expire" in p or "on_hold_expire_duration" in p:
        res = await rebase_plans(api, username, u) or res
    return res


async def apply_user_save(api, username: str, gb=None, days=None, service_id=None, note=None):
    """ذخیره‌ی یک‌جای تغییرات ویرایش. فقط مقدارهایی که None نیستند اعمال می‌شوند.
    gb = حجم کل جدید (۰=نامحدود) ، days = روز از «الان» (۰=نامحدود؛ برای On-Hold مدت پس از اولین اتصال)."""
    ph = api.upath(username)
    u = await api.request("GET", ph)
    p: dict = {}
    if gb is not None:
        p["data_limit"] = int(gb * GB) if gb > 0 else 0
    if days is not None:
        if u.get("status") == "on_hold":
            p["on_hold_expire_duration"] = days * 86400 if days > 0 else 30 * 86400
        else:
            p["expire"] = int(time.time()) + days * 86400 if days > 0 else 0
    if service_id is not None and service_id != u.get("service_id"):
        p["service_id"] = int(service_id)
    if note is not None and note != (u.get("note") or ""):
        p["note"] = note[:500]
    if not p:
        return u
    if ("data_limit" in p or "expire" in p) and u.get("status") in ("expired", "limited"):
        p["status"] = "active"
    res = await api.request("PUT", ph, json=p)
    if "expire" in p or "on_hold_expire_duration" in p:
        res = await rebase_plans(api, username, u) or res
    if "service_id" in p:
        got = (res if isinstance(res, dict) and "service_id" in res else await api.request("GET", ph)).get("service_id")
        if got is not None and int(got) != p["service_id"]:
            raise RebeccaError("پنل تغییر سرویس را اعمال نکرد (سرویس همچنان قبلی است).")
    return res


_PLAN_DROP = ("id", "user_id")                      # فیلدهایی که هنگام نوشتن نباید فرستاده شوند
_PLAN_DEFAULTS = {"add_remaining_traffic": False, "fire_on_either": True, "increase_data_limit": False, "start_on_first_connect": False}


def _raw_plans(u: dict) -> list[dict]:
    """فهرست خام پلن‌های بعدی کاربر؛ ربکا ≥0.2 «next_plans» (لیست) دارد، نسخه‌های قدیمی «next_plan» (تکی)."""
    pl = u.get("next_plans")
    if isinstance(pl, list):
        return [x for x in pl if isinstance(x, dict)]
    old = u.get("next_plan")
    return [old] if isinstance(old, dict) and (old.get("data_limit") or old.get("expire")) else []


def _is_dur(p: dict, legacy: bool = False) -> bool:
    """expire این پلن «مدت به ثانیه» است (نه تاریخ مطلق)؟ — نسخه‌ی قدیمی یا شروع از اولین اتصال."""
    return bool(legacy or (p.get("start_on_first_connect") and 0 < int(p.get("expire") or 0) < 10 ** 9))


def _is_broken(p: dict, legacy: bool = False) -> bool:
    """پلن تاریخ‌مطلق با expire کوچک (مثل 2592000 = «۳۰ روز» که اشتباهاً به‌جای تاریخ ذخیره شده)."""
    ex = int(p.get("expire") or 0)
    return (not _is_dur(p, legacy)) and 0 < ex < 10 ** 9


def _plan_base(u: dict) -> float:
    """نقطه‌ی شروع زنجیره‌ی پلن‌ها: انقضای فعلی (اگر در آینده است) وگرنه همین الان."""
    now = time.time()
    if u.get("status") == "on_hold":
        return now + int(u.get("on_hold_expire_duration") or 0)
    exp = int(u.get("expire") or 0)
    return max(float(exp), now) if exp else now


def next_plans_view(u: dict, mode: str | None = None) -> list[dict]:
    """پلن‌های بعدی برای نمایش: [{idx, gb, days, add_remaining}] به ترتیب اجرا.
    در ربکا، expire پلن یک «تاریخ مطلق» است و خودِ پنل «روز» را برابر (expire − همین الان) نشان می‌دهد.
    mode=duration (پیش‌فرض): روز = فاصله‌ی expire تا همین الان (دقیقاً مثل پنل) | chain: فاصله تا پلن قبلی / انقضای فعلی."""
    mode = mode if mode in ("duration", "chain") else load_config_ro()["next_plan_mode"]
    legacy = "next_plans" not in u
    now, base, out = time.time(), _plan_base(u), []
    for i, p in enumerate(_raw_plans(u)):
        dl, ex = int(p.get("data_limit") or 0), int(p.get("expire") or 0)
        if _is_dur(p, legacy) or _is_broken(p, legacy):
            days = ex // 86400
        elif ex:
            days = max(0, round((ex - (now if mode == "duration" else base)) / 86400))
            base = float(ex)
        else:
            days = 0
        out.append({"idx": i, "gb": round(dl / GB, 2), "days": days, "add_remaining": bool(p.get("add_remaining_traffic")),
                    "broken": _is_dur(p, legacy) or _is_broken(p, legacy)})
    return out


async def set_next_plans(api, username: str, plans: list[dict], mode: str | None = None):
    """جایگزینی کامل فهرست «پلن بعدی» (شارژ خودکار). هر پلن: {idx|None, gb, days, add_remaining}.
    idx = شماره‌ی پلن موجود. پلنِ بدون تغییر دست‌نخورده می‌ماند؛ duration: همین الان + N روز (پنل همان N را نشان می‌دهد) | chain: پایان پلن قبلی/انقضای فعلی + N.
    بعد از نوشتن دوباره می‌خواند تا مطمئن شود پنل واقعاً پذیرفته است."""
    ph = api.upath(username)
    u = await api.request("GET", ph)
    mode = mode if mode in ("duration", "chain") else load_config_ro()["next_plan_mode"]
    # ربکا هنگام اجرای پلن، expire را مستقیماً روی کاربر می‌نویسد (تاریخ مطلق) و start_on_first_connect فقط شرط اجراست، نه «مدت».
    # پس duration = «از همین الان + N روز» (پنل هم همان N را نشان می‌دهد) | chain = بعد از پایان اشتراک فعلی + N روز
    raw, view = _raw_plans(u), next_plans_view(u, mode)
    legacy = "next_plans" not in u and "next_plan" in u          # ربکای قدیمی
    now = time.time()
    base, built = (now if mode == "duration" else _plan_base(u)), []
    for i, pl in enumerate(plans):
        gb, days, rem = float(pl.get("gb") or 0), int(pl.get("days") or 0), bool(pl.get("add_remaining"))
        if gb <= 0 and days <= 0:
            raise RebeccaError("حجم یا مدت پلن بعدی را وارد کنید.")
        idx = pl.get("idx")
        known = isinstance(idx, int) and 0 <= idx < len(raw)
        same = (known and not view[idx]["broken"] and abs(view[idx]["gb"] - gb) < 0.01
                and view[idx]["days"] == days and view[idx]["add_remaining"] == rem)
        if same:
            q = dict(raw[idx])                                    # بدون تغییر: همان‌طور که هست (جز پرچم‌های انتقال حجم که پایین اجباری می‌شوند)
            if mode == "chain" and not _is_dur(q, legacy) and int(q.get("expire") or 0):
                base = float(q["expire"])
        else:
            q = dict(raw[idx]) if known else {**_PLAN_DEFAULTS, **{k: v for k, v in (raw[0] if raw else {}).items() if k not in ("data_limit", "expire")}}
            q["data_limit"] = int(gb * GB) if gb > 0 else 0
            q["add_remaining_traffic"] = rem
            if not legacy:
                q["start_on_first_connect"] = False               # مدت نیست؛ تاریخ مطلق است
            q["expire"] = int(base) + days * 86400 if days > 0 else 0
            if days > 0 and mode == "chain":
                base = float(q["expire"])
        # انتقال حجم فقط وقتی «حجم باقی‌مانده منتقل شود» تیک خورده؛ در غیر این صورت هر دو پرچم صراحتاً خاموش می‌شوند
        # (increase_data_limit روشن = حجم پلن به «حجم کل فعلی» اضافه می‌شود و مصرف صفر نمی‌شود → یعنی باقی‌مانده منتقل می‌شود؛
        #  پلن‌های قدیمی/ساخته‌شده در خود پنل یا کپی‌شده از پلن اول ممکن است این پرچم را روشن داشته باشند)
        q["add_remaining_traffic"] = rem
        q["increase_data_limit"] = False
        for k in _PLAN_DROP:
            q.pop(k, None)
        if "position" in q:
            q["position"] = i
        built.append(q)
    body = {"next_plan": built[0] if built else None} if legacy else {"next_plans": built}
    await api.request("PUT", ph, json=body)
    after = await api.request("GET", ph)
    if len(next_plans_view(after)) != len(built):
        raise RebeccaError("پنل پلن بعدی را ذخیره نکرد (نسخه‌ی ربکا یا فیلدها سازگار نیست). جزئیات فنی را بفرستید.")
    for want, got in zip(built, _raw_plans(after)):
        if "add_remaining_traffic" in got and bool(got["add_remaining_traffic"]) != bool(want["add_remaining_traffic"]):
            log.warning("panel kept add_remaining_traffic=%s for %s (wanted %s)", got["add_remaining_traffic"], username, want["add_remaining_traffic"])
            raise RebeccaError("پنل تنظیم «انتقال حجم باقی‌مانده» را همان‌طور که فرستاده شد ذخیره نکرد؛ همین پلن را از خود پنل بررسی کنید.")
        if got.get("increase_data_limit"):
            log.warning("panel kept increase_data_limit=True for %s", username)
            raise RebeccaError("پنل گزینه‌ی «افزایش حجم کل» را روشن نگه داشت (باعث انتقال حجم می‌شود). جزئیات فنی را بفرستید.")
    return after


async def rebase_plans(api, username: str, before: dict):
    """بعد از تغییر انقضای کاربر، تاریخ پایان پلن‌های بعدی (که تاریخ مطلق‌اند) را به‌اندازه‌ی جابه‌جایی انقضا هم جابه‌جا می‌کند
    تا بعد از تمدید/تغییر، پلن بعدی عقب‌تر از انقضای جدید نیفتد. اگر چیزی عوض نشد None برمی‌گرداند."""
    raw = _raw_plans(before)
    legacy = "next_plans" not in before
    if load_config_ro()["next_plan_mode"] != "chain":      # duration: پلن «از همین الان + N روز» است و با تمدید جابه‌جا نمی‌شود
        return None
    if legacy or not any(not _is_dur(p) and int(p.get("expire") or 0) >= 10 ** 9 for p in raw):
        return None
    ph = api.upath(username)
    after = await api.request("GET", ph)
    delta = int(_plan_base(after) - _plan_base(before))
    if abs(delta) < 3600:
        return None
    new = []
    for i, p in enumerate(_raw_plans(after)):
        q = {k: v for k, v in p.items() if k not in _PLAN_DROP}
        if not _is_dur(q) and int(q.get("expire") or 0) >= 10 ** 9:
            q["expire"] = int(q["expire"]) + delta
        new.append(q)
    await api.request("PUT", ph, json={"next_plans": new})
    return await api.request("GET", ph)


async def set_service(api, username: str, service_id: int):
    """تغییر سرویس کاربر؛ بعد از تغییر وضعیت را می‌خواند تا مطمئن شود پنل واقعاً پذیرفته است."""
    p = api.upath(username)
    res = await api.request("PUT", p, json={"service_id": int(service_id)})
    after = res if isinstance(res, dict) and "service_id" in res else await api.request("GET", p)
    got = after.get("service_id")
    if got is not None and int(got) != int(service_id):
        raise RebeccaError("پنل تغییر سرویس را اعمال نکرد (سرویس همچنان قبلی است).")
    return after


# ───────────────────────────── برگشت تمدید / ریست اشتباهی ─────────────────────────────
_UNDO_LOCK = threading.Lock()
_UNDO_CACHE: dict = {"sig": None, "data": []}


def _undo_file() -> str:
    return os.path.join(os.path.dirname(CONFIG_FILE) or ".", "renew_undo.json")


def _undo_read() -> list[dict]:
    path = _undo_file()
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if _UNDO_CACHE["sig"] == sig:
        return _UNDO_CACHE["data"]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data = [x for x in data if isinstance(x, dict) and "u" in x and "ts" in x] if isinstance(data, list) else []
    except (OSError, ValueError):
        data = []
    _UNDO_CACHE.update(sig=sig, data=data)
    return data


def _undo_write(items: list[dict]) -> None:
    path = _undo_file()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    _UNDO_CACHE["sig"] = None


def undo_snapshot(pid: str, username: str, before: dict, action: str = "renew") -> None:
    """وضعیت کاربر را «قبل از» تمدید/ریست در فایل محلی نگه می‌دارد. هیچ درخواستی به پنل نمی‌زند و هیچ‌وقت خطا نمی‌دهد."""
    try:
        uc = load_config_ro()["undo"]
        if not uc["enabled"] or not isinstance(before, dict):
            return
        now = time.time()
        snap = {
            "pid": str(pid or ""), "u": str(username), "ts": now, "act": action,
            "used": int(before.get("used_traffic") or 0), "limit": int(before.get("data_limit") or 0),
            "expire": int(before.get("expire") or 0), "hold": int(before.get("on_hold_expire_duration") or 0),
            "status": str(before.get("status") or ""), "legacy": "next_plans" not in before,
            "np": [{k: v for k, v in p.items() if k not in _PLAN_DROP} for p in _raw_plans(before)],
        }
        with _UNDO_LOCK:
            cut = now - uc["days"] * 86400
            items = [x for x in _undo_read() if float(x.get("ts", 0)) >= cut] + [snap]
            _undo_write(items[-uc["keep"]:])
    except Exception:  # noqa: BLE001
        log.exception("undo_snapshot")


def undo_latest(pid: str, username: str) -> dict | None:
    """آخرین نقطه‌ی برگشت این کاربر (یا None)."""
    try:
        cut = time.time() - load_config_ro()["undo"]["days"] * 86400
        for x in reversed(_undo_read()):
            if x.get("u") == username and str(x.get("pid", "")) == str(pid or "") and float(x.get("ts", 0)) >= cut:
                return x
    except Exception:  # noqa: BLE001
        pass
    return None


def undo_drop(snap: dict) -> None:
    with _UNDO_LOCK:
        _undo_write([x for x in _undo_read() if not (x.get("u") == snap.get("u") and x.get("ts") == snap.get("ts") and x.get("pid") == snap.get("pid"))])


async def undo_restore(api, username: str) -> tuple[dict, dict, list[str]]:
    """آخرین تمدید/ریست کاربر را برمی‌گرداند: (کاربر بعد از برگشت، نقطه‌ی برگشت، هشدارها).
    مدت/انقضا، وضعیت و پلن‌های بعدی دقیقاً به حالت قبل برمی‌گردند. پنل اجازه‌ی نوشتن «مصرف» را نمی‌دهد؛ پس حجم کل طوری تنظیم می‌شود
    که «حجم باقی‌مانده» همان قبل از تمدید شود (حجم کل = باقی‌مانده‌ی قبلی + مصرف فعلی). فقط ۲–۴ درخواست سبک، آن هم فقط وقتی دکمه زده شود."""
    snap = undo_latest(getattr(api, "pid", ""), username)
    if not snap:
        raise RebeccaError("نقطه‌ی برگشتی برای این کاربر نیست (تمدید قبل از فعال شدن این قابلیت بوده یا قدیمی‌تر از مدت نگه‌داری است).")
    p = api.upath(username)
    cur = await api.request("GET", p)
    warns: list[str] = []
    lim, used = int(snap["limit"]), int(snap["used"])
    body: dict = {"data_limit": (max(0, lim - used) + int(cur.get("used_traffic") or 0)) if lim > 0 else 0}
    st = snap.get("status")
    if st == "on_hold":
        body.update(status="on_hold", on_hold_expire_duration=int(snap["hold"]) or 30 * 86400, expire=0)
    elif st in ("active", "disabled"):
        body.update(status=st, expire=int(snap["expire"]))
    else:                                                     # limited / expired: وضعیت را خود پنل از روی حجم و تاریخ تعیین می‌کند
        body["expire"] = int(snap["expire"])
    await api.request("PUT", p, json=body)
    want = snap.get("np") or []
    have = [{k: v for k, v in x.items() if k not in _PLAN_DROP} for x in _raw_plans(cur)]
    if want != have:
        try:
            put = {"next_plan": want[0] if want else None} if snap.get("legacy") else {"next_plans": want}
            await api.request("PUT", p, json=put)
        except Exception as e:  # noqa: BLE001
            warns.append(f"پلن‌های بعدی برنگشتند: {e}")
    after = await api.request("GET", p)
    await asyncio.to_thread(undo_drop, snap)
    return after, snap, warns


# ───────────────────────────── تاریخچه‌ی کاربر (ساخت / تمدید) ─────────────────────────────
# فقط‌نمایشی: در فایل محلی user_history.json ثبت می‌شود و هیچ‌وقت روی عملیات اصلی (ساخت/تمدید/کیف پول) اثر ندارد.
# هر رکورد: {"ts", "pid", "u": username, "k": new|renew|renew-keep|attach|next, "gb", "days"}
_HIST_LOCK = threading.Lock()
_HIST_MAX = 60000          # سقف کل رکوردها؛ قدیمی‌ترها حذف می‌شوند
_HIST_KINDS = ("new", "renew", "renew-keep", "attach", "next")


def _hist_file() -> str:
    return os.path.join(os.path.dirname(CONFIG_FILE) or ".", "user_history.json")


def _hist_read() -> list[dict]:
    try:
        with open(_hist_file(), encoding="utf-8") as f:
            data = json.load(f)
        return [x for x in data if isinstance(x, dict) and "u" in x and "ts" in x] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def hist_add_many(items: list[dict]) -> None:
    """ثبت چند رویداد با یک بار نوشتن فایل. هیچ‌وقت خطا نمی‌دهد."""
    for it in items:                       # ساخت تازه با همین نام: قفل قبلی دیگر معتبر نیست
        if it.get("k") == "new":
            pins_clear(it.get("pid", ""), [it.get("u", "")])
    try:
        now = time.time()
        rows = []
        for x in items or []:
            k = x.get("k")
            if k not in _HIST_KINDS or not x.get("u"):
                continue
            rows.append({"ts": float(x.get("ts") or now), "pid": str(x.get("pid") or ""), "u": str(x["u"]), "k": k,
                         "gb": float(x.get("gb") or 0), "days": int(x.get("days") or 0)})
        if not rows:
            return
        with _HIST_LOCK:
            data = (_hist_read() + rows)[-_HIST_MAX:]
            path = _hist_file()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        log.exception("hist_add_many")


def hist_get(pid: str, username: str) -> list[dict]:
    """رویدادهای ثبت‌شده‌ی این کاربر (قدیمی‌ترین اول)."""
    pid = str(pid or "")
    return [x for x in _hist_read() if x.get("u") == username and str(x.get("pid", "")) == pid]


async def renew_user(api, username: str, tpl: dict, reset_usage: bool = True):
    """حجم/مدت جدید طبق تمپلت. با reset_usage مصرف صفر می‌شود (ابتدا ریست، بعد وضعیت تا On-Hold خراب نشود)."""
    p = api.upath(username)
    before = await api.request("GET", p)
    await asyncio.to_thread(undo_snapshot, getattr(api, "pid", ""), username, before, "renew" if reset_usage else "renew-keep")
    if reset_usage:
        await api.request("POST", p + "/reset")
    res = await api.request("PUT", p, json=build_renew_payload(tpl))
    await asyncio.to_thread(hist_add_many, [{"pid": getattr(api, "pid", ""), "u": username, "k": "renew" if reset_usage else "renew-keep",
                                             "gb": tpl.get("gb") or 0, "days": tpl.get("days") or 0}])
    return await rebase_plans(api, username, before) or res


async def set_note(api, username: str, note: str):
    return await api.request("PUT", api.upath(username), json={"note": note[:500]})


BULK_ACTIONS = {
    "service": "🔀 تغییر سرویس", "renew": "⚡ تمدید با تمپلت", "reset": "🔄 صفر کردن مصرف",
    "disable": "⛔ غیرفعال‌سازی", "enable": "✅ فعال‌سازی",   # حذف عمداً نیست: حذف کاربر فقط دستی و تکی
}


async def bulk_apply(api, names, action: str, *, service_id=None, tpl=None, concurrency=5, on_progress=None):
    """اجرای یک عملیات روی چند کاربر. خروجی: (موفق‌ها، [(نام، دلیل)])"""
    if action not in BULK_ACTIONS:
        raise ValueError("عملیات ناشناخته")
    sem = asyncio.Semaphore(concurrency)
    ok, bad, done = [], {}, 0

    async def one(n):
        nonlocal done
        async with sem:
            p = api.upath(n)
            try:
                if action == "service":
                    await set_service(api, n, service_id)
                elif action == "renew":
                    await renew_user(api, n, tpl)
                elif action == "reset":
                    if len(names) <= load_config_ro()["undo"]["bulk_max"]:      # ریست دسته‌ای بزرگ: عکس‌برداری نمی‌کنیم تا پنل سنگین نشود
                        await asyncio.to_thread(undo_snapshot, getattr(api, "pid", ""), n, await api.request("GET", p), "reset")
                    await api.request("POST", p + "/reset")
                elif action in ("disable", "enable"):
                    await api.request("PUT", p, json={"status": "disabled" if action == "disable" else "active"})
                else:
                    raise ValueError("عملیات ناشناخته")
                ok.append(n)
            except RebeccaError as e:
                bad[n] = "پیدا نشد" if e.status == 404 else str(e)
            except Exception as e:  # noqa: BLE001
                log.exception("bulk %s %s", action, n)
                bad[n] = f"خطای غیرمنتظره: {e.__class__.__name__}"
            done += 1
            if on_progress:
                try:
                    await on_progress(done, len(names))
                except Exception:  # noqa: BLE001
                    pass

    await asyncio.gather(*(one(n) for n in names))
    return [n for n in names if n in ok], [(n, bad[n]) for n in names if n in bad]


# ───────────────────── ارسال نتایج به تلگرام (QR دسته‌ای) ─────────────────────
async def _retry(fn):
    from telegram.error import RetryAfter

    for _ in range(4):
        try:
            return await fn()
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 1)
    return await fn()


def build_info(panel: str, tpl: dict, service: str) -> dict:
    """مشخصات ساخت برای پیام تلگرام."""
    return {"panel": panel, "gb": tpl["gb"], "days": tpl["days"], "mode": tpl.get("mode", "on_hold"), "service": str(service)}


def _info_lines(info) -> list[str]:
    if isinstance(info, str):            # سازگاری با فراخوانی قدیمی
        return [esc(info)]
    gb = "نامحدود" if not info["gb"] else f"{info['gb']} گیگابایت"
    days = "نامحدود" if not info["days"] else f"{info['days']} روز"
    start = "از اولین اتصال" if info["mode"] == "on_hold" else "از همین حالا"
    rows = [("🖥", "پنل", info["panel"]), ("📂", "سرویس", info["service"]), ("💾", "حجم", gb), ("📅", "اعتبار", days), ("⏳", "شروع", start)]
    rows = [r for r in rows if r[2]]
    return [f"{'└' if i == len(rows) - 1 else '├'} {ic} {lb}: <b>{esc(v)}</b>" for i, (ic, lb, v) in enumerate(rows)]


# ═════════════════════ دکمه‌ی «افزودن به Happ» ═════════════════════
# تلگرام در دکمه‌ها فقط لینک https می‌پذیرد، پس دکمه به صفحه‌ی /happ روی وب‌پنل می‌رود و آن صفحه مرورگر را
# به happ://add/<لینک اشتراک> می‌برد (تلگرام بسته و Happ باز می‌شود و اشتراک خودکار اضافه می‌شود).
def public_base_url() -> str:
    """آدرس https عمومی وب‌پنل؛ فقط وقتی SSL سالم و دامنه مشخص است، وگرنه رشته‌ی خالی."""
    import tlsutil
    c = load_config_ro()
    ss = c.get("ssl") or {}
    if not ss.get("enabled") or ss.get("error"):
        return ""
    dom = ss.get("domain") or ""
    if not dom:
        p = get_panel(c, c["active_panel"]) or (c["panels"][0] if c["panels"] else None)
        dom = tlsutil._domain_of(p["panel_url"]) if p else ""
    if not dom:
        return ""
    port = int(c.get("web_port") or 8686)
    return f"https://{dom}" + ("" if port == 443 else f":{port}")


def happ_page_url(sub: str) -> str:
    """لینک https صفحه‌ی واسط Happ برای یک لینک اشتراک؛ اگر وب‌پنل https ندارد خالی برمی‌گرداند."""
    import base64 as _b64
    base = public_base_url()
    if not base or not sub:
        return ""
    return f"{base}/happ?u=" + _b64.urlsafe_b64encode(sub.encode()).decode().rstrip("=")


def happ_kb(sub: str):
    """کیبورد تک‌دکمه‌ای «افزودن به Happ» (None اگر ممکن نباشد)."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    u = happ_page_url(sub)
    return InlineKeyboardMarkup([[InlineKeyboardButton("📲 افزودن به Happ", url=u)]]) if u else None


async def send_results(bot, chat_id, results: list[dict], header, max_qr: int = 100, send_qr: bool = True, send_link: bool = True):
    """هر اشتراک را جداگانه می‌فرستد. send_link: متن لینک (و فایل فهرست)، send_qr: تصویر QR. هر دو خاموش ← چیزی ارسال نمی‌شود."""
    from telegram.constants import ParseMode
    from telegram.error import TelegramError

    if not (send_link or send_qr) or not results:
        return
    lines = _info_lines(header)

    def caption(r):
        txt = f"✅ <b>{esc(r['username'])}</b>\n\n" + "\n".join(lines)
        if send_link:
            txt += f"\n\n🔗 <b>لینک اشتراک</b> (لمس کنید تا کپی شود):\n<code>{esc(r['sub'])}</code>"
        return txt

    def kb(r):
        return happ_kb(r["sub"]) if send_link else None

    if len(results) > 1:   # خلاصه‌ی ساخت گروهی قبل از ارسال‌ها
        rng = f"{results[0]['username']} … {results[-1]['username']}"
        await _retry(lambda: bot.send_message(
            chat_id, f"📦 <b>{len(results)} اکانت ساخته شد</b>\n<code>{esc(rng)}</code>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML))

    with_qr = [r for r in results if r["sub"]][:max_qr]
    pngs = await asyncio.gather(*(asyncio.to_thread(make_qr_png, r["sub"]) for r in with_qr)) if send_qr else [None] * len(with_qr)
    # هر اشتراک جداگانه و پشت‌سرهم (به ترتیب ساخت)؛ لینک و QR هرکدام فقط در صورت روشن بودن
    for r, png in zip(with_qr, pngs):
        if png is not None:
            try:
                await _retry(lambda: bot.send_photo(chat_id, png, caption=caption(r), parse_mode=ParseMode.HTML, reply_markup=kb(r)))
            except TelegramError as e:
                log.warning("send_photo failed for %s: %s", r["username"], e)
                await _retry(lambda: bot.send_message(chat_id, caption(r), parse_mode=ParseMode.HTML, reply_markup=kb(r)))
        else:
            await _retry(lambda: bot.send_message(chat_id, caption(r), parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=kb(r)))
        await asyncio.sleep(0.5)  # رعایت محدودیت نرخ تلگرام
    if send_link and (len(results) > 1 or len(results) > len(with_qr)):
        txt = "\n".join(f"{r['username']} | {r['sub']}" for r in results)
        bio = io.BytesIO(txt.encode("utf-8"))
        bio.name = f"{results[0]['username']}_to_{results[-1]['username']}.txt"
        await _retry(lambda: bot.send_document(chat_id, bio, caption=f"📂 فهرست کامل ({len(results)} کاربر)"))


# ───────────────────────────── CLI نصب ─────────────────────────────
def _cli(argv):
    import argparse

    p = argparse.ArgumentParser(prog="common.py")
    sp = p.add_subparsers(dest="cmd", required=True)
    i = sp.add_parser("init")
    i.add_argument("--token", default="")
    i.add_argument("--admin", default="")
    i.add_argument("--port", type=int, default=0)
    i.add_argument("--user", default="")
    w = sp.add_parser("passwd")
    w.add_argument("--password", default="")
    s_ = sp.add_parser("ssl")
    s_.add_argument("action", choices=["off", "status"])
    po = sp.add_parser("port")
    po.add_argument("number", nargs="?", type=int, default=0)
    t_ = sp.add_parser("twofa")
    t_.add_argument("action", choices=["off", "status"])
    un = sp.add_parser("unlock")
    un.add_argument("--rep", required=True)
    ex = sp.add_parser("export")
    ex.add_argument("path", nargs="?", default="")
    im = sp.add_parser("import")
    im.add_argument("path")
    sp.add_parser("rotate-keys")
    ip_ = sp.add_parser("allowip")
    ip_.add_argument("action", choices=["off", "status"])
    a = p.parse_args(argv)

    cfg = load_config()
    if a.cmd == "unlock":
        hit = _rep_find(cfg, a.rep)
        if not hit:
            sys.exit("نماینده پیدا نشد.")
        unlock_rep(hit[0])
        print(f"REP_UNLOCKED={hit[1]['name']}")
        return
    if a.cmd == "export":
        dst = a.path or f"{CONFIG_FILE}.export-{time.strftime('%Y%m%d-%H%M%S')}"
        export_config(dst)
        print(f"EXPORTED={dst}")
        return
    if a.cmd == "import":
        with open(a.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("config"), dict):
            data = data["config"]
        if not isinstance(data, dict) or not set(data) & {"panels", "panel_url", "bot_token", "sales", "templates"}:
            sys.exit("این فایل شبیه تنظیمات ربات نیست.")
        safety = f"{CONFIG_FILE}.pre-restore-{time.strftime('%Y%m%d-%H%M%S')}"
        export_config(safety)
        save_config(_normalize(data))
        print(f"IMPORTED={a.path}\nBACKUP={safety}")
        return
    if a.cmd == "rotate-keys":
        with _CfgLock():
            v = secretbox.rotate(CONFIG_FILE)
            save_config(load_config(), force=True)
        print(f"KEY_VERSION={v}")
        return
    if a.cmd == "allowip":
        if a.action == "off":
            cfg["security"]["allow_ips"] = []
            save_config(cfg)
        print("ALLOW_IPS=" + (",".join(cfg["security"]["allow_ips"]) or "off"))
        return
    out = {}
    if a.cmd == "ssl":
        if a.action == "off":
            cfg["ssl"]["enabled"] = False
            save_config(cfg)
            print("SSL=off")
        else:
            ss = cfg["ssl"]
            print(f"SSL={'on' if ss['enabled'] else 'off'}\nCERT={ss['cert']}\nKEY={ss['key']}\nERROR={ss['error']}")
        return
    if a.cmd == "port":
        if a.number:
            if not 1 <= a.number <= 65535:
                sys.exit("پورت باید بین 1 تا 65535 باشد.")
            cfg["web_port"] = a.number
            save_config(cfg)
        print(f"WEB_PORT={cfg['web_port']}")
        return
    if a.cmd == "twofa":                      # بازیابی اضطراری (گم‌شدن گوشی و کدهای بازیابی)؛ فقط با دسترسی root به سرور
        if a.action == "off":
            totp_disable()
            print("TWOFA=off")
        else:
            print("TWOFA=" + ("on" if totp_enabled() else "off"))
        return
    # رمز از متغیر محیطی خوانده می‌شود تا در لیست پروسه‌ها (ps) دیده نشود
    env_pw = os.environ.get("REBECCA_INIT_PASSWORD", "")
    if a.cmd == "init":
        if a.token:
            cfg["bot_token"] = a.token.strip()
        if a.admin:
            ids = [int(x) for x in re.split(r"[,\s]+", a.admin.strip()) if x.lstrip("-").isdigit()]
            if ids:
                cfg["admin_ids"] = ids
        if a.port:
            if not 1 <= a.port <= 65535:
                sys.exit("پورت باید بین 1 تا 65535 باشد.")
            cfg["web_port"] = a.port
        if a.user:
            if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,32}", a.user):
                sys.exit("نام کاربری فقط حروف انگلیسی/عدد/_.-@ و ۳ تا ۳۲ کاراکتر.")
            cfg["web"]["user"] = a.user
        if env_pw or not cfg["web"].get("hash"):
            if env_pw and len(env_pw) < 8:
                sys.exit("رمز باید حداقل ۸ کاراکتر باشد.")
            pw = env_pw or secrets.token_urlsafe(12)
            cfg["web"].update(hash_password(pw))
            cfg["web"]["secret"] = secrets.token_hex(32)
            if not cfg["web"].get("user"):
                cfg["web"]["user"] = "admin"
            if not env_pw:
                out["WEB_PASSWORD"] = pw
    else:
        pw = a.password or env_pw or secrets.token_urlsafe(12)
        cfg["web"].update(hash_password(pw))
        cfg["web"]["secret"] = secrets.token_hex(32)
        out["WEB_PASSWORD"] = pw
    save_config(cfg)
    out.update(WEB_USER=cfg["web"].get("user", "admin"), WEB_PORT=cfg["web_port"])
    for k, v in out.items():
        print(f"{k}={v}")


# ───────────────────────────── مرکز اعلان‌ها (تاریخچه‌ی هشدارهای پنل) ─────────────────────────────
NOTIF_MAX = 500         # سقف اعلان‌های نگهداری‌شده؛ قدیمی‌ترها حذف می‌شوند
_NOTIF_LOCK = threading.Lock()
_NOTIF_CACHE: dict = {"sig": None, "data": []}


def _notif_file() -> str:
    return os.path.join(os.path.dirname(CONFIG_FILE) or ".", "notifications.json")


def _notif_read() -> list[dict]:
    path = _notif_file()
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    if _NOTIF_CACHE["sig"] == sig:
        return _NOTIF_CACHE["data"]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data = [x for x in data if isinstance(x, dict) and "text" in x and "ts" in x] if isinstance(data, list) else []
    except (OSError, ValueError):
        data = []
    _NOTIF_CACHE.update(sig=sig, data=data)
    return data


def _notif_write(items: list[dict]) -> None:
    path = _notif_file()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    _NOTIF_CACHE["sig"] = None


def notif_level(text: str) -> str:
    """سطح هشدار از ایموجی آغازین: bad=خطا/قطعی، warn=هشدار، ok=موفقیت/برقراری، info=سایر."""
    t = str(text or "").lstrip()
    if t.startswith(("🔴", "🚨", "❌")):
        return "bad"
    if t.startswith(("⚠️", "🟠", "⏰", "📉")):
        return "warn"
    if t.startswith(("🟢", "✅")):
        return "ok"
    return "info"


def notif_add(text: str, source: str = "") -> None:
    """ثبت هشدار در مرکز اعلان‌ها (مستقل از تلگرام؛ هیچ‌وقت خطا نمی‌دهد).
    ربات و وب دو پروسه‌ی جدا هستند؛ os.replace اتمیک است پس فایل خراب نمی‌شود و در بدترین حالت
    اگر دو پروسه دقیقاً هم‌زمان بنویسند یکی از دو اعلان ثبت نمی‌شود (نادر)."""
    try:
        plain = html.unescape(re.sub(r"<[^>]+>", "", str(text or ""))).strip()
        if not plain:
            return
        now = time.time()
        with _NOTIF_LOCK:
            items = list(_notif_read())                  # کپی؛ تا اگر نوشتن روی دیسک خطا داد کش آلوده نشود
            if items and items[-1].get("text") == plain[:1000] and now - float(items[-1].get("ts") or 0) < 60:
                return                                   # هشدار تکراریِ کمتر از یک دقیقه ثبت نمی‌شود
            items.append({"id": secrets.token_hex(6), "ts": now, "text": plain[:1000],
                          "level": notif_level(plain), "src": str(source or "")[:20]})
            _notif_write(items[-NOTIF_MAX:])
    except Exception:  # noqa: BLE001
        log.exception("notif_add")


def notif_list(limit: int = 100) -> list[dict]:
    """تاریخچه‌ی اعلان‌ها، جدیدترین اول."""
    return list(reversed(_notif_read()))[:max(1, min(int(limit), NOTIF_MAX))]


def notif_stats() -> dict:
    items = _notif_read()
    return {"count": len(items), "latest": float(items[-1]["ts"]) if items else 0}


def notif_clear() -> None:
    with _NOTIF_LOCK:
        _notif_write([])


if __name__ == "__main__":
    _cli(sys.argv[1:])
