#!/usr/bin/env python3
"""وب‌پنل مدیریت ربکا (FastAPI). رمز از config.json (هش‌شده) خوانده می‌شود، نه از داخل کد."""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
import secrets
import logging
import os
import time
from datetime import date, datetime, timezone
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from telegram import Bot
from telegram.error import Forbidden, RetryAfter, TelegramError

import common as C
import checker
import rbac
import ops
import sales
import shop
import tlsutil
import zarinpal as Z
from sales import price_for
from common import get_api, get_panel, load_config, new_panel_id, update_config, RebeccaClient
from sessions import SessionStore

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)      # آدرس درخواست‌های httpx شامل توکن ربات است؛ در لاگ نیاید
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("rebecca.web")

INDEX = os.path.join(C.BASE_DIR, "index.html")
LOGIN = os.path.join(C.BASE_DIR, "login.html")
_html_cache = {"mtime": 0.0, "data": ""}
_login_cache = {"mtime": 0.0, "data": ""}
COOKIE = "rb_session"
COOKIE_REP = "rb_rep"
_bg: set = set()

# نشست‌های سمت سرور (sessions.json کنار config.json): لیست دستگاه‌های واردشده، ابطال تکی و «خروج از بقیه‌ی دستگاه‌ها».
# توکن کوکی همچنان امضاشده است ولی اعتبار واقعی از همین‌جاست؛ پس ابطال نشست فوراً اثر می‌کند.
_sessions = SessionStore(os.path.join(os.path.dirname(C.CONFIG_FILE) or ".", "sessions.json"))
SESSION_IDLE = C.SESSION_SHORT          # بی‌کاری بیش از این مدت = انقضای نشست کوتاه‌مدت (نشست «مرا به خاطر بسپار» انقضا ندارد)


def _admin_sess(tok: str) -> dict | None:
    """نشست ادمین: امضای توکن معتبر + نشست در sessions.json زنده باشد. خروجی {"user","exp","sid","rec"} یا None."""
    s = C.parse_session(tok) if tok else None
    if not s:
        return None
    rec = _sessions.check(s["sid"], idle=SESSION_IDLE) if s["sid"] else None
    if not rec or rec.get("user") != s["user"]:
        return None
    return {**s, "rec": rec}


def _new_admin_session(user: str, long: bool, request: Request, role: str = "owner") -> tuple[str, int]:
    """ساخت نشست سمت سرور + توکن امضاشده. خروجی (توکن، ttl)."""
    ip = _client_ip(request)
    ua = (request.headers.get("user-agent") or "")[:160]
    ttl = C.SESSION_LONG if long else C.SESSION_SHORT
    sid = _sessions.create(user, role, ttl, long=long, ip=ip, ua=ua)
    return C.make_session(user, long, sid)


def _sid_id(sid: str) -> str:
    """شناسه‌ی عمومی و کوتاه نشست برای نمایش در UI (خود sid هرگز به مرورگر نمی‌رود)."""
    return hashlib.sha256(str(sid).encode()).hexdigest()[:16]


def _audit(*a, **k) -> None:
    """ثبت لاگ فعالیت بدون بلوکه‌کردن وب‌پنل: ذخیره‌ی config (کپی + نوشتن + fsync) در یک نخ جدا انجام می‌شود. خارج از حلقه‌ی رویداد مستقیم ثبت می‌شود."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        C.audit_event(*a, **k)
        return
    t = loop.create_task(asyncio.to_thread(C.audit_event, *a, **k))
    _bg.add(t)
    t.add_done_callback(_bg.discard)
_bot = {"token": None, "obj": None}


async def _restart_self(delay: float = 1.0):
    """ریستارت وب‌پنل بعد از تأخیر کوتاه تا پاسخ HTTP به مرورگر برسد."""
    await asyncio.sleep(delay)
    try:
        proc = await asyncio.create_subprocess_exec("systemctl", "--no-block", "restart", "rebecca-webapp")
        await proc.wait()
    except Exception:  # noqa: BLE001
        log.warning("ریستارت خودکار وب‌پنل ممکن نشد؛ دستی: systemctl restart rebecca-webapp")


async def _cert_watch():
    """اگر گواهی (تمدید خودکار Let's Encrypt/پنل ربکا) عوض شد، وب‌پنل خودش ریستارت می‌شود."""
    ss = load_config()["ssl"]

    def sig():
        try:
            return tuple(os.stat(p).st_mtime_ns for p in (ss["cert"], ss["key"]))
        except OSError:
            return None
    base = sig()
    while True:
        await asyncio.sleep(3600)
        if sig() != base:
            log.info("گواهی SSL تغییر کرد؛ ریستارت وب‌پنل برای بارگذاری گواهی جدید")
            await _restart_self(0)
            return


async def _wallet_sweeper():
    """هر ۵ دقیقه: خریدی که پول کسر شده ولی بعد از ۱۰ دقیقه هنوز نتیجه‌اش ثبت نشده (کرش/قطع برق وسط عملیات) را به ادمین گزارش می‌دهد."""
    while True:
        try:
            await asyncio.sleep(300)
            for t in await asyncio.to_thread(C.wallet_tx_stale, 600):
                await _notify_admins(load_config(), f"🚨 <b>تراکنش نیمه‌تمام کیف پول</b>\nنماینده: <code>{C.esc(t['rid'])}</code>\nکاربر: <code>{C.esc(t.get('user') or '-')}</code>\nمبلغ: {abs(int(t['amount'])):,} تومان\nپول کسر شده ولی نتیجه‌ی ساخت/تمدید ثبت نشده؛ وضعیت کاربر را در پنل بررسی و در صورت نیاز دستی برگردانید.")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("wallet sweeper")


@asynccontextmanager
async def lifespan(_app):
    watcher = asyncio.create_task(_cert_watch()) if os.environ.get("REBECCA_SSL_ACTIVE") == "1" else None
    sweeper = asyncio.create_task(_wallet_sweeper())
    zp_task = asyncio.create_task(shop.zp_loop())             # پرداخت آنلاینی که کاربر بعدش مرورگر را بست، خودکار verify می‌شود
    yield
    sweeper.cancel()
    zp_task.cancel()
    if watcher:
        watcher.cancel()
    for c in list(C._clients.values()):
        await c.aclose()


app = FastAPI(title="Rebecca Panel", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class _SlowLog:
    """لاگ درخواست‌های کند API (بیش از ۰٫۸ ثانیه) برای پیدا کردن علت کندی: journalctl -u rebecca-webapp | grep SLOW"""
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await self.inner(scope, receive, send)
        t0 = time.perf_counter()
        try:
            await self.inner(scope, receive, send)
        finally:
            dt = time.perf_counter() - t0
            if dt > 0.8:
                log.warning("SLOW %s %s %.2fs", scope.get("method", "?"), scope.get("path"), dt)


app.add_middleware(_SlowLog)
from secheaders import SecurityHeaders          # noqa: E402
app.add_middleware(SecurityHeaders)
_fails: dict[str, list[float]] = {}
_fails_user: dict[str, list[float]] = {}      # تلاش‌های ناموفق ورود به تفکیک نام کاربری (مستقل از IP)
_fails_all: list[float] = []                  # مدارشکن کلی در برابر سیل تلاش ناموفق
FAIL_WINDOW = 300
USER_FAIL_MAX = 15                            # ۱۵ تلاش ناموفق برای یک نام کاربری در ۵ دقیقه (از هر IP) ← قفل موقت
ALL_FAIL_MAX = 80                             # ۸۰ تلاش ناموفق کلی در ۵ دقیقه ← قفل موقت ورود


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _is_https(request: Request) -> bool:
    """کوکی Secure حتی وقتی TLS جلوی برنامه خاتمه می‌یابد (run_web با SSL فعال این متغیر را می‌گذارد)."""
    return request.url.scheme == "https" or os.environ.get("REBECCA_SSL_ACTIVE") == "1"


def _basic_ok(request: Request) -> bool:
    """سازگاری با اسکریپت‌های قدیمی (curl -u)؛ مرورگر دیگر از Basic استفاده نمی‌کند."""
    import base64
    if C.totp_enabled():                       # Basic فقط رمز دارد؛ با 2FA روشن نباید راه دور زدن کد باشد
        return False
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("basic "):
        return False
    try:
        u, _, pw = base64.b64decode(h[6:]).decode().partition(":")
    except Exception:  # noqa: BLE001
        return False
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 300]
    if len(recent) >= 8:
        return False
    if C.check_web_login(u, pw):
        return True
    _fails[ip] = recent + [now]
    return False


def _role_of(s: dict | None) -> tuple[str, str]:
    """(نقش، نام همکار). نقش از تنظیمات فعلی خوانده می‌شود نه از نشست؛ تغییر نقش فوراً اثر می‌کند."""
    u = (s or {}).get("user", "")
    if not u.startswith(C.STAFF_PREFIX):
        return "owner", ""
    name = u[len(C.STAFF_PREFIX):]
    return C.load_config_ro()["staff"][name]["role"], name


async def guard(request: Request):
    """ورود + مجوز نقش + CSRF. async است تا نام همکار (ACTOR) به خود مسیر و لاگ فعالیت برسد."""
    role, name = await asyncio.to_thread(_guard_check, request)
    if name:
        C.ACTOR.set(f"همکار: {name} ({rbac.ROLES[role]})")


def _guard_check(request: Request) -> tuple[str, str]:
    if not C.ip_allowed(_client_ip(request)):
        raise HTTPException(403, "دسترسی به مدیریت از این IP مجاز نیست.")
    if not C.web_configured():
        raise HTTPException(503, "رمز وب‌پنل تنظیم نشده است. روی سرور اجرا کنید: rebecca-bot passwd")
    tok = request.cookies.get(COOKIE, "")
    sess = _admin_sess(tok) if tok else None
    if not sess and not _basic_ok(request):
        raise HTTPException(401, "نشست شما تمام شده؛ دوباره وارد شوید.")
    role, name = _role_of(sess)
    if not rbac.allowed(role, request.method, request.url.path):
        raise HTTPException(403, f"نقش «{rbac.ROLES[role]}» به این بخش دسترسی ندارد.")
    # ضد CSRF: مرورگر بدون preflight نمی‌تواند هدر سفارشی بفرستد
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "rebecca":
        raise HTTPException(403, "درخواست نامعتبر.")
    return role, name


def page_guard(request: Request):
    """برای صفحه‌ی اصلی: بدون نشست، به صفحه‌ی ورود هدایت می‌شود."""
    tok = request.cookies.get(COOKIE, "")
    if C.web_configured() and tok and _admin_sess(tok):
        return None
    rt = request.cookies.get(COOKIE_REP, "")
    if C.web_configured() and rt and C.check_rep_session(rt):
        return None
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(C.RebeccaError)
async def rebecca_error(_req, exc: C.RebeccaError):
    code = exc.status if exc.status in (400, 404, 409, 422) else 502
    return JSONResponse({"detail": str(exc)}, status_code=code)


@app.exception_handler(sales.DBNotConfigured)
async def db_not_configured(_req, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(ValueError)
async def value_error(_req, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


def P(panel: str | None = Query(None, max_length=20)) -> RebeccaClient:
    """کلاینت پنل انتخاب‌شده (?panel=p2)؛ بدون آن پنل فعال."""
    cfg = C.load_config_ro()
    pid = panel or cfg["active_panel"]
    if not get_panel(cfg, pid):
        raise HTTPException(404, "پنل پیدا نشد؛ از تب تنظیمات یک پنل اضافه کنید.")
    c = get_api(pid)
    if not c.is_configured():
        raise HTTPException(409, "اتصال این پنل کامل نیست؛ از تب تنظیمات آن را ویرایش کنید.")
    return c


# ───────────────────────────── صفحه ─────────────────────────────
_PAGE_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}


def _read_cached(path: str, cache: dict) -> str:
    m = os.path.getmtime(path)
    if m != cache["mtime"]:
        with open(path, encoding="utf-8") as f:
            cache.update(mtime=m, data=f.read())
    return cache["data"]


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    r = page_guard(request)
    if r is not None:
        return r
    return HTMLResponse(_read_cached(INDEX, _html_cache), headers=_PAGE_HEADERS)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    tok, rt = request.cookies.get(COOKIE, ""), request.cookies.get(COOKIE_REP, "")
    if C.web_configured() and ((tok and _admin_sess(tok)) or (rt and C.check_rep_session(rt))):
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(_read_cached(LOGIN, _login_cache), headers=_PAGE_HEADERS)


def _notify_lock(rep_name: str):
    """به ادمین‌ها در تلگرام خبر می‌دهد که حساب نماینده قفل شد (بی‌صدا؛ خطا نادیده گرفته می‌شود)."""
    cfg = load_config()
    if not (cfg["bot_token"] and cfg["admin_ids"]):
        return

    async def go():
        bot = _tg_bot(cfg["bot_token"])
        for uid in cfg["admin_ids"]:
            try:
                await bot.send_message(uid, f"🔒 حساب نماینده «{rep_name}» بعد از {C.REP_MAX_FAILS} رمز اشتباه پیاپی موقتاً غیرفعال شد.\nاز وب‌پنل > تنظیمات > نماینده‌ها می‌توانید دوباره فعالش کنید.")
            except Exception:  # noqa: BLE001
                pass
    t = asyncio.create_task(go())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


class LoginReq(BaseModel):
    user: str = Field(max_length=100)
    password: str = Field(max_length=256)
    remember: bool = False


def _bg_notify(text: str) -> None:
    async def go():
        try:
            await _notify_admins(load_config(), text)
        except Exception:  # noqa: BLE001
            log.exception("bg notify")
    t = asyncio.create_task(go())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


async def _log_login(ip: str, user: str, ok: bool, why: str) -> None:
    """ثبت تلاش ورود با IP؛ ورود موفق ادمین از IP تازه ← هشدار تلگرام."""
    try:
        new_ip = await asyncio.to_thread(C.login_log_add, ip, user, ok, why)
    except Exception:  # noqa: BLE001
        log.exception("login log")
        return
    if ok and why == "admin" and new_ip:
        _bg_notify(f"🔔 <b>ورود ادمین از IP جدید</b>\nIP: <code>{C.esc(ip)}</code>\nاگر خودتان نیستید فوراً رمز وب‌پنل را عوض و ورود دومرحله‌ای را فعال کنید.")


def _fail_hit(ip: str, recent: list[float], now: float, user: str, track_user: bool = True) -> None:
    recent.append(now)
    _fails[ip] = recent
    if track_user:
        _fails_user.setdefault(str(user or "").strip().lower()[:64], []).append(now)
        _fails_all.append(now)
        if len(_fails_user) > 2000:                                # سقف حافظه: کلیدهای بی‌فعالیت پاک می‌شوند
            for k in [k for k, v in _fails_user.items() if not any(now - t < FAIL_WINDOW for t in v)]:
                _fails_user.pop(k, None)
        if len(_fails_all) > 500:
            _fails_all[:] = [t for t in _fails_all if now - t < FAIL_WINDOW]
    C.prune_attempts(_fails, now, FAIL_WINDOW)
    if len(recent) == 5:
        _bg_notify(f"🚨 <b>چند تلاش ناموفق ورود به وب‌پنل</b>\nIP: <code>{C.esc(ip)}</code>\nنام کاربری: <code>{C.esc(user[:40])}</code>\nاین IP به‌مدت ۵ دقیقه مسدود شد.")


def _login_blocked(ip: str, user: str, now: float) -> str:
    """علت مسدود بودن تلاش ورود ("" = آزاد). سه لایه: IP، نام کاربری، و مدارشکن کلی.
    لایه‌های نام‌کاربری/کلی مستقل از IP هستند تا چرخش IP یا جعل X-Forwarded-For قفل را دور نزند."""
    if len([t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]) >= 5:
        return "ip"
    if user and len([t for t in _fails_user.get(str(user).strip().lower()[:64], []) if now - t < FAIL_WINDOW]) >= USER_FAIL_MAX:
        return "user"
    if len([t for t in _fails_all if now - t < FAIL_WINDOW]) >= ALL_FAIL_MAX:
        return "all"
    return ""


def _login_blocked_msg(why: str) -> str:
    if why == "user":
        return "تلاش ناموفق زیاد برای این حساب؛ چند دقیقه بعد دوباره امتحان کنید."
    if why == "all":
        return "تلاش ناموفق زیاد از چند دستگاه؛ چند دقیقه بعد دوباره امتحان کنید."
    return "تلاش ناموفق زیاد؛ چند دقیقه بعد دوباره امتحان کنید."


def _admin_cookie(resp, tok: str, ttl: int, secure: bool):
    resp.set_cookie(COOKIE, tok, max_age=ttl, httponly=True, samesite="strict", secure=secure, path="/")
    resp.delete_cookie(COOKIE_REP, path="/")
    return resp


@app.post("/api/login")
async def login(r: LoginReq, request: Request):
    if request.headers.get("x-requested-with") != "rebecca":
        raise HTTPException(403, "درخواست نامعتبر.")
    if not C.web_configured():
        raise HTTPException(503, "رمز وب‌پنل تنظیم نشده است. روی سرور اجرا کنید: rebecca-bot passwd")
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
    user = r.user.strip()
    _why = _login_blocked(ip, user, now)
    if _why:
        raise HTTPException(429, _login_blocked_msg(_why))
    secure = _is_https(request)
    st_ = await asyncio.to_thread(C.staff_login, user, r.password) if C.ip_allowed(ip) else None
    if st_:
        if st_["blocked"]:
            await _log_login(ip, user, False, "staff-blocked")
            raise HTTPException(403, "حساب شما غیرفعال شده است؛ با مدیر تماس بگیرید.")
        su = C.STAFF_PREFIX + user
        if st_["totp"]:
            return {"ok": True, "need_code": True, "pre": C.make_pre_token(su, r.remember)}
        _fails.pop(ip, None)
        await _log_login(ip, user, True, "staff")
        tok, ttl = _new_admin_session(su, r.remember, request, st_["role"])
        return _admin_cookie(JSONResponse({"ok": True, "role": "admin"}), tok, ttl, secure)
    if not await asyncio.to_thread(C.check_web_login, user, r.password):      # PBKDF2 سنگین است؛ حلقه‌ی رویداد را نمی‌بندد
        st, rid = await asyncio.to_thread(C.rep_login, user, r.password)      # شاید نماینده باشد
        if st in ("locked", "locked_now"):
            if st == "locked_now":
                _notify_lock(user)
            _fail_hit(ip, recent, now, user)
            await _log_login(ip, user, False, "rep-locked")
            raise HTTPException(423, "این حساب به‌خاطر چند بار رمز اشتباه موقتاً غیرفعال شده است؛ با مدیر تماس بگیرید.")
        if st in ("ok", "blocked"):
            if st == "blocked":
                await _log_login(ip, user, False, "rep-blocked")
                raise HTTPException(403, "حساب شما مسدود شده است؛ با مدیر تماس بگیرید.")
            _fails.pop(ip, None)
            await _log_login(ip, user, True, "rep")
            tok, ttl = C.make_rep_session(rid)
            resp = JSONResponse({"ok": True, "role": "rep"})
            resp.set_cookie(COOKIE_REP, tok, max_age=ttl, httponly=True, samesite="strict", secure=secure, path="/")
            resp.delete_cookie(COOKIE, path="/")
            return resp
        _fail_hit(ip, recent, now, user)
        await _log_login(ip, user, False, "bad-password")
        await asyncio.sleep(0.6)   # کند کردن حدس رمز
        raise HTTPException(401, "نام کاربری یا رمز اشتباه است.")
    if not C.ip_allowed(ip):
        await _log_login(ip, user, False, "ip-denied")
        raise HTTPException(403, "ورود مدیر از این IP مجاز نیست.")
    if C.totp_enabled():                                   # رمز درست است؛ کد دومرحله‌ای هنوز لازم است (نشست ساخته نمی‌شود)
        return {"ok": True, "need_code": True, "pre": C.make_pre_token(user, r.remember)}
    _fails.pop(ip, None)
    await _log_login(ip, user, True, "admin")
    tok, ttl = _new_admin_session(user, r.remember, request)
    return _admin_cookie(JSONResponse({"ok": True, "role": "admin"}), tok, ttl, secure)


class Login2Req(BaseModel):
    pre: str = Field(max_length=400)
    code: str = Field(max_length=64)


@app.post("/api/login/2fa")
async def login_2fa(r: Login2Req, request: Request):
    if request.headers.get("x-requested-with") != "rebecca":
        raise HTTPException(403, "درخواست نامعتبر.")
    ip, now = _client_ip(request), time.time()
    p = C.check_pre_token(r.pre)
    if not p:
        raise HTTPException(401, "زمان وارد کردن کد تمام شد؛ دوباره با رمز وارد شوید.")
    user, remember = p
    recent = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
    _why = _login_blocked(ip, user, now)
    if _why:
        raise HTTPException(429, _login_blocked_msg(_why))
    if not C.ip_allowed(ip):
        raise HTTPException(403, "ورود مدیر از این IP مجاز نیست.")
    staff = user[len(C.STAFF_PREFIX):] if user.startswith(C.STAFF_PREFIX) else ""
    good = await asyncio.to_thread(C.staff_totp_use, staff, r.code) if staff else await asyncio.to_thread(C.totp_verify_use, r.code)
    if not good:
        _fail_hit(ip, recent, now, user)
        await _log_login(ip, user, False, "bad-2fa")
        await asyncio.sleep(0.6)
        raise HTTPException(401, "کد اشتباه یا قبلاً استفاده شده است. کد جدید اپلیکیشن (یا یک کد بازیابی) را وارد کنید.")
    _fails.pop(ip, None)
    await _log_login(ip, staff or user, True, "staff" if staff else "admin")
    tok, ttl = _new_admin_session(user, remember, request, C.load_config_ro()["staff"][staff]["role"] if staff else "owner")
    return _admin_cookie(JSONResponse({"ok": True, "role": "admin"}), tok, ttl, _is_https(request))


@app.post("/api/logout")
async def logout(request: Request):
    # ضد CSRF: سایت دیگر نباید بتواند ادمین را بی‌خبر خارج کند
    if request.headers.get("x-requested-with") != "rebecca":
        raise HTTPException(403, "درخواست نامعتبر.")
    tok = request.cookies.get(COOKIE, "")
    s = C.parse_session(tok) if tok else None
    if s and s.get("sid"):
        try:
            _sessions.revoke(s["sid"])                 # نشست سمت سرور هم باطل می‌شود (نه فقط کوکی مرورگر)
        except Exception:  # noqa: BLE001
            log.exception("logout revoke")
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    resp.delete_cookie(COOKIE_REP, path="/")
    return resp


@app.get("/api/me")
async def me(request: Request):
    """نقش نشست فعلی: admin یا rep (برای انتخاب رابط)."""
    tok, rt = request.cookies.get(COOKIE, ""), request.cookies.get(COOKIE_REP, "")
    s = _admin_sess(tok) if tok else None
    if s:
        role, name = _role_of(s)
        return {"role": "admin", "staff_role": role, "staff": name, "role_fa": rbac.ROLES[role], "actions": rbac.actions_of(role)}
    rr = C.check_rep_session(rt) if rt else None
    if rr:
        return {"role": "rep", "name": rr[1]["name"], "label": rr[1]["label"]}
    raise HTTPException(401, "نشست شما تمام شده؛ دوباره وارد شوید.")


def _panels_view(cfg):
    return [{"id": p["id"], "name": p["name"], "ok": bool(p["panel_url"] and p["username"] and p["password"])} for p in cfg["panels"]]


@app.get("/api/state", dependencies=[Depends(guard)])
async def state():
    cfg = C.load_config_ro()
    return {
        "panels": _panels_view(cfg), "active_panel": cfg["active_panel"],
        "bot": bool(cfg["bot_token"] and cfg["admin_ids"]),
        "templates": cfg["templates"], "templates_order": list(cfg["templates"]), "active": cfg["active_template"], "active_group": cfg.get("active_group_template", ""), "max_batch": cfg["max_batch"],
        "default_prefix": cfg["default_prefix"], "multi_panel": len(cfg["panels"]) > 1, "unpaid_hours": cfg["unpaid"]["hours"],
        "ham_names": cfg.get("sales", {}).get("hamkari_service_names", ["hamkari"]),
        "next_plan_mode": cfg.get("next_plan_mode", "duration"), "undo": cfg["undo"]["enabled"],
        "defaults": cfg["defaults"],
    }


class DefaultsReq(BaseModel):
    create_send_link_single: bool | None = None
    create_send_qr_single: bool | None = None
    create_send_link_group: bool | None = None
    create_send_qr_group: bool | None = None
    create_unpaid: bool | None = None
    renew_reset_usage: bool | None = None
    renew_unpaid: bool | None = None
    next_add_remaining: bool | None = None
    activate_unpaid: bool | None = None
    rep_buy_paid: bool | None = None
    top_alerts: bool | None = None
    ui_tools: bool | None = None
    ui_strip: bool | None = None
    ui_pause: bool | None = None
    ui_reps: bool | None = None
    ui_log: bool | None = None
    ui_staff: bool | None = None
    ui_allowip: bool | None = None
    bot_extra: bool | None = None


@app.get("/api/defaults", dependencies=[Depends(guard)])
async def defaults_get():
    return C.load_config_ro()["defaults"]


@app.post("/api/defaults", dependencies=[Depends(guard)])
async def defaults_save(r: DefaultsReq):
    vals = {k: v for k, v in r.model_dump().items() if v is not None}

    def mut(c):
        c.setdefault("defaults", {}).update(vals)
    update_config(mut)
    _aud("تغییر پیش‌فرض‌های فرم‌ها", "", "، ".join(f"{k}={'روشن' if v else 'خاموش'}" for k, v in vals.items()), "sys")
    return {"ok": True, "defaults": C.load_config_ro()["defaults"]}


@app.get("/api/services", dependencies=[Depends(guard)])
async def services(refresh: bool = False, api: RebeccaClient = Depends(P)):
    return {"services": await api.list_services(force=refresh)}


@app.get("/api/stats", dependencies=[Depends(guard)])
async def stats(api: RebeccaClient = Depends(P)):
    return await api.request("GET", "/api/system")


_SVC_CNT: dict = {}


@app.get("/api/service-counts", dependencies=[Depends(guard)])
async def service_counts(refresh: bool = False, api: RebeccaClient = Depends(P)):
    """تعداد کاربران «فعال» هر سرویس (ms / hamkari / ...) روی پنل انتخاب‌شده؛ ۶۰ ثانیه کش (شمارش همه‌ی کاربران چند درخواست دارد)."""
    hit = _SVC_CNT.get(api.pid)
    if hit and not refresh and time.time() - hit[0] < 60:
        return hit[1]
    svcs = await api.list_services(force=refresh)
    users = await api.iter_users()
    cnt: dict = {}          # فقط کاربران فعال (status=active)
    allc: dict = {}         # همه‌ی کاربران (برای نمایش «از کل»)
    for u in users:
        sid = u.get("service_id")
        allc[sid] = allc.get(sid, 0) + 1
        if u.get("status") == "active":
            cnt[sid] = cnt.get(sid, 0) + 1
    sc = C.load_config_ro().get("sales", {})
    ham_ids = {int(x) for x in sc.get("hamkari_service_ids", []) if str(x).lstrip("-").isdigit()}
    ham_names = [str(n).lower() for n in sc.get("hamkari_service_names", ["hamkari"]) if n]      # همان منطق sales._is_hamkari
    out = []
    for sv in svcs:
        nm = sv["name"].strip().lower()
        kind = "ham" if (sv["id"] in ham_ids or any(n in nm for n in ham_names)) else ("ms" if nm == "ms" else "other")
        out.append({"id": sv["id"], "name": sv["name"], "kind": kind, "count": cnt.pop(sv["id"], 0), "all": allc.pop(sv["id"], 0)})
    res = {"services": out, "none": cnt.pop(None, 0), "total": len(users), "active": sum(x["count"] for x in out) + sum(cnt.values())}
    _SVC_CNT[api.pid] = (time.time(), res)
    return res


@app.get("/api/report", dependencies=[Depends(guard)])
async def report(day: str = "today", date_from: str = Query("", alias="from", max_length=10), date_to: str = Query("", alias="to", max_length=10)):
    if date_from and date_to:
        try:
            sales.shift_day(date_from, 0); sales.shift_day(date_to, 0)
        except ValueError:
            raise HTTPException(400, "تاریخ نامعتبر؛ فرمت YYYY-MM-DD")
        return {"day": "range", "text": await asyncio.to_thread(sales.build_period_report, date_from, date_to, "", False)}
    if day in ("week", "month", "lmonth"):
        return {"day": day, "text": await asyncio.to_thread(sales.build_range_report, day, False)}
    today = sales.tehran_day()
    d = {"today": today, "yesterday": sales.shift_day(today, -1)}.get(day, day)
    try:
        sales.shift_day(d, 0)
    except ValueError:
        raise HTTPException(400, "تاریخ نامعتبر؛ today / yesterday / YYYY-MM-DD")
    return {"day": d, "text": await asyncio.to_thread(sales.build_report, d, html=False, partial=(d == today))}


@app.get("/api/report/summary", dependencies=[Depends(guard)])
async def report_summary(kind: str = Query("today", pattern="^(today|yday|week|month|lmonth)$")):
    return await asyncio.to_thread(sales.summary, kind)


@app.get("/api/report/series", dependencies=[Depends(guard)])
async def report_series(days: int = Query(30, ge=2, le=90)):
    """سری زمانی فروش روزانه (۲ تا ۹۰ روز) برای نمودار داشبورد."""
    return await asyncio.to_thread(sales.daily_series, days)


class OnePlanReq(BaseModel):
    gb: int = Field(ge=1, le=100000)
    months: int = Field(ge=1, le=24)
    price: int = Field(ge=0, le=10**10)


@app.post("/api/sales/plan", dependencies=[Depends(guard)])
async def sales_plan(r: OnePlanReq):
    """ثبت قیمت یک حجم خارج از لیست؛ از گزارش بعدی جزو فروش‌های لیست حساب می‌شود."""
    sales.set_plan(r.gb, r.months, r.price)
    _aud("ثبت قیمت پلن", f"{r.gb} گیگ {r.months} ماهه", f"قیمت: {r.price:,} تومان", "sys")
    return {"ok": True}


@app.get("/api/report/months", dependencies=[Depends(guard)])
async def report_months():
    return {"months": sales.jmonths(12)}


@app.get("/api/report/events", dependencies=[Depends(guard)])
async def report_events(day: str = "today"):
    today = sales.tehran_day()
    d = {"today": today, "yesterday": sales.shift_day(today, -1)}.get(day, day)
    try:
        sales.shift_day(d, 0)
    except ValueError:
        raise HTTPException(400, "تاریخ نامعتبر")
    return {"day": d, "text": await asyncio.to_thread(sales.build_events, d, False, d == today, 300)}


def _rep_range(day: str, d_from: str, d_to: str) -> tuple[str, str]:
    try:
        return sales.resolve_range(day, d_from, d_to)
    except ValueError:
        raise HTTPException(400, "تاریخ نامعتبر؛ برای بازه هر دو تاریخ شروع و پایان را با قالب YYYY-MM-DD وارد کنید. شروع بازه نمی‌تواند در آینده باشد.")


@app.get("/api/report/list", dependencies=[Depends(guard)])
async def report_list(day: str = "today", date_from: str = Query("", alias="from", max_length=10), date_to: str = Query("", alias="to", max_length=10)):
    """فهرست تک‌تک فروش‌های بازه برای حذف/ویرایش (حذف‌شده‌ها هم با علامت می‌آیند تا قابل بازگرداندن باشند)."""
    d1, d2 = _rep_range(day, date_from, date_to)
    return {"from": d1, "to": d2, "events": await asyncio.to_thread(sales.events_list, d1, d2)}


class SaleEventReq(BaseModel):
    eid: str = Field(min_length=3, max_length=400, pattern=r"^[^\x00-\x1f\x7f]+$")        # شناسه = نوع|نام‌کاربری|زمان؛ نام کاربری می‌تواند . @ + و … داشته باشد
    op: str = Field(pattern="^(hide|show|edit|reset)$")        # hide=حذف از گزارش | show=بازگرداندن | edit=ویرایش | reset=لغو ویرایش
    gb: int | None = Field(default=None, ge=1, le=100000)
    months: int | None = Field(default=None, ge=1, le=2)
    type: str | None = Field(default=None, pattern="^(ham|single)$")


@app.post("/api/report/event", dependencies=[Depends(guard)])
async def report_event(r: SaleEventReq):
    if r.op == "hide":
        await asyncio.to_thread(sales.ovr_hide, r.eid, True)
    elif r.op == "show":
        await asyncio.to_thread(sales.ovr_hide, r.eid, False)
    elif r.op == "reset":
        await asyncio.to_thread(sales.ovr_edit_clear, r.eid)
    else:
        if r.gb is None and r.months is None and r.type is None:
            raise HTTPException(400, "حداقل یکی از حجم، مدت یا نوع را مشخص کنید.")
        await asyncio.to_thread(sales.ovr_edit, r.eid, r.gb, r.months, r.type)
    _aud("ویرایش گزارش فروش", str(r.eid)[:60], {"hide": "حذف از گزارش", "show": "برگرداندن به گزارش", "reset": "بازگردانی ویرایش"}.get(r.op, f"حجم: {r.gb}؛ مدت: {r.months}؛ نوع: {r.type}"), "sys")
    return {"ok": True}


class PlanReq(BaseModel):
    gb: int = Field(ge=1, le=100000)
    months: int = Field(ge=1, le=24)
    price: int = Field(ge=0, le=10**10)


class SalesReq(BaseModel):
    hamkari_per_gb: int = Field(ge=0, le=10**8)
    buy_per_tb: int = Field(ge=0, le=10**10)
    hamkari_usage_multiplier: float = Field(ge=0.1, le=100)
    hamkari_multiplier_enabled: bool = True
    hamkari_service_names: str = Field(default="hamkari", max_length=200)
    ignore_service_names: str = Field(default="", max_length=200)
    single_prices: list[PlanReq] = Field(max_length=50)
    attach_extra_mode: str = Field(default="skip", pattern="^(skip|count)$")
    target_monthly: int | None = Field(default=None, ge=0, le=10**12)      # هدف فروش ماه (تومان؛ خالی = بدون تغییر)


@app.get("/api/sales/settings", dependencies=[Depends(guard)])
async def sales_settings_get():
    sc = C.load_config_ro()["sales"]
    return {"hamkari_per_gb": sc["hamkari_per_gb"], "buy_per_tb": sc.get("buy_per_tb", 750000),
            "hamkari_usage_multiplier": sc.get("hamkari_usage_multiplier", 1.5),
            "hamkari_multiplier_enabled": sc.get("hamkari_multiplier_enabled", True),
            "hamkari_service_names": ", ".join(sc.get("hamkari_service_names", [])),
            "ignore_service_names": ", ".join(sc.get("ignore_service_names", [])),
            "fallback_rate": round(sales.fallback_rate(sc)), "attach_extra_mode": sc.get("attach_extra_mode", "skip"),
            "target_monthly": int(sc.get("target_monthly") or 0),
            "single_prices": sorted(sc["single_prices"], key=lambda x: (x["months"], x["gb"]))}


@app.post("/api/sales/settings", dependencies=[Depends(guard)])
async def sales_settings_save(r: SalesReq):
    names = [n.strip() for n in r.hamkari_service_names.split(",") if n.strip()]
    plans, seen = [], set()
    for p in r.single_prices:
        if (p.gb, p.months) in seen:
            raise HTTPException(400, f"پلن تکراری: {p.gb} گیگ {p.months} ماهه")
        seen.add((p.gb, p.months))
        plans.append({"gb": p.gb, "months": p.months, "price": p.price})

    def mut(c):
        c["sales"].update(hamkari_per_gb=r.hamkari_per_gb, buy_per_tb=r.buy_per_tb,
                          hamkari_usage_multiplier=r.hamkari_usage_multiplier,
                          hamkari_multiplier_enabled=r.hamkari_multiplier_enabled,
                          hamkari_service_names=names or ["hamkari"],
                          ignore_service_names=[n.strip().lower() for n in r.ignore_service_names.split(",") if n.strip()],
                          single_prices=plans, attach_extra_mode=r.attach_extra_mode)
        if r.target_monthly is not None:
            c["sales"]["target_monthly"] = int(r.target_monthly)
    update_config(mut)
    _aud("تغییر قیمت‌ها و تنظیمات فروش", "", f"قیمت هر گیگ همکاری: {r.hamkari_per_gb:,}؛ خرید هر ترابایت: {r.buy_per_tb:,}؛ تعداد پلن تکی: {len(plans)}؛ پیوست/پلن بعدی خارج از لیست: {'حساب نمی‌شود' if r.attach_extra_mode == 'skip' else 'به‌نرخ گیگی'}", "sys")
    return {"ok": True}


@app.post("/api/report/send", dependencies=[Depends(guard)])
async def report_send(day: str = "today"):
    """گزارش را همین الان به ادمین‌ها در تلگرام می‌فرستد (فقط یک کوئری read-only)."""
    cfg = load_config()
    if not (cfg["bot_token"] and cfg["admin_ids"]):
        raise HTTPException(400, "توکن ربات یا ادمین تنظیم نشده")
    today = sales.tehran_day()
    d = {"today": today, "yesterday": sales.shift_day(today, -1)}.get(day, day)
    try:
        sales.shift_day(d, 0)
    except ValueError:
        raise HTTPException(400, "تاریخ نامعتبر؛ today / yesterday / YYYY-MM-DD")
    text = await asyncio.to_thread(sales.build_report, d, True, d == today)
    bot = _tg_bot(cfg["bot_token"])
    sent = 0
    for uid in cfg["admin_ids"]:
        try:
            await bot.send_message(uid, text, parse_mode="HTML")
            sent += 1
        except Exception as e:  # noqa: BLE001
            log.warning("send report to %s: %s", uid, e)
    if not sent:
        raise HTTPException(502, "ارسال به تلگرام ناموفق بود (ربات را در تلگرام Start کرده‌اید؟)")
    return {"sent": sent}


@app.get("/api/qr", dependencies=[Depends(guard)])
async def qr(text: str = Query(..., min_length=1, max_length=2000)):
    png = await asyncio.to_thread(C.make_qr_png, text)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


# ───────────────────────────── ساخت گروهی ─────────────────────────────
class CreateReq(BaseModel):
    base: str = Field(min_length=1, max_length=32)
    start: int | None = None
    count: int = 1
    service_id: int
    template: str | None = None
    telegram: bool = False                                          # قدیمی؛ نادیده گرفته می‌شود (لینک همیشه ارسال می‌شود)
    send_link: bool = False                                         # لینک اشتراک به تلگرام ادمین ارسال شود؟ (پیش‌فرض خاموش)
    send_qr: bool = False                                           # تصویر QR به تلگرام ادمین ارسال شود؟ (پیش‌فرض خاموش)
    gb: float | None = Field(default=None, ge=0, le=100000)      # جایگزین حجم تمپلت (تکی)
    days: int | None = Field(default=None, ge=0, le=36500)       # جایگزین مدت تمپلت
    mode: str | None = Field(default=None, pattern="^(on_hold|active)$")
    rep_id: str | None = Field(default=None, max_length=20)          # نمایندگی که اکانت‌ها به لیستش اضافه می‌شوند
    unpaid: bool = False                                             # ساخت «واریز نشده»: بعد از مهلت خودکار غیرفعال می‌شود
    unpaid_hours: int | None = Field(default=None, ge=1, le=24 * 365)


def _tg_bot(token: str):
    from telegram import Bot
    if _bot["token"] != token:
        _bot.update(token=token, obj=Bot(token))
    return _bot["obj"]


@app.get("/api/next-name", dependencies=[Depends(guard)])
async def next_name(prefix: str = Query("", max_length=28), api: RebeccaClient = Depends(P)):
    """آخرین کاربر با این پیشوند و شماره‌ی بعدی (برای پر کردن خودکار فرم ساخت)."""
    prefix = prefix.strip() or load_config()["default_prefix"]
    if not re.fullmatch(r"[A-Za-z0-9_]{1,28}", prefix):
        raise HTTPException(400, "پیشوند فقط حروف انگلیسی، عدد و _")
    use_db = len(load_config()["panels"]) <= 1  # دیتابیس مربوط به یک پنل است
    return await sales.next_number(api, prefix, use_db)


@app.post("/api/create", dependencies=[Depends(guard)])
async def create(req: CreateReq, api: RebeccaClient = Depends(P)):
    cfg = load_config()
    name = req.template or cfg["active_template"]
    tpl = cfg["templates"].get(name)
    if not tpl:
        raise HTTPException(404, "تمپلت پیدا نشد.")
    tpl = dict(tpl)
    if req.gb is not None:
        tpl["gb"] = int(req.gb) if float(req.gb).is_integer() else req.gb
    if req.days is not None:
        tpl["days"] = req.days
    if req.mode:
        tpl["mode"] = req.mode
    names = C.make_names(req.base, req.start, req.count, cfg["max_batch"])
    results, failed = await C.create_users(api, names, tpl, req.service_id)
    if req.rep_id and results:
        if req.rep_id not in cfg["reps"]:
            raise HTTPException(404, "نماینده پیدا نشد.")
        await asyncio.to_thread(C.assign_users, req.rep_id, api.pid, [x["username"] for x in results])
    if req.unpaid and results:
        for x in results:
            await asyncio.to_thread(C.unpaid_mark, api.pid, x["username"], req.unpaid_hours)
    tg = "off"
    if results and (req.send_link or req.send_qr):
        if cfg["bot_token"] and cfg["admin_ids"]:
            svc = next((s["name"] for s in await api.list_services() if s["id"] == req.service_id), req.service_id)
            header = C.build_info(api.name, tpl, svc)
            t = asyncio.create_task(_safe_send(cfg, results, header, req.send_qr, req.send_link))
            _bg.add(t)
            t.add_done_callback(_bg.discard)
            tg = "queued"
        else:
            tg = "no_bot"
    value = 0
    try:
        svc_name = next((s["name"] for s in await api.list_services() if s["id"] == req.service_id), "")
        months = 2 if int(tpl["days"]) > 45 else 1
        value = price_for(svc_name, tpl["gb"], months)[0] * len(results) if tpl["gb"] else 0
    except Exception:  # noqa: BLE001
        pass
    if results:
        _aud("ساخت کاربر", results[0]["username"] if len(results) == 1 else f"{results[0]['username']} … {results[-1]['username']}",
             f"تعداد: {len(results)}؛ پنل: {api.name}؛ تمپلت: {name}" + (f"؛ ناموفق: {len(failed)}" if failed else "") + (f"؛ نسبت‌داده‌شده به نماینده: {cfg['reps'][req.rep_id]['name']}" if req.rep_id in cfg["reps"] else ""))
    return {"ok": results, "failed": [{"username": n, "reason": r} for n, r in failed], "telegram": tg, "value": value}


async def _safe_send(cfg, results, header, send_qr=True, send_link=True):
    try:
        await C.send_results(_tg_bot(cfg["bot_token"]), cfg["admin_ids"][0], results, header, cfg["max_qr"], send_qr, send_link)
    except Exception:  # noqa: BLE001
        log.exception("ارسال به تلگرام ناموفق بود")


# ───────────────────────────── نماینده‌ها ─────────────────────────────
def rep_guard(request: Request):
    """فقط نماینده‌ی واردشده و غیرمسدود؛ کوکی ادمین به این مسیرها دسترسی نمی‌دهد."""
    tok = request.cookies.get(COOKIE_REP, "")
    r = C.check_rep_session(tok) if tok else None
    if not r:
        raise HTTPException(401, "نشست شما تمام شده؛ دوباره وارد شوید.")
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "rebecca":
        raise HTTPException(403, "درخواست نامعتبر.")
    return r


@app.middleware("http")
async def _id_fallback_for_panels(request: Request, call_next):
    """فقط مسیرهای پنل ادمین و نماینده اجازه دارند کاربر را با ID صدا بزنند (رفع خطای reassigned)."""
    p = request.url.path
    rep = p.startswith("/api/rep/")
    tok = C.ALLOW_ID_FALLBACK.set(rep or p.startswith(("/api/user/", "/api/users")))
    C.PIN_USER_ID.set(rep)
    try:
        return await call_next(request)
    finally:
        C.ALLOW_ID_FALLBACK.reset(tok)


_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _slim_rep(u: dict, api) -> dict:
    """فقط چیزهایی که نماینده باید ببیند (بدون یادداشت، سرویس، پلن بعدی و ...)."""
    d = _slim(u, api)
    return {k: d[k] for k in ("username", "status", "used", "limit", "days_left", "unlimited_days", "expire_text", "sub")}   # «یادداشت پنل» مال ادمین است؛ یادداشت نماینده جداست


@app.get("/api/rep/users")
async def rep_users(offset: int = Query(0, ge=0, le=100000), limit: int = Query(20, ge=1, le=50), search: str = Query("", max_length=64), rep=Depends(rep_guard)):
    rid = rep[0]
    cfg = load_config()
    q = search.translate(_FA_DIGITS).strip().lstrip("@").lower()
    notes = cfg["rep_notes"]
    can_np = bool(cfg["reps"][rid].get("next_plan"))

    def note_of(pid, u):
        return notes.get(pid, {}).get(u, "")
    items = [(pid, u) for pid, m in cfg["rep_users"].items() for u, r in m.items()
             if r == rid and (not q or q in u.lower() or q in note_of(pid, u).translate(_FA_DIGITS).lower())]
    items.sort(key=lambda x: C._natkey(x[1]), reverse=True)      # از عدد بزرگ به کوچک (MS_150 قبل از MS_149)
    page = items[offset:offset + limit]
    sem = asyncio.Semaphore(6)

    async def one(pid, u):
        async with sem:
            try:
                api = get_api(pid)
                if not api.is_configured():
                    return None
                raw = await api.request("GET", api.upath(u))
                d = _slim_rep(raw, api)
                d["pid"], d["note"], d["paid"] = pid, note_of(pid, u), bool(cfg["rep_paid"].get(pid, {}).get(u))
                if can_np:
                    d["next_plans"] = [{"gb": x["gb"], "days": x["days"]} for x in C.next_plans_view(raw)]
                return d
            except C.RebeccaError as e:   # حذف‌شده از پنل یا خطای موقت
                C.log.warning("rep users %s: %s", u, e)
                return None
    res = [x for x in await asyncio.gather(*(one(p, u) for p, u in page)) if x]
    return {"users": res, "total": len(items), "missing": len(page) - len(res)}


@app.get("/api/rep/history")
async def rep_history(username: str = Query(..., min_length=1, max_length=64), pid: str = Query("", max_length=20), rep=Depends(rep_guard)):
    """تاریخچه‌ی ساخت و تمدیدِ یکی از کاربرهای خودِ نماینده (تاریخ شمسی)."""
    rid = rep[0]
    cfg = load_config()
    pids = [p for p, m in cfg["rep_users"].items() if m.get(username) == rid and (not pid or p == pid)]
    if not pids:
        raise HTTPException(404, "این کاربر در لیست شما نیست.")
    api = get_api(pids[0])
    if not api.is_configured():
        raise HTTPException(502, "پنل در دسترس نیست؛ به ادمین اطلاع دهید.")
    return {"items": await _history_for(api, username)}


class RepNoteReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pid: str = Field(default="", max_length=20)
    note: str = Field(default="", max_length=400)


@app.post("/api/rep/note")
async def rep_note(r: RepNoteReq, rep=Depends(rep_guard)):
    """ذخیره‌ی اسم/یادداشت نماینده برای یکی از کاربرهای خودش (جدا از یادداشت پنل که فقط ادمین می‌بیند)."""
    rid = rep[0]
    cfg = load_config()
    pids = [p for p, m in cfg["rep_users"].items() if m.get(r.username) == rid and (not r.pid or p == r.pid)]
    if not pids:
        raise HTTPException(404, "این کاربر در لیست شما نیست.")
    try:
        note = await asyncio.to_thread(C.set_rep_note, rid, pids[0], r.username, r.note)
    except ValueError as e:
        raise HTTPException(400, str(e))
    rep_name = cfg.get("reps", {}).get(rid, {}).get("name", rid)
    _audit(f"نماینده: {rep_name}", "تغییر یادداشت کاربر", r.username, note)
    return {"ok": True, "note": note}


class RepPaidReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pid: str = Field(default="", max_length=20)
    paid: bool


@app.post("/api/rep/paid")
async def rep_paid(r: RepPaidReq, rep=Depends(rep_guard)):
    """نماینده علامت می‌زند که پول این کاربر را از مشتری گرفته است."""
    rid = rep[0]
    cfg = load_config()
    pids = [p for p, m in cfg["rep_users"].items() if m.get(r.username) == rid and (not r.pid or p == r.pid)]
    if not pids:
        raise HTTPException(404, "این کاربر در لیست شما نیست.")
    try:
        paid = await asyncio.to_thread(C.set_rep_paid, rid, pids[0], r.username, r.paid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    rep_name = cfg.get("reps", {}).get(rid, {}).get("name", rid)
    _audit(f"نماینده: {rep_name}", "تغییر وضعیت پرداخت مشتری", r.username, "پرداخت شد" if paid else "پرداخت نشده")
    return {"ok": True, "paid": paid}


class RepStatusReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pid: str = Field(default="", max_length=20)
    enabled: bool


@app.post("/api/rep/status")
async def rep_status(r: RepStatusReq, rep=Depends(rep_guard)):
    """نماینده اشتراکِ یکی از کاربرهای خودش را فعال/غیرفعال می‌کند."""
    rid = rep[0]
    cfg = load_config()
    pids = [p for p, m in cfg["rep_users"].items() if m.get(r.username) == rid and (not r.pid or p == r.pid)]
    if not pids:
        raise HTTPException(404, "این کاربر در لیست شما نیست.")
    pid = pids[0]
    api = get_api(pid)
    if not api.is_configured():
        raise HTTPException(502, "پنل در دسترس نیست.")
    u = await api.request("PUT", api.upath(r.username), json={"status": "active" if r.enabled else "disabled"})
    if r.enabled:                                                  # فعال‌سازی دستی ← شمارش معکوس «واریز نشده»ی قبلی لغو شود
        await asyncio.to_thread(C.unpaid_clear, pid, r.username)
    rep_name = cfg.get("reps", {}).get(rid, {}).get("name", rid)
    _audit(f"نماینده: {rep_name}", "تغییر وضعیت اشتراک", r.username, "فعال" if r.enabled else "غیرفعال")
    return {"ok": True, "status": _slim_rep(u, api)["status"]}


def _rep_templates(cfg: dict, rep: dict) -> dict:
    """تمپلت‌های همکاری که ادمین برای این نماینده فعال کرده و قیمت دارند (تمپلت تکی برای نماینده نیست)."""
    allowed = set(rep["tpls"])                                      # ترتیب نمایش = ترتیب سراسری تمپلت‌ها (ادمین از تب «تمپلت» تعیین می‌کند)
    return {n: t for n, t in cfg["templates"].items() if n in allowed and t.get("kind") == "group" and t.get("price", 0) > 0}


async def _notify_admins(cfg: dict, text: str):
    C.notif_add(text, "web")
    if not (cfg["bot_token"] and cfg["admin_ids"]):
        return
    bot = _tg_bot(cfg["bot_token"])
    for uid in cfg["admin_ids"]:
        try:
            await bot.send_message(uid, text[:4000], parse_mode="HTML")
        except Exception:  # noqa: BLE001
            log.warning("notify admin %s failed", uid)


async def _notify_low_wallet(rid: str, balance: int):
    cfg = load_config()
    alerts = cfg.get("smart_alerts", {})
    threshold = int(alerts.get("low_wallet_threshold", 100000))
    if not alerts.get("low_rep_wallet", True) or balance > threshold:
        return
    rp = cfg.get("reps", {}).get(rid, {})
    await _notify_admins(cfg, f"⚠️ <b>موجودی کم نماینده</b>\nنماینده: <b>{C.esc(rp.get('label') or rp.get('name') or rid)}</b>\nموجودی فعلی: <b>{balance:,} تومان</b> (حد هشدار: {threshold:,} تومان)")


_money_locks: dict[str, asyncio.Lock] = {}
_money_hits: dict[str, list[float]] = {}


def _money_guard(rid: str) -> asyncio.Lock:
    """محدودیت عملیات مالی نماینده (حداکثر ۱۵ بار در دقیقه) و قفل اختصاصی تا دو درخواست هم‌زمان از یک موجودی خرج نکنند."""
    now = time.time()
    hits = [t for t in _money_hits.get(rid, []) if now - t < 60]
    if len(hits) >= 15:
        raise HTTPException(429, "تعداد درخواست‌ها زیاد است؛ یک دقیقه بعد دوباره تلاش کنید.")
    hits.append(now)
    _money_hits[rid] = hits
    return _money_locks.setdefault(rid, asyncio.Lock())


_idem_cache: dict[tuple, tuple[float, dict]] = {}


def _idem_txid(request: Request | None, rid: str, op: str, fallback: str = "") -> str:
    """شناسه‌ی یکتای تراکنش. اگر مرورگر هدر Idempotency-Key بفرستد (برای تلاش مجدد پس از قطعی شبکه ثابت می‌ماند) همان استفاده می‌شود
    تا همان درخواست دوباره پول کم نکند؛ وگرنه شناسه‌ی تصادفی ساخته می‌شود."""
    key = (request.headers.get("idempotency-key", "") if request is not None else "").strip()
    key = re.sub(r"[^A-Za-z0-9_.-]", "", key)[:48]
    return f"{op}:{rid}:{key}" if key else f"{op}:{rid}:s{secrets.token_hex(6)}"


def _idem_get(txid: str):
    now = time.time()
    for k in [k for k, v in _idem_cache.items() if now - v[0] > 600]:
        _idem_cache.pop(k, None)
    v = _idem_cache.get((txid,))
    return v[1] if v else None


def _idem_put(txid: str, result: dict) -> None:
    _idem_cache[(txid,)] = (time.time(), result)


_recent_ops: dict[str, float] = {}


def _dup_window(sig: str, seconds: float) -> bool:
    """True اگر همین عملیات (مثلاً تمدید همان کاربر با همان تمپلت) در چند ثانیه‌ی اخیر انجام شده باشد."""
    now = time.time()
    for k in [k for k, t in _recent_ops.items() if now - t > 120]:
        _recent_ops.pop(k, None)
    if now - _recent_ops.get(sig, 0) < seconds:
        return True
    _recent_ops[sig] = now
    return False


async def _refund_safely(rid: str, txid: str, note: str, sale_meta: dict | None = None) -> bool:
    """بازگشت وجه با چند بار تلاش. چون به txid خرید وصل است، حداکثر یک‌بار انجام می‌شود (تلاش مجدد خطر برگشت دوباره ندارد)."""
    last = None
    for i in range(4):
        try:
            await asyncio.to_thread(lambda: C.wallet_adjust_ex(rid, 0, "refund", note, sale_meta, refund_of=txid))
            await asyncio.to_thread(C.wallet_tx_mark, txid, "refunded")
            return True
        except Exception as e:  # noqa: BLE001
            last = e
            log.exception("refund attempt %s failed (%s)", i + 1, txid)
            await asyncio.sleep(0.4 * (i + 1))
    try:
        await _notify_admins(load_config(), f"🚨 <b>بازگشت وجه خودکار ناموفق بود</b>\nنماینده: <code>{C.esc(rid)}</code>\nتراکنش: <code>{C.esc(txid)}</code>\nخطا: {C.esc(last)}\nلطفاً کیف پول را دستی بررسی کنید.")
    except Exception:  # noqa: BLE001
        pass
    return False


async def _hide_from_sales(username: str, t_start: float):
    """ساخت/تمدید با کیف پول نماینده در گزارش فروش حساب نمی‌شود؛ فقط خودِ شارژ کیف پول فروش است."""
    try:
        await asyncio.to_thread(sales.ovr_add_span, username, t_start - 30, time.time() + 90, True)
    except Exception:  # noqa: BLE001
        log.exception("hide rep purchase from sales")


def _rep_debt_view(cfg: dict, rp: dict) -> dict:
    """وضعیت بدهی برای نماینده. بدهی‌ای که با شارژ/کسر دستی یا تأیید درخواست ثبت شده همیشه نمایش داده می‌شود؛
    کلید کلی (feature) فقط مشخص می‌کند نماینده بتواند «درخواست فعال‌سازی بدهی» بدهد یا نه."""
    amount = int(rp.get("debt") or 0)
    return {"feature": bool(cfg.get("debt_feature")), "on": bool(rp.get("debt_on")) or amount > 0, "amount": amount, "req": rp.get("debt_req"), "pay": rp.get("debt_pay"),
            "log": list(reversed(rp.get("debt_log") or []))[:5]}


class RepDebtAskReq(BaseModel):
    amount: int = Field(default=0, ge=0, le=10 ** 10)
    note: str = Field(default="", max_length=200)


@app.post("/api/rep/debt-request")
async def rep_debt_request(r: RepDebtAskReq, request: Request, rep=Depends(rep_guard)):
    """درخواست دستی نماینده برای فعال‌سازی بدهی؛ تا تأیید ادمین اثری ندارد."""
    rid = rep[0]
    try:
        await asyncio.to_thread(C.request_rep_debt, rid, r.amount, r.note)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rp = C.load_config_ro()["reps"].get(rid, {})
    _audit("نماینده", "درخواست بدهی", rid, f"مبلغ درخواستی: {r.amount:,} تومان" if r.amount else "بدون مبلغ", cat="rep")
    try:
        _bg_notify(f"💳 <b>درخواست فعال‌سازی بدهی</b>\nنماینده: <b>{C.esc(_rp.get('label') or _rp.get('name') or rid)}</b>\n"
                   f"مبلغ: <b>{r.amount:,}</b> تومان\nتوضیح: {C.esc(r.note) or '—'}\nاز «تنظیمات ← نماینده‌ها» تأیید یا رد کنید.")
    except Exception:  # noqa: BLE001
        log.exception("notify debt request")
    return {"ok": True}


@app.post("/api/rep/debt-paid")
async def rep_debt_paid(r: RepDebtAskReq, rep=Depends(rep_guard)):
    """نماینده اعلام می‌کند بخشی/تمام بدهی را واریز کرده؛ برای ادمین پیام می‌آید و ادمین مبلغ واقعی را ثبت می‌کند."""
    rid = rep[0]
    try:
        await asyncio.to_thread(C.report_rep_debt_payment, rid, r.amount, r.note)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rp = C.load_config_ro()["reps"].get(rid, {})
    _audit("نماینده", "اعلام واریز بدهی", rid, f"مبلغ اعلامی: {r.amount:,} تومان" if r.amount else "بدون مبلغ", cat="rep")
    try:
        _bg_notify(f"💸 <b>اعلام واریز بدهی</b>\nنماینده: <b>{C.esc(_rp.get('label') or _rp.get('name') or rid)}</b>\n"
                   f"مبلغ اعلامی: <b>{r.amount:,}</b> تومان\nبدهی فعلی: {int(_rp.get('debt') or 0):,} تومان\nتوضیح: {C.esc(r.note) or '—'}\n"
                   f"از «تنظیمات ← نماینده‌ها» مبلغ واقعی واریزشده را ثبت کنید.")
    except Exception:  # noqa: BLE001
        log.exception("notify debt paid")
    return {"ok": True}


@app.get("/api/rep/wallet")
async def rep_wallet(rep=Depends(rep_guard)):
    rid, rp = rep
    cfg = load_config()
    rp = cfg["reps"][rid]
    return {"balance": rp["balance"], "can_next_plan": bool(rp.get("next_plan")),
            "templates": [{"name": n, "gb": t["gb"], "days": t["days"], "price": t["price"], "kind": t.get("kind", "single")} for n, t in _rep_templates(cfg, rp).items()],
            "sales": await asyncio.to_thread(sales.rep_daily_sales, rid, 7),
            "log": list(reversed(rp["log"]))[:30],
            "topups": [t for t in reversed(cfg["topups"]) if t["rid"] == rid][:15],
            "auto_ok": bool(cfg["shop"]["auto"]["enabled"] and cfg["shop"]["cards"]), "auto_cards": [dict(x) for x in cfg["shop"]["cards"]], "now": int(time.time()),
            "zp": _rep_zp_view(cfg, rid), "defaults": {"paid_new": bool(cfg["defaults"].get("rep_buy_paid"))},
            "debt": _rep_debt_view(cfg, rp)}


class RepTopupReq(BaseModel):
    amount: int = Field(ge=1000, le=10 ** 10)
    note: str = Field(default="", max_length=200)
    auto: bool = False


@app.post("/api/rep/topup")
async def rep_topup(r: RepTopupReq, rep=Depends(rep_guard)):
    rid = rep[0]
    if r.auto:                                                         # شارژ خودکار با پیامک بانک
        try:
            rec = await asyncio.to_thread(shop.rep_topup_auto_new, rid, r.amount, r.note)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "id": rec["id"], "auto": True, "pay_amount": rec["pay_amount"], "pay_rial": rec["pay_amount"] * 10,
                "exp": rec["exp"], "now": int(time.time()), "cards": rec["cards"]}
    try:
        rec = await asyncio.to_thread(C.topup_add, rid, r.amount, r.note)
    except ValueError as e:
        raise HTTPException(400, str(e))
    cfg = load_config()
    rp = cfg["reps"][rid]
    if cfg.get("smart_alerts", {}).get("topup_request", True):
        await _notify_admins(cfg, f"💰 <b>درخواست افزایش موجودی</b>\nنماینده: <b>{C.esc(rp['label'] or rp['name'])}</b> ({C.esc(rp['name'])})\nمبلغ: <b>{r.amount:,}</b> تومان"
                         + (f"\nتوضیح: {C.esc(r.note)}" if r.note else "") + "\n\nاز وب‌پنل ← تنظیمات ← نماینده‌ها بررسی کنید.")
    return {"ok": True, "id": rec["id"]}


@app.get("/api/rep/topup/{tid}")
async def rep_topup_status(tid: str, rep=Depends(rep_guard)):
    rid = rep[0]
    cfg = load_config()
    t = next((x for x in cfg["topups"] if x["id"] == tid and x["rid"] == rid), None)
    if not t:
        raise HTTPException(404, "درخواست پیدا نشد.")
    return {"status": t["status"], "hold": t.get("hold", ""), "amount": t["amount"], "exp": t.get("exp", 0), "now": int(time.time()),
            "balance": cfg["reps"][rid]["balance"]}


@app.post("/api/rep/topup/{tid}/cancel")
async def rep_topup_cancel(tid: str, rep=Depends(rep_guard)):
    rid = rep[0]

    def mut(c):
        t = next((x for x in c["topups"] if x["id"] == tid and x["rid"] == rid), None)
        if not t or t["status"] != "pending" or t.get("mode") != "auto" or t.get("hold"):
            raise ValueError("این درخواست قابل لغو نیست.")
        t.update(status="rejected", done=int(time.time()), hold="لغو توسط نماینده")
    try:
        await asyncio.to_thread(C.update_config, mut)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


def _rep_zp_view(cfg: dict, rid: str) -> dict:
    """وضعیت پرداخت آنلاین برای کیف پول نماینده (فقط اگر ادمین «پنل نماینده» را روشن کرده باشد ok=True است)."""
    z = cfg["shop"]["zp"]
    pays = [x for x in reversed(z["pays"]) if x["kind"] == "rep" and x["ref"] == rid][:6]
    return {"ok": Z.rep_ready(z), "min": Z.MIN_TOMAN, "max": z["max_amount"],
            "pays": [{"amount": x["amount"], "status": x["status"], "ts": x["ts"], "ref_id": x["ref_id"]} for x in pays]}


class RepZpReq(BaseModel):
    amount: int = Field(ge=1000, le=10 ** 9)


@app.post("/api/rep/zp/start")
async def rep_zp_start(r: RepZpReq, rep=Depends(rep_guard)):
    """شروع شارژ آنلاین کیف پول نماینده با زرین‌پال. خروجی: لینک پرداخت. شارژ فقط بعد از verify موفق در بازگشت از درگاه (یا پایشگر) اعمال می‌شود."""
    rid = rep[0]
    cfg = load_config()
    z = cfg["shop"]["zp"]
    if not Z.rep_ready(z):
        raise HTTPException(400, "پرداخت آنلاین برای نماینده‌ها فعال نیست.")
    if r.amount < Z.MIN_TOMAN or r.amount > z["max_amount"]:
        raise HTTPException(400, f"مبلغ پرداخت آنلاین باید بین {Z.MIN_TOMAN:,} و {z['max_amount']:,} تومان باشد.")
    rp = cfg["reps"].get(rid)
    if not rp:
        raise HTTPException(404, "نماینده پیدا نشد.")
    if int(rp["balance"]) + r.amount > C.WALLET_MAX:
        raise HTTPException(400, "با این مبلغ موجودی کیف پول از سقف مجاز بیشتر می‌شود.")
    if _dup_window(f"zpstart:{rid}:{r.amount}", 4):
        raise HTTPException(429, "درخواست تکراری؛ چند ثانیه صبر کنید.")
    if await asyncio.to_thread(Z.rep_open_count, rid) >= Z.OPEN_REP_MAX:
        raise HTTPException(400, "چند پرداخت باز دارید؛ چند دقیقه صبر کنید یا آن‌ها را کامل کنید.")
    try:
        auth, url = await Z.request_payment(r.amount, f"شارژ کیف پول نماینده {rp.get('label') or rp['name']}")
        await asyncio.to_thread(Z.pay_new, "rep", rid, 0, r.amount, auth)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Z.ZPError as e:
        log.warning("zarinpal rep start failed (%s): %s", rid, e)
        await shop.zp_warn_admins(None, "start", f"⚠️ <b>ساخت پرداخت زرین‌پال ناموفق بود</b>\n{C.esc(str(e))}\n\nتنظیمات درگاه را در وب‌پنل ← فروشگاه ← ربات ← زرین‌پال بررسی کنید (دکمه‌ی «تست اتصال»).")
        raise HTTPException(502, "ساخت پرداخت آنلاین الان ممکن نشد؛ دقایقی بعد دوباره امتحان کنید یا درخواست افزایش موجودی بدهید.")
    return {"ok": True, "url": url}


async def _next_rep_name(cfg: dict, rp: dict) -> tuple[str, str]:
    """(pid, نام کاربریِ بعدی) طبق شماره‌گذاریِ پنل."""
    pid = rp["panel"] if rp["panel"] and get_panel(cfg, rp["panel"]) else cfg["active_panel"]
    api = get_api(pid)
    if not api.is_configured():
        raise HTTPException(502, "پنل در دسترس نیست؛ به ادمین اطلاع دهید.")
    prefix = cfg["default_prefix"]
    nx = await sales.next_number(api, prefix, len(cfg["panels"]) <= 1)
    return pid, C.make_names(prefix, int(nx.get("next") or 1), 1, 1)[0]


@app.get("/api/rep/next-name")
async def rep_next_name(rep=Depends(rep_guard)):
    """نام کاربری که اکانت بعدی می‌گیرد (فقط نمایش؛ نماینده نمی‌تواند تغییرش دهد)."""
    cfg = load_config()
    return {"name": (await _next_rep_name(cfg, cfg["reps"][rep[0]]))[1]}


class RepBuyReq(BaseModel):
    template: str = Field(min_length=1, max_length=40)
    note: str = Field(default="", max_length=100)
    paid: bool = False                                                 # نماینده همان موقع ساخت «پرداخت شد» را هم می‌زند (مشتری پول را داده)


def _rep_open() -> None:
    msg = C.paused("rep")
    if msg:
        raise HTTPException(503, msg)


@app.post("/api/rep/buy")
async def rep_buy(r: RepBuyReq, request: Request, rep=Depends(rep_guard)):
    """ساخت اکانت با تمپلت مجاز نماینده؛ قیمت از کیف پول کم می‌شود و اگر ساخت ناموفق بود (و اکانت واقعاً ساخته نشده بود) برمی‌گردد.
    هر درخواست یک شناسه‌ی تراکنش دارد: ارسال دوباره‌ی همان درخواست (کلیک مجدد/قطعی شبکه) پول را دوباره کم نمی‌کند."""
    rid = rep[0]
    _rep_open()
    txid = _idem_txid(request, rid, "buy")
    async with _money_guard(rid):
        return await _rep_buy(r, rid, txid)


_rep_create_lock = asyncio.Lock()


async def _create_rep_account(api, pid: str, names: list[str], tpl: dict, svc) -> tuple[list, list]:
    """ساخت اکانت نماینده. قبل از هر ساخت مطمئن می‌شود نام آزاد است؛ اکانتی که از قبل وجود داشته هرگز تحویل داده نمی‌شود."""
    name, failed = names[0], []

    async def lookup(n: str) -> dict | None:
        try:
            u = await api.request("GET", api.upath(n))
        except C.RebeccaError as e:
            if e.status == 404:
                return None
            raise
        return u if isinstance(u, dict) and u.get("username") else None

    for _ in range(8):
        try:
            taken = await lookup(name) is not None or await asyncio.to_thread(sales.username_taken, name)
        except Exception:  # noqa: BLE001
            return [], [(name, "بررسی پنل ناموفق بود")]
        if not taken:
            try:
                results, failed = await C.create_users(api, [name], tpl, svc, concurrency=1)
            except Exception:  # noqa: BLE001
                results, failed = [], [(name, "خطای پنل")]
            if results:
                return results, []
            if not failed or "قبل" not in failed[0][1]:
                # شکست مبهم (مثلاً timeout): نام قبل از ساخت آزاد بود؛ اگر حالا هست و مال کسی نیست، ساخت ما انجام شده
                try:
                    u = await lookup(name)
                except Exception:  # noqa: BLE001
                    u = None
                if u and not C.rep_owner(load_config(), pid, name):
                    return [{"username": name, "sub": api.full_sub(u.get("subscription_url", ""))}], []
                return [], failed
        failed = [(name, "از قبل وجود دارد")]
        m = re.fullmatch(r"(.*?)(\d+)", name)
        if not m:
            break
        name = C.make_names(m.group(1), int(m.group(2)) + 1, 1, 1)[0]
    return [], failed


async def _rep_buy(r: RepBuyReq, rid: str, txid: str):
    done = _idem_get(txid)
    if done:
        return done
    cfg = load_config()
    rp = cfg["reps"][rid]
    tpl = _rep_templates(cfg, rp).get(r.template)
    if not tpl:
        raise HTTPException(403, "این تمپلت برای شما فعال نیست.")
    prev = await asyncio.to_thread(C.wallet_tx_get, txid)
    if prev:                                                           # همین درخواست قبلاً پردازش شده (تلاش مجدد)
        return await _replay_buy(prev, cfg, rid, rp, tpl)
    if _dup_window(f"buy|{rid}|{r.template}", 4):
        raise HTTPException(429, "درخواست تکراری: چند ثانیه‌ی پیش همین خرید ثبت شد. اگر واقعاً اکانت دیگری می‌خواهید چند ثانیه بعد دوباره بزنید.")
    pid = rp["panel"] if rp["panel"] and get_panel(cfg, rp["panel"]) else cfg["active_panel"]
    api = get_api(pid)
    if not api.is_configured():
        raise HTTPException(502, "پنل در دسترس نیست؛ به ادمین اطلاع دهید.")
    price = int(tpl["price"])
    if price <= 0:
        raise HTTPException(400, "قیمت این تمپلت نامعتبر است.")
    if rp["balance"] < price:
        raise HTTPException(402, f"موجودی کافی نیست. قیمت: {price:,} تومان — موجودی شما: {rp['balance']:,} تومان")
    svc = C.pick_default_service(await api.list_services(), tpl.get("kind") == "group")
    if svc is None:
        raise HTTPException(502, "سرویس مناسب در پنل پیدا نشد؛ به ادمین اطلاع دهید.")
    prefix = cfg["default_prefix"]
    nx = await sales.next_number(api, prefix, len(cfg["panels"]) <= 1)
    names = C.make_names(prefix, int(nx.get("next") or 1), 1, 1)
    t_start = time.time()
    sale_meta = {"action": "new", "template": r.template, "gb": int(tpl.get("gb") or 0), "days": int(tpl.get("days") or 0), "username": names[0]}
    try:
        w = await asyncio.to_thread(lambda: C.wallet_adjust_ex(rid, -price, "purchase", f"ساخت اکانت {names[0]} — {r.template}", sale_meta, txid))
    except ValueError:
        raise HTTPException(402, "موجودی کافی نیست.")
    if w.get("dup"):
        return await _replay_buy(w["tx"], cfg, rid, rp, tpl)
    async with _rep_create_lock:                                   # دو نماینده هم‌زمان یک شماره را نگیرند
        results, failed = await _create_rep_account(api, pid, names, tpl, svc)
    if results:
        names = [results[0]["username"]]
        sale_meta["username"] = names[0]
    if not results:
        ok = await _refund_safely(rid, txid, f"بازگشت وجه — ساخت {names[0]} ناموفق بود", sale_meta)
        msg = "ساخت اکانت ناموفق بود: " + (failed[0][1] if failed else "نامشخص")
        raise HTTPException(400, msg + (" — مبلغ برگشت داده شد." if ok else " — بازگشت وجه خودکار انجام نشد؛ به ادمین اطلاع داده شد."))
    uname = results[0]["username"]
    await asyncio.to_thread(C.wallet_tx_mark, txid, "done", uname)      # نتیجه‌ی موفق قطعی ثبت شد (دیگر برگشت‌پذیر خودکار نیست)
    await _hide_from_sales(uname, t_start)
    for i in range(3):                                                 # اتصال اکانت به نماینده نباید با یک خطای گذرا از دست برود
        try:
            await asyncio.to_thread(C.assign_users, rid, pid, [uname])
            break
        except Exception:  # noqa: BLE001
            log.exception("assign_users failed (%s)", uname)
            await asyncio.sleep(0.3 * (i + 1))
    if r.note.strip():
        try:
            await asyncio.to_thread(C.set_rep_note, rid, pid, uname, r.note)
        except Exception:  # noqa: BLE001
            pass
    paid = False
    if r.paid:
        try:
            paid = await asyncio.to_thread(C.set_rep_paid, rid, pid, uname, True)
            _audit(f"نماینده: {rp['label'] or rp['name']}", "تغییر وضعیت پرداخت مشتری", uname, "پرداخت شد (هنگام ساخت)")
        except Exception:  # noqa: BLE001
            log.exception("set paid on buy (%s)", uname)
    bal = C.load_config_ro()["reps"][rid]["balance"]
    result = {"ok": True, "username": uname, "sub": results[0]["sub"], "balance": bal, "gb": tpl["gb"], "days": tpl["days"], "paid": paid}
    _idem_put(txid, result)
    try:                                                               # اعلان‌ها بعد از ثبت نتیجه؛ خطایشان نباید جواب موفق را خراب کند
        await _notify_low_wallet(rid, bal)
        await _notify_admins(cfg, f"🛒 نماینده <b>{C.esc(rp['label'] or rp['name'])}</b> اکانت <code>{C.esc(uname)}</code> ساخت ({C.esc(r.template)} — {price:,} تومان). موجودی باقی‌مانده: {bal:,}")
    except Exception:  # noqa: BLE001
        log.exception("notify after buy")
    return result


async def _replay_buy(tx: dict, cfg: dict, rid: str, rp: dict, tpl: dict):
    """درخواست تکراریِ خریدی که قبلاً کسر شده: بدون کسر دوباره، نتیجه‌ی قبلی را (اگر ساخته شده) برمی‌گرداند."""
    if tx.get("state") == "done" and tx.get("user"):
        pid = rp["panel"] if rp["panel"] and get_panel(cfg, rp["panel"]) else cfg["active_panel"]
        api = get_api(pid)
        sub = ""
        try:
            u = await api.request("GET", api.upath(tx["user"]))
            sub = api.full_sub((u or {}).get("subscription_url", ""))
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "duplicate": True, "username": tx["user"], "sub": sub, "balance": load_config()["reps"][rid]["balance"], "gb": tpl["gb"], "days": tpl["days"]}
    if tx.get("state") == "refunded":
        raise HTTPException(400, "این درخواست قبلاً ناموفق بود و مبلغ برگشت داده شد؛ دوباره تلاش کنید.")
    raise HTTPException(409, "این درخواست در حال پردازش است؛ چند لحظه بعد وضعیت «کاربران من» را بررسی کنید و دوباره پول نپردازید.")


class RepRenewReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pid: str = Field(default="", max_length=20)
    template: str = Field(min_length=1, max_length=40)


def _user_fingerprint(u: dict | None) -> tuple:
    u = u or {}
    return (int(u.get("data_limit") or 0), int(u.get("expire") or 0), int(u.get("used_traffic") or 0), str(u.get("status") or ""))


@app.post("/api/rep/renew")
async def rep_renew(r: RepRenewReq, request: Request, rep=Depends(rep_guard)):
    """تمدید کاربرِ خود نماینده با تمپلت مجاز؛ قیمت تمپلت از کیف پول کم می‌شود (ناموفق ← برگشت وجه، فقط وقتی تمدید واقعاً اعمال نشده).
    ارسال دوباره‌ی همان درخواست (کلید یکسان) یا تمدید همان کاربر با همان تمپلت در چند ثانیه، دوباره پول کم نمی‌کند."""
    rid = rep[0]
    _rep_open()
    txid = _idem_txid(request, rid, "renew")
    async with _money_guard(rid):
        done = _idem_get(txid)
        if done:
            return done
        cfg = load_config()
        rp = cfg["reps"][rid]
        pids = [p for p, m in cfg["rep_users"].items() if m.get(r.username) == rid and (not r.pid or p == r.pid)]
        if not pids:
            raise HTTPException(404, "این کاربر در لیست شما نیست.")
        pid = pids[0]
        tpl = _rep_templates(cfg, rp).get(r.template)
        if not tpl:
            raise HTTPException(403, "این تمپلت برای شما فعال نیست.")
        prev = await asyncio.to_thread(C.wallet_tx_get, txid)
        if prev:
            if prev.get("state") == "done":
                return {"ok": True, "duplicate": True, "balance": rp["balance"]}
            if prev.get("state") == "refunded":
                raise HTTPException(400, "این درخواست قبلاً ناموفق بود و مبلغ برگشت داده شد؛ دوباره تلاش کنید.")
            raise HTTPException(409, "این تمدید در حال پردازش است؛ چند لحظه بعد وضعیت کاربر را ببینید و دوباره پول نپردازید.")
        if _dup_window(f"renew|{rid}|{r.username}|{r.template}", 20):
            raise HTTPException(429, "درخواست تکراری: همین کاربر چند لحظه‌ی پیش با همین تمپلت تمدید شد.")
        api = get_api(pid)
        if not api.is_configured():
            raise HTTPException(502, "پنل در دسترس نیست؛ به ادمین اطلاع دهید.")
        price = int(tpl["price"])
        if price <= 0:
            raise HTTPException(400, "قیمت این تمپلت نامعتبر است.")
        try:                                                                       # قبل از کسر پول مطمئن شو کاربر در پنل هست (و حالت قبل را بگیر)
            before = await api.request("GET", api.upath(r.username))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(404 if isinstance(e, C.RebeccaError) and e.status == 404 else 502, "کاربر در پنل پیدا نشد یا پنل در دسترس نیست؛ پولی کسر نشد.")
        t_start = time.time()
        sale_meta = {"action": "renew", "template": r.template, "gb": int(tpl.get("gb") or 0), "days": int(tpl.get("days") or 0), "username": r.username}
        try:
            w = await asyncio.to_thread(lambda: C.wallet_adjust_ex(rid, -price, "purchase", f"تمدید {r.username} — {r.template}", sale_meta, txid))
        except ValueError:
            raise HTTPException(402, f"موجودی کافی نیست. قیمت: {price:,} تومان — موجودی شما: {rp['balance']:,} تومان")
        if w.get("dup"):
            raise HTTPException(409, "این درخواست قبلاً ثبت شده است.")
        res, err = None, None
        try:
            await C.renew_user(api, r.username, dict(tpl), reset_usage=True)
            res = await api.request("GET", api.upath(r.username))
        except Exception as e:  # noqa: BLE001
            err = e
            log.exception("renew failed %s", r.username)
        if err is not None:
            # شکست مبهم (timeout وسط راه): ببین تمدید روی پنل اعمال شده یا نه؛ اگر اعمال شده، پول برنمی‌گردد
            applied, after = False, None
            try:
                after = await api.request("GET", api.upath(r.username))
                applied = _user_fingerprint(after) != _user_fingerprint(before)
            except Exception:  # noqa: BLE001
                applied = False
            await _hide_from_sales(r.username, t_start)                            # هر تغییری روی پنل ایجاد شده باشد در گزارش فروش حساب نشود
            if applied:
                await asyncio.to_thread(C.wallet_tx_mark, txid, "done", r.username)
                await _notify_admins(cfg, f"⚠️ تمدید <code>{C.esc(r.username)}</code> (نماینده {C.esc(rp['label'] or rp['name'])}) با خطا برگشت ولی تغییرات روی پنل اعمال شده بود؛ مبلغ برنگشت. لطفاً وضعیت کاربر را بررسی کنید.")
                res = after
            else:
                ok = await _refund_safely(rid, txid, f"بازگشت وجه — تمدید {r.username} ناموفق بود", sale_meta)
                raise HTTPException(400, "تمدید ناموفق بود؛ " + ("مبلغ برگشت داده شد." if ok else "بازگشت وجه خودکار انجام نشد و به ادمین اطلاع داده شد.") + (f" ({err})" if isinstance(err, C.RebeccaError) else ""))
        else:
            await asyncio.to_thread(C.wallet_tx_mark, txid, "done", r.username)
            await _hide_from_sales(r.username, t_start)
        try:
            await asyncio.to_thread(C.unpaid_clear, pid, r.username)
        except Exception:  # noqa: BLE001
            log.exception("unpaid_clear")
        bal = C.load_config_ro()["reps"][rid]["balance"]
        result = {"ok": True, "balance": bal, "user": _slim_rep(res, api)}
        _idem_put(txid, result)
        try:
            await _notify_low_wallet(rid, bal)
            await _notify_admins(cfg, f"🔄 نماینده <b>{C.esc(rp['label'] or rp['name'])}</b> کاربر <code>{C.esc(r.username)}</code> را تمدید کرد ({C.esc(r.template)} — {price:,} تومان). موجودی باقی‌مانده: {bal:,}")
        except Exception:  # noqa: BLE001
            log.exception("notify after renew")
        return result


class RepNextPlanReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pid: str = Field(default="", max_length=20)
    template: str = Field(min_length=1, max_length=40)


REP_MAX_NEXT_PLANS = 3          # سقف پلن‌های بعدیِ صف‌شده برای هر کاربر (جلوگیری از اشتباه/سوءاستفاده)


@app.post("/api/rep/next-plan")
async def rep_next_plan(r: RepNextPlanReq, request: Request, rep=Depends(rep_guard)):
    """افزودن «پلن بعدی» (طبق یکی از تمپلت‌های مجاز نماینده) به کاربرِ خود نماینده؛ قیمت تمپلت از کیف پول کم می‌شود.
    پلن وقتی حجم/زمان فعلی تمام شد خودکار شروع می‌شود. ارسال دوباره‌ی همان درخواست پول را دوباره کم نمی‌کند."""
    rid = rep[0]
    _rep_open()
    txid = _idem_txid(request, rid, "nextplan")
    async with _money_guard(rid):
        done = _idem_get(txid)
        if done:
            return done
        cfg = load_config()
        rp = cfg["reps"][rid]
        if not rp.get("next_plan"):
            raise HTTPException(403, "دسترسی «پلن بعدی» برای شما فعال نیست؛ با ادمین تماس بگیرید.")
        pids = [p for p, m in cfg["rep_users"].items() if m.get(r.username) == rid and (not r.pid or p == r.pid)]
        if not pids:
            raise HTTPException(404, "این کاربر در لیست شما نیست.")
        pid = pids[0]
        tpl = _rep_templates(cfg, rp).get(r.template)
        if not tpl:
            raise HTTPException(403, "این تمپلت برای شما فعال نیست.")
        prev = await asyncio.to_thread(C.wallet_tx_get, txid)
        if prev:
            if prev.get("state") == "done":
                return {"ok": True, "duplicate": True, "balance": rp["balance"]}
            if prev.get("state") == "refunded":
                raise HTTPException(400, "این درخواست قبلاً ناموفق بود و مبلغ برگشت داده شد؛ دوباره تلاش کنید.")
            raise HTTPException(409, "این درخواست در حال پردازش است؛ چند لحظه بعد وضعیت کاربر را ببینید و دوباره پول نپردازید.")
        api = get_api(pid)
        if not api.is_configured():
            raise HTTPException(502, "پنل در دسترس نیست؛ به ادمین اطلاع دهید.")
        price = int(tpl["price"])
        if price <= 0:
            raise HTTPException(400, "قیمت این تمپلت نامعتبر است.")
        gb, days = float(tpl.get("gb") or 0), int(tpl.get("days") or 0)
        if gb <= 0 and days <= 0:
            raise HTTPException(400, "این تمپلت حجم یا مدت ندارد و برای پلن بعدی مناسب نیست.")
        try:                                                              # قبل از کسر پول: کاربر باید در پنل باشد؛ وضعیت فعلی صف را بگیر
            before = await api.request("GET", api.upath(r.username))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(404 if isinstance(e, C.RebeccaError) and e.status == 404 else 502, "کاربر در پنل پیدا نشد یا پنل در دسترس نیست؛ پولی کسر نشد.")
        view = C.next_plans_view(before)
        if len(view) >= REP_MAX_NEXT_PLANS:
            raise HTTPException(400, f"برای این کاربر از قبل {len(view)} پلن بعدی ثبت شده (حداکثر {REP_MAX_NEXT_PLANS}). پولی کسر نشد.")
        if any(x.get("broken") for x in view):
            raise HTTPException(409, "پلن‌های بعدیِ این کاربر نیاز به بررسی ادمین دارد؛ پولی کسر نشد.")
        plans = [{"idx": x["idx"], "gb": x["gb"], "days": x["days"], "add_remaining": x["add_remaining"]} for x in view]
        plans.append({"idx": None, "gb": gb, "days": days, "add_remaining": False})
        t_start = time.time()
        sale_meta = {"action": "next", "template": r.template, "gb": int(gb), "days": days, "username": r.username}
        sig = f"nextplan|{rid}|{r.username}|{r.template}"
        if _dup_window(sig, 20):                                           # دابل‌کلیک؛ فقط درست قبل از کسر پول (خطاهای اعتبارسنجی قفل نمی‌سازند)
            raise HTTPException(429, "درخواست تکراری: برای همین کاربر چند لحظه‌ی پیش پلن بعدی ثبت شد.")
        try:
            w = await asyncio.to_thread(lambda: C.wallet_adjust_ex(rid, -price, "purchase", f"پلن بعدی {r.username} — {r.template}", sale_meta, txid))
        except ValueError:
            _recent_ops.pop(sig, None)                                     # پولی کم نشد؛ بعد از شارژ می‌تواند فوراً دوباره تلاش کند
            raise HTTPException(402, f"موجودی کافی نیست. قیمت: {price:,} تومان — موجودی شما: {rp['balance']:,} تومان")
        if w.get("dup"):
            raise HTTPException(409, "این درخواست قبلاً ثبت شده است.")
        res, err = None, None
        try:
            res = await C.set_next_plans(api, r.username, plans, None)
        except Exception as e:  # noqa: BLE001
            err = e
            log.exception("rep next plan failed %s", r.username)
        if err is not None:
            applied, after = False, None                                  # شکست مبهم: ببین پلن واقعاً روی پنل اضافه شده یا نه
            try:
                after = await api.request("GET", api.upath(r.username))
                applied = len(C._raw_plans(after)) > len(C._raw_plans(before))
            except Exception:  # noqa: BLE001
                applied = False
            if applied:
                await asyncio.to_thread(C.wallet_tx_mark, txid, "done", r.username)
                await _notify_admins(cfg, f"⚠️ پلن بعدیِ <code>{C.esc(r.username)}</code> (نماینده {C.esc(rp['label'] or rp['name'])}) با خطا برگشت ولی روی پنل اعمال شده بود؛ مبلغ برنگشت. لطفاً بررسی کنید.")
                res = after
            else:
                ok = await _refund_safely(rid, txid, f"بازگشت وجه — پلن بعدی {r.username} ناموفق بود", sale_meta)
                if ok:
                    _recent_ops.pop(sig, None)                             # پول برگشت؛ تلاش دوباره‌ی فوری مجاز است
                raise HTTPException(400, "ثبت پلن بعدی ناموفق بود؛ " + ("مبلغ برگشت داده شد." if ok else "بازگشت وجه خودکار انجام نشد و به ادمین اطلاع داده شد.") + (f" ({err})" if isinstance(err, C.RebeccaError) else ""))
        else:
            await asyncio.to_thread(C.wallet_tx_mark, txid, "done", r.username)
        try:        # نشانه‌ی «پلن بعدی ثبت شد» (خودش با بازه‌ی نماینده از فروش حذف می‌شود) تا ریستِ فعال‌سازی بعدیِ پنل هم فروش حساب نشود
            await asyncio.to_thread(sales.record_attach, r.username, (res or {}).get("service_id"), gb, days, None, "next")
        except Exception:  # noqa: BLE001
            log.exception("record rep next plan")
        await _hide_from_sales(r.username, t_start)
        await asyncio.to_thread(C.hist_add_many, [{"pid": getattr(api, "pid", ""), "u": r.username, "k": "next", "gb": gb, "days": days}])
        bal = C.load_config_ro()["reps"][rid]["balance"]
        result = {"ok": True, "balance": bal, "next_plans": [{"gb": x["gb"], "days": x["days"]} for x in C.next_plans_view(res or {})]}
        _idem_put(txid, result)
        try:
            await _notify_low_wallet(rid, bal)
            await _notify_admins(cfg, f"🔁 نماینده <b>{C.esc(rp['label'] or rp['name'])}</b> برای <code>{C.esc(r.username)}</code> پلن بعدی اضافه کرد ({C.esc(r.template)} — {price:,} تومان). موجودی باقی‌مانده: {bal:,}")
        except Exception:  # noqa: BLE001
            log.exception("notify after next plan")
        return result


class RepNextAccessReq(BaseModel):
    enabled: bool


class DebtFeatureReq(BaseModel):
    enabled: bool


@app.post("/api/debt/feature", dependencies=[Depends(guard)])
async def debt_feature(r: DebtFeatureReq):
    """کلید کلی: نمایش/عدم نمایش بخش بدهی در پنل نماینده‌ها."""
    v = await asyncio.to_thread(C.set_debt_feature, r.enabled)
    _audit("ادمین وب‌پنل", "قابلیت بدهی پنل نماینده", "", "فعال شد" if v else "غیرفعال شد", cat="sys")
    return {"ok": True, "debt_feature": v}


class RepDebtReq(BaseModel):
    enabled: bool | None = None
    amount: int | None = Field(default=None, ge=0, le=10 ** 10)       # مقدار جدید (ویرایش دستی)
    delta: int | None = Field(default=None, ge=-10 ** 10, le=10 ** 10)   # افزودن (+) یا کم کردن (−)


@app.post("/api/reps/{rid}/debt", dependencies=[Depends(guard)])
async def reps_debt(rid: str, r: RepDebtReq, request: Request):
    """ادمین: فعال/غیرفعال کردن بدهی یک نماینده و ویرایش دستی مبلغ بدهی (دفتر ثبت؛ موجودی کیف پول تغییر نمی‌کند)."""
    if r.enabled is None and r.amount is None and r.delta is None:
        raise HTTPException(400, "چیزی برای تغییر ارسال نشده است.")
    try:
        before = C.load_config_ro()["reps"].get(rid, {})
        b_debt, b_on = int(before.get("debt") or 0), bool(before.get("debt_on"))
        out = await asyncio.to_thread(C.set_rep_debt, rid, r.enabled, r.amount, r.delta)
    except ValueError as e:
        raise HTTPException(400, str(e))
    parts = []
    if r.enabled is not None and r.enabled != b_on:
        parts.append("بدهی فعال شد" if r.enabled else "بدهی غیرفعال شد")
    if out["debt"] != b_debt:
        parts.append(f"بدهی {b_debt:,} ← {out['debt']:,} تومان")
    if parts:
        _audit("ادمین وب‌پنل", "تغییر بدهی نماینده", rid, "، ".join(parts), cat="rep")
        try:
            _bg_notify(f"💳 <b>تغییر بدهی نماینده</b>\nنماینده: <b>{C.esc(before.get('label') or before.get('name') or rid)}</b>\n{C.esc('، '.join(parts))}\nIP: <code>{C.esc(_client_ip(request))}</code>")
        except Exception:  # noqa: BLE001
            log.exception("notify debt change")
    return {"ok": True, **out}


class DebtResolveReq(BaseModel):
    approve: bool


@app.post("/api/reps/{rid}/debt-request", dependencies=[Depends(guard)])
async def reps_debt_request(rid: str, r: DebtResolveReq):
    """ادمین: تأیید یا رد درخواست فعال‌سازی بدهی نماینده."""
    try:
        out = await asyncio.to_thread(C.resolve_rep_debt_req, rid, r.approve)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("ادمین وب‌پنل", "بررسی درخواست بدهی", rid, "تأیید شد" if r.approve else "رد شد", cat="rep")
    return {"ok": True, **out}


class DebtPayResolveReq(BaseModel):
    approve: bool
    amount: int | None = Field(default=None, ge=1, le=10 ** 10)    # مبلغ واقعی واریزشده (ادمین وارد می‌کند)


@app.post("/api/reps/{rid}/debt-payment", dependencies=[Depends(guard)])
async def reps_debt_payment(rid: str, r: DebtPayResolveReq):
    """ادمین: ثبت مبلغ واریزشده‌ی بدهی (از بدهی کم می‌شود) یا رد اعلام واریز."""
    try:
        out = await asyncio.to_thread(C.resolve_rep_debt_payment, rid, r.approve, r.amount)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("ادمین وب‌پنل", "ثبت واریز بدهی نماینده", rid, f"{out.get('paid', 0):,} تومان واریز ثبت شد — باقی‌مانده {out['debt']:,}" if r.approve else "اعلام واریز رد شد", cat="rep")
    return {"ok": True, **out}


@app.post("/api/reps/{rid}/next-plan-access", dependencies=[Depends(guard)])
async def reps_next_plan_access(rid: str, r: RepNextAccessReq):
    try:
        v = await asyncio.to_thread(C.set_rep_next_plan, rid, r.enabled)
    except ValueError as e:
        raise HTTPException(404, str(e))
    _audit("ادمین وب‌پنل", "دسترسی پلن بعدی نماینده", rid, "فعال شد" if v else "غیرفعال شد")
    return {"ok": True, "next_plan": v}


class RepRevokeReq(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    pid: str = Field(default="", max_length=20)


@app.post("/api/rep/revoke")
async def rep_revoke(r: RepRevokeReq, rep=Depends(rep_guard)):
    """تغییر لینک اشتراکِ یکی از کاربرهای خودِ نماینده (لینک قبلی از کار می‌افتد)."""
    rid = rep[0]
    cfg = load_config()
    pids = [p for p, m in cfg["rep_users"].items() if m.get(r.username) == rid and (not r.pid or p == r.pid)]
    if not pids:
        raise HTTPException(404, "این کاربر در لیست شما نیست.")
    api = get_api(pids[0])
    if not api.is_configured():
        raise HTTPException(502, "پنل در دسترس نیست.")
    u = await api.request("POST", api.upath(r.username) + "/revoke_sub")
    _audit(f"نماینده: {cfg.get('reps', {}).get(rid, {}).get('name', rid)}", "تغییر لینک اشتراک کاربر", r.username, "لینک قبلی از کار افتاد", cat="user")
    return {"ok": True, "sub": _slim_rep(u, api)["sub"]}


@app.get("/api/rep/qr")
async def rep_qr(text: str = Query(..., min_length=1, max_length=2000), rep=Depends(rep_guard)):
    png = await asyncio.to_thread(C.make_qr_png, text)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


class RepCreateReq(BaseModel):
    name: str = Field(min_length=3, max_length=32)
    password: str = Field(default="", max_length=64)
    label: str = Field(default="", max_length=60)


class RepPwReq(BaseModel):
    password: str = Field(default="", max_length=64)


class RepBlockReq(BaseModel):
    blocked: bool


class RepSpecReq(BaseModel):
    prefix: str = Field(default="", max_length=28)
    start: int | None = Field(default=None, ge=0, le=10 ** 9)
    end: int | None = Field(default=None, ge=0, le=10 ** 9)
    names: str = Field(default="", max_length=20000)


def _rep_pid(panel: str | None) -> str:
    cfg = load_config()
    pid = panel or cfg["active_panel"]
    if not get_panel(cfg, pid):
        raise HTTPException(404, "پنل پیدا نشد.")
    return pid


@app.get("/api/reps", dependencies=[Depends(guard)])
async def reps_list():
    cfg = C.load_config_ro()
    cnt: dict[str, int] = {}
    for m in cfg["rep_users"].values():
        for r in m.values():
            cnt[r] = cnt.get(r, 0) + 1
    return {"reps": [{"id": i, "name": r["name"], "label": r["label"], "blocked": r["blocked"], "locked": r["locked"], "fails": r["fails"], "locked_at": r["locked_at"],
                      "count": cnt.get(i, 0), "created": r["created"], "balance": r["balance"], "tpls": r["tpls"], "panel": r["panel"], "next_plan": bool(r.get("next_plan")),
                      "debt_on": bool(r.get("debt_on")), "debt": int(r.get("debt") or 0), "debt_req": r.get("debt_req"), "debt_pay": r.get("debt_pay")}
                     for i, r in cfg["reps"].items()],
            "debt_feature": bool(cfg.get("debt_feature")),
            "topups": [{**t, "rep": cfg["reps"][t["rid"]]["label"] or cfg["reps"][t["rid"]]["name"]} for t in cfg["topups"] if t["status"] == "pending"]}


@app.get("/api/topups/pending", dependencies=[Depends(guard)])
async def topups_pending():
    """درخواست‌های افزایش موجودی در انتظار؛ سبک و مناسب polling برای اعلان بالای صفحه و عدد تب تنظیمات."""
    cfg = C.load_config_ro()
    items = [{"id": t["id"], "rid": t["rid"], "rep": (cfg["reps"].get(t["rid"], {}).get("label") or cfg["reps"].get(t["rid"], {}).get("name") or t["rid"]),
              "amount": t.get("amount", 0), "ts": t.get("ts", 0)} for t in cfg["topups"] if t.get("status") == "pending"]
    return {"count": len(items), "items": items[-20:]}


@app.post("/api/reps", dependencies=[Depends(guard)])
async def reps_create(r: RepCreateReq):
    result = await asyncio.to_thread(C.create_rep, r.name, r.password, r.label)
    _audit("ادمین وب‌پنل", "ساخت نماینده", r.name, f"نام نمایشی: {r.label}")
    return result


@app.post("/api/reps/{rid}/password", dependencies=[Depends(guard)])
async def reps_password(rid: str, r: RepPwReq):
    result = await asyncio.to_thread(C.reset_rep_password, rid, r.password)
    _audit("ادمین وب‌پنل", "تغییر رمز نماینده", rid, "رمز بازنشانی شد؛ مقدار رمز ثبت نمی‌شود")
    _bg_notify(f"🔑 رمز نماینده <code>{C.esc(rid)}</code> توسط ادمین بازنشانی شد.")
    return {"password": result}


@app.post("/api/reps/{rid}/block", dependencies=[Depends(guard)])
async def reps_block(rid: str, r: RepBlockReq):
    await asyncio.to_thread(C.set_rep_blocked, rid, r.blocked)
    _audit("ادمین وب‌پنل", "تغییر وضعیت نماینده", rid, "مسدود" if r.blocked else "رفع مسدودی")
    return {"ok": True}


@app.post("/api/reps/{rid}/unlock", dependencies=[Depends(guard)])
async def reps_unlock(rid: str):
    await asyncio.to_thread(C.unlock_rep, rid)
    _aud("فعال‌سازی مجدد حساب نماینده", rid, "", "rep")
    return {"ok": True}


@app.post("/api/reps/{rid}/delete", dependencies=[Depends(guard)])
async def reps_delete(rid: str):
    cfg_before = load_config(); rep_name = cfg_before.get("reps", {}).get(rid, {}).get("name", rid)
    await asyncio.to_thread(C.delete_rep, rid)
    _audit("ادمین وب‌پنل", "حذف نماینده", rep_name, "نماینده و ارتباط‌های ثبت‌شده حذف شدند")
    return {"ok": True}


async def _gate_code(request: Request, code: str, amount: int | None, what: str, always: bool = False) -> None:
    """اگر ورود دومرحله‌ای روشن باشد و عملیات مالیِ بزرگ (یا همیشه برای کارهای حساس) باشد، کد تازه لازم است."""
    if not (C.totp_enabled() and (always or (amount is not None and C.code_needed_for(amount)))):
        return
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 300]
    if len(recent) >= 5:
        raise HTTPException(429, "تلاش ناموفق زیاد؛ چند دقیقه بعد دوباره امتحان کنید.")
    code = (code or "").strip()
    if code and await asyncio.to_thread(C.totp_verify_use, code):
        return
    if code:
        _fail_hit(ip, recent, now, "admin", track_user=False)
        await _log_login(ip, "admin", False, "bad-2fa-op")
    msg = f"برای {what} کد ورود دومرحله‌ای لازم است."
    if code:
        msg = "کد اشتباه یا قبلاً استفاده شده است؛ کدِ بعدیِ اپلیکیشن را وارد کنید (هر کد فقط یک‌بار)."
    raise HTTPException(403, msg, headers={"X-Need-Code": "1"})


async def _pw_gate(request: Request, password: str) -> str:
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 300]
    if len(recent) >= 5:
        raise HTTPException(429, "تلاش ناموفق زیاد؛ چند دقیقه بعد دوباره امتحان کنید.")
    user = str(C.load_config_ro()["web"].get("user", "admin"))
    if not C.check_web_login(user, password):
        _fail_hit(ip, recent, now, user, track_user=False)
        await _log_login(ip, user, False, "bad-password-op")
        await asyncio.sleep(0.6)
        raise HTTPException(403, "رمز وب‌پنل اشتباه است.")
    return user


class PwReq(BaseModel):
    password: str = Field(max_length=256)


class TwoFaConfirmReq(BaseModel):
    code: str = Field(max_length=64)


class TwoFaDisableReq(BaseModel):
    password: str = Field(max_length=256)
    code: str = Field(max_length=64)


class SecuritySettingsReq(BaseModel):
    wallet_code_threshold: int = Field(ge=0, le=10 ** 10)
    code: str = Field(default="", max_length=64)


@app.get("/api/security", dependencies=[Depends(guard)])
async def security_get(request: Request):
    cfg = C.load_config_ro()
    now = time.time()
    lg = cfg.get("login_log", [])
    return {"totp": C.totp_enabled(), "threshold": C.wallet_code_threshold(), "https": _is_https(request),
            "known_ips": len(cfg["web"].get("known_ips", [])), "recovery_left": len(cfg["web"].get("recovery", [])),
            "fails_24h": sum(1 for x in lg if not x.get("ok") and now - float(x.get("ts") or 0) < 86400),
            "log": list(reversed(lg[-40:]))}


@app.post("/api/security/2fa/begin", dependencies=[Depends(guard)])
async def twofa_begin(r: PwReq, request: Request):
    await _pw_gate(request, r.password)
    if C.totp_enabled():
        raise HTTPException(400, "ورود دومرحله‌ای از قبل روشن است. برای تعویض، اول خاموشش کنید.")
    return await asyncio.to_thread(C.totp_begin)


@app.post("/api/security/2fa/confirm", dependencies=[Depends(guard)])
async def twofa_confirm(r: TwoFaConfirmReq, request: Request):
    try:
        codes = await asyncio.to_thread(C.totp_confirm, r.code)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _audit("ادمین وب‌پنل", "فعال‌سازی ورود دومرحله‌ای", "", "کدهای بازیابی صادر شد")
    _bg_notify("🛡 ورود دومرحله‌ای (2FA) برای وب‌پنل فعال شد.")
    user = str(C.load_config_ro()["web"].get("user", "admin"))
    tok, ttl = _new_admin_session(user, False, request)   # کلید نشست عوض شده؛ همین مرورگر وارد بماند
    return _admin_cookie(JSONResponse({"ok": True, "codes": codes}), tok, ttl, _is_https(request))


@app.post("/api/security/2fa/disable", dependencies=[Depends(guard)])
async def twofa_disable(r: TwoFaDisableReq, request: Request):
    await _pw_gate(request, r.password)
    await _gate_code(request, r.code, None, "خاموش کردن ورود دومرحله‌ای", always=True)
    await asyncio.to_thread(C.totp_disable)
    _audit("ادمین وب‌پنل", "خاموش‌کردن ورود دومرحله‌ای", "", "")
    _bg_notify("⚠️ ورود دومرحله‌ای (2FA) وب‌پنل <b>خاموش</b> شد.")
    return {"ok": True}


@app.post("/api/security/settings", dependencies=[Depends(guard)])
async def security_settings(r: SecuritySettingsReq, request: Request):
    await _gate_code(request, r.code, None, "تغییر آستانه‌ی کد برای عملیات مالی", always=True)
    await asyncio.to_thread(lambda: update_config(lambda c: c["security"].__setitem__("wallet_code_threshold", int(r.wallet_code_threshold))))
    _audit("ادمین وب‌پنل", "تغییر آستانه‌ی کد 2FA", "", f"{r.wallet_code_threshold:,} تومان")
    return {"ok": True}


# ───────────────────────────── همکاران، محدودیت IP، توقف فروش ─────────────────────────────
class StaffReq(BaseModel):
    name: str = Field(max_length=32)
    role: str = Field(max_length=16)
    label: str = Field(default="", max_length=40)
    password: str = Field(default="", max_length=256)
    totp: bool | None = None
    blocked: bool | None = None
    code: str = Field(default="", max_length=64)


@app.get("/api/staff", dependencies=[Depends(guard)])
def staff_get():
    return {"items": C.staff_list(), "roles": {k: rbac.ROLES[k] for k in rbac.STAFF_ROLES}, "actions": {k: rbac.actions_of(k) for k in rbac.STAFF_ROLES}}


@app.post("/api/staff", dependencies=[Depends(guard)])
async def staff_post(r: StaffReq, request: Request):
    await _gate_code(request, r.code, None, "تغییر همکاران", always=True)
    out = await asyncio.to_thread(C.staff_save, r.name, r.role, r.label, r.password, r.totp, r.blocked)
    if r.password or r.blocked or r.totp:                  # رمز/کد تازه یا غیرفعال‌سازی: نشست‌های باز همان همکار بسته می‌شود
        await asyncio.to_thread(_sessions.revoke_all, "", C.STAFF_PREFIX + out["name"])
    _aud("ذخیره همکار", out["name"], f"نقش: {rbac.ROLES[r.role]}" + ("؛ غیرفعال" if r.blocked else ""), "sys")
    return out


class StaffDelReq(BaseModel):
    code: str = Field(default="", max_length=64)


@app.post("/api/staff/{name}/delete", dependencies=[Depends(guard)])
async def staff_del(name: str, r: StaffDelReq, request: Request):
    await _gate_code(request, r.code, None, "حذف همکار", always=True)
    await asyncio.to_thread(C.staff_delete, name)
    await asyncio.to_thread(_sessions.revoke_all, "", C.STAFF_PREFIX + name)
    _aud("حذف همکار", name, "", "sys")
    return {"ok": True}


class AllowIpReq(BaseModel):
    ips: list[str] = Field(default_factory=list, max_length=50)
    code: str = Field(default="", max_length=64)


@app.get("/api/security/allow-ips", dependencies=[Depends(guard)])
def allow_ips_get(request: Request):
    return {"ips": C.load_config_ro()["security"]["allow_ips"], "my_ip": _client_ip(request)}


@app.post("/api/security/allow-ips", dependencies=[Depends(guard)])
async def allow_ips_set(r: AllowIpReq, request: Request):
    import ipaddress
    want = [x.strip() for x in r.ips if x.strip()]
    nets = C._clean_nets(want)
    if len(nets) != len(set(want)):
        raise HTTPException(400, "یکی از آدرس‌ها نامعتبر یا تکراری است. نمونه: 1.2.3.4 یا 1.2.3.0/24")
    ip = _client_ip(request)
    try:
        me = ipaddress.ip_address(ip)
        inside = me.is_loopback or any(me in ipaddress.ip_network(n) for n in nets)
    except ValueError:
        inside = False
    if nets and not inside:
        raise HTTPException(400, f"IP فعلی شما ({ip}) در فهرست نیست؛ اول آن را اضافه کنید تا دسترسی خودتان قطع نشود.")
    await _gate_code(request, r.code, None, "محدودیت IP", always=True)
    await asyncio.to_thread(update_config, lambda c: c["security"].__setitem__("allow_ips", nets))
    _aud("تغییر IPهای مجاز مدیریت", "", "، ".join(nets) or "بدون محدودیت", "sys")
    return {"ok": True, "ips": nets}


class PauseReq(BaseModel):
    shop: bool | None = None
    rep: bool | None = None
    note: str | None = Field(default=None, max_length=200)


@app.get("/api/pause", dependencies=[Depends(guard)])
def pause_get():
    return C.load_config_ro()["pause"]


@app.post("/api/pause", dependencies=[Depends(guard)])
async def pause_set(r: PauseReq):
    p = await asyncio.to_thread(C.set_pause, r.shop, r.rep, r.note)
    _aud("توقف/ادامه فروش", "", f"فروشگاه: {'متوقف' if p['shop'] else 'باز'}؛ نماینده‌ها: {'متوقف' if p['rep'] else 'باز'}", "sys")
    return p


# ───────────────────────────── نمره‌ی امنیت (خودارزیابی) ─────────────────────────────
@app.get("/api/security/posture", dependencies=[Depends(guard)])
async def security_posture(request: Request):
    """چک‌لیست امنیتی وب‌پنل با نمره‌ی ۰ تا ۱۰۰ — همان چیزهایی که یک مهاجم اول از همه چک می‌کند."""
    cfg = C.load_config_ro()
    w = cfg["web"]
    now = time.time()
    lg = cfg.get("login_log", [])
    fails_24h = sum(1 for x in lg if not x.get("ok") and now - float(x.get("ts") or 0) < 86400)
    sh = cfg.get("shop") or {}
    au = sh.get("auto") or {}
    zp = sh.get("zp") or {}
    bk = cfg.get("backup") or {}
    https = _is_https(request)
    checks: list[dict] = []

    def chk(cid: str, title: str, ok: bool, weight: int, hint: str = "") -> None:
        checks.append({"id": cid, "title": title, "ok": bool(ok), "weight": weight, "hint": "" if ok else hint})

    chk("twofa", "ورود دومرحله‌ای (2FA) فعال است", C.totp_enabled(), 3, "با رمز لو رفته، مهاجم بدون کد گوشی وارد نمی‌شود؛ از همین بخش فعالش کنید.")
    chk("https", "وب‌پنل روی HTTPS باز می‌شود", https, 3, "بدون SSL رمز و کوکی در شبکه خوانده می‌شود؛ از تنظیمات ← SSL روشن کنید.")
    chk("hsts", "HSTS فعال است (REBECCA_HSTS=1)", bool(https and os.environ.get("REBECCA_HSTS") == "1"), 1, "در سرویس وب‌پنل متغیر محیطی REBECCA_HSTS=1 بگذارید تا مرورگر همیشه HTTPS را اجبار کند.")
    iters = 0
    try:
        iters = int(w.get("iter") or 0)
    except (TypeError, ValueError):
        iters = 0
    chk("hash", "هش رمز با ۶۰۰هزار تکرار PBKDF2 است", iters >= C.PBKDF2_ITERS, 1, "با اولین ورود موفق خودکار ارتقا می‌یابد؛ اگر این پیام را می‌بینید یک‌بار خارج و دوباره وارد شوید.")
    chk("user", "نام کاربری پیش‌فرض admin عوض شده است", str(w.get("user", "admin")).lower() != "admin", 1, "نام کاربری وب‌پنل را از تنظیمات عوض کنید تا حدس‌زدن نام کاربری بی‌فایده شود.")
    chk("allow_ips", "ورود مدیر به IPهای مشخص محدود است", bool(cfg["security"]["allow_ips"]), 1, "اگر IP ثابت دارید، در «همکاران و دسترسی» فهرست IP مجاز را پر کنید.")
    chk("backup", "بکاپ خودکار روشن است", bool(bk.get("enabled")), 1, "از تنظیمات ← بکاپ و بازیابی روشنش کنید.")
    chk("backup_enc", "بکاپ رمزگذاری‌شده است", bool(bk.get("password")), 1, "برای بکاپ رمز بگذارید تا فایل بکاپ در تلگرام/سرور قابل خواندن نباشد.")
    chk("fails", "تلاش ناموفق ورود در ۲۴ ساعت کم است", fails_24h < 20, 1, f"{fails_24h} تلاش ناموفق در ۲۴ ساعت ثبت شده؛ رمز را عوض و 2FA را روشن کنید.")
    hook_on = bool(au.get("enabled"))
    chk("hook", "رمز وب‌هوک پیامک قوی است (یا خاموش است)", (not hook_on) or len(str(au.get("secret") or "")) >= 32, 1, "رمز وب‌هوک کوتاه است؛ از تنظیمات فروشگاه یک رمز ۳۲ کاراکتری بسازید.")
    zp_on = bool(zp.get("merchant")) and bool(zp.get("shop_on") or zp.get("rep_on"))
    chk("sandbox", "زرین‌پال در حالت آزمایشی نیست (یا تنظیم نشده)", not (zp_on and zp.get("sandbox")), 1, "درگاه روی حالت آزمایشی (sandbox) است؛ در تنظیمات درگاه خاموشش کنید.")

    total_w = sum(x["weight"] for x in checks) or 1
    got_w = sum(x["weight"] for x in checks if x["ok"])
    score = int(round(100 * got_w / total_w))
    if score >= 90:
        grade, grade_fa = "A", "عالی"
    elif score >= 75:
        grade, grade_fa = "B", "خوب"
    elif score >= 60:
        grade, grade_fa = "C", "متوسط"
    elif score >= 40:
        grade, grade_fa = "D", "ضعیف"
    else:
        grade, grade_fa = "E", "بحرانی"
    return {"score": score, "grade": grade, "grade_fa": grade_fa, "checks": checks,
            "passed": sum(1 for x in checks if x["ok"]), "total": len(checks),
            "sessions": len(_sessions.list(idle=SESSION_IDLE))}


# ───────────────────────────── نشست‌های فعال (دستگاه‌های واردشده) ─────────────────────────────
@app.get("/api/sessions", dependencies=[Depends(guard)])
async def sessions_list(request: Request):
    """فهرست نشست‌های فعال وب‌پنل: IP، مرورگر، زمان ورود/آخرین فعالیت، نشست جاری."""
    cur = _admin_sess(request.cookies.get(COOKIE, ""))
    cur_sid = cur["sid"] if cur else ""
    items = []
    for r in _sessions.list(idle=SESSION_IDLE):
        items.append({
            "id": _sid_id(r["sid"]),
            "current": r["sid"] == cur_sid,
            "ip": r.get("ip", ""),
            "user": str(r.get("user") or "").replace(C.STAFF_PREFIX, "همکار: "),
            "ua": r.get("ua", ""),
            "created": int(r.get("created") or 0),
            "seen": int(r.get("seen") or 0),
            "exp": int(r.get("exp") or 0),
            "long": bool(r.get("long")),
        })
    return {"items": items, "count": len(items)}


@app.post("/api/sessions/{sid_id}/revoke", dependencies=[Depends(guard)])
async def session_revoke(sid_id: str, request: Request):
    """ابطال فوری یک نشست دیگر (دستگاه گم‌شده/مشکوک) — همان لحظه آن کوکی بی‌اعتبار می‌شود."""
    cur = _admin_sess(request.cookies.get(COOKIE, ""))
    cur_sid = cur["sid"] if cur else ""
    target = next((r["sid"] for r in _sessions.list(0) if _sid_id(r["sid"]) == sid_id), None)
    if not target:
        raise HTTPException(404, "این نشست پیدا نشد یا قبلاً بسته شده است.")
    if target == cur_sid:
        raise HTTPException(400, "نشست فعلی را از همین‌جا نبندید؛ از دکمه‌ی «خروج» استفاده کنید.")
    _sessions.revoke(target)
    _audit("ادمین وب‌پنل", "ابطال نشست یک دستگاه", sid_id, f"IP: {_client_ip(request)}", cat="sys")
    return {"ok": True}


@app.post("/api/sessions/revoke-others", dependencies=[Depends(guard)])
async def sessions_revoke_others(request: Request):
    """خروج از همه‌ی دستگاه‌های دیگر (نشست جاری باز می‌ماند)."""
    cur = _admin_sess(request.cookies.get(COOKIE, ""))
    cur_sid = cur["sid"] if cur else ""
    n = _sessions.revoke_all(keep=cur_sid)
    _audit("ادمین وب‌پنل", "خروج از همه‌ی دستگاه‌های دیگر", "", f"{n} نشست باطل شد", cat="sys")
    return {"ok": True, "revoked": n}


class WalletReq(BaseModel):
    as_debt: bool = True          # پیش‌فرض روشن: شارژ ← به بدهی اضافه می‌شود، کسر ← از بدهی کم می‌شود (حداقل صفر)
    amount: int = Field(ge=-10 ** 10, le=10 ** 10)
    note: str = Field(default="", max_length=120)
    code: str = Field(default="", max_length=64)


@app.post("/api/reps/{rid}/wallet", dependencies=[Depends(guard)])
async def reps_wallet(rid: str, r: WalletReq, request: Request):
    """شارژ (مبلغ مثبت) یا کسر (مبلغ منفی) موجودی نماینده توسط ادمین."""
    if r.amount == 0:
        raise HTTPException(400, "مبلغ را وارد کنید.")
    txid = _idem_txid(request, rid, "adm")
    if not await asyncio.to_thread(C.wallet_tx_get, txid):          # تلاش مجدد همان درخواست (کد قبلاً مصرف شده) دوباره کد نمی‌خواهد
        await _gate_code(request, r.code, r.amount, "این شارژ/کسر")
    if "idempotency-key" not in request.headers and _dup_window(f"adm|{rid}|{r.amount}", 5):
        raise HTTPException(429, "درخواست تکراری: همین مبلغ چند ثانیه‌ی پیش ثبت شد.")
    try:
        w = await asyncio.to_thread(lambda: C.wallet_adjust_ex(rid, r.amount, "charge" if r.amount > 0 else "deduct", r.note or ("شارژ توسط ادمین" if r.amount > 0 else "کسر توسط ادمین"), None, txid))
    except ValueError as e:
        raise HTTPException(400, str(e))
    b = w["balance"]
    debt_now = None
    if r.as_debt and not w.get("dup"):
        try:
            d = await asyncio.to_thread(C.rep_debt_adjust, rid, r.amount, "charge" if r.amount > 0 else "deduct")
            debt_now = d["debt"]
            if d["applied"]:
                _audit("ادمین وب‌پنل", "ثبت در بدهی نماینده" , rid, f"{'+' if d['applied'] > 0 else '−'}{abs(d['applied']):,} تومان ← بدهی: {d['debt']:,} تومان", cat="rep")
        except Exception:  # noqa: BLE001
            log.exception("debt on wallet adjust")
    if not w.get("dup"):
        try:                                                     # هر شارژ/کسر دستی ادمین ← هشدار تلگرام (اگر کسی پنل را هک کند فوراً دیده می‌شود)
            _rp = C.load_config_ro()["reps"].get(rid, {})
            _bg_notify(f"{'➕ شارژ' if r.amount > 0 else '➖ کسر'} <b>دستیِ کیف پول</b>\nنماینده: <b>{C.esc(_rp.get('label') or _rp.get('name') or rid)}</b>\n"
                       f"مبلغ: <b>{abs(r.amount):,}</b> تومان\nموجودی جدید: {b:,} تومان\nIP: <code>{C.esc(_client_ip(request))}</code>")
        except Exception:  # noqa: BLE001
            log.exception("notify wallet adjust")
        try:
            await _notify_low_wallet(rid, b)
        except Exception:  # noqa: BLE001
            log.exception("notify low wallet")
    if debt_now is None:
        debt_now = int((C.load_config_ro()["reps"].get(rid) or {}).get("debt") or 0)
    return {"ok": True, "balance": b, "debt": debt_now, "duplicate": bool(w.get("dup"))}


class RepTplsReq(BaseModel):
    names: list[str] = Field(default_factory=list, max_length=200)


@app.post("/api/reps/{rid}/templates", dependencies=[Depends(guard)])
async def reps_templates(rid: str, r: RepTplsReq):
    result = await asyncio.to_thread(C.set_rep_templates, rid, r.names)
    _audit("ادمین وب‌پنل", "تغییر تمپلت‌های نماینده", rid, ", ".join(result))
    return {"ok": True, "tpls": result}


class RepPanelReq(BaseModel):
    panel: str = Field(default="", max_length=20)


@app.post("/api/reps/{rid}/panel", dependencies=[Depends(guard)])
async def reps_panel(rid: str, r: RepPanelReq):
    cfg = load_config()
    if rid not in cfg["reps"]:
        raise HTTPException(404, "نماینده پیدا نشد.")
    if r.panel and not get_panel(cfg, r.panel):
        raise HTTPException(404, "پنل پیدا نشد.")
    update_config(lambda c: c["reps"][rid].__setitem__("panel", r.panel))
    _audit("ادمین وب‌پنل", "تغییر پنل نماینده", rid, f"پنل: {r.panel or 'پنل فعال'}")
    return {"ok": True}


class TopupResolveReq(BaseModel):
    approve: bool
    as_debt: bool = True          # پیش‌فرض: مبلغِ تأییدشده به بدهی نماینده اضافه شود
    amount: int | None = Field(default=None, ge=1, le=10 ** 10)
    code: str = Field(default="", max_length=64)


@app.post("/api/topups/{tid}", dependencies=[Depends(guard)])
async def topup_resolve(tid: str, r: TopupResolveReq, request: Request):
    if r.approve:
        t0 = next((t for t in load_config()["topups"] if t.get("id") == tid and t.get("status") == "pending"), None)
        if t0:
            await _gate_code(request, r.code, r.amount or int(t0.get("amount") or 0), "تأیید این افزایش موجودی")
    try:
        t = await asyncio.to_thread(C.topup_resolve, tid, r.approve, r.amount, bool(r.as_debt and r.approve))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "status": t["status"]}


@app.get("/api/reps/{rid}/log", dependencies=[Depends(guard)])
async def reps_log(rid: str):
    rp = load_config()["reps"].get(rid)
    if not rp:
        raise HTTPException(404, "نماینده پیدا نشد.")
    return {"balance": rp["balance"], "log": list(reversed(rp["log"]))[:50]}


@app.post("/api/reps/{rid}/assign", dependencies=[Depends(guard)])
async def reps_assign(rid: str, r: RepSpecReq, panel: str | None = Query(None, max_length=20)):
    names = C.parse_user_spec(r.prefix, r.start, r.end, r.names)
    if not names:
        raise HTTPException(400, "نام کاربری یا بازه را وارد کنید.")
    n = await asyncio.to_thread(C.assign_users, rid, _rep_pid(panel), names)
    _audit("ادمین وب‌پنل", "افزودن کاربران به نماینده", rid, f"پنل: {_rep_pid(panel)}؛ تعداد: {n}؛ کاربران: {', '.join(names[:30])}")
    return {"added": n}


@app.post("/api/reps/{rid}/unassign", dependencies=[Depends(guard)])
async def reps_unassign(rid: str, r: RepSpecReq, panel: str | None = Query(None, max_length=20)):
    names = C.parse_user_spec(r.prefix, r.start, r.end, r.names)
    if not names:
        raise HTTPException(400, "نام کاربری یا بازه را وارد کنید.")
    n = await asyncio.to_thread(C.unassign_users, rid, _rep_pid(panel), names)
    _audit("ادمین وب‌پنل", "حذف کاربران از نماینده", rid, f"پنل: {_rep_pid(panel)}؛ تعداد: {n}؛ کاربران: {', '.join(names[:30])}")
    return {"removed": n}


# ───────────────────────────── کاربران ─────────────────────────────
def _slim(u: dict, api, pend: dict | None = None) -> dict:
    st = u.get("status")
    if pend is None:
        pend = C.unpaid_map(getattr(api, "pid", ""))
    username = u.get("username") or ""
    # در پنل ادمین، مالکیت کاربران ساخته‌شده توسط نماینده را از نگاشت محلی می‌خوانیم.
    # این فیلد فقط در پاسخ مدیریتی استفاده می‌شود؛ پاسخ نماینده در _slim_rep آن را فیلتر می‌کند.
    cfg = C.load_config_ro()
    rid = C.rep_owner(cfg, str(getattr(api, "pid", "")), username)
    rep = cfg.get("reps", {}).get(rid, {}) if rid else {}
    rep_owner_label = (rep.get("label") or rep.get("name") or "").strip()
    rec = pend.get(username)
    exp, hold = int(u.get("expire") or 0), int(u.get("on_hold_expire_duration") or 0)
    if st == "on_hold":
        days_left = hold // 86400
    elif exp:
        days_left = max(0, -(-(exp - int(time.time())) // 86400))      # گرد به بالا
    else:
        days_left = 0
    return {
        "username": u.get("username"), "status": st,
        "used": u.get("used_traffic") or 0, "limit": u.get("data_limit") or 0,
        "limit_gb": round((u.get("data_limit") or 0) / C.GB, 2),
        "days_left": days_left, "unlimited_days": st != "on_hold" and not exp,
        "expire_text": C.fmt_expire(u.get("expire"), st, u.get("on_hold_expire_duration")),
        "sub": api.full_sub(u.get("subscription_url", "")),
        "pid": str(getattr(api, "pid", "")),
        "panel_name": getattr(api, "name", "") or (get_panel(cfg, str(getattr(api, "pid", ""))) or {}).get("name", ""),
        "service_id": u.get("service_id"), "note": u.get("note") or "",
        "rep_note": cfg.get("rep_notes", {}).get(str(getattr(api, "pid", "")), {}).get(username, ""),
        "labels": C.user_labels_of(cfg, str(getattr(api, "pid", "")), username),
        "created_by_rep": rep_owner_label, "rep_id": rid or "",
        "next_plans": C.next_plans_view(u),
        "np_raw": json.dumps(C._raw_plans(u), ensure_ascii=False)[:1500] if C._raw_plans(u) else "",
        "unpaid_due": int(rec["due"]) if rec and st != "disabled" else 0,      # زمان غیرفعال‌سازی خودکار (timestamp)؛ ۰ = ندارد
        "undo": _undo_view(C.undo_latest(getattr(api, "pid", ""), u.get("username") or "")),
    }


def _undo_view(snap: dict | None) -> dict | None:
    """خلاصه‌ی نقطه‌ی برگشت برای نمایش در دکمه‌ی «برگشت تمدید» (فقط خواندن از فایل محلی)."""
    if not snap:
        return None
    lim, used = int(snap["limit"]), int(snap["used"])
    st = snap.get("status")
    days = int(snap["hold"]) // 86400 if st == "on_hold" else (max(0, -(-(int(snap["expire"]) - int(time.time())) // 86400)) if snap.get("expire") else 0)
    return {"ts": int(snap["ts"]), "act": snap.get("act", "renew"), "left_gb": round(max(0, lim - used) / C.GB, 2) if lim else 0, "limit_gb": round(lim / C.GB, 2),
            "unlimited_gb": not lim, "days": days, "unlimited_days": st != "on_hold" and not snap.get("expire"), "status": st}


def _is_unlimited(u: dict) -> bool:
    """حجم نامحدود (data_limit=0) یا زمان نامحدود (بدون تاریخ انقضا / مدت On-Hold صفر)."""
    if not (u.get("data_limit") or 0):
        return True
    if u.get("status") == "on_hold":
        return not int(u.get("on_hold_expire_duration") or 0)
    return not int(u.get("expire") or 0)


async def _unlimited_users(api, search: str, offset: int, limit: int) -> dict:
    found, off, step = [], 0, 200
    for _ in range(200):                                   # سقف ایمنی: ۴۰ هزار کاربر
        params = {"offset": off, "limit": step}
        if search.strip():
            params["search"] = search.strip()
        res = await api.request("GET", "/api/users", params=params)
        batch = res.get("users", [])
        found += [u for u in batch if _is_unlimited(u)]
        off += step
        if len(batch) < step or off >= int(res.get("total") or 0):
            break
    pend = C.unpaid_map(api.pid)
    return {"users": [_slim(u, api, pend) for u in found[offset:offset + limit]], "total": len(found)}


async def _search_panel_smart(ap: RebeccaClient, cfg: dict, q_raw: str, q_norm: str, status: str, limit_per_panel: int = 40) -> list[dict]:
    """جستجوی ترکیبی در یک پنل: API پنل (نام کاربری و یادداشت پنل) + یادداشت‌های محلی نماینده‌ها (rep_notes)."""
    if not ap.is_configured():
        return []
    pid = ap.pid
    pend = C.unpaid_map(pid)
    seen: set[str] = set()
    out: list[dict] = []

    # ۱) تطابق در یادداشت‌های محلی نماینده‌ها برای این پنل
    rep_hits: list[str] = []
    for uname, rnote in (cfg.get("rep_notes", {}).get(pid) or {}).items():
        if q_norm and q_norm in str(rnote).translate(_FA_DIGITS).lower():
            rep_hits.append(uname)

    # ۲) جستجوی استاندارد در API پنل
    try:
        if status == "unlimited":
            u_res = await _unlimited_users(ap, q_raw, 0, limit_per_panel)
            batch = u_res.get("users", [])
            for item in batch:
                un = item.get("username") or ""
                if un and un not in seen:
                    seen.add(un)
                    if un in rep_hits:
                        item["match_via"] = "یادداشت نماینده"
                    out.append(item)
        else:
            params: dict = {"offset": 0, "limit": limit_per_panel}
            if q_raw:
                params["search"] = q_raw
            if status:
                params["status"] = status
            res = await ap.request("GET", "/api/users", params=params)
            for raw_u in res.get("users", []):
                un = raw_u.get("username") or ""
                if un and un not in seen:
                    seen.add(un)
                    item = _slim(raw_u, ap, pend)
                    if un in rep_hits:
                        item["match_via"] = "یادداشت نماینده"
                    out.append(item)
    except Exception:  # noqa: BLE001
        pass

    # ۳) واکشی کاربرانی که فقط از طریق یادداشت نماینده پیدا شدند
    extra_names = [un for un in rep_hits if un not in seen][:20]
    if extra_names:
        sem = asyncio.Semaphore(6)

        async def fetch_one(uname: str):
            async with sem:
                try:
                    raw_u = await asyncio.wait_for(ap.request("GET", ap.upath(uname)), 12)
                    if not isinstance(raw_u, dict) or not raw_u.get("username"):
                        return None
                    if status == "unlimited" and not _is_unlimited(raw_u):
                        return None
                    if status and status != "unlimited" and raw_u.get("status") != status:
                        return None
                    item = _slim(raw_u, ap, pend)
                    item["match_via"] = "یادداشت نماینده"
                    return item
                except Exception:  # noqa: BLE001
                    return None

        for item in await asyncio.gather(*(fetch_one(un) for un in extra_names)):
            if item and item["username"] not in seen:
                seen.add(item["username"])
                out.append(item)

    return out


async def _users_core(search: str, status: str, scope: str, offset: int, limit: int, api) -> dict:
    q_raw = search.strip()
    cfg = C.load_config_ro()

    # ۱) تشخیص لینک ساب (مستقیم از روی توکن اشتراک در همه پنل‌ها پیدا می‌کند)
    if q_raw and ("/sub/" in q_raw or q_raw.lower().startswith(("http://", "https://"))):
        link_candidate = q_raw if "://" in q_raw else "https://" + q_raw.lstrip("/")
        try:
            hit = await shop.find_service_by_link(link_candidate)
        except Exception:  # noqa: BLE001
            hit = None
        if not hit:
            return {"users": [], "total": 0, "match_reason": "لینک اشتراک در هیچ پنلی پیدا نشد"}
        pid, _uname, raw_u = hit
        ap_hit = get_api(pid)
        item = _slim(raw_u, ap_hit)
        item["match_via"] = "لینک اشتراک"
        return {
            "users": [item],
            "total": 1,
            "found_panel": pid,
            "found_panel_name": ap_hit.name,
            "match_reason": f"پیدا شده از روی لینک اشتراک در پنل «{ap_hit.name}»",
        }

    # ۲) جستجوی سراسری بین همه پنل‌ها (وقتی scope=global انتخاب شده)
    if q_raw and scope == "global":
        q_norm = q_raw.translate(_FA_DIGITS).strip().lstrip("@").lower()
        apis = [get_api(pn["id"]) for pn in cfg["panels"]]
        batches = await asyncio.gather(*(_search_panel_smart(ap, cfg, q_raw, q_norm, status, 40) for ap in apis))
        merged: list[dict] = []
        for ap, items in zip(apis, batches):
            for it in items:
                if ap.pid != api.pid and not it.get("match_via"):
                    it["match_via"] = f"پنل {ap.name}"
                merged.append(it)
        return {"users": merged[offset:offset + limit], "total": len(merged), "global": True}

    # ۳) حالت عادی (بدون جستجو): صفحه‌بندی سریع روی پنل فعال
    if not q_raw:
        if status == "unlimited":
            return await _unlimited_users(api, "", offset, limit)
        params: dict = {"offset": offset, "limit": limit}
        if status:
            params["status"] = status
        res = await api.request("GET", "/api/users", params=params)
        pend = C.unpaid_map(api.pid)
        return {"users": [_slim(u, api, pend) for u in res.get("users", [])], "total": res.get("total", 0)}

    # ۴) جستجو در پنل فعال (شامل یادداشت نماینده) + جستجوی خودکار در سایر پنل‌ها در صورت نبود نتیجه
    q_norm = q_raw.translate(_FA_DIGITS).strip().lstrip("@").lower()
    local_items = await _search_panel_smart(api, cfg, q_raw, q_norm, status, max(50, offset + limit))
    if local_items or len(cfg["panels"]) <= 1 or offset > 0:
        return {"users": local_items[offset:offset + limit], "total": len(local_items)}

    other_apis = [get_api(pn["id"]) for pn in cfg["panels"] if pn["id"] != api.pid]
    other_batches = await asyncio.gather(*(_search_panel_smart(ap, cfg, q_raw, q_norm, status, 30) for ap in other_apis))
    fallback_items: list[dict] = []
    for ap, items in zip(other_apis, other_batches):
        for it in items:
            if not it.get("match_via"):
                it["match_via"] = f"پنل {ap.name}"
            fallback_items.append(it)
    return {
        "users": fallback_items[:limit],
        "total": len(fallback_items),
        "auto_global": bool(fallback_items),
    }


async def _users_by_label(api, label: str, search: str, status: str, offset: int, limit: int) -> dict:
    """کاربران یک برچسب: نام‌ها از نگاشت محلیِ برچسب‌ها می‌آید و جزئیاتشان از پنل خوانده می‌شود."""
    cfg = load_config()
    lm = (cfg.get("user_labels") or {}).get(str(getattr(api, "pid", "")), {}) or {}
    names = [u for u, ls in lm.items() if label in (ls or [])]
    if not names:
        return {"users": [], "total": 0, "label_filter": label}
    sem = asyncio.Semaphore(6)

    async def one(u):
        async with sem:
            try:
                raw = await api.request("GET", api.upath(u))
                return _slim(raw, api)
            except Exception:  # noqa: BLE001
                return None

    items = [x for x in await asyncio.gather(*(one(u) for u in names)) if x]
    q = search.strip().translate(_FA_DIGITS).lower().lstrip("@")
    if q:
        items = [x for x in items
                 if q in (x.get("username") or "").lower()
                 or q in (x.get("note") or "").lower()
                 or q in (x.get("rep_note") or "").lower()
                 or q in " ".join(x.get("labels") or []).lower()]
    if status:
        if status == "unlimited":
            items = [x for x in items if not x.get("limit")
                     and (x.get("unlimited_days") or (x.get("status") == "on_hold" and not x.get("days_left")))]
        else:
            items = [x for x in items if x.get("status") == status]
    items.sort(key=lambda x: C._natkey(x.get("username") or ""), reverse=True)
    page = items[offset:offset + limit] if limit else items
    return {"users": page, "total": len(items), "label_filter": label}


@app.get("/api/users", dependencies=[Depends(guard)])
async def users(search: str = "", status: str = "", scope: str = Query("panel", pattern="^(panel|global)$"),
                offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
                label: str = Query("", max_length=64),
                api: RebeccaClient = Depends(P)):
    """لیست کاربران. با label= فقط کاربرانِ همان برچسب برمی‌گردند (نام‌ها از نگاشت محلی)."""
    if label.strip():
        return await _users_by_label(api, label.strip(), search, status, offset, limit)
    return await _users_core(search, status, scope, offset, limit, api)


@app.get("/api/labels", dependencies=[Depends(guard)])
async def labels_list(panel: str = Query("", max_length=20)):
    """فهرست برچسب‌های یکتا و تعداد کاربران هرکدام."""
    cfg = load_config()
    pid = str(panel or "").strip()
    return {"labels": C.all_labels(cfg, pid if pid else None)}


class LabelsReq(BaseModel):
    labels: list[str] = Field(default_factory=list, max_length=10)
    mode: str = Field(default="set", pattern="^(set|add|remove)$")


@app.post("/api/user/{uname}/labels", dependencies=[Depends(guard)])
async def user_labels_set(uname: str, r: LabelsReq, api: RebeccaClient = Depends(P)):
    """برچسب‌های کاربر: mode=set (جایگزینی) | add (افزودن) | remove (حذف)."""
    pid = str(getattr(api, "pid", ""))
    if r.mode == "add":
        out = C.add_user_labels(pid, uname, r.labels, remove=False)
    elif r.mode == "remove":
        out = C.add_user_labels(pid, uname, r.labels, remove=True)
    else:
        out = C.set_user_labels(pid, uname, r.labels)
    _aud("برچسب کاربر", uname, "، ".join(out) if out else "بدون برچسب", "user")
    return {"ok": True, "labels": out}


EXPORT_MAX = 5000          # سقف تعداد ردیف در خروجی CSV

_STATUS_FA = {"active": "فعال", "on_hold": "خام (در انتظار اتصال)", "expired": "منقضی",
              "limited": "حجم تمام", "disabled": "غیرفعال"}


def _csv_cell(v):
    """خنثی‌سازی CSV injection: هر مقدار متنی که با = + - @ یا تب/CR شروع شود با ' پیشوند می‌گیرد تا Excel آن را فرمول اجرا نکند."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _csv_response(rows: list[list], header: list[str], filename: str) -> Response:
    """ساخت فایل CSV با BOM تا Excel متن فارسی را درست باز کند."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([_csv_cell(c) for c in header])
    w.writerows([[_csv_cell(c) for c in row] for row in rows])
    body = "\ufeff" + buf.getvalue()
    return Response(content=body.encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def _collect_users(search: str, status: str, label: str, scope: str, api) -> list[dict]:
    """جمع‌آوری کاربران برای خروجی CSV (همان فیلترهای لیست کاربران)."""
    if label.strip():
        r = await _users_by_label(api, label.strip(), search, status, 0, EXPORT_MAX)
        return (r.get("users") or [])[:EXPORT_MAX]
    if status == "unlimited":                       # یک‌بار کل پنل اسکن و فیلتر می‌شود
        r = await _users_core("", status, scope, 0, EXPORT_MAX, api)
        return (r.get("users") or [])[:EXPORT_MAX]
    if search.strip():
        r = await _users_core(search, status, scope, 0, min(EXPORT_MAX, 1000), api)
        return (r.get("users") or [])[:EXPORT_MAX]
    out: list[dict] = []
    off = 0
    while len(out) < EXPORT_MAX:
        r = await _users_core("", status, scope, off, 100, api)
        batch = r.get("users") or []
        if not batch:
            break
        out.extend(batch)
        total = int(r.get("total") or 0)
        off += len(batch)
        if off >= total or len(out) >= EXPORT_MAX:
            break
    return out[:EXPORT_MAX]


@app.get("/api/users/export.csv", dependencies=[Depends(guard)])
async def users_export(search: str = "", status: str = "", label: str = Query("", max_length=64),
                        scope: str = Query("panel", pattern="^(panel|global)$"),
                        api: RebeccaClient = Depends(P)):
    """خروجی CSV لیست کاربران (همان فیلترهایی که در تب «کاربران» فعال است)."""
    items = await _collect_users(search, status, label, scope, api)
    svc: dict = {}
    try:
        svc = {int(s["id"]): s.get("name") or "" for s in await api.list_services()}
    except Exception:  # noqa: BLE001
        svc = {}
    header = ["نام کاربری", "وضعیت", "سرویس", "مصرف (گیگ)", "سقف (گیگ)", "روز باقی‌مانده",
              "انقضا", "یادداشت پنل", "یادداشت نماینده", "سازنده", "برچسب‌ها", "لینک ساب"]
    rows = []
    for u in items:
        rows.append([
            u.get("username") or "", _STATUS_FA.get(u.get("status"), u.get("status") or ""),
            svc.get(int(u.get("service_id") or 0), "") if u.get("service_id") else "",
            round((u.get("used") or 0) / C.GB, 2), round((u.get("limit") or 0) / C.GB, 2),
            u.get("days_left") if u.get("unlimited_days") is not True else "نامحدود",
            u.get("expire_text") or "", u.get("note") or "", u.get("rep_note") or "",
            u.get("created_by_rep") or "", "، ".join(u.get("labels") or []), u.get("sub") or "",
        ])
    name = f"users-{sales.tehran_day()}.csv"
    _aud("خروجی CSV کاربران", name, f"{len(rows)} کاربر", "sys")
    return _csv_response(rows, header, name)


@app.get("/api/report/export.csv", dependencies=[Depends(guard)])
async def report_export(day: str = "today", date_from: str = Query("", alias="from", max_length=10),
                        date_to: str = Query("", alias="to", max_length=10)):
    """خروجی CSV فروش‌های بازه (همان داده‌های قابل ویرایشِ گزارش)."""
    d1, d2 = _rep_range(day, date_from, date_to)
    events = await asyncio.to_thread(sales.events_list, d1, d2, 5000)
    header = ["تاریخ", "ساعت", "کاربر", "نوع", "حجم (گیگ)", "مدت (ماه)", "مبلغ (تومان)", "سرویس", "وضعیت"]
    rows = [[e.get("day") or "", e.get("time") or "", e.get("username") or "", e.get("kind_fa") or "",
             e.get("gb") or 0, e.get("months") or 0, e.get("price") or 0, e.get("service") or "",
             "حذف‌شده" if e.get("hidden") else ("ویرایش‌شده" if e.get("edited") else "—")] for e in events]
    name = f"sales-{d1}-{d2}.csv"
    _aud("خروجی CSV گزارش فروش", name, f"{len(rows)} فروش", "sys")
    return _csv_response(rows, header, name)


class TargetReq(BaseModel):
    target: int = Field(ge=0, le=10**12)


@app.get("/api/sales/target", dependencies=[Depends(guard)])
async def sales_target_get():
    """هدف فروش ماه و پیشرفت آن نسبت به فروش ماه شمسیِ جاری."""
    cfg = C.load_config_ro()
    target = int(cfg["sales"].get("target_monthly") or 0)
    income, no_db = 0, False
    try:
        s = await asyncio.to_thread(sales.summary, "month")
        income = int(s.get("income") or 0)
    except Exception:  # noqa: BLE001 — دیتابیس وصل نیست؛ هدف و تقویم ماه همچنان نمایش داده می‌شود
        no_db = True
    month = sales.jmonths(1)[0]
    today = sales.tehran_day()
    days_total = (date.fromisoformat(month["to"]) - date.fromisoformat(month["from"])).days + 1
    days_passed = (date.fromisoformat(today) - date.fromisoformat(month["from"])).days + 1
    days_left = max(0, days_total - days_passed)
    remaining = max(0, target - income)
    return {
        "target": target, "income": income, "remaining": remaining,
        "pct": round(income * 100 / target, 1) if target else 0,
        "month_label": month["label"], "month_from": month["from"], "month_to": month["to"],
        "days_total": days_total, "days_passed": min(days_passed, days_total), "days_left": days_left,
        "pace_pct": round(days_passed * 100 / days_total, 1) if days_total else 0,
        "daily_needed": int(remaining / days_left) if days_left else remaining,
        "no_db": no_db,
    }


@app.post("/api/sales/target", dependencies=[Depends(guard)])
async def sales_target_set(r: TargetReq):
    """تعیین هدف فروش ماه (تومان). صفر یعنی هدفی تعیین نشده."""
    def mut(c):
        c["sales"]["target_monthly"] = int(r.target)
    update_config(mut)
    _aud("تعیین هدف فروش ماه", f"{r.target:,} تومان", "هدف ماهانه", "sys")
    return {"ok": True, "target": int(r.target)}


class EditReq(BaseModel):
    unpaid: bool = False                                             # فقط برای toggle: بعد از فعال‌سازی «واریز نشده» ثبت شود
    unpaid_hours: int | None = Field(default=None, ge=1, le=24 * 365)
    gb: float | None = Field(default=None, ge=0, le=100000)
    days: int | None = Field(default=None, ge=0, le=36500)
    add_gb: float | None = Field(default=None, gt=0, le=100000)     # افزودن حجم به حجم فعلی
    add_days: int | None = Field(default=None, gt=0, le=36500)      # افزودن روز به اعتبار فعلی


class ServiceReq(BaseModel):
    service_id: int


class NoteReq(BaseModel):
    note: str = Field(default="", max_length=500)


class RenewReq(BaseModel):
    template: str | None = None
    reset_usage: bool = True                                         # False = مصرف فعلی حفظ شود
    gb: float | None = Field(default=None, ge=0, le=100000)         # تمدید دلخواه (بدون تمپلت)
    days: int | None = Field(default=None, ge=0, le=36500)
    mode: str | None = Field(default=None, pattern="^(on_hold|active)$")
    unpaid: bool = False                                             # تمدید «واریز نشده»: بعد از مهلت خودکار غیرفعال می‌شود
    unpaid_hours: int | None = Field(default=None, ge=1, le=24 * 365)  # مهلت (ساعت)؛ خالی = مقدار تنظیمات


@app.post("/api/user/{uname}/service", dependencies=[Depends(guard)])
async def user_service(uname: str, r: ServiceReq, api: RebeccaClient = Depends(P)):
    res = await C.set_service(api, uname, r.service_id)
    _aud("تغییر سرویس کاربر", uname, f"سرویس: {r.service_id}")
    return _slim(res, api)


@app.post("/api/user/{uname}/note", dependencies=[Depends(guard)])
async def user_note(uname: str, r: NoteReq, api: RebeccaClient = Depends(P)):
    await C.set_note(api, uname, r.note.strip())
    _aud("تغییر یادداشت کاربر", uname, r.note.strip()[:200])
    return _slim(await api.request("GET", api.upath(uname)), api)


@app.post("/api/user/{uname}/renew", dependencies=[Depends(guard)])
async def user_renew(uname: str, r: RenewReq, api: RebeccaClient = Depends(P)):
    if r.template:
        tpl = load_config()["templates"].get(r.template)
        if not tpl:
            raise HTTPException(404, "تمپلت پیدا نشد.")
        tpl = dict(tpl)
    elif r.gb is not None and r.days is not None:
        tpl = {"gb": r.gb, "days": r.days, "mode": r.mode or "active"}
    else:
        raise HTTPException(400, "تمپلت یا حجم و روز را مشخص کنید.")
    await C.renew_user(api, uname, tpl, reset_usage=r.reset_usage)
    res = await api.request("GET", api.upath(uname))
    if r.unpaid:                                                      # واریز نشده ← شمارش معکوس غیرفعال‌سازی
        await asyncio.to_thread(C.unpaid_mark, api.pid, uname, r.unpaid_hours)
    else:                                                             # تمدید عادی ← هر علامت «واریز نشده»ی قبلی پاک می‌شود
        await asyncio.to_thread(C.unpaid_clear, api.pid, uname)
    if not r.reset_usage:      # بدون ریست در دیتابیس ربکا ردی نمی‌ماند؛ برای گزارش فروش خودمان ثبت می‌کنیم
        try:
            await asyncio.to_thread(sales.record_attach, uname, res.get("service_id"), tpl.get("gb"), int(tpl.get("days") or 0))
        except Exception:  # noqa: BLE001
            log.exception("record_attach")
    _aud("تمدید کاربر", uname, f"پنل: {api.name}؛ حجم: {tpl.get('gb') or 'نامحدود'} گیگ؛ مدت: {tpl.get('days') or 'نامحدود'} روز؛ "
         + ("با ریست مصرف" if r.reset_usage else "بدون ریست مصرف") + ("؛ واریز نشده" if r.unpaid else ""))
    return _slim(res, api)


class SaveReq(BaseModel):
    gb: float | None = Field(default=None, ge=0, le=100000)
    days: int | None = Field(default=None, ge=0, le=36500)
    service_id: int | None = None
    note: str | None = Field(default=None, max_length=500)


class PlanItem(BaseModel):
    idx: int | None = Field(default=None, ge=0, le=50)
    gb: float = Field(default=0, ge=0, le=100000)
    days: int = Field(default=0, ge=0, le=36500)
    add_remaining: bool = False


class NextPlansReq(BaseModel):
    plans: list[PlanItem] = Field(default_factory=list, max_length=10)
    mode: str | None = Field(default=None, pattern="^(duration|chain)$")      # خالی = تنظیم next_plan_mode


@app.post("/api/user/{uname}/save", dependencies=[Depends(guard)])
async def user_save(uname: str, r: SaveReq, api: RebeccaClient = Depends(P)):
    await C.apply_user_save(api, uname, r.gb, r.days, r.service_id, r.note)
    _aud("ویرایش کاربر", uname, f"حجم: {r.gb}؛ روز: {r.days}؛ سرویس: {r.service_id}؛ یادداشت: {'تغییر کرد' if r.note is not None else '-'}")
    return _slim(await api.request("GET", api.upath(uname)), api)


@app.post("/api/user/{uname}/next-plans", dependencies=[Depends(guard)])
async def user_next_plans(uname: str, r: NextPlansReq, api: RebeccaClient = Depends(P)):
    res = await C.set_next_plans(api, uname, [p.model_dump() for p in r.plans], r.mode)
    for pl in r.plans:                      # هر پلنِ تازه‌اضافه‌شده همان روز در فروش ثبت می‌شود
        if pl.idx is None and pl.gb > 0:
            try:
                await asyncio.to_thread(sales.record_attach, uname, res.get("service_id"), pl.gb, pl.days, None, "next")
            except Exception:  # noqa: BLE001
                log.exception("record next plan")
            await asyncio.to_thread(C.hist_add_many, [{"pid": api.pid, "u": uname, "k": "next", "gb": pl.gb, "days": pl.days}])
    _aud("پلن بعدی کاربر", uname, f"تعداد پلن‌های صف: {len(r.plans)}")
    return _slim(res, api)


class UnpaidReq(BaseModel):
    hours: int | None = Field(default=None, ge=1, le=24 * 365)       # خالی = مهلت پیش‌فرض تنظیمات


@app.post("/api/user/{uname}/unpaid", dependencies=[Depends(guard)])
async def user_unpaid(uname: str, r: UnpaidReq | None = None, api: RebeccaClient = Depends(P)):
    """هر زمان: کاربر را «واریز نشده» می‌کند؛ بعد از مهلت اگر «واریز شد» نخورد خودکار غیرفعال می‌شود."""
    cur = await api.request("GET", api.upath(uname))
    if cur.get("status") == "disabled":
        raise HTTPException(400, "کاربر غیرفعال است؛ «واریز نشده» برای کاربر فعال/در انتظار معنی دارد (موقع فعال‌سازی هم می‌توانید بزنید).")
    await asyncio.to_thread(C.unpaid_mark, api.pid, uname, r.hours if r else None)
    _aud("ثبت واریز نشده برای کاربر", uname, f"مهلت تا غیرفعال‌سازی: {r.hours if r and r.hours else load_config()['unpaid']['hours']} ساعت")
    return _slim(await api.request("GET", api.upath(uname)), api)


@app.post("/api/user/{uname}/paid", dependencies=[Depends(guard)])
async def user_paid(uname: str, api: RebeccaClient = Depends(P)):
    """«واریز شد»: شمارش معکوس غیرفعال‌سازی لغو می‌شود."""
    await asyncio.to_thread(C.unpaid_clear, api.pid, uname)
    _aud("ثبت واریز مشتری", uname, "واریز شد")
    return _slim(await api.request("GET", api.upath(uname)), api)


@app.post("/api/user/{uname}/undo", dependencies=[Depends(guard)])
async def user_undo(uname: str, api: RebeccaClient = Depends(P)):
    """برگشت آخرین تمدید/ریست: حجم باقی‌مانده، مدت/انقضا، وضعیت و پلن‌های بعدی مثل قبل می‌شود و همان تمدید از گزارش فروش حذف می‌شود."""
    after, snap, warns = await C.undo_restore(api, uname)
    await asyncio.to_thread(C.unpaid_clear, api.pid, uname)
    try:                         # تمدید/ریست/پیوستِ ثبت‌شده از لحظه‌ی عکس‌برداری تا حالا، از فروش حذف شود
        await asyncio.to_thread(sales.ovr_add_span, uname, float(snap["ts"]) - 120, time.time() + 60)
    except Exception:  # noqa: BLE001
        log.exception("undo sales span")
        warns.append("حذف از گزارش فروش انجام نشد؛ از «ویرایش فروش‌ها» دستی حذف کنید.")
    _aud("برگشت تمدید/ریست کاربر", uname, "به وضعیت قبل از آخرین تمدید/ریست برگشت")
    return {"user": _slim(after, api), "warnings": warns}


def _aud(action: str, target: str = "", details: str = "", cat: str = "user") -> None:
    """ثبت یک تغییر ادمین وب‌پنل در لاگ فعالیت (هیچ‌وقت خطا نمی‌دهد)."""
    _audit("ادمین وب‌پنل", action, target, details, cat=cat)


def _created_ts(raw: dict) -> float:
    """اگر پنل تاریخ ساخت را در خود کاربر برگرداند (created_at) آن را به timestamp تبدیل می‌کند؛ وگرنه ۰."""
    v = (raw or {}).get("created_at")
    try:
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
        if isinstance(v, str) and v.strip():
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return 0.0


async def _history_for(api, uname: str) -> list[dict]:
    raw = {}
    try:
        raw = await api.request("GET", api.upath(uname))
    except Exception:  # noqa: BLE001
        pass
    return await asyncio.to_thread(sales.user_history, getattr(api, "pid", ""), uname, _created_ts(raw))


@app.get("/api/user/{uname}/history", dependencies=[Depends(guard)])
async def user_history(uname: str, api: RebeccaClient = Depends(P)):
    """تاریخچه‌ی ساخت و تمدید یک کاربر (تاریخ شمسی)؛ فقط‌خواندنی."""
    return {"items": await _history_for(api, uname)}


@app.post("/api/user/{uname}/{action}", dependencies=[Depends(guard)])
async def user_action(uname: str, action: str, body: EditReq | None = None, api: RebeccaClient = Depends(P)):
    p = api.upath(uname)
    if action == "reset":
        try:                     # یک GET سبک برای نقطه‌ی برگشت؛ اگر ناموفق بود ریست بدون آن انجام می‌شود
            await asyncio.to_thread(C.undo_snapshot, api.pid, uname, await api.request("GET", p), "reset")
        except Exception:  # noqa: BLE001
            log.warning("undo snapshot before reset failed")
        await api.request("POST", p + "/reset")
        _aud("ریست مصرف کاربر", uname)
        return {"ok": True}
    if action == "revoke":
        res = await api.request("POST", p + "/revoke_sub")
        _aud("تغییر لینک اشتراک کاربر", uname, "لینک قبلی از کار افتاد")
        return _slim(res, api)
    if action == "toggle":
        cur = await api.request("GET", p)
        new = "active" if cur.get("status") == "disabled" else "disabled"
        res = await api.request("PUT", p, json={"status": new})
        b = body or EditReq()
        if new == "active" and b.unpaid:                       # فعال‌سازی «واریز نشده» ← شمارش معکوس غیرفعال‌سازی
            await asyncio.to_thread(C.unpaid_mark, api.pid, uname, b.unpaid_hours)
        else:                                                  # فعال‌سازی عادی یا غیرفعال‌سازی ← علامت قبلی پاک شود
            await asyncio.to_thread(C.unpaid_clear, api.pid, uname)
        _aud("فعال‌سازی کاربر" if new == "active" else "غیرفعال‌سازی کاربر", uname,
             f"واریز نشده: {b.unpaid_hours or load_config()['unpaid']['hours']} ساعت" if (new == "active" and b.unpaid) else "")
        return _slim(res, api)
    if action == "edit":
        b = body or EditReq()
        before = await api.request("GET", p) if b.add_gb else None
        res = await C.apply_user_edit(api, uname, b.gb, b.days, b.add_gb, b.add_days)
        if before is not None and int(res.get("data_limit") or 0) > int(before.get("data_limit") or 0):   # فقط وقتی حجم واقعاً اضافه شد
            try:
                await asyncio.to_thread(sales.record_attach, uname, res.get("service_id"), b.add_gb, b.add_days or 0)
            except Exception:  # noqa: BLE001
                log.exception("record_attach")
            await asyncio.to_thread(C.hist_add_many, [{"pid": api.pid, "u": uname, "k": "attach", "gb": b.add_gb, "days": b.add_days or 0}])
        _aud("ویرایش کاربر", uname, f"حجم جدید: {b.gb}؛ روز جدید: {b.days}؛ افزودن حجم: {b.add_gb}؛ افزودن روز: {b.add_days}")
        return _slim(res, api)
    if action == "delete":
        # حذف کاربر فقط دستی و تکی توسط ادمین؛ قبل از حذف وضعیت کاربر در لاگ ثبت می‌شود
        try:
            before = await api.request("GET", p)
        except Exception:  # noqa: BLE001
            before = {}
        await api.request("DELETE", p)
        await asyncio.to_thread(C.unpaid_clear, api.pid, uname)
        owner = (load_config().get("rep_users", {}).get(api.pid, {}) or {}).get(uname)
        owner_name = load_config().get("reps", {}).get(owner, {}).get("name") if owner else ""
        _aud("حذف کاربر (دستی)", uname, f"پنل: {api.name}؛ {C.user_brief(before)}" + (f"؛ نماینده: {owner_name}" if owner_name else ""), "del")
        return {"ok": True}
    raise HTTPException(404, "عملیات ناشناخته")


@app.post("/api/cleanup", dependencies=[Depends(guard)])
async def cleanup(dry: bool = True, api: RebeccaClient = Depends(P)):
    """غیرفعال: پاکسازی/حذف دسته‌ای برداشته شد؛ حذف کاربر فقط دستی و تکی (از کارت کاربر) انجام می‌شود."""
    raise HTTPException(410, "پاکسازی دسته‌ای حذف شده است؛ حذف کاربر فقط دستی و تکی از کارت کاربر ممکن است.")


@app.post("/api/core/restart", dependencies=[Depends(guard)])
async def core_restart(api: RebeccaClient = Depends(P)):
    await api.request("POST", "/api/core/restart")
    return {"ok": True}


# ───────────────────────────── تمپلت‌ها ─────────────────────────────
class TplReq(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    old_name: str | None = None
    gb: float = Field(ge=0, le=100000)
    days: int = Field(ge=0, le=36500)
    mode: str = Field(pattern="^(on_hold|active)$")
    kind: str = Field(default="single", pattern="^(single|group)$")
    price: int = Field(default=0, ge=0, le=10 ** 10)             # قیمت فروش به نماینده‌ها (تومان)


@app.post("/api/templates", dependencies=[Depends(guard)])
async def tpl_save(r: TplReq):
    gb = int(r.gb) if float(r.gb).is_integer() else r.gb

    def mut(c):
        old = r.old_name or r.name
        if r.old_name is None and r.name in c["templates"]:
            raise ValueError("نام تمپلت تکراری است.")
        if r.name != old and r.name in c["templates"]:
            raise ValueError("نام تمپلت تکراری است.")
        items = [(r.name if k == old else k, v) for k, v in c["templates"].items()]
        d = dict(items)
        d[r.name] = {"gb": gb, "days": r.days, "mode": r.mode, "kind": r.kind, "price": r.price}
        c["templates"] = d
        C.rename_template_refs(c, old, r.name)                         # نماینده‌ها، پلن‌های فروشگاه، تست رایگان و سفارش‌های باز
        if c["active_template"] == old or c["active_template"] not in d:
            c["active_template"] = r.name
        if c.get("active_group_template") == r.name:
            c["active_group_template"] = r.name if r.kind == "group" else ""
    update_config(mut)
    _aud("ذخیره تمپلت", r.name, f"حجم: {gb}؛ روز: {r.days}؛ حالت: {r.mode}؛ نوع: {r.kind}؛ قیمت: {r.price}", "sys")
    return {"ok": True}


class NameReq(BaseModel):
    name: str


def _reorder_templates(templates: dict, names: list) -> dict:
    """نام‌های names اول و به همان ترتیب؛ بقیه‌ی تمپلت‌ها با ترتیب قبلی‌شان بعد از آن‌ها. نام ناشناس یا تکراری نادیده گرفته می‌شود
    و هیچ تمپلتی هرگز گم نمی‌شود (حتی اگر لیست ناقص بیاید)."""
    first = [n for n in dict.fromkeys(names) if n in templates]
    taken = set(first)
    return {n: templates[n] for n in first + [n for n in templates if n not in taken]}


class TplOrderReq(BaseModel):
    names: list[str] = Field(max_length=500)


@app.post("/api/templates/order", dependencies=[Depends(guard)])
async def tpl_order(r: TplOrderReq):
    """ترتیب نمایش تمپلت‌ها؛ هم در پنل ادمین و هم در پنل همه‌ی نماینده‌ها اعمال می‌شود."""
    def mut(c):
        c["templates"] = _reorder_templates(c["templates"], r.names)
    update_config(mut)
    order = list(load_config()["templates"])
    _aud("ترتیب تمپلت‌ها", "", "؛ ".join(order)[:300], "sys")
    return {"ok": True, "order": order}


@app.post("/api/templates/active", dependencies=[Depends(guard)])
async def tpl_active(r: NameReq):
    def mut(c):
        if r.name not in c["templates"]:
            raise ValueError("تمپلت پیدا نشد.")
        if c["templates"][r.name].get("kind") == "group":
            c["active_group_template"] = r.name
        else:
            c["active_template"] = r.name
    update_config(mut)
    _aud("فعال‌سازی تمپلت", r.name, "", "sys")
    return {"ok": True}


@app.post("/api/templates/delete", dependencies=[Depends(guard)])
async def tpl_delete(r: NameReq):
    def mut(c):
        if len(c["templates"]) <= 1:
            raise ValueError("حداقل یک تمپلت باید باقی بماند.")
        c["templates"].pop(r.name, None)
    update_config(mut)
    _aud("حذف تمپلت", r.name, "", "sys")
    return {"ok": True}


# ───────────────────────────── تنظیمات ─────────────────────────────
def _mask(tok: str) -> str:
    return "" if not tok else tok[:5] + "…" + tok[-4:]


@app.get("/api/settings", dependencies=[Depends(guard)])
async def settings_get():
    c = C.load_config_ro()
    panels = [{"id": p["id"], "name": p["name"], "panel_url": p["panel_url"], "sub_url": p["sub_url"], "username": p["username"],
               "has_password": bool(p["password"]), "verify_ssl": p["verify_ssl"]} for p in c["panels"]]
    return {"panels": panels, "active_panel": c["active_panel"], "bot_token": _mask(c["bot_token"]),
            "admin_ids": c["admin_ids"], "web_user": c["web"].get("user", "admin"), "web_port": c["web_port"],
            "backup_enabled": c["backup"]["enabled"], "backup_interval": c["backup"]["interval_min"], "backup_has_password": bool(c["backup"].get("password")), "backup_live": c["backup"].get("live", False), "backup_live_chat": c["backup"].get("live_chat", ""), "backup_bot_id": (c["backup"].get("bot_token") or "").split(":")[0], "default_prefix": c["default_prefix"],
            "unpaid_hours": c["unpaid"]["hours"], "unpaid_count": sum(len(m) for m in c["unpaid"]["pending"].values()),
            "smart_alerts": c.get("smart_alerts", {}), "audit_count": len(c.get("audit_log", [])), "totp": C.totp_enabled()}


class SettingsReq(BaseModel):
    bot_token: str | None = None
    admin_ids: str | None = None
    web_password: str | None = Field(default=None, min_length=8, max_length=128)
    default_prefix: str | None = Field(default=None, max_length=28)       # اسم پیش‌فرض کاربر جدید (مثلاً MS_)
    unpaid_hours: int | None = Field(default=None, ge=1, le=24 * 365)     # مهلت غیرفعال‌سازی خودکارِ «واریز نشده» (ساعت)
    alert_low_rep_wallet: bool | None = None
    alert_panel_down: bool | None = None
    alert_backup_failed: bool | None = None
    alert_topup_request: bool | None = None
    alert_low_wallet_threshold: int | None = Field(default=None, ge=0, le=10**10)
    current_password: str | None = Field(default=None, max_length=256)     # برای تغییر رمز وب‌پنل
    code: str = Field(default="", max_length=64)                            # کد 2FA برای تغییرهای حساس


@app.post("/api/settings", dependencies=[Depends(guard)])
async def settings_save(r: SettingsReq, request: Request):
    restart_bot = False
    cur = load_config()
    new_ids = None if r.admin_ids is None else sorted(int(x) for x in r.admin_ids.replace("،", ",").replace(" ", ",").split(",") if x.strip().lstrip("-").isdigit())
    sensitive = bool(r.web_password) or bool(r.bot_token and "…" not in r.bot_token and r.bot_token.strip() != cur["bot_token"]) \
        or (new_ids is not None and new_ids != sorted(cur["admin_ids"]))
    if r.web_password:                                   # با نشستِ دزدیده‌شده نباید بشود رمز را عوض و صاحب را بیرون کرد
        await _pw_gate(request, r.current_password or "")
    if sensitive:                                        # توکن ربات / ادمین‌ها / رمز = مسیر تصاحب پنل و دریافت هشدارها
        await _gate_code(request, r.code, None, "تغییر رمز وب‌پنل، توکن ربات یا ادمین‌ها", always=True)
        _audit("ادمین وب‌پنل", "تغییر تنظیمات حساس", "", ", ".join(k for k, v in (("رمز وب‌پنل", r.web_password), ("توکن ربات", r.bot_token and "…" not in r.bot_token), ("ادمین‌ها", new_ids is not None and new_ids != sorted(cur["admin_ids"]))) if v))

    if sensitive:
        try:
            _what = ", ".join(k for k, v in (("رمز وب‌پنل", r.web_password), ("توکن ربات", r.bot_token and "…" not in r.bot_token),
                                             ("ادمین‌ها", new_ids is not None and new_ids != sorted(cur["admin_ids"]))) if v)
            await _notify_admins(cur, f"🔐 <b>تغییر تنظیمات حساس وب‌پنل</b>\nمورد: {C.esc(_what)}\nIP: <code>{C.esc(_client_ip(request))}</code>\nاگر خودتان نبودید فوراً اقدام کنید.")
        except Exception:  # noqa: BLE001
            log.exception("notify sensitive settings")

    def mut(c):
        nonlocal restart_bot
        if r.bot_token and "…" not in r.bot_token and r.bot_token.strip() != c["bot_token"]:
            if ":" not in r.bot_token:
                raise ValueError("فرمت توکن ربات صحیح نیست.")
            c["bot_token"] = r.bot_token.strip()
            restart_bot = True
        if r.admin_ids is not None:
            c["admin_ids"] = [int(x) for x in r.admin_ids.replace("،", ",").replace(" ", ",").split(",") if x.strip().lstrip("-").isdigit()]
        if r.web_password:
            c["web"].update(C.hash_password(r.web_password))
        if r.default_prefix is not None:
            pre = r.default_prefix.strip()
            if not re.fullmatch(r"[A-Za-z0-9_]{1,28}", pre):
                raise ValueError("اسم پیش‌فرض: ۱ تا ۲۸ حرف انگلیسی، عدد یا _ (مثلاً MS_)")
            c["default_prefix"] = pre
        if r.unpaid_hours is not None:
            c["unpaid"]["hours"] = r.unpaid_hours
        alerts = c.setdefault("smart_alerts", {})
        for field, key in ((r.alert_low_rep_wallet, "low_rep_wallet"), (r.alert_panel_down, "panel_down"),
                           (r.alert_backup_failed, "backup_failed"), (r.alert_topup_request, "topup_request")):
            if field is not None:
                alerts[key] = field
        if r.alert_low_wallet_threshold is not None:
            alerts["low_wallet_threshold"] = r.alert_low_wallet_threshold
    update_config(mut)
    if r.web_password:
        try:
            _sessions.revoke_all()                         # با عوض شدن رمز، همه‌ی نشست‌های قبلی (حتی دزدیده‌شده) باطل می‌شوند
        except Exception:  # noqa: BLE001
            log.exception("revoke sessions on password change")
    if restart_bot:
        try:
            proc = await asyncio.create_subprocess_exec("systemctl", "restart", "rebecca-bot")
            asyncio.create_task(proc.wait())
        except Exception:  # noqa: BLE001
            log.warning("ریستارت خودکار ربات ممکن نشد")
    return {"ok": True, "bot_restarted": restart_bot}


def _audit_filtered(cfg: dict, cat: str, q: str) -> list[dict]:
    names = {i: (r.get("label") or r.get("name") or i) for i, r in cfg.get("reps", {}).items()}
    q = q.strip().lower()
    out = []
    for x in reversed(cfg.get("audit_log", [])):                   # جدیدترین اول
        c = C.audit_category(x)
        if cat not in ("", "all") and c != cat:
            continue
        item = {**x, "cat": c, "target_name": names.get(str(x.get("target")), "")}
        if q and q not in " ".join(str(item.get(k, "")) for k in ("action", "target", "target_name", "actor", "details")).lower():
            continue
        out.append(item)
    return out


@app.get("/api/audit", dependencies=[Depends(guard)])
async def audit_get(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0, le=100000), cat: str = Query("all", max_length=10), q: str = Query("", max_length=80)):
    items = _audit_filtered(C.load_config_ro(), cat, q)
    return {"items": items[offset:offset + limit], "total": len(items)}


@app.get("/api/audit/export", dependencies=[Depends(guard)])
async def audit_export(cat: str = Query("all", max_length=10), q: str = Query("", max_length=80)):
    """دانلود لاگ به‌صورت CSV (با BOM تا در اکسل فارسی درست باز شود)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["زمان (تهران)", "دسته", "عملیات", "هدف", "انجام‌دهنده", "مبلغ (تومان)", "موجودی بعد", "توضیح"])
    for x in _audit_filtered(load_config(), cat, q):
        t = sales.datetime.fromtimestamp(int(x.get("ts") or 0), sales.TEHRAN).strftime("%Y-%m-%d %H:%M:%S")
        def safe(v):                                               # جلوگیری از تزریق فرمول در اکسل
            v = str(v if v is not None else "")
            return "'" + v if v[:1] in ("=", "+", "-", "@") else v
        w.writerow([t, {"wallet": "کیف پول", "rep": "نماینده", "user": "کاربر", "del": "حذف", "sys": "سیستم"}.get(x["cat"], x["cat"]), safe(x.get("action")), safe(x.get("target_name") or x.get("target")), safe(x.get("actor")), x.get("amt", ""), x.get("bal", ""), safe(x.get("details"))])
    return Response(("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="rebecca-audit-{sales.tehran_day()}.csv"'})


_STARTED = time.time()
_LV = {"ok": 0, "warn": 1, "bad": 2}


def _fmt_dur(sec: float) -> str:
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    return (f"{d} روز " if d else "") + (f"{h} ساعت " if h else "") + f"{m} دقیقه"


async def _service_active(name: str) -> str | None:
    try:
        proc = await asyncio.create_subprocess_exec("systemctl", "is-active", name, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 4)
        return out.decode().strip()
    except Exception:  # noqa: BLE001
        return None


@app.get("/api/health", dependencies=[Depends(guard)])
async def health(request: Request):
    """وضعیت سلامت: پنل‌ها، دیتابیس، ربات، دیسک، بکاپ، کیف پول و امنیت ورود؛ هر مورد ok / warn / bad."""
    import shutil
    import stat
    cfg = C.load_config_ro()
    items: list[dict] = []

    def add(key: str, title: str, level: str, text: str):
        items.append({"key": key, "title": title, "level": level, "text": text})

    async def chk_panel(p: dict):
        t0 = time.time()
        try:
            api = get_api(p["id"])
            if not api.is_configured():
                return p, "bad", "تنظیمات پنل ناقص است"
            svcs = await asyncio.wait_for(api.list_services(True), 12)
            ms = int((time.time() - t0) * 1000)
            return p, ("ok" if svcs else "warn"), (f"متصل · {ms} میلی‌ثانیه" if svcs else "متصل شد ولی سرویسی برنگشت")
        except Exception as e:  # noqa: BLE001
            return p, "bad", f"قطع: {str(e)[:100] or type(e).__name__}"

    async def chk_db():
        if not (cfg["sales"].get("db") or {}).get("name"):
            return "warn", "دیتابیس فروش تنظیم نشده"
        try:
            ms = await asyncio.wait_for(asyncio.to_thread(sales.db_ping), 12)
            return "ok", f"متصل · {ms} میلی‌ثانیه"
        except Exception as e:  # noqa: BLE001
            return "bad", f"قطع: {str(e)[:100] or type(e).__name__}"

    panel_res, db_res, bot_st = await asyncio.gather(
        asyncio.gather(*[chk_panel(p) for p in cfg["panels"]]), chk_db(), _service_active("rebecca-bot"))
    if not cfg["panels"]:
        add("panel", "پنل ربکا", "bad", "هیچ پنلی تنظیم نشده")
    for p, lv, tx in panel_res:
        add("panel", f"پنل «{p.get('name') or p['id']}»", lv, tx)
    for p in cfg["panels"]:
        if not p.get("verify_ssl") and C.default_verify_ssl(p.get("panel_url", "")):
            add("ssl", f"گواهی پنل «{p.get('name') or p['id']}»", "warn",
                "بررسی گواهی SSL خاموش است ولی آدرس پنل دامنه‌ی https است؛ اگر گواهی معتبر دارد در تنظیمات پنل روشنش کنید (رمز ادمین پنل در برابر حمله‌ی MITM محافظت می‌شود)")
    add("db", "دیتابیس فروش", *db_res)
    if bot_st is None:
        add("bot", "سرویس ربات", "warn", "وضعیت قابل بررسی نیست (systemctl در دسترس نیست)")
    else:
        add("bot", "سرویس ربات تلگرام", "ok" if bot_st == "active" else "bad", "در حال اجرا" if bot_st == "active" else f"وضعیت: {bot_st} ← rebecca-bot restart")
    add("tg", "اعلان تلگرام", "ok" if (cfg["bot_token"] and cfg["admin_ids"]) else "warn",
        f"{len(cfg['admin_ids'])} ادمین دریافت‌کننده" if (cfg["bot_token"] and cfg["admin_ids"]) else "توکن یا شناسه‌ی ادمین تنظیم نشده؛ هشدارها نمی‌رسند")

    try:
        du = shutil.disk_usage(os.path.dirname(C.CONFIG_FILE) or ".")
        pct = du.free * 100 // du.total
        add("disk", "فضای دیسک", "ok" if pct >= 15 else ("warn" if pct >= 7 else "bad"), f"{du.free / 2**30:.1f} گیگ آزاد ({pct}٪)")
    except OSError:
        add("disk", "فضای دیسک", "warn", "قابل بررسی نیست")
    try:
        st = os.stat(C.DB_FILE)
        mode = stat.S_IMODE(st.st_mode)
        add("cfgfile", "پایگاه داده", "ok" if mode & 0o077 == 0 else "warn",
            f"{st.st_size / 1024:.0f} کیلوبایت · دسترسی {oct(mode)[2:]}" + ("" if mode & 0o077 == 0 else " ← باید 600 باشد: chmod 600 rebecca.db"))
    except OSError:
        add("cfgfile", "پایگاه داده", "bad", "فایل پیدا نشد")

    bk = cfg["backup"]
    bst = sales.backup_state_info()
    last = float(bst.get("last_ok") or 0)
    berr = str(bst.get("last_err") or "")
    iv = int(bk.get("interval_min") or 1440)
    if not bk.get("enabled"):
        add("backup", "بکاپ خودکار", "warn", "خاموش است؛ بدون بکاپ، خرابیِ دیسک یعنی از دست رفتن موجودی‌ها")
    elif not last:
        if berr:
            add("backup", "بکاپ خودکار", "bad", "هنوز بکاپ موفقی ثبت نشده؛ آخرین خطا: " + berr)
        else:
            add("backup", "بکاپ خودکار", "warn", "روشن است ولی هنوز بکاپ موفقی ثبت نشده (اگر ربات روشن باشد تا چند ثانیه‌ی دیگر اولین بکاپ ارسال می‌شود)")
    else:
        age = time.time() - last
        lim = 26 * 3600
        late = age > lim and (iv >= 1440)
        lvl = "bad" if late else ("warn" if age > lim else "ok")
        det = f"{_fmt_dur(age)} پیش ارسال شد" + ("" if age <= lim else (" ← بکاپ روزانه عقب افتاده؛ تلگرام/ربات را بررسی کنید" if iv >= 1440 else " (در بازه‌های کوتاه فقط با تغییر تنظیمات بکاپ می‌آید؛ اگر تغییری نبوده طبیعی است)"))
        if berr:
            lvl, det = ("bad" if lvl == "bad" else "warn"), det + " · خطا: " + berr
        add("backup", "آخرین بکاپ", lvl, det)

    pend = [t for t in cfg["wallet_tx"] if t["state"] == "pending" and t["kind"] == "purchase"]
    stale = [t for t in pend if time.time() - t["ts"] > 600]
    tops = sum(1 for t in cfg["topups"] if t.get("status") == "pending")
    neg = [r for r in cfg["reps"].values() if r["balance"] < 0]
    lv = "bad" if (stale or neg) else ("warn" if (pend or tops) else "ok")
    bits = [f"موجودی کل نماینده‌ها {sum(r['balance'] for r in cfg['reps'].values()):,} تومان"]
    if tops:
        bits.append(f"{tops} درخواست افزایش موجودی منتظر تأیید")
    if pend:
        bits.append(f"{len(pend)} خرید در حال انجام" + (f" ({len(stale)} مورد بیش از ۱۰ دقیقه — بررسی کنید)" if stale else ""))
    if neg:
        bits.append("موجودی منفی دارد!")
    add("wallet", "کیف پول نماینده‌ها", lv, " · ".join(bits))

    try:
        rc = ops.reconcile(cfg, ops.recon_load_state().get("snap"))
        rs = ops.recon_summary(rc)
        add("recon", "تطابق مالی کیف پول‌ها", rs["level"],
            "موجودی همه‌ی نماینده‌ها با تراکنش‌ها می‌خواند" if rs["ok"] else f"{rs['count']} اختلاف پیدا شد: " + "؛ ".join(f"{i['name']} ({i['text']})" for i in rs["issues"][:3]))
    except Exception:  # noqa: BLE001
        log.exception("health recon")

    try:
        lc, ac = await asyncio.to_thread(C.ledger_check, cfg), await asyncio.to_thread(C._auditlog.verify)
        bad = [t for t, x in (("دفتر کل", lc), ("لاگ فعالیت", ac)) if not x["ok"]]
        add("chain", "دفتر ضد دست‌کاری", "bad" if bad or lc["mismatch"] else "ok",
            f"زنجیره‌ی {' و '.join(bad)} شکسته است؛ داده بیرون از برنامه تغییر کرده" if bad else
            f"{len(lc['mismatch'])} موجودی با دفتر کل نمی‌خواند" if lc["mismatch"] else f"{lc['count']} رکورد مالی و {ac['count']} رویداد، سالم")
    except Exception:  # noqa: BLE001
        log.exception("health chain")
    if cfg["pause"]["shop"] or cfg["pause"]["rep"]:
        add("pause", "فروش", "warn", "متوقف است: " + " و ".join(t for k, t in (("shop", "فروشگاه"), ("rep", "نماینده‌ها")) if cfg["pause"][k]))

    now = time.time()
    fails = sum(1 for x in cfg.get("login_log", []) if not x.get("ok") and now - float(x.get("ts") or 0) < 86400)
    add("2fa", "ورود دومرحله‌ای", "ok" if C.totp_enabled() else "warn", "روشن است" if C.totp_enabled() else "خاموش است؛ برای محافظت از کیف پول در «امنیت ورود» روشنش کنید")
    add("https", "اتصال امن", "ok" if _is_https(request) else "warn", "HTTPS فعال" if _is_https(request) else "HTTP ساده؛ رمز و کوکی بدون رمزنگاری می‌رود (SSL را فعال کنید)")
    add("fails", "تلاش‌های ناموفق ورود (۲۴ ساعت)", "ok" if fails < 10 else ("warn" if fails < 30 else "bad"), f"{fails} مورد")

    overall = max((i["level"] for i in items), key=lambda x: _LV[x])
    return {"overall": overall, "items": items, "uptime": _fmt_dur(time.time() - _STARTED), "ts": time.time()}


# ───────────────────────────── SSL و پورت وب‌پنل ─────────────────────────────
def _panel_domain(cfg) -> str:
    p = get_panel(cfg, cfg["active_panel"]) or (cfg["panels"][0] if cfg["panels"] else None)
    return tlsutil._domain_of(p["panel_url"]) if p else ""


def _web_url(scheme: str, host: str, port: int) -> str:
    return f"{scheme}://{host}" + ("" if (scheme, port) in (("https", 443), ("http", 80)) else f":{port}")


@app.get("/api/ssl", dependencies=[Depends(guard)])
async def ssl_get(request: Request):
    c = C.load_config_ro()
    ss = c["ssl"]
    info = await asyncio.to_thread(tlsutil.cert_info, ss["cert"]) if ss["cert"] else {}
    return {"enabled": ss["enabled"], "active": os.environ.get("REBECCA_SSL_ACTIVE") == "1", "cert": ss["cert"], "key": ss["key"],
            "domain": ss["domain"] or _panel_domain(c), "error": ss["error"], "port": c["web_port"],
            "info": info, "scheme": request.url.scheme,
            "launcher": os.environ.get("REBECCA_LAUNCHER", "")}


@app.post("/api/ssl/detect", dependencies=[Depends(guard)])
async def ssl_detect():
    c = load_config()
    items = await asyncio.to_thread(tlsutil.detect, (get_panel(c, c["active_panel"]) or {}).get("panel_url", ""))
    return {"items": items}


def _ensure_port_free(port: int) -> None:
    """اگر پورت روی سرور اشغال باشد خطا می‌دهد (برای پورت فعلیِ خود وب‌پنل صدا زده نشود)."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        try:
            sk.bind(("0.0.0.0", port))
        except OSError:
            raise ValueError(f"پورت {port} روی سرور در حال استفاده است؛ پورت دیگری بدهید.")


class SslReq(BaseModel):
    enabled: bool
    cert: str = Field(default="", max_length=500)
    key: str = Field(default="", max_length=500)
    domain: str = Field(default="", max_length=253)
    port: int = Field(default=8686, ge=1, le=65535)


@app.post("/api/ssl", dependencies=[Depends(guard)])
async def ssl_save(r: SslReq, request: Request):
    cert, key, domain = r.cert.strip(), r.key.strip(), r.domain.strip().lower()
    if domain and not re.fullmatch(r"[a-z0-9.-]{1,253}", domain):
        raise ValueError("دامنه نامعتبر است.")
    if r.enabled:
        err = await asyncio.to_thread(tlsutil.check_pair, cert, key)
        if err:
            raise ValueError(err)
    old = load_config()
    if r.port != old["web_port"]:
        _ensure_port_free(r.port)
    changed = (old["ssl"]["enabled"], old["ssl"]["cert"], old["ssl"]["key"], old["web_port"]) != (r.enabled, cert, key, r.port)

    def mut(c):
        c["ssl"].update(enabled=r.enabled, cert=cert, key=key, domain=domain, error="")
        c["web_port"] = r.port
    cfg = update_config(mut)
    host = (domain or _panel_domain(cfg)) if r.enabled else (request.url.hostname or "")
    url = _web_url("https" if r.enabled else "http", host or request.url.hostname or "", r.port)
    _aud("تغییر SSL و پورت وب‌پنل", "", f"SSL: {'روشن' if r.enabled else 'خاموش'}؛ پورت: {r.port}؛ دامنه: {domain or '-'}", "sys")
    if changed:
        t = asyncio.create_task(_restart_self())
        _bg.add(t)
        t.add_done_callback(_bg.discard)
    return {"ok": True, "restart": changed, "url": url}


class PortReq(BaseModel):
    port: int = Field(ge=1, le=65535)


@app.post("/api/port", dependencies=[Depends(guard)])
async def port_save(r: PortReq, request: Request):
    """فقط پورت وب‌پنل را عوض می‌کند (SSL و دامنه دست نمی‌خورند)؛ وب‌پنل ریستارت می‌شود و آدرس جدید برگردانده می‌شود."""
    old = load_config()
    if r.port == old["web_port"]:
        return {"ok": True, "restart": False, "port": r.port, "url": ""}
    _ensure_port_free(r.port)

    def mut(c):
        c["web_port"] = r.port
    cfg = update_config(mut)
    ssl_on = os.environ.get("REBECCA_SSL_ACTIVE") == "1"
    host = (cfg["ssl"]["domain"] or _panel_domain(cfg)) if ssl_on else ""
    url = _web_url("https" if ssl_on else request.url.scheme, host or request.url.hostname or "", r.port)
    _aud("تغییر پورت وب‌پنل", "", f"{old['web_port']} ← {r.port}", "sys")
    t = asyncio.create_task(_restart_self())
    _bg.add(t)
    t.add_done_callback(_bg.discard)
    return {"ok": True, "restart": True, "port": r.port, "url": url}


# ───────────────────────────── بکاپ و بازیابی ─────────────────────────────
class BackupSettingsReq(BaseModel):
    enabled: bool
    interval_min: int | None = Field(default=None, ge=5, le=1440)       # ۱۴۴۰ = روزانه؛ کمتر = هر N دقیقه (فقط در صورت تغییر)
    password: str | None = Field(default=None, max_length=128)           # None = بدون تغییر؛ "" = حذف رمز؛ غیر خالی = رمز جدید (حداقل ۶ کاراکتر)
    live: bool | None = None                                             # بکاپ آنلاین: یک پیام که خودش به‌روز می‌شود
    live_chat: str | None = Field(default=None, max_length=64)           # شناسه‌ی کانال/گروه خصوصی (خالی = پیام خصوصی ادمین‌ها)
    bot_token: str | None = Field(default=None, max_length=128)          # توکن «ربات بکاپ» جدا (خالی = حذف و استفاده از ربات اصلی)
    code: str = Field(default="", max_length=64)


BACKUP_UPLOAD_MAX = 50 * 1024 * 1024     # ۵۰MB (قبلاً ۲MB)


class RestoreReq(BaseModel):
    content: str = Field(min_length=2, max_length=BACKUP_UPLOAD_MAX)      # سقف فایل بکاپ: ۵۰ مگابایت
    wallet_mode: str = Field(default="keep", pattern="^(keep|restore)$")   # keep = موجودی/تراکنش‌های فعلی حفظ شود (امن)؛ restore = همه چیز از بکاپ
    confirm_wallet: bool = False
    code: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=128)        # رمز بکاپ (فقط برای فایل‌های رمزنگاری‌شده)


def _parse_restore(content: str, password: str = "") -> tuple[dict, dict, dict | None]:
    """فایل بکاپ (رمزنگاری‌شده یا ساده؛ کامل یا config.json) ← (داده‌ی خام، کانفیگ نرمال‌شده، {attach_log, sales_overrides} یا None)."""
    import json
    if C.is_encrypted_backup(content):
        if not password:
            raise HTTPException(400, "این بکاپ رمزنگاری شده است؛ رمز بکاپ را وارد کنید.")
        try:
            content = C.decrypt_backup(content, password).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as e:
            raise HTTPException(400, str(e))
    try:
        data = json.loads(content)
    except ValueError:
        raise HTTPException(400, "فایل JSON معتبر نیست.")
    extra = None
    if isinstance(data, dict) and data.get("format") == sales.BACKUP_FORMAT:       # بکاپ کامل (همانی که در تلگرام می‌آید)
        extra = {"attach_log": data.get("attach_log"), "sales_overrides": data.get("sales_overrides")}
        data = data.get("config")
    if not isinstance(data, dict) or not (set(data) & {"panels", "panel_url", "bot_token", "sales", "templates"}):
        raise HTTPException(400, "این فایل شبیه بکاپ تنظیمات ربات نیست.")
    return data, C._normalize(data), extra


@app.post("/api/backup/restore/preview", dependencies=[Depends(guard)])
async def backup_restore_preview(r: RestoreReq):
    """قبل از بازیابی: تفاوت موجودی نماینده‌ها و تراکنش‌هایی که از دست می‌رود (چیزی تغییر نمی‌کند)."""
    data, new, _ = _parse_restore(r.content, r.password)
    cur = load_config()
    if "reps" not in data:
        return {"old_format": True, "needs_code": C.totp_enabled(), "diff": None}
    d = C.restore_diff(cur, new)
    return {"old_format": False, "needs_code": C.totp_enabled(), "diff": d}


@app.get("/api/backup", dependencies=[Depends(guard)])
async def backup_download():
    try:
        data = await asyncio.to_thread(C.config_backup_bytes)
    except OSError:
        raise HTTPException(404, "فایل تنظیمات پیدا نشد.")
    ext = "json"
    pw = load_config()["backup"].get("password") or ""
    if pw:                                                       # با رمز تنظیم‌شده، دانلود هم رمزنگاری می‌شود
        data = await asyncio.to_thread(C.encrypt_backup, data, pw)
        ext = "enc"
    return Response(data, media_type="application/json" if ext == "json" else "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="rebecca-config-{sales.tehran_day()}.{ext}"'})


@app.post("/api/backup/settings", dependencies=[Depends(guard)])
async def backup_settings(r: BackupSettingsReq, request: Request):
    if r.password is not None:
        if r.password and len(r.password) < 8:
            raise HTTPException(400, "رمز بکاپ حداقل ۸ کاراکتر باشد.")
        if r.password != (load_config()["backup"].get("password") or ""):
            await _gate_code(request, r.code, None, "تغییر رمز بکاپ", always=True)

    cur_bk = load_config()["backup"]
    need_gate, bot_user = False, None
    if r.live_chat is not None:
        r.live_chat = r.live_chat.strip()
        if r.live_chat and not re.fullmatch(r"-?\d{5,20}|@[A-Za-z0-9_]{5,32}", r.live_chat):
            raise HTTPException(400, "شناسه‌ی کانال/گروه باید عددی (مثل -1001234567890) یا @username باشد.")
        need_gate = need_gate or r.live_chat != (cur_bk.get("live_chat") or "")
    if r.bot_token is not None:
        r.bot_token = r.bot_token.strip()
        if r.bot_token:
            if not re.fullmatch(r"\d{6,14}:[A-Za-z0-9_-]{30,60}", r.bot_token):
                raise HTTPException(400, "فرمت توکن ربات درست نیست (مثل 123456789:AAH...).")
            try:                                                    # قبل از ذخیره مطمئن شو توکن واقعاً کار می‌کند
                from telegram import Bot
                me = await asyncio.wait_for(Bot(r.bot_token).get_me(), 20)
                bot_user = "@" + (me.username or str(me.id))
            except Exception:  # noqa: BLE001
                raise HTTPException(400, "تلگرام این توکن را قبول نکرد؛ توکن را از @BotFather دوباره کپی کنید.")
        need_gate = need_gate or r.bot_token != (cur_bk.get("bot_token") or "")
    if need_gate:                                                   # مقصد/فرستنده‌ی بکاپ = دسترسی به توکن‌ها و رمزها
        await _gate_code(request, r.code, None, "تغییر مقصد یا ربات بکاپ", always=True)

    def mut(c):
        c["backup"]["enabled"] = r.enabled
        if r.interval_min is not None:
            c["backup"]["interval_min"] = r.interval_min
        if r.live is not None:
            c["backup"]["live"] = r.live
        if r.live_chat is not None:
            c["backup"]["live_chat"] = r.live_chat
        if r.bot_token is not None:
            c["backup"]["bot_token"] = r.bot_token
        if r.password is not None:
            c["backup"]["password"] = r.password
    update_config(mut)
    if r.password is not None:
        _audit("ادمین وب‌پنل", "رمز بکاپ", "", "تنظیم شد" if r.password else "حذف شد")
    if r.bot_token is not None:
        _audit("ادمین وب‌پنل", "ربات بکاپ", "", f"تنظیم شد ({bot_user})" if r.bot_token else "حذف شد")
    return {"ok": True, "bot": bot_user}


@app.post("/api/backup/send", dependencies=[Depends(guard)])
async def backup_send():
    cfg = load_config()
    if not (cfg["bot_token"] and cfg["admin_ids"]):
        raise HTTPException(400, "توکن ربات یا ادمین تنظیم نشده")
    n = await sales.send_backup(sales.backup_bot(_tg_bot(cfg["bot_token"]), cfg), cfg["admin_ids"], "💾 بکاپ تنظیمات — جای امن نگه دارید.", manual=True)
    if not n:
        raise HTTPException(502, "ارسال به تلگرام ناموفق بود: " + (sales.LAST_BACKUP_ERR or "ربات را در تلگرام Start کرده‌اید؟"))
    return {"sent": n}


@app.post("/api/backup/restore", dependencies=[Depends(guard)])
async def backup_restore(r: RestoreReq, request: Request):
    """فایل بکاپ را اعتبارسنجی، از وضعیت فعلی نسخه‌ی پشتیبان می‌گیرد، اعمال می‌کند و ربات را ریستارت می‌کند.
    پیش‌فرض (wallet_mode=keep): فقط تنظیمات برمی‌گردد و موجودی/تراکنش‌های فعلی حفظ می‌شود. ورود دومرحله‌ای هیچ‌وقت خاموش نمی‌شود."""
    import shutil
    data, new, extra = _parse_restore(r.content, r.password)
    await _gate_code(request, r.code, None, "بازیابی بکاپ", always=True)
    cur = load_config()
    if not (new.get("web") or {}).get("hash"):          # بکاپ بدون رمز وب: رمز فعلی حفظ شود
        new["web"] = cur["web"]
    has_reps = "reps" in data
    if not has_reps:                                    # بکاپ قدیمی (قبل از نماینده‌ها): نماینده‌های فعلی پاک نشوند
        new["reps"], new["rep_users"], new["rep_notes"], new["rep_paid"] = cur["reps"], cur["rep_users"], cur["rep_notes"], cur["rep_paid"]
    # سرور خالی/تازه (بدون موجودی و تراکنش): کیف پول همیشه از بکاپ برگردد
    _sh = C.shop_totals(cur)
    fresh_srv = (not any(x["balance"] for x in cur["reps"].values()) and not cur["wallet_tx"]
                 and not _sh["customers"] and not _sh["orders"])
    keep = (r.wallet_mode == "keep" and not fresh_srv) or not has_reps
    if not keep and not r.confirm_wallet and not fresh_srv:
        raise HTTPException(400, "برای برگرداندنِ موجودی و تراکنش‌ها از بکاپ، تأیید صریح لازم است.")
    C.preserve_security(new, cur)
    if keep:
        C.restore_keep_wallet(new, cur)
    web_changed = (new["web"].get("hash"), new["web"].get("user")) != (cur["web"].get("hash"), cur["web"].get("user"))
    safety = None
    if os.path.exists(C.DB_FILE):
        safety = f"{C.CONFIG_FILE}.pre-restore-{time.strftime('%Y%m%d-%H%M%S')}"
        await asyncio.to_thread(C.export_config, safety)
        try:
            import glob
            for _old in sorted(glob.glob(C.CONFIG_FILE + ".pre-restore-*"))[:-8]:
                os.remove(_old)
        except OSError:
            log.warning("پاک‌سازی نسخه‌های قدیمی pre-restore ممکن نشد")
    C.save_config(new)
    if extra:                                                   # لاگ فروش و ویرایش‌های گزارش (فقط در بکاپ کامل هست)
        if isinstance(extra.get("attach_log"), list):
            sales.attach_import(extra["attach_log"])
        ov = extra.get("sales_overrides")
        if isinstance(ov, dict):
            base = {"hide": {}, "edit": {}, "spans": []}
            base.update({k: ov[k] for k in base if isinstance(ov.get(k), type(base[k]))})
            sales._save_ovr(base)
    for p in {p["id"] for p in cur["panels"]} | {p["id"] for p in new["panels"]}:
        C.drop_api(p)
    _bot.update(token=None, obj=None)
    _audit("ادمین وب‌پنل", "بازیابی بکاپ", "", f"حالت کیف پول: {'حفظ وضعیت فعلی' if keep else 'برگردانده‌شده از بکاپ'}؛ نسخه‌ی پشتیبان: {os.path.basename(safety) if safety else '-'}")
    _bg_notify(f"♻️ <b>بکاپ بازیابی شد</b>\nکیف پول: {'وضعیت فعلی حفظ شد' if keep else '⚠️ از بکاپ برگردانده شد'}\nIP: <code>{C.esc(_client_ip(request))}</code>")
    try:
        proc = await asyncio.create_subprocess_exec("systemctl", "restart", "rebecca-bot")
        asyncio.create_task(proc.wait())
    except Exception:  # noqa: BLE001
        log.warning("ریستارت خودکار ربات ممکن نشد")
    fresh = load_config()
    return {"ok": True, "panels": len(fresh["panels"]), "reps": len(fresh["reps"]),
            "balance": sum(x["balance"] for x in fresh["reps"].values()),
            "shop": C.shop_totals(fresh),
            "wallet_kept": keep, "web_changed": web_changed,
            "recon": ops.recon_summary(ops.reconcile(fresh, None), 8)}


@app.get("/api/reconcile", dependencies=[Depends(guard)])
async def reconcile_api():
    """بررسی تطابق مالی: موجودی هر نماینده با زنجیره‌ی تراکنش‌هایش و با وضعیت بررسی قبلی (چیزی تغییر نمی‌کند)."""
    return await asyncio.to_thread(ops.reconcile_now, False)


@app.post("/api/backup/verify", dependencies=[Depends(guard)])
async def backup_verify(r: RestoreReq):
    """فقط بررسی فایل بکاپ (رمزگشایی + اعتبارسنجی + خلاصه‌ی محتوا)؛ هیچ چیزی تغییر نمی‌کند."""
    data, new, extra = _parse_restore(r.content, r.password)
    s = C.backup_summary(new)
    return {"ok": True, "encrypted": C.is_encrypted_backup(r.content), "full": extra is not None,
            "old_format": "reps" not in data, "panels": s["panels"], "reps": s["reps"], "rep_users": s["rep_users"],
            "balance": sum(x["balance"] for x in new["reps"].values()),
            "shop": C.shop_totals(new),
            "attach_log": len((extra or {}).get("attach_log") or [])}


# ── مدیریت فایل‌های پشتیبان روی سرور (pre-restore) ──
def _snap_dir() -> str:
    return os.path.dirname(C.CONFIG_FILE) or "."


def _snap_prefix() -> str:
    return os.path.basename(C.CONFIG_FILE) + ".pre-restore-"


def _snap_path(name: str) -> str:
    """مسیر امن فایل پشتیبان سرور (جلوگیری کامل از path traversal)."""
    clean = os.path.basename(str(name or "").strip())
    if clean != name or not clean.startswith(_snap_prefix()) or not re.fullmatch(r"[A-Za-z0-9._-]+", clean):
        raise HTTPException(400, "نام فایل پشتیبان نامعتبر است.")
    path = os.path.join(_snap_dir(), clean)
    if not os.path.isfile(path):
        raise HTTPException(404, "فایل پشتیبان پیدا نشد.")
    return path


def _snap_list_sync() -> list[dict]:
    import glob
    pattern = os.path.join(_snap_dir(), _snap_prefix() + "*")
    out = []
    for path in sorted(glob.glob(pattern), reverse=True):
        if not os.path.isfile(path):
            continue
        name = os.path.basename(path)
        try:
            st = os.stat(path)
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            norm = C._normalize(raw if isinstance(raw, dict) else {})
            sm = C.backup_summary(norm)
            out.append({
                "name": name,
                "ts": int(st.st_mtime),
                "size_kb": round(st.st_size / 1024, 1),
                "panels": sm["panels"],
                "reps": sm["reps"],
                "rep_users": sm["rep_users"],
                "balance": sum(int(x.get("balance") or 0) for x in norm["reps"].values()),
                "shop_customers": sm["shop_customers"],
                "shop_balance": sm["shop_balance"],
            })
        except Exception:  # noqa: BLE001
            try:
                st = os.stat(path)
                out.append({"name": name, "ts": int(st.st_mtime), "size_kb": round(st.st_size / 1024, 1), "broken": True})
            except OSError:
                pass
    return out


def _snap_create_sync() -> str:
    import glob
    import shutil
    if not os.path.exists(C.DB_FILE):
        raise HTTPException(404, "فایل تنظیمات فعلی پیدا نشد.")
    base = f"{C.CONFIG_FILE}.pre-restore-{time.strftime('%Y%m%d-%H%M%S')}"
    target = base
    n = 1
    while os.path.exists(target):
        target = f"{base}-{n}"
        n += 1
    C.export_config(target)
    for old in sorted(glob.glob(os.path.join(_snap_dir(), _snap_prefix() + "*")))[:-8]:
        try:
            os.remove(old)
        except OSError:
            pass
    return os.path.basename(target)


@app.get("/api/backup/snapshots", dependencies=[Depends(guard)])
async def backup_snapshots():
    """فهرست نسخه‌های پشتیبان ذخیره‌شده روی سرور."""
    return {"items": await asyncio.to_thread(_snap_list_sync)}


@app.post("/api/backup/snapshot", dependencies=[Depends(guard)])
async def backup_snapshot_create():
    """ایجاد یک نسخه‌ی پشتیبان فوری روی سرور قبل از تغییرات حساس."""
    name = await asyncio.to_thread(_snap_create_sync)
    _aud("ایجاد نقطه بازیابی سرور", name, "", "sys")
    return {"ok": True, "name": name}


@app.get("/api/backup/snapshots/{name}", dependencies=[Depends(guard)])
async def backup_snapshot_download(name: str):
    path = _snap_path(name)

    def _read() -> bytes:
        with open(path, "rb") as f:
            return f.read()
    data = await asyncio.to_thread(_read)
    fname = os.path.basename(path)
    pw = load_config()["backup"].get("password") or ""
    if pw:                                                       # مثل دانلود عادی بکاپ: با رمز تنظیم‌شده، فایل رمزنگاری می‌شود (قبلاً متن ساده بود)
        data = await asyncio.to_thread(C.encrypt_backup, data, pw)
        fname += ".enc"
    return Response(data, media_type="application/octet-stream" if pw else "application/json",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.post("/api/backup/snapshots/{name}/delete", dependencies=[Depends(guard)])
async def backup_snapshot_delete(name: str):
    path = _snap_path(name)
    os.remove(path)
    _aud("حذف نقطه بازیابی سرور", os.path.basename(path), "", "sys")
    return {"ok": True}


class SnapRestoreReq(BaseModel):
    wallet_mode: str = Field(default="keep", pattern="^(keep|restore)$")
    confirm_wallet: bool = False
    code: str = Field(default="", max_length=64)


@app.post("/api/backup/snapshots/{name}/restore", dependencies=[Depends(guard)])
async def backup_snapshot_restore(name: str, r: SnapRestoreReq, request: Request):
    """بازیابی یک‌کلیکی از فایل پشتیبان موجود روی سرور (همراه با گرفتن بکاپ از وضعیت فعلی)."""
    path = _snap_path(name)
    await _gate_code(request, r.code, None, "بازیابی نقطه بازیابی سرور", always=True)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    data, new, extra = _parse_restore(content, "")
    cur = load_config()
    if not (new.get("web") or {}).get("hash"):
        new["web"] = cur["web"]
    has_reps = "reps" in data
    if not has_reps:
        new["reps"], new["rep_users"], new["rep_notes"], new["rep_paid"] = cur["reps"], cur["rep_users"], cur["rep_notes"], cur["rep_paid"]
    _sh = C.shop_totals(cur)
    fresh_srv = (not any(x["balance"] for x in cur["reps"].values()) and not cur["wallet_tx"]
                 and not _sh["customers"] and not _sh["orders"])
    keep = (r.wallet_mode == "keep" and not fresh_srv) or not has_reps
    if not keep and not r.confirm_wallet and not fresh_srv:
        raise HTTPException(400, "برای برگرداندنِ موجودی و تراکنش‌ها از بکاپ، تأیید صریح لازم است.")
    C.preserve_security(new, cur)
    if keep:
        C.restore_keep_wallet(new, cur)
    web_changed = (new["web"].get("hash"), new["web"].get("user")) != (cur["web"].get("hash"), cur["web"].get("user"))
    safety_name = await asyncio.to_thread(_snap_create_sync)
    C.save_config(new)
    if extra:
        if isinstance(extra.get("attach_log"), list):
            sales.attach_import(extra["attach_log"])
        ov = extra.get("sales_overrides")
        if isinstance(ov, dict):
            base = {"hide": {}, "edit": {}, "spans": []}
            base.update({k: ov[k] for k in base if isinstance(ov.get(k), type(base[k]))})
            sales._save_ovr(base)
    for p in {p["id"] for p in cur["panels"]} | {p["id"] for p in new["panels"]}:
        C.drop_api(p)
    _bot.update(token=None, obj=None)
    _aud("بازیابی نقطه بازیابی سرور", os.path.basename(path), f"حالت کیف پول: {'حفظ وضعیت فعلی' if keep else 'برگردانده‌شده از بکاپ'}؛ پشتیبان قبلی: {safety_name}")
    _bg_notify(f"♻️ <b>نقطه بازیابی سرور بازگردانی شد</b>\nفایل: <code>{C.esc(os.path.basename(path))}</code>\nکیف پول: {'وضعیت فعلی حفظ شد' if keep else '⚠️ از بکاپ برگردانده شد'}\nIP: <code>{C.esc(_client_ip(request))}</code>")
    try:
        proc = await asyncio.create_subprocess_exec("systemctl", "restart", "rebecca-bot")
        asyncio.create_task(proc.wait())
    except Exception:  # noqa: BLE001
        log.warning("ریستارت خودکار ربات ممکن نشد")
    fresh = load_config()
    return {
        "ok": True,
        "panels": len(fresh["panels"]),
        "reps": len(fresh["reps"]),
        "balance": sum(x["balance"] for x in fresh["reps"].values()),
        "shop": C.shop_totals(fresh),
        "wallet_kept": keep,
        "web_changed": web_changed,
        "recon": ops.recon_summary(ops.reconcile(fresh, None), 8),
    }


# ───────────────────────────── داشبورد نماینده ─────────────────────────────
@app.get("/api/rep/dashboard")
async def rep_dashboard(rep=Depends(rep_guard)):
    """خلاصه‌ی عددی + سری زمانی ۳۰ روز فروش برای نمودارهای داشبورد نماینده."""
    rid = rep[0]
    cfg = load_config()
    rp = cfg["reps"][rid]
    sales_30d = await asyncio.to_thread(sales.rep_daily_sales, rid, 30)
    today = sales_30d[0] if sales_30d else {"total": 0, "count": 0, "new_count": 0, "renew_count": 0, "breakdown": []}
    templates: dict = {}
    for day in sales_30d:
        for x in day.get("breakdown", []):
            name = x.get("template") or "—"
            templates.setdefault(name, {"name": name, "count": 0})["count"] += int(x.get("count") or 0)
    total_users = sum(1 for m in cfg["rep_users"].values() for r in m.values() if r == rid)

    def _row(x):
        return {"day": x["day"], "date": x["date"], "total": int(x.get("total") or 0), "count": int(x.get("count") or 0)}

    return {
        "balance": int(rp["balance"]),
        "today": {"total": int(today.get("total") or 0), "count": int(today.get("count") or 0),
                  "new_count": int(today.get("new_count") or 0), "renew_count": int(today.get("renew_count") or 0)},
        "month": {"total": sum(int(x.get("total") or 0) for x in sales_30d), "count": sum(int(x.get("count") or 0) for x in sales_30d), "days": 30},
        "sales_30d": [_row(x) for x in reversed(sales_30d)],
        "sales_7d": [_row(x) for x in reversed(sales_30d[:7])],
        "templates": sorted(templates.values(), key=lambda t: -t["count"])[:8],
        "total_users": total_users,
        "next_plan_enabled": bool(rp.get("next_plan")),
        "debt": _rep_debt_view(cfg, rp),
    }


_REP_STATS_CACHE: dict[str, tuple[float, dict]] = {}      # rid ← (زمان, نتیجه)؛ تا هر بار باز کردن داشبورد صدها درخواست به پنل نزند
_REP_STATS_TTL = 120


@app.get("/api/rep/dashboard/user-stats")
async def rep_dashboard_user_stats(rep=Depends(rep_guard)):
    """توزیع وضعیت کاربرهای یک نماینده (اگر بیش از ۲۰۰ کاربر باشد، نمونه‌گیری یکنواخت و تخمین)."""
    rid = rep[0]
    hit = _REP_STATS_CACHE.get(rid)
    if hit and time.time() - hit[0] < _REP_STATS_TTL:
        return hit[1]
    cfg = load_config()
    items = [(pid, u) for pid, m in cfg["rep_users"].items() for u, r in m.items() if r == rid]
    total = len(items)
    stats = {"active": 0, "on_hold": 0, "expired": 0, "limited": 0, "disabled": 0, "unknown": 0}
    cap = 200
    sample = items if total <= cap else [items[int(i * total / cap)] for i in range(cap)]
    sem = asyncio.Semaphore(10)

    async def one(pid, u):
        async with sem:
            try:
                ap = get_api(pid)
                if not ap.is_configured():
                    return None
                return (await ap.request("GET", ap.upath(u))).get("status")
            except Exception:  # noqa: BLE001
                return None

    for s in await asyncio.gather(*(one(p, u) for p, u in sample)):
        stats[s if s in stats else "unknown"] += 1
    if total > cap:
        ratio = total / cap
        for k in stats:
            stats[k] = int(round(stats[k] * ratio))
    out = {"total": total, "status_stats": stats, "sampled": total > cap}
    _REP_STATS_CACHE[rid] = (time.time(), out)
    return out


# ───────────────────────────── پنل‌های ربکا و تست اتصال ─────────────────────────────
class PanelReq(BaseModel):
    id: str | None = None
    name: str = Field(min_length=1, max_length=40)
    panel_url: str
    sub_url: str = ""
    username: str = Field(min_length=1, max_length=100)
    password: str | None = None
    verify_ssl: bool | None = None      # None = پنل جدید: خودکار طبق آدرس؛ پنل موجود: بدون تغییر


@app.post("/api/panels", dependencies=[Depends(guard)])
async def panel_save(r: PanelReq):
    url = r.panel_url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("آدرس پنل باید با http:// یا https:// شروع شود.")
    out = {}

    def mut(c):
        pn = get_panel(c, r.id) if r.id else None
        if r.id and not pn:
            raise ValueError("پنل پیدا نشد.")
        if not pn:
            if not r.password:
                raise ValueError("رمز عبور پنل الزامی است.")
            pn = {"id": new_panel_id(c), "services": [], "password": ""}
            c["panels"].append(pn)
            if not c["active_panel"]:
                c["active_panel"] = pn["id"]
        pn.update(name=r.name.strip(), panel_url=url, sub_url=r.sub_url.strip().rstrip("/"), username=r.username.strip(),
                  verify_ssl=r.verify_ssl if r.verify_ssl is not None else bool(pn.get("verify_ssl", C.default_verify_ssl(url))))
        if r.password:
            pn["password"] = r.password
        out["id"] = pn["id"]
    update_config(mut)
    C.drop_api(out["id"])                      # اطلاعات ورود/آدرس عوض شده؛ نشست قدیمی دور ریخته شود
    _aud("ذخیره پنل ربکا", r.name.strip(), f"آدرس: {url}؛ " + ("ویرایش" if r.id else "پنل جدید") + ("؛ رمز تغییر کرد" if r.password else ""), "sys")
    return {"ok": True, "id": out["id"]}


@app.post("/api/panels/delete", dependencies=[Depends(guard)])
async def panel_delete(r: NameReq):  # name = panel id
    def mut(c):
        c["panels"] = [p for p in c["panels"] if p["id"] != r.name]
        if c["active_panel"] == r.name:        # پنل فعالِ حذف‌شده: به اولین پنل باقی‌مانده برگرد
            c["active_panel"] = c["panels"][0]["id"] if c["panels"] else ""
    update_config(mut)
    C.drop_api(r.name)
    _aud("حذف پنل ربکا از ربات", r.name, "کاربران داخل پنل دست نخوردند", "sys")
    return {"ok": True}


@app.post("/api/panels/active", dependencies=[Depends(guard)])
async def panel_active(r: NameReq):
    def mut(c):
        if not get_panel(c, r.name):
            raise ValueError("پنل پیدا نشد.")
        c["active_panel"] = r.name
    update_config(mut)
    _aud("تغییر پنل فعال", r.name, "", "sys")
    return {"ok": True}


@app.post("/api/settings/test", dependencies=[Depends(guard)])
async def settings_test(api: RebeccaClient = Depends(P)):
    await api.login()
    s = await api.request("GET", "/api/system")
    svc = await api.list_services(force=True)
    return {"ok": True, "total_user": s.get("total_user", 0), "services": len(svc)}


# ───────────────────────────── فروشگاه: مدیریت ربات فروش از وب‌پنل ─────────────────────────────
# داده‌ها همان config.json > shop است (مشترک با ربات فروش). تأیید/رد رسید و ... با همان توابع اتمیک shop.py انجام می‌شود،
# پس اگر ادمین هم‌زمان از ربات و وب‌پنل بزند فقط یکی موفق می‌شود. پیام به مشتری با خودِ توکن ربات فروش ارسال می‌شود.
_SHOP_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
_SHOP_STATUSES = ("new", "pending", "processing", "done", "rejected", "cancelled", "failed", "refunded", "credited")


def _shop_token() -> str:
    t = C.load_config_ro()["shop"]["token"]
    if not t:
        raise HTTPException(409, "ابتدا توکن ربات فروش را در بخش «ربات» همین صفحه وارد کنید.")
    return t


def _shop_actor() -> str:
    return "ادمین وب‌پنل"


def _order_view(o: dict, custs: dict) -> dict:
    cu = custs.get(str(o.get("uid"))) or {}
    return {"id": o["id"], "uid": o.get("uid"), "name": cu.get("name", ""), "username": cu.get("username", ""), "kind": o.get("kind", ""),
            "pname": o.get("pname", ""), "service": o.get("username", ""), "amount": int(o.get("amount") or 0), "status": o.get("status", ""),
            "method": o.get("method", ""), "ts": int(o.get("ts") or 0), "rts": int(o.get("rts") or 0), "dts": int(o.get("dts") or 0),
            "text": o.get("text", ""), "receipt": bool(o.get("file")), "err": o.get("err", ""), "reason": o.get("reason", ""),
            "unsure": bool(o.get("unsure")), "result": o.get("result", ""), "balance": cu.get("balance")}


def _shop_counts(s: dict) -> dict:
    cnt = {k: 0 for k in _SHOP_STATUSES}
    for o in s["orders"]:
        cnt[o["status"]] = cnt.get(o["status"], 0) + 1
    return cnt


@app.get("/api/live", dependencies=[Depends(guard)])
def live():
    """یک درخواست سبک برای اعلان‌های زنده: درخواست‌های افزایش موجودی نماینده + رسید/سفارش‌های فروشگاه که منتظر ادمین‌اند."""
    cfg = C.load_config_ro()
    reps = cfg["reps"]
    top = [{"id": t["id"], "rep": (reps.get(t["rid"], {}).get("label") or reps.get(t["rid"], {}).get("name") or t["rid"]),
            "amount": t.get("amount", 0), "ts": t.get("ts", 0)} for t in cfg["topups"] if t.get("status") == "pending"]
    s = cfg["shop"]
    custs = s["customers"]
    items = [{"id": o["id"], "kind": o.get("kind", ""), "status": o["status"], "amount": int(o.get("amount") or 0),
              "name": (custs.get(str(o.get("uid"))) or {}).get("name", "")} for o in s["orders"] if o["status"] in ("pending", "failed")]
    return {"topups": {"count": len(top), "items": top[-20:]},
            "shop": {"pending": sum(1 for x in items if x["status"] == "pending"), "failed": sum(1 for x in items if x["status"] == "failed"), "items": items[-20:]},
            "notif": C.notif_stats()}


@app.get("/api/notifications", dependencies=[Depends(guard)])
def notifications(limit: int = Query(100, ge=1, le=500)):
    """تاریخچه‌ی هشدارها برای مرکز اعلان‌ها (جدیدترین اول)."""
    return {"items": C.notif_list(limit), "total": C.notif_stats()["count"]}


@app.post("/api/notifications/clear", dependencies=[Depends(guard)])
def notifications_clear():
    C.notif_clear()
    _aud("پاک کردن تاریخچه اعلان‌ها", "", "", "sys")
    return {"ok": True}


@app.get("/api/shop/summary", dependencies=[Depends(guard)])
def shop_summary():
    """عدد کوچک برای نشان روی تب (هر ۳۰ ثانیه)."""
    s = C.load_config_ro()["shop"]
    cnt = _shop_counts(s)
    return {"pending": cnt["pending"], "failed": cnt["failed"], "enabled": s["enabled"], "has_token": bool(s["token"])}


@app.get("/api/shop", dependencies=[Depends(guard)])
def shop_overview():
    cfg = C.load_config_ro()
    s = cfg["shop"]
    cnt = _shop_counts(s)
    day0 = int(time.time()) - 86400
    sold = [o for o in s["orders"] if o["status"] == "done" and o["kind"] in ("buy", "renew", "reserve")]      # رزرو اشتراک هم فروش است
    sales_total = sum(int(o.get("amount") or 0) for o in sold)
    sales_24h = sum(int(o.get("amount") or 0) for o in sold if int(o.get("dts") or o.get("cts") or o.get("ts") or 0) >= day0)
    tok = s["token"]
    return {"enabled": s["enabled"], "panel": shop.shop_panel(cfg), "panels": [{"id": p["id"], "name": p["name"]} for p in cfg["panels"]],
            "cards": s["cards"], "welcome": s["welcome"], "support": s["support"], "min_topup": s["min_topup"], "max_topup": s["max_topup"],
            "receipt_hours": s["receipt_hours"], "has_token": bool(tok), "token_hint": ("…" + tok[-6:]) if tok else "",
            "test": s["test"], "force": s["force"], "remind": s["remind"], "plans": s["plans"], "templates": [{"name": n, "gb": t["gb"], "days": t["days"], "price": t.get("price", 0)} for n, t in cfg["templates"].items()],
            "auto": {k: s["auto"][k] for k in ("enabled", "secret", "unit", "minutes", "max_amount", "daily_max", "must")} | {"log": s["auto"]["log"][-10:]},
            "counts": cnt, "customers": len(s["customers"]), "wallet_total": sum(c["balance"] for c in s["customers"].values()),
            "sales_total": sales_total, "sales_24h": sales_24h}


class ShopSettingsReq(BaseModel):
    enabled: bool | None = None
    panel: str | None = Field(default=None, max_length=40)
    cards: list[dict] | None = Field(default=None, max_length=10)
    welcome: str | None = Field(default=None, max_length=1000)
    support: str | None = Field(default=None, max_length=1000)
    min_topup: int | None = Field(default=None, ge=1000, le=10 ** 9)
    max_topup: int | None = Field(default=None, ge=1000, le=10 ** 10)
    receipt_hours: int | None = Field(default=None, ge=1, le=720)
    force_enabled: bool | None = None
    force_channels: str | None = Field(default=None, max_length=1500)
    test_enabled: bool | None = None
    test_template: str | None = Field(default=None, max_length=80)
    test_prefix: str | None = Field(default=None, max_length=16)
    test_hours: int | None = Field(default=None, ge=1, le=720)
    token: str | None = Field(default=None, max_length=120)
    clear_token: bool = False
    auto_enabled: bool | None = None
    auto_regen: bool = False
    auto_unit: str | None = Field(default=None, pattern="^(rial|toman)$")
    auto_minutes: int | None = Field(default=None, ge=5, le=240)
    auto_max: int | None = Field(default=None, ge=1000, le=10 ** 9)
    auto_daily: int | None = Field(default=None, ge=1000, le=10 ** 10)
    auto_must: str | None = Field(default=None, max_length=120)
    code: str = Field(default="", max_length=64)


@app.post("/api/shop/settings", dependencies=[Depends(guard)])
async def shop_settings(r: ShopSettingsReq, request: Request):
    cur = C.load_config_ro()
    tok_new = (r.token or "").strip()
    if tok_new and "…" in tok_new:           # مقدار نمایشی (مخفی‌شده) دوباره فرستاده شده؛ تغییری نیست
        tok_new = ""
    cards_new = None
    if r.cards is not None:
        cards_new = []
        for x in r.cards:
            num = re.sub(r"\D", "", str(x.get("number") or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")))
            if not num:
                continue
            if len(num) != 16:
                raise HTTPException(400, f"شماره کارت «{num[:6]}…» باید ۱۶ رقم باشد.")
            if any(c["number"] == num for c in cards_new):
                raise HTTPException(400, "یک کارت دو بار وارد شده است.")
            cards_new.append({"number": num, "holder": str(x.get("holder") or "").strip()[:60], "bank": str(x.get("bank") or "").strip()[:60]})
        if len(cards_new) > C.SHOP_CARDS_MAX:
            raise HTTPException(400, f"حداکثر {C.SHOP_CARDS_MAX} کارت.")
    digits = None if cards_new is None else ",".join(c["number"] for c in cards_new)
    if r.panel is not None and r.panel and not get_panel(cur, r.panel):
        raise HTTPException(400, "پنل پیدا نشد.")
    force_list = None
    if r.force_channels is not None:
        try:
            force_list = C.parse_force_channels(r.force_channels)
        except ValueError as e:
            raise HTTPException(400, str(e))
    if r.force_enabled and not (force_list if force_list is not None else cur["shop"]["force"]["channels"]):
        raise HTTPException(400, "برای فعال‌سازی، حداقل یک کانال وارد کنید.")
    if r.test_template and r.test_template not in cur["templates"]:
        raise HTTPException(400, "تمپلت تست پیدا نشد.")
    if r.test_prefix is not None and not re.fullmatch(r"[A-Za-z0-9_]{1,16}", r.test_prefix.strip()):
        raise HTTPException(400, "پیشوند نام کاربری تست فقط حروف انگلیسی، عدد و _ (حداکثر ۱۶ کاراکتر) باشد.")
    if r.test_enabled and not (r.test_template or cur["shop"]["test"]["template"]):
        raise HTTPException(400, "ابتدا تمپلت تست را انتخاب کنید.")
    lo = r.min_topup if r.min_topup is not None else cur["shop"]["min_topup"]
    hi = r.max_topup if r.max_topup is not None else cur["shop"]["max_topup"]
    if lo > hi:
        raise HTTPException(400, "حداقل شارژ نباید از حداکثر بیشتر باشد.")
    token_changed = bool(tok_new and tok_new != cur["shop"]["token"]) or (r.clear_token and bool(cur["shop"]["token"]))
    card_changed = cards_new is not None and digits != ",".join(c["number"] for c in cur["shop"]["cards"])
    auto_changed = r.auto_regen or any(x is not None for x in (r.auto_enabled, r.auto_unit, r.auto_minutes, r.auto_max, r.auto_daily, r.auto_must))
    if token_changed or card_changed or auto_changed:        # توکن، کارت و تأیید خودکار = مسیر تأیید پرداخت/تصاحب ربات؛ با 2FA روشن کد تازه می‌خواهد
        await _gate_code(request, r.code, None, "تغییر توکن ربات فروش، شماره کارت یا تنظیمات تأیید خودکار", always=True)
    username = ""
    if tok_new and token_changed:
        if not _SHOP_TOKEN_RE.match(tok_new):
            raise HTTPException(400, "فرمت توکن ربات فروش صحیح نیست.")
        if tok_new == cur["bot_token"]:
            raise HTTPException(400, "توکن ربات فروش باید با توکن ربات مدیریت فرق داشته باشد (دو ربات نمی‌توانند یک توکن را هم‌زمان بخوانند).")
        try:
            async with Bot(tok_new) as b:
                me = await asyncio.wait_for(b.get_me(), 15)
            username = me.username or ""
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"توکن معتبر نیست یا تلگرام جواب نداد ({e.__class__.__name__}).")

    def mut(c):
        sh = c["shop"]
        if r.enabled is not None:
            sh["enabled"] = r.enabled
        if r.panel is not None:
            sh["panel"] = r.panel
        if cards_new is not None:
            sh["cards"] = cards_new
            sh["card"] = dict(cards_new[0]) if cards_new else {"number": "", "holder": "", "bank": ""}
        if r.welcome is not None:
            sh["welcome"] = r.welcome.strip()[:1000]
        if r.support is not None:
            sh["support"] = r.support.strip()[:1000]
        if r.min_topup is not None:
            sh["min_topup"] = r.min_topup
        if r.max_topup is not None:
            sh["max_topup"] = r.max_topup
        if r.receipt_hours is not None:
            sh["receipt_hours"] = r.receipt_hours
        if force_list is not None:
            sh["force"]["channels"] = force_list
        if r.force_enabled is not None:
            sh["force"]["enabled"] = r.force_enabled
        if r.test_enabled is not None:
            sh["test"]["enabled"] = r.test_enabled
        if r.test_template is not None:
            sh["test"]["template"] = r.test_template
        if r.test_prefix is not None:
            sh["test"]["prefix"] = r.test_prefix.strip()
        if r.test_hours is not None:
            sh["test"]["hours"] = r.test_hours
        if tok_new and token_changed:
            sh["token"] = tok_new
        elif r.clear_token:
            sh["token"] = ""
        au = sh["auto"]
        if r.auto_regen or (r.auto_enabled and len(au["secret"]) < 24):
            au["secret"] = secrets.token_urlsafe(32)                 # ۴۳ نویسه؛ با ساخت رمز جدید، رمز قبلی فوراً بی‌اعتبار می‌شود
        if r.auto_unit is not None:
            au["unit"] = r.auto_unit
        if r.auto_minutes is not None:
            au["minutes"] = r.auto_minutes
        if r.auto_max is not None:
            au["max_amount"] = r.auto_max
        if r.auto_daily is not None:
            au["daily_max"] = r.auto_daily
        if r.auto_must is not None:
            au["must"] = r.auto_must.strip()[:120]
        if r.auto_enabled is not None:
            au["enabled"] = r.auto_enabled
    update_config(mut)
    what = [k for k, v in (("وضعیت باز/بسته", r.enabled is not None), ("پنل فروش", r.panel is not None), ("کارت‌ها", cards_new is not None),
                           ("متن‌ها", r.welcome is not None or r.support is not None), ("محدوده شارژ/مهلت رسید", r.min_topup is not None or r.max_topup is not None or r.receipt_hours is not None),
                           ("عضویت اجباری", r.force_enabled is not None or force_list is not None), ("تست رایگان", r.test_enabled is not None or r.test_template is not None or r.test_prefix is not None or r.test_hours is not None),
                           ("توکن ربات فروش", token_changed),
                           ("تأیید خودکار", any(x is not None for x in (r.auto_enabled, r.auto_unit, r.auto_minutes, r.auto_max, r.auto_daily, r.auto_must)) or r.auto_regen)) if v]
    _aud("تنظیمات فروشگاه", "", "، ".join(what) + (" — " + "، ".join("****" + c["number"][-4:] for c in cards_new) if cards_new else ""), "sys")
    restarted = False
    if token_changed:                         # Runner فقط داخل پروسه‌ی ربات است؛ برای اتصال/قطع ربات فروش ربات مدیریت ریستارت می‌شود
        try:
            proc = await asyncio.create_subprocess_exec("systemctl", "restart", "rebecca-bot")
            t = asyncio.create_task(proc.wait())
            _bg.add(t)
            t.add_done_callback(_bg.discard)
            restarted = True
        except Exception:  # noqa: BLE001
            log.warning("ریستارت خودکار ربات برای ربات فروش ممکن نشد؛ دستی: rebecca-bot restart")
    return {"ok": True, "bot_restarted": restarted, "username": username}



# ── پرداخت آنلاین زرین‌پال ──
_ZP_PAGE = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>نتیجه پرداخت</title><style>
:root{color-scheme:light dark;--bg:#f5f6f8;--fg:#1c1f24;--card:#fff;--mut:#6b7280;--ok:#15803d;--bad:#b91c1c;--warn:#b45309}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--fg:#e8eaee;--card:#181b21;--mut:#9aa3af;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24}}
body{margin:0;background:var(--bg);color:var(--fg);font-family:Tahoma,Vazirmatn,system-ui,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px;box-sizing:border-box}
.c{background:var(--card);max-width:420px;width:100%;border-radius:16px;padding:28px 22px;text-align:center;box-shadow:0 4px 24px rgba(0,0,0,.08)}
.i{font-size:48px}h1{font-size:19px;margin:10px 0 8px;color:var(--@@C@@)}p{line-height:1.9;color:var(--mut);margin:6px 0;font-size:14px}
code{direction:ltr;unicode-bidi:embed;background:rgba(127,127,127,.15);padding:2px 6px;border-radius:6px}
a.b{display:inline-block;margin-top:14px;padding:10px 22px;border-radius:10px;background:var(--fg);color:var(--bg);text-decoration:none;font-size:14px}
</style></head><body><div class="c"><div class="i">@@ICON@@</div><h1>@@TITLE@@</h1>@@BODY@@@@LINK@@</div></body></html>"""


def _zp_page(kind: str, title: str, lines: list[str], back: bool = False, code: int = 200) -> HTMLResponse:
    c, icon = {"ok": ("ok", "✅"), "bad": ("bad", "❌"), "warn": ("warn", "⏳")}[kind]
    body = "".join(f"<p>{x}</p>" for x in lines)
    link = '<a class="b" href="/">بازگشت به پنل</a>' if back else ""
    page = _ZP_PAGE.replace("@@C@@", c).replace("@@ICON@@", icon).replace("@@TITLE@@", C.esc(title)).replace("@@BODY@@", body).replace("@@LINK@@", link)
    return HTMLResponse(page, status_code=code,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})


async def _zp_after_bg(res: dict) -> None:
    """بعد از تأیید پرداخت: شروع انجام سفارش و پیام به مشتری/ادمین. جدا از پاسخ مرورگر اجرا می‌شود (ساخت اکانت ممکن است چند ثانیه طول بکشد)."""
    token = C.load_config_ro()["shop"]["token"]
    try:
        if token:
            async with Bot(token) as b:
                await shop.zp_after(b, res)
        else:
            await shop.zp_after(None, res)
    except Exception:  # noqa: BLE001
        log.exception("zp_after_bg")


@app.get("/api/zp/callback", response_class=HTMLResponse)
async def zp_callback(Authority: str = Query("", max_length=80), Status: str = Query("", max_length=12)):
    """بازگشت مرورگر از درگاه. عمومی است؛ همیشه با verify مستقیم از زرین‌پال تأیید می‌شود و Status فقط یک اشاره است."""
    auth = Authority.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", auth):
        return _zp_page("bad", "درخواست نامعتبر", ["این آدرس فقط برای بازگشت از درگاه پرداخت است."], code=400)
    res = await Z.finalize(auth, Status.strip() or None)
    st, pay = res.get("state"), res.get("pay") or {}
    is_rep = pay.get("kind") == "rep"
    ref = f'<p>کد پیگیری: <code>{C.esc(pay.get("ref_id") or "-")}</code></p>' if pay.get("ref_id") else ""
    if st in ("order_ok", "credited", "stuck", "rep_ok"):
        t = asyncio.create_task(_zp_after_bg(res))
        _bg.add(t)
        t.add_done_callback(_bg.discard)
    if st == "rep_ok":
        return _zp_page("ok", "پرداخت تأیید شد", [f"کیف پول شما <b>{int(pay.get('amount') or 0):,}</b> تومان شارژ شد.", ref], back=True)
    if st == "order_ok":
        return _zp_page("ok", "پرداخت تأیید شد", ["سفارش شما در حال انجام است؛ نتیجه و لینک سرویس داخل ربات تلگرام برایتان ارسال می‌شود.", ref])
    if st == "credited":
        return _zp_page("ok", "پرداخت تأیید شد", ["سفارش دیگر باز نبود و مبلغ به کیف پول شما در ربات اضافه شد.", ref])
    if st == "dup":
        return _zp_page("ok", "این پرداخت قبلاً ثبت شده است", [ref or "نیازی به اقدام دیگری نیست."], back=is_rep)
    if st == "stuck":
        return _zp_page("warn", "پرداخت دریافت شد", ["ثبت نهایی نیاز به بررسی ادمین دارد؛ پول شما از بین نمی‌رود. با پشتیبانی تماس بگیرید.", ref], back=is_rep)
    if st == "retry":
        return _zp_page("warn", "در حال بررسی پرداخت", ["ارتباط با درگاه برای تأیید برقرار نشد. اگر مبلغ از حساب شما کسر شده، تا چند دقیقه‌ی دیگر خودکار ثبت می‌شود."], back=is_rep)
    if st == "failed":
        return _zp_page("bad", "پرداخت انجام نشد", ["پرداخت لغو شد یا ناموفق بود. اگر مبلغی کسر شده، تا ۷۲ ساعت توسط بانک برگشت می‌خورد."], back=is_rep)
    if st == "unpaid":
        return _zp_page("bad", "پرداخت تکمیل نشده است", ["درگاه این پرداخت را تأیید نکرد. اگر پرداخت کرده‌اید چند دقیقه صبر کنید؛ در صورت تأیید خودکار ثبت می‌شود."], back=is_rep)
    return _zp_page("bad", "پرداخت پیدا نشد", ["این پرداخت در سیستم ثبت نشده یا منقضی شده است."], code=404)


def _zp_admin_view(cfg: dict) -> dict:
    z, rs = cfg["shop"]["zp"], cfg["shop"]["reserve"]
    m = z["merchant"]
    reps = cfg["reps"]
    pays = []
    for x in list(reversed(z["pays"]))[:10]:
        who = (reps.get(x["ref"]) or {}).get("label") or x["ref"] if x["kind"] == "rep" else "#" + x["ref"]
        pays.append({"kind": x["kind"], "who": who, "amount": x["amount"], "status": x["status"], "fx": x.get("fx", ""), "ts": x["ts"], "ref_id": x["ref_id"], "msg": x["msg"]})
    st = {k: sum(1 for x in z["pays"] if x["status"] == k) for k in ("created", "paid", "failed", "expired")}
    return {"merchant_set": bool(m), "merchant_hint": ("…" + m[-6:]) if m else "", "shop_on": z["shop_on"], "rep_on": z["rep_on"], "sandbox": z["sandbox"],
            "api_base": z["api_base"], "proxy": z["proxy"], "base_url": z["base_url"], "minutes": z["minutes"], "max_amount": z["max_amount"],
            "min_amount": Z.MIN_TOMAN, "public_base": Z.public_base(), "stats": st, "pays": pays,
            "reserve": {"enabled": rs["enabled"], "max": rs["max"]}}


@app.get("/api/zp", dependencies=[Depends(guard)])
async def zp_get():
    return _zp_admin_view(C.load_config_ro())


class ZpSettingsReq(BaseModel):
    merchant: str | None = Field(default=None, max_length=60)
    clear_merchant: bool = False
    shop_on: bool | None = None
    rep_on: bool | None = None
    sandbox: bool | None = None
    api_base: str | None = Field(default=None, max_length=200)
    proxy: str | None = Field(default=None, max_length=220)
    base_url: str | None = Field(default=None, max_length=200)
    minutes: int | None = Field(default=None, ge=5, le=180)
    max_amount: int | None = Field(default=None, ge=1000, le=10 ** 9)
    reserve_enabled: bool | None = None
    reserve_max: int | None = Field(default=None, ge=1, le=3)
    code: str = Field(default="", max_length=64)


@app.post("/api/zp/settings", dependencies=[Depends(guard)])
async def zp_settings(r: ZpSettingsReq, request: Request):
    cur = C.load_config_ro()
    z0 = cur["shop"]["zp"]
    m_new = (r.merchant or "").strip().lower()
    if m_new and "…" in m_new:                         # مقدار نمایشی (مخفی‌شده) دوباره فرستاده شده؛ تغییری نیست
        m_new = ""
    if m_new and not C._ZP_MERCHANT_RE.fullmatch(m_new):
        raise HTTPException(400, "مرچنت‌کد باید ۳۶ نویسه به شکل xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx باشد.")
    api_base = None if r.api_base is None else r.api_base.strip().rstrip("/")
    base_url = None if r.base_url is None else r.base_url.strip().rstrip("/")
    proxy = None if r.proxy is None else r.proxy.strip()
    if proxy and not re.fullmatch(r"(https?|socks5h?)://[^\s]{3,200}", proxy):
        raise HTTPException(400, "آدرس پروکسی معتبر نیست (مثل http://127.0.0.1:8080 یا socks5://127.0.0.1:1080).")
    if api_base and not re.fullmatch(r"https?://[A-Za-z0-9.\-_:/]{3,200}", api_base):
        raise HTTPException(400, "آدرس رله‌ی API معتبر نیست (مثل https://relay.example.com).")
    if base_url and not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d{2,5})?", base_url):
        raise HTTPException(400, "آدرس عمومی وب‌پنل باید مثل https://panel.example.com:8686 باشد (بدون مسیر).")
    merchant = "" if r.clear_merchant else (m_new or z0["merchant"])
    want_shop = False if r.clear_merchant else (z0["shop_on"] if r.shop_on is None else r.shop_on)
    want_rep = False if r.clear_merchant else (z0["rep_on"] if r.rep_on is None else r.rep_on)
    if (want_shop or want_rep) and not merchant:
        raise HTTPException(400, "ابتدا مرچنت‌کد زرین‌پال را وارد و ذخیره کنید.")
    if (r.shop_on or r.rep_on) and not (base_url if base_url is not None else z0["base_url"]) and not Z.public_base():
        raise HTTPException(400, "آدرس بازگشت از درگاه مشخص نیست؛ «آدرس عمومی وب‌پنل» را بنویسید (یا SSL وب‌پنل را با دامنه فعال کنید).")
    sensitive = (bool(m_new) and m_new != z0["merchant"]) or (r.clear_merchant and bool(z0["merchant"])) \
        or (api_base is not None and api_base != z0["api_base"]) or (proxy is not None and proxy != z0.get("proxy", "")) or (base_url is not None and base_url != z0["base_url"]) \
        or (r.sandbox is not None and r.sandbox != z0["sandbox"])
    if sensitive:                                      # مرچنت‌کد و آدرس‌ها مسیر دریافت پول‌اند؛ با 2FA روشن کد تازه می‌خواهد
        await _gate_code(request, r.code, None, "تغییر مرچنت‌کد یا آدرس‌های درگاه زرین‌پال", always=True)

    def mut(c):
        z = c["shop"]["zp"]
        z["merchant"] = merchant
        z["shop_on"], z["rep_on"] = want_shop, want_rep
        if r.sandbox is not None:
            z["sandbox"] = r.sandbox
        if api_base is not None:
            z["api_base"] = api_base
        if proxy is not None:
            z["proxy"] = proxy
        if base_url is not None:
            z["base_url"] = base_url
        if r.minutes is not None:
            z["minutes"] = r.minutes
        if r.max_amount is not None:
            z["max_amount"] = r.max_amount
        rs = c["shop"]["reserve"]
        if r.reserve_enabled is not None:
            rs["enabled"] = r.reserve_enabled
        if r.reserve_max is not None:
            rs["max"] = r.reserve_max
    update_config(mut)
    what = [k for k, v in (("مرچنت‌کد", bool(m_new) or r.clear_merchant),
                           ("درگاه ربات فروش: " + ("روشن" if want_shop else "خاموش"), r.shop_on is not None or r.clear_merchant),
                           ("درگاه پنل نماینده: " + ("روشن" if want_rep else "خاموش"), r.rep_on is not None or r.clear_merchant),
                           ("حالت آزمایشی", r.sandbox is not None), ("آدرس‌ها", api_base is not None or base_url is not None or proxy is not None),
                           ("مهلت/سقف", r.minutes is not None or r.max_amount is not None),
                           ("رزرو اشتراک: " + ("روشن" if (r.reserve_enabled if r.reserve_enabled is not None else cur["shop"]["reserve"]["enabled"]) else "خاموش"),
                            r.reserve_enabled is not None or r.reserve_max is not None)) if v]
    _aud("تنظیمات زرین‌پال و رزرو", "", "، ".join(what), "sys")
    return {"ok": True, **_zp_admin_view(C.load_config_ro())}


@app.post("/api/zp/test", dependencies=[Depends(guard)])
async def zp_test():
    """تست اتصال: یک درخواست پرداخت ۱٬۰۰۰ تومانی می‌سازد. تا کسی پرداختش نکند هیچ اثری ندارد و خودش منقضی می‌شود."""
    try:
        await Z.request_payment(Z.MIN_TOMAN, "تست اتصال")
    except Z.ZPError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


# ── وب‌هوک تأیید خودکار (پیامک واریز بانک) ──
# عمومی است (بدون نشست)؛ فقط با رمز مخفی کار می‌کند. هر خطا یک پاسخ یکسان می‌دهد تا چیزی لو نرود.
_hook_fails: dict[str, list[float]] = {}
_hook_ok: list[float] = []
_HOOK_MAX_BODY = 4096


def _hook_text(ctype: str, raw: bytes) -> tuple[str, str]:
    """(متن پیامک، رمز داخل بدنه). JSON، فرم یا متن ساده."""
    body = raw.decode("utf-8", "replace")
    if "json" in ctype:
        try:
            d = json.loads(body)
        except ValueError:
            d = None
        if isinstance(d, dict):
            txt = next((str(d[k]) for k in ("text", "message", "body", "sms", "content", "msg") if isinstance(d.get(k), (str, int))), "")
            return txt, str(d.get("secret") or d.get("key") or "")
        return "", ""
    if "x-www-form-urlencoded" in ctype:
        from urllib.parse import parse_qs
        q = parse_qs(body, keep_blank_values=True)
        pick = lambda *ks: next((q[k][0] for k in ks if q.get(k)), "")  # noqa: E731
        return pick("text", "message", "body", "sms", "content", "msg"), pick("secret", "key")
    return body, ""


@app.post("/api/shop/sms-hook")
async def shop_sms_hook(request: Request):
    deny = JSONResponse({"ok": False}, status_code=403)
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _hook_fails.get(ip, []) if now - t < 600]
    if len(recent) >= 10:
        return JSONResponse({"ok": False}, status_code=429)
    au = C.load_config_ro()["shop"]["auto"]
    try:
        if not au["enabled"] or len(au["secret"]) < 24:
            raise PermissionError
        if int(request.headers.get("content-length") or 0) > _HOOK_MAX_BODY:
            raise PermissionError
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > _HOOK_MAX_BODY:
                raise PermissionError
        text, body_key = _hook_text(request.headers.get("content-type", "").lower(), raw)
        bearer = request.headers.get("authorization", "")
        got = request.headers.get("x-hook-secret") or (bearer[7:] if bearer.lower().startswith("bearer ") else "") or body_key or request.query_params.get("key", "")
        if not got or not secrets.compare_digest(got.encode(), au["secret"].encode()):
            raise PermissionError
    except PermissionError:
        _hook_fails[ip] = recent + [now]
        C.prune_attempts(_hook_fails, now, 600)
        return deny
    _hook_fails.pop(ip, None)
    _hook_ok[:] = [t for t in _hook_ok if now - t < 60] + [now]
    if len(_hook_ok) > 60:                                           # حداکثر ۶۰ پیامک در دقیقه
        return JSONResponse({"ok": False}, status_code=429)
    if not text.strip():
        return {"ok": True, "res": "empty"}
    token = C.load_config_ro()["shop"]["token"]
    if not token:
        return {"ok": False, "res": "no_shop_token"}
    async def _run():
        async with Bot(token) as b:
            return await shop.auto_confirm(b, text)
    task = asyncio.create_task(_run())                               # اگر فرستنده‌ی پیامک وسط کار قطع کرد، انجام سفارش نیمه‌کاره نمی‌ماند
    _bg.add(task)
    task.add_done_callback(_bg.discard)
    try:
        r = await asyncio.wait_for(asyncio.shield(task), 8)
    except asyncio.TimeoutError:
        return {"ok": True, "res": "processing"}
    return {"ok": True, "res": r["res"]}


# ── پلن‌ها و قیمت‌ها ──
class ShopPlanReq(BaseModel):
    template: str = Field(min_length=1, max_length=80)
    name: str = Field(default="", max_length=60)
    price: int = Field(ge=1, le=10 ** 9)


class ShopPlanEditReq(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    price: int | None = Field(default=None, ge=0, le=10 ** 9)
    active: bool | None = None


@app.post("/api/shop/plans", dependencies=[Depends(guard)])
def shop_plan_add(r: ShopPlanReq):
    out: dict = {}

    def mut(c):
        if r.template not in c["templates"]:
            raise ValueError("تمپلت پیدا نشد.")
        ids = {x["id"] for x in c["shop"]["plans"]}
        n = 1
        while f"p{n}" in ids:
            n += 1
        pl = {"id": f"p{n}", "name": (r.name.strip() or r.template)[:60], "template": r.template, "price": r.price, "active": True}
        c["shop"]["plans"].append(pl)
        out.update(pl)
    update_config(mut)
    _aud("پلن فروشگاه", out["id"], f"افزودن «{out['name']}» — قیمت {r.price:,}", "sys")
    return {"ok": True, "plan": out}


@app.post("/api/shop/plans/{pid}", dependencies=[Depends(guard)])
def shop_plan_edit(pid: str, r: ShopPlanEditReq):
    out: dict = {}

    def mut(c):
        pl = shop.plan_get(c["shop"], pid)
        if not pl:
            raise ValueError("پلن پیدا نشد.")
        if r.name is not None and r.name.strip():
            pl["name"] = r.name.strip()[:60]
        if r.price is not None:
            pl["price"] = r.price
        if r.active is not None:
            pl["active"] = r.active
        out.update(pl)
    update_config(mut)
    _aud("پلن فروشگاه", pid, f"ویرایش «{out['name']}» — قیمت {out['price']:,}" + ("" if out["active"] else " (غیرفعال)"), "sys")
    return {"ok": True, "plan": out}


@app.post("/api/shop/plans/{pid}/move/{direction}", dependencies=[Depends(guard)])
def shop_plan_move(pid: str, direction: str):
    if direction not in ("up", "down"):
        raise HTTPException(400, "جهت نامعتبر است.")
    update_config(lambda c: shop.move_plan(c, pid, -1 if direction == "up" else 1))
    _aud("پلن فروشگاه", pid, "تغییر ترتیب", "sys")
    return {"ok": True}


@app.post("/api/shop/plans/{pid}/delete", dependencies=[Depends(guard)])
def shop_plan_delete(pid: str):
    def mut(c):
        if not shop.plan_get(c["shop"], pid):
            raise ValueError("پلن پیدا نشد.")
        c["shop"]["plans"] = [x for x in c["shop"]["plans"] if x["id"] != pid]
    update_config(mut)
    _aud("پلن فروشگاه", pid, "حذف", "sys")
    return {"ok": True}


# ── سفارش‌ها و رسیدها ──
@app.get("/api/shop/orders", dependencies=[Depends(guard)])
def shop_orders(status: str = Query("open", max_length=12), kind: str = Query("", max_length=8), q: str = Query("", max_length=40),
                      offset: int = Query(0, ge=0, le=10 ** 5), limit: int = Query(20, ge=1, le=50)):
    s = C.load_config_ro()["shop"]
    custs = s["customers"]
    needle = q.strip().lstrip("@#").lower()
    items = []
    for o in reversed(s["orders"]):
        st = o["status"]
        if status == "open" and st not in ("pending", "failed"):
            continue
        if status not in ("open", "all", "") and st != status:
            continue
        if kind and o.get("kind") != kind:
            continue
        if needle:
            cu = custs.get(str(o["uid"])) or {}
            if not (needle == str(o["uid"]) or needle == o["id"].lower() or needle in (cu.get("username") or "").lower() or needle in (cu.get("name") or "").lower()
                    or needle in str(o.get("username") or "").lower()):
                continue
        items.append(o)
    page = items[offset:offset + limit]
    return {"total": len(items), "items": [_order_view(o, custs) for o in page]}


_receipt_cache: dict[str, tuple[str, bytes]] = {}          # file_id ← (content-type, bytes)؛ حداکثر ۴۰ عکس اخیر (باز کردن دوباره‌ی رسید بدون رفت‌وبرگشت به تلگرام)


@app.get("/api/shop/orders/{oid}/receipt", dependencies=[Depends(guard)])
async def shop_receipt(oid: str):
    o = shop.order_get(oid)
    if not o or not o.get("file"):
        raise HTTPException(404, "عکس رسید پیدا نشد.")
    hit = _receipt_cache.get(o["file"])
    if hit:
        return Response(hit[1], media_type=hit[0], headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})
    try:
        async with Bot(_shop_token()) as b:
            f = await asyncio.wait_for(b.get_file(o["file"]), 20)
            data = bytes(await asyncio.wait_for(f.download_as_bytearray(), 30))
            path = (f.file_path or "").lower()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"دریافت عکس از تلگرام ناموفق بود ({e.__class__.__name__}).")
    ctype = "image/png" if path.endswith(".png") else "image/webp" if path.endswith(".webp") else "image/gif" if path.endswith(".gif") else "image/jpeg"
    _receipt_cache[o["file"]] = (ctype, data)
    while len(_receipt_cache) > 40:
        _receipt_cache.pop(next(iter(_receipt_cache)))
    return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


async def _shop_fulfil(oid: str) -> dict:
    async with Bot(_shop_token()) as b:
        await shop.fulfil(b, oid)
    o = shop.order_get(oid) or {}
    return {"status": o.get("status", ""), "result": o.get("result", ""), "err": o.get("err", "")}


def _claim_web(oid: str, allowed: tuple) -> dict:
    try:
        return shop.order_claim(oid, 0, allowed)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/shop/orders/{oid}/approve", dependencies=[Depends(guard)])
async def shop_order_approve(oid: str):
    _shop_token()
    o = await asyncio.to_thread(_claim_web, oid, ("pending",))
    _aud("تأیید رسید فروشگاه", oid, f"{shop.KIND_FA.get(o['kind'], o['kind'])} — {o['amount']:,} تومان", "wallet")
    return {"ok": True, **(await _shop_fulfil(oid))}


@app.post("/api/shop/orders/{oid}/retry", dependencies=[Depends(guard)])
async def shop_order_retry(oid: str):
    _shop_token()
    await asyncio.to_thread(_claim_web, oid, ("failed",))
    _aud("تلاش مجدد سفارش فروشگاه", oid, "", "wallet")
    return {"ok": True, **(await _shop_fulfil(oid))}


@app.post("/api/shop/orders/{oid}/credit", dependencies=[Depends(guard)])
async def shop_order_credit(oid: str, request: Request):
    """سفارشِ ناموفق را انجام نمی‌دهد و مبلغش را به کیف پول مشتری اضافه می‌کند."""
    token = _shop_token()
    o = await asyncio.to_thread(_claim_web, oid, ("failed",))
    try:
        w = await asyncio.to_thread(shop.wallet_apply, o["uid"], o["amount"], "refund", f"اعتبار سفارش #{oid}", "credit:" + oid)
        o = await asyncio.to_thread(shop.order_update, oid, status="credited", dts=int(time.time())) or o
    except ValueError as e:
        await asyncio.to_thread(shop.order_update, oid, status="failed")      # برگردان تا ادمین دوباره تلاش کند
        raise HTTPException(409, str(e))
    _aud("اعتبار سفارش فروشگاه به کیف پول", str(o["uid"]), f"#{oid}", "wallet")
    async with Bot(token) as b:
        await shop._tell(b, o["uid"], f"💰 سفارش #{oid} انجام نشد و مبلغ <b>{shop.money(o['amount'])}</b> تومان به کیف پول شما اضافه شد.\nموجودی: <b>{shop.money(w['balance'])}</b> تومان")
        await shop._edit_admin_msgs(b, o, "💰 توسط ادمین وب‌پنل به کیف پول مشتری اضافه شد.")
    return {"ok": True, "balance": w["balance"]}


class ShopRejectReq(BaseModel):
    reason_key: str = Field(default="a", max_length=2)
    reason: str = Field(default="", max_length=200)


@app.post("/api/shop/orders/{oid}/reject", dependencies=[Depends(guard)])
async def shop_order_reject(oid: str, r: ShopRejectReq):
    token = _shop_token()
    reason = r.reason.strip() or shop.REJECT_REASONS.get(r.reason_key, shop.REJECT_REASONS["a"])
    try:
        o = await asyncio.to_thread(shop.order_reject, oid, 0, reason)
    except ValueError as e:
        raise HTTPException(409, str(e))
    _aud("رد رسید فروشگاه", oid, reason, "wallet")
    async with Bot(token) as b:
        await shop._tell(b, o["uid"], f"❌ <b>رسید سفارش #{o['id']} رد شد.</b>\nدلیل: {C.esc(reason)}\n\nاگر پرداخت کرده‌اید با پشتیبانی تماس بگیرید.")
        await shop._edit_admin_msgs(b, o, "❌ توسط ادمین وب‌پنل رد شد.")
    return {"ok": True}


# ── مشتری‌ها ──
def _cust_view(uid: str, c: dict, norders: int) -> dict:
    return {"uid": uid, "name": c["name"], "username": c["username"], "balance": c["balance"], "joined": c["joined"], "banned": c["banned"],
            "services": len(c["services"]), "orders": norders, "test": c.get("test", 0), "test_user": c.get("test_user", "")}


@app.get("/api/shop/customers", dependencies=[Depends(guard)])
def shop_customers(q: str = Query("", max_length=40), offset: int = Query(0, ge=0, le=10 ** 5), limit: int = Query(20, ge=1, le=50)):
    s = C.load_config_ro()["shop"]
    needle = q.strip().lstrip("@").lower()
    norders: dict[str, int] = {}
    for o in s["orders"]:
        norders[str(o["uid"])] = norders.get(str(o["uid"]), 0) + 1
    rows = [(uid, c) for uid, c in s["customers"].items()
            if not needle or needle == uid or needle in (c["username"] or "").lower() or needle in (c["name"] or "").lower()]
    rows.sort(key=lambda kv: -kv[1]["joined"])
    return {"total": len(rows), "items": [_cust_view(u, c, norders.get(u, 0)) for u, c in rows[offset:offset + limit]]}


@app.get("/api/shop/customers/{uid}", dependencies=[Depends(guard)])
def shop_customer(uid: str):
    s = C.load_config_ro()["shop"]
    c = s["customers"].get(uid)
    if not c:
        raise HTTPException(404, "مشتری پیدا نشد.")
    mine = [o for o in s["orders"] if str(o["uid"]) == uid]
    return {**_cust_view(uid, c, len(mine)), "service_list": [x["u"] for x in c["services"][-30:]], "log": c["log"][-15:][::-1],
            "recent": [_order_view(o, s["customers"]) for o in mine[-8:][::-1]]}


class ShopWalletReq(BaseModel):
    amount: int = Field(ge=1, le=10 ** 9)
    sign: int = Field(default=1)
    note: str = Field(default="", max_length=80)
    code: str = Field(default="", max_length=64)


@app.post("/api/shop/customers/{uid}/wallet", dependencies=[Depends(guard)])
async def shop_customer_wallet(uid: str, r: ShopWalletReq, request: Request):
    if r.sign not in (1, -1):
        raise HTTPException(400, "نوع عملیات نامعتبر است.")
    if not uid.lstrip("-").isdigit():
        raise HTTPException(400, "شناسه نامعتبر است.")
    await _gate_code(request, r.code, r.amount, "این شارژ/کسر کیف پول مشتری")
    key = (request.headers.get("idempotency-key") or "").strip()[:40]
    txid = ("web:" + key) if re.fullmatch(r"[A-Za-z0-9_-]{8,40}", key) else None
    note = (r.note.strip() or "توسط ادمین وب‌پنل")
    try:
        w = await asyncio.to_thread(shop.wallet_apply, int(uid), r.sign * r.amount, "charge" if r.sign > 0 else "deduct", note, txid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if w.get("dup"):
        return {"ok": True, "balance": w["balance"], "dup": True}
    if r.sign > 0:
        tok = C.load_config_ro()["shop"]["token"]
        if tok:
            try:
                async with Bot(tok) as b:
                    await shop._tell(b, int(uid), f"✅ کیف پول شما <b>{shop.money(r.amount)}</b> تومان شارژ شد.\nموجودی: <b>{shop.money(w['balance'])}</b> تومان")
            except Exception:  # noqa: BLE001
                log.exception("notify customer wallet")
    return {"ok": True, "balance": w["balance"]}


@app.post("/api/shop/customers/{uid}/test-reset", dependencies=[Depends(guard)])
def shop_customer_test_reset(uid: str):
    """به مشتری اجازه‌ی یک تست رایگان دیگر می‌دهد (مثلاً وقتی ساخت تستش مبهم ماند)."""
    def mut(c):
        cu = c["shop"]["customers"].get(uid)
        if cu is None:
            raise ValueError("مشتری پیدا نشد.")
        cu["test"], cu["test_user"] = 0, ""
    try:
        update_config(mut)
    except ValueError as e:
        raise HTTPException(404, str(e))
    _aud("بازنشانی تست رایگان مشتری", uid, "", "sys")
    return {"ok": True}


@app.post("/api/shop/force/check", dependencies=[Depends(guard)])
async def shop_force_check():
    """آیا ربات فروش می‌تواند عضویت را در کانال‌های تنظیم‌شده بررسی کند؟ (ادمین کانال بودن لازم است)"""
    tok = _shop_token()
    chans = C.load_config_ro()["shop"]["force"]["channels"]
    if not chans:
        raise HTTPException(400, "کانالی تنظیم نشده است.")
    out = []
    async with Bot(tok) as b:
        me = await asyncio.wait_for(b.get_me(), 15)
        for ch in chans:
            chat = int(ch["chat"]) if ch["chat"].lstrip("-").isdigit() else ch["chat"]
            try:
                m = await asyncio.wait_for(b.get_chat_member(chat, me.id), 15)
                ok = m.status in ("administrator", "creator")
                out.append({"chat": ch["chat"], "ok": ok, "msg": "✅ ربات ادمین کانال است" if ok else f"⚠️ ربات ادمین نیست (وضعیت: {m.status})"})
            except Exception as e:  # noqa: BLE001
                out.append({"chat": ch["chat"], "ok": False, "msg": f"❌ {str(e)[:120]}"})
    return {"bot": me.username, "items": out}


# ── کد تخفیف ──
class ShopCodeReq(BaseModel):
    code: str = Field(min_length=3, max_length=20)
    kind: str = Field(pattern="^(percent|amount)$")
    value: int = Field(ge=1, le=10 ** 9)
    max: int = Field(default=0, ge=0, le=10 ** 6)             # کل دفعات استفاده (۰ = نامحدود)
    per_user: int = Field(default=1, ge=1, le=100)
    days: int = Field(default=0, ge=0, le=3650)               # اعتبار از همین حالا، به روز (۰ = بدون انقضا)
    plans: list[str] = Field(default_factory=list, max_length=50)
    note: str = Field(default="", max_length=80)


@app.get("/api/shop/codes", dependencies=[Depends(guard)])
def shop_codes():
    s = C.load_config_ro()["shop"]
    uses: dict[str, int] = {}
    for o in s["orders"]:
        if o.get("code") and o["status"] not in shop._CODE_DEAD:
            uses[o["code"]] = uses.get(o["code"], 0) + 1
    return {"items": [{"code": k, **v, "used": uses.get(k, 0)} for k, v in sorted(s["codes"].items(), key=lambda kv: -kv[1]["created"])],
            "plans": [{"id": p["id"], "name": p["name"]} for p in s["plans"]]}


@app.post("/api/shop/codes", dependencies=[Depends(guard)])
def shop_code_save(r: ShopCodeReq):
    code = re.sub(r"\s", "", r.code).upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,20}", code):
        raise HTTPException(400, "کد فقط حروف انگلیسی، عدد، - و _ (۳ تا ۲۰ کاراکتر) باشد.")
    if r.kind == "percent" and not 1 <= r.value <= 100:
        raise HTTPException(400, "درصد تخفیف بین ۱ تا ۱۰۰ باشد.")

    def mut(c):
        sh = c["shop"]
        old = sh["codes"].get(code)
        ids = {p["id"] for p in sh["plans"]}
        sh["codes"][code] = {"kind": r.kind, "value": r.value, "max": r.max, "per_user": r.per_user,
                             "exp": int(time.time()) + r.days * 86400 if r.days else 0, "active": True,
                             "plans": [x for x in r.plans if x in ids], "note": r.note.strip(), "created": (old or {}).get("created") or int(time.time())}
    update_config(mut)
    _aud("کد تخفیف فروشگاه", code, f"{r.value}{'٪' if r.kind == 'percent' else ' تومان'}", "sys")
    return {"ok": True}


class ShopCodeToggleReq(BaseModel):
    active: bool


@app.post("/api/shop/codes/{code}/active", dependencies=[Depends(guard)])
def shop_code_active(code: str, r: ShopCodeToggleReq):
    def mut(c):
        if code not in c["shop"]["codes"]:
            raise ValueError("کد پیدا نشد.")
        c["shop"]["codes"][code]["active"] = r.active
    try:
        update_config(mut)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True}


@app.post("/api/shop/codes/{code}/delete", dependencies=[Depends(guard)])
def shop_code_delete(code: str):
    update_config(lambda c: c["shop"]["codes"].pop(code, None))
    _aud("حذف کد تخفیف فروشگاه", code, "", "sys")
    return {"ok": True}


# ── یادآوری انقضا و حجم ──
class ShopRemindReq(BaseModel):
    enabled: bool
    days: list[int] = Field(max_length=4)
    usage: int = Field(ge=50, le=99)
    wb_enabled: bool | None = None                  # بازگشت مشتری؛ None = تنظیم فعلی بدون تغییر
    wb_days: int | None = Field(default=None, ge=1, le=60)
    wb_percent: int | None = Field(default=None, ge=1, le=90)
    wb_hours: int | None = Field(default=None, ge=6, le=168)


@app.post("/api/shop/remind", dependencies=[Depends(guard)])
def shop_remind_save(r: ShopRemindReq):
    days = sorted({d for d in r.days if 1 <= d <= 30}, reverse=True)
    if not days:
        raise HTTPException(400, "حداقل یک روز (۱ تا ۳۰) وارد کنید.")

    def mut(c):
        old = c["shop"]["remind"].get("winback") or {}
        c["shop"]["remind"] = {"enabled": r.enabled, "days": days, "usage": r.usage, "winback": {
            "enabled": old.get("enabled", False) if r.wb_enabled is None else r.wb_enabled,
            "after_days": r.wb_days or old.get("after_days", 3), "percent": r.wb_percent or old.get("percent", 15),
            "hours": r.wb_hours or old.get("hours", 48)}}
    update_config(mut)
    wbs = C.load_config_ro()["shop"]["remind"]["winback"]
    _aud("یادآوری انقضای فروشگاه", "", f"{'روشن' if r.enabled else 'خاموش'}؛ روزها {days}؛ حجم {r.usage}٪؛ بازگشت مشتری "
         f"{'روشن' if wbs['enabled'] else 'خاموش'} ({wbs['after_days']} روز بعد، {wbs['percent']}٪، {wbs['hours']} ساعت)", "sys")
    return {"ok": True}


# ── پیام همگانی ──
_BC_AUD = {"all": "همه‌ی مشتری‌ها", "buyers": "مشتری‌هایی که سرویس دارند", "nobuyers": "مشتری‌هایی که هنوز سرویس ندارند", "wallet": "مشتری‌هایی که موجودی کیف پول دارند"}


def _bc_targets(s: dict, aud: str) -> list[int]:
    out = []
    for uid, c in s["customers"].items():
        if c["banned"]:
            continue
        if aud == "buyers" and not c["services"]:
            continue
        if aud == "nobuyers" and c["services"]:
            continue
        if aud == "wallet" and c["balance"] <= 0:
            continue
        out.append(int(uid))
    return out


@app.get("/api/shop/broadcast", dependencies=[Depends(guard)])
def shop_broadcast_info():
    s = C.load_config_ro()["shop"]
    return {"audiences": [{"key": k, "name": v, "count": len(_bc_targets(s, k))} for k, v in _BC_AUD.items()], "last": s["bcast"], "has_token": bool(s["token"])}


class ShopBroadcastReq(BaseModel):
    text: str = Field(min_length=1, max_length=3500)
    audience: str = Field(pattern="^(all|buyers|nobuyers|wallet)$")


async def _broadcast_run(token: str, bid: str, text: str, targets: list[int]) -> None:
    sent = failed = 0

    def prog(done: bool):
        def mut(c):
            b = c["shop"]["bcast"]
            if b.get("id") == bid:
                b.update(sent=sent, failed=failed, running=not done)
                if done:
                    b["done_ts"] = int(time.time())
        update_config(mut)
    try:
        async with Bot(token) as b:
            for n, uid in enumerate(targets, 1):
                for attempt in range(3):
                    try:
                        await b.send_message(uid, text, disable_web_page_preview=True)
                        sent += 1
                        break
                    except RetryAfter as e:
                        await asyncio.sleep(min(60, float(e.retry_after) + 1))
                    except (Forbidden, TelegramError):
                        failed += 1                        # ربات را بلاک کرده یا چت پیدا نشد
                        break
                else:
                    failed += 1
                await asyncio.sleep(0.05)                  # ~۲۰ پیام در ثانیه (زیر سقف تلگرام)
                if n % 25 == 0:
                    await asyncio.to_thread(prog, False)
    except Exception:  # noqa: BLE001
        log.exception("broadcast")
    finally:
        await asyncio.to_thread(prog, True)


@app.post("/api/shop/broadcast", dependencies=[Depends(guard)])
async def shop_broadcast(r: ShopBroadcastReq):
    tok = _shop_token()
    s = C.load_config_ro()["shop"]
    last = s["bcast"]
    if last.get("running") and time.time() - int(last.get("ts") or 0) < 7200:
        raise HTTPException(409, "یک ارسال همگانی هنوز در حال انجام است؛ صبر کنید تا تمام شود.")
    targets = _bc_targets(s, r.audience)
    if not targets:
        raise HTTPException(400, "مخاطبی برای این گروه پیدا نشد.")
    bid = secrets.token_hex(4)
    text = r.text.strip()

    def mut(c):
        c["shop"]["bcast"] = {"id": bid, "ts": int(time.time()), "audience": r.audience, "text": text[:120], "total": len(targets), "sent": 0, "failed": 0, "running": True}
    await asyncio.to_thread(update_config, mut)
    _aud("پیام همگانی فروشگاه", bid, f"{_BC_AUD[r.audience]} — {len(targets)} نفر", "sys")
    t = asyncio.create_task(_broadcast_run(tok, bid, text, targets))
    _bg.add(t)
    t.add_done_callback(_bg.discard)
    return {"ok": True, "total": len(targets)}


class ShopBanReq(BaseModel):
    banned: bool


@app.post("/api/shop/customers/{uid}/ban", dependencies=[Depends(guard)])
def shop_customer_ban(uid: str, r: ShopBanReq):
    def mut(c):
        cu = c["shop"]["customers"].get(uid)
        if cu is None:
            raise ValueError("مشتری پیدا نشد.")
        cu["banned"] = r.banned
    update_config(mut)
    _aud("مسدود/آزاد کردن مشتری فروشگاه", uid, "مسدود" if r.banned else "آزاد", "sys")
    return {"ok": True}


# ───────────────────────────── مینی‌اپ تلگرام (مشتری‌های فروشگاه) ─────────────────────────────
# ───────────────────────────── افزودن خودکار به Happ ─────────────────────────────
# صفحه‌ی عمومی واسط: دکمه‌ی تلگرام اینجا می‌آید و مرورگر را به happ://add/<sub> می‌برد.
# برای جلوگیری از سوءاستفاده (open redirect) فقط لینک‌هایی که روی دامنه‌ی ساب پنل‌های همین ربات هستند پذیرفته می‌شوند.
_HAPP_PAGE = """<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>افزودن به Happ</title>
<style>body{font-family:Tahoma,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}
.c{max-width:380px;padding:24px}a.b{display:block;margin:12px 0;padding:14px;border-radius:12px;background:#2563eb;color:#fff;text-decoration:none;font-weight:bold}
a.s{background:#334155}p{line-height:1.9;color:#94a3b8;font-size:14px}</style></head><body><div class="c">
<h2>📲 در حال باز کردن Happ…</h2>
<p>اگر برنامه خودکار باز نشد، دکمه‌ی زیر را بزنید.</p>
<a class="b" id="go" href="__DEEP__">➕ افزودن اشتراک به Happ</a>
<p>برنامه را نصب ندارید؟ اول نصب کنید، بعد دوباره دکمه‌ی بالا را بزنید:</p>
<a class="b s" href="https://play.google.com/store/apps/details?id=com.happproxy">Google Play</a>
<a class="b s" href="https://apps.apple.com/us/app/happ-proxy-utility/id6504287215">App Store</a>
<p>اگر باز هم باز نشد، لینک این صفحه را در مرورگر اصلی گوشی (Chrome/Safari) باز کنید.</p>
</div><script>setTimeout(function(){location.href=document.getElementById('go').href},300)</script></body></html>"""


def _happ_sub_allowed(sub: str) -> bool:
    from urllib.parse import urlsplit
    sp = urlsplit(sub)
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return False
    cfg = C.load_config_ro()
    for pn in cfg["panels"]:
        for k in ("sub_url", "panel_url"):
            u = str(pn.get(k) or "").strip()
            if u and (urlsplit(u if "://" in u else "//" + u).hostname or "").lower() == sp.hostname.lower():
                return True
    return False


@app.get("/happ", response_class=HTMLResponse)
async def happ_redirect(u: str = Query("", max_length=1500)):
    import base64
    from html import escape
    try:
        sub = base64.urlsafe_b64decode(u + "=" * (-len(u) % 4)).decode()
    except Exception:  # noqa: BLE001
        return HTMLResponse("لینک نامعتبر است.", status_code=400)
    if not _happ_sub_allowed(sub):
        return HTMLResponse("لینک نامعتبر است.", status_code=400)
    return HTMLResponse(_HAPP_PAGE.replace("__DEEP__", escape("happ://add/" + sub, quote=True)), headers=_PAGE_HEADERS)


# ورود فقط با امضای initData تلگرام (HMAC با توکن ربات فروش) است؛ بدون کوکی/رمز.
MINI = os.path.join(C.BASE_DIR, "miniapp.html")
_mini_cache = {"mtime": 0.0, "data": ""}
_mini_hits: dict[int, list[float]] = {}
_mini_link_hits: dict[int, list[float]] = {}   # اتصال سرویس با لینک: حداکثر ۵ تلاش در دقیقه برای هر مشتری
_MINI_MAX_IMG_B64 = 2_600_000   # ~1.9MB تصویر


@app.get("/app", response_class=HTMLResponse)
async def mini_page():
    try:
        page = _read_cached(MINI, _mini_cache)
    except OSError:
        log.error("miniapp.html کنار webapp.py پیدا نشد: %s", MINI)
        return HTMLResponse(f"miniapp.html در مسیر {MINI} پیدا نشد؛ فایل را کنار webapp.py بگذارید.", status_code=404)
    return HTMLResponse(page, headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "frame-ancestors https://web.telegram.org https://*.telegram.org"})


def _mini_user(init: str, token: str) -> dict:
    import hashlib
    import hmac
    from urllib.parse import parse_qsl
    bad = HTTPException(401, "نشست نامعتبر است؛ مینی‌اپ را از داخل ربات باز کنید.")
    if not token or not init:
        raise bad
    pairs = dict(parse_qsl(init, keep_blank_values=True))
    got = pairs.pop("hash", "")
    chk = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not got or not hmac.compare_digest(hmac.new(key, chk.encode(), hashlib.sha256).hexdigest(), got):
        raise bad
    try:
        ad = int(pairs.get("auth_date") or 0)
        if ad <= 0 or time.time() - ad > 86400 or ad > time.time() + 60:      # نه قدیمی‌تر از ۲۴ ساعت، نه در آینده
            raise bad
        u = json.loads(pairs.get("user") or "{}")
        full_name = f"{u.get('first_name') or ''} {u.get('last_name') or ''}".strip()
        return {"id": int(u["id"]), "name": full_name, "username": str(u.get("username") or "")}
    except (ValueError, KeyError, TypeError):
        raise bad


_mini_bot: dict[str, str] = {}


async def _mini_bot_name(token: str) -> str:
    """یوزرنیم ربات فروش؛ یک‌بار از تلگرام گرفته و نگه داشته می‌شود."""
    if token not in _mini_bot:
        try:
            _mini_bot[token] = (await asyncio.wait_for(Bot(token).get_me(), 8)).username or ""
        except Exception:  # noqa: BLE001
            return ""
    return _mini_bot[token]


async def _mini_auth(init: str, *, allow_closed: bool = False) -> tuple[dict, int, dict]:
    s = C.load_config_ro()["shop"]
    uinfo = _mini_user(init, s["token"])
    uid = uinfo["id"]
    now = time.time()
    hits = [t for t in _mini_hits.get(uid, []) if now - t < 10]
    if len(hits) >= 25:
        raise HTTPException(429, "تعداد درخواست‌ها زیاد است؛ چند لحظه صبر کنید.")
    hits.append(now)
    _mini_hits[uid] = hits
    C.prune_attempts(_mini_hits, now, 10, cap=5000)
    cu = await asyncio.to_thread(shop.customer_touch, uid, uinfo["name"], uinfo["username"])
    if cu.get("banned") and not C.is_admin(uid):
        raise HTTPException(403, "دسترسی شما به فروشگاه محدود شده است.")
    if not allow_closed and not s["enabled"] and not C.is_admin(uid):
        raise HTTPException(403, "فروشگاه موقتاً بسته است؛ بعداً سر بزنید.")
    return s, uid, cu


def _mini_order_view(o: dict, s: dict) -> dict:
    st = o.get("status", "")
    mode = o.get("mode", "manual")
    pay_amt = int(o.get("pay_amount") or 0)
    return {
        "id": o["id"],
        "kind": o["kind"],
        "kind_fa": shop.KIND_FA.get(o["kind"], o["kind"]),
        "pname": o.get("pname", ""),
        "username": o.get("username", ""),
        "amount": int(o.get("amount") or 0),
        "orig": int(o.get("orig") or 0),
        "disc": int(o.get("disc") or 0),
        "code": o.get("code", ""),
        "status": st,
        "status_fa": shop.STATUS_FA.get(st, st),
        "mode": mode,
        "method": o.get("method", "card"),
        "pay_amount": pay_amt,
        "pay_rial": pay_amt * 10 if pay_amt else 0,
        "exp": int(o.get("exp") or 0),
        "ts": int(o.get("ts") or 0),
        "err": o.get("err", ""),
        "reason": o.get("reason", ""),
        "result": o.get("result", ""),
        "cards": [dict(c) for c in s["cards"]] if st == "new" and mode in ("manual", "auto") else [],
        "receipt_hours": s["receipt_hours"],
        "auto_minutes": s["auto"]["minutes"],
    }


async def _mini_attach_sub(ov: dict, o: dict | None) -> dict:
    """اگر سفارش خرید با موفقیت انجام شده باشد، لینک ساب و Happ اکانت ساخته‌شده را به خروجی اضافه می‌کند."""
    if not o or o.get("status") != "done" or o.get("kind") != "buy" or not o.get("result"):
        return ov
    try:
        cfg = C.load_config_ro()
        pid = o.get("pid") or shop.shop_panel(cfg)
        api = C.get_api(pid)
        if api.is_configured():
            u = await asyncio.wait_for(api.request("GET", api.upath(o["result"])), 10)
            if isinstance(u, dict):
                sub = api.full_sub(u.get("subscription_url", "")) or ""
                if sub:
                    ov["sub"] = sub
                    ov["happ"] = C.happ_page_url(sub)
    except Exception:  # noqa: BLE001
        pass
    return ov


class MiniReq(BaseModel):
    init: str = Field(default="", max_length=4096)


class MiniCodeReq(BaseModel):
    init: str = Field(default="", max_length=4096)
    plan_id: str = Field(min_length=1, max_length=20)
    code: str = Field(min_length=1, max_length=32)


class MiniOrderReq(BaseModel):
    init: str = Field(default="", max_length=4096)
    kind: str = Field(pattern="^(buy|renew|reserve|topup)$")
    plan_id: str = Field(default="", max_length=20)
    amount: int = Field(default=0, ge=0, le=10 ** 10)
    username: str = Field(default="", max_length=64)
    code: str = Field(default="", max_length=32)
    method: str = Field(default="wallet", pattern="^(wallet|zp|auto|manual)$")


class MiniReceiptReq(BaseModel):
    init: str = Field(default="", max_length=4096)
    text: str = Field(default="", max_length=300)
    image_b64: str = Field(default="", max_length=_MINI_MAX_IMG_B64)


class MiniRevokeReq(BaseModel):
    init: str = Field(default="", max_length=4096)
    username: str = Field(min_length=1, max_length=64)


class MiniLinkReq(BaseModel):
    init: str = Field(default="", max_length=4096)
    link: str = Field(min_length=8, max_length=1500)


class MiniQrReq(BaseModel):
    init: str = Field(default="", max_length=4096)
    text: str = Field(min_length=1, max_length=2000)


@app.post("/api/mini/me")
async def mini_me(r: MiniReq):
    s, uid, cu = await _mini_auth(r.init, allow_closed=True)
    if s["force"]["enabled"] and not C.is_admin(uid):
        try:
            async with Bot(s["token"]) as b:
                miss = await shop.missing_channels(b, uid)
            if miss:
                return {
                    "force": [{"chat": ch["chat"], "url": shop._chan_url(ch)} for ch in miss if shop._chan_url(ch)],
                    "bot": await _mini_bot_name(s["token"]),
                }
        except Exception:  # noqa: BLE001
            log.exception("mini force check")
    plans = [{"id": p["id"], "name": p["name"], "price": p["price"], "info": shop._plan_line(t)} for p, t in shop._active_plans()]
    svcs = (cu or {}).get("services", [])[:20]
    rsv_cfg = s["reserve"]

    async def one(sv):
        try:
            u, api = await asyncio.wait_for(shop._service_info(sv), 12)
        except Exception:  # noqa: BLE001
            u, api = None, None
        if not u:
            return {"name": sv["u"], "ok": False}
        st = u.get("status", "unknown")
        sub = api.full_sub(u.get("subscription_url", "")) or ""
        queue = C.next_plans_view(u) if (rsv_cfg["enabled"] or C._raw_plans(u)) else []
        return {
            "name": sv["u"],
            "ok": True,
            "status": st,
            "used": C.fmt_gb(u.get("used_traffic", 0) or 0),
            "limit": C.fmt_gb(u.get("data_limit") or 0),
            "pct": round((u.get("used_traffic", 0) or 0) * 100 / u["data_limit"]) if u.get("data_limit") else 0,
            "expire": C.fmt_expire(u.get("expire"), st, u.get("on_hold_expire_duration")),
            "sub": sub,
            "happ": C.happ_page_url(sub) if sub else "",
            "queue": [{"gb": x["gb"], "days": x["days"]} for x in queue],
            "can_reserve": bool(rsv_cfg["enabled"] and len(queue) < rsv_cfg["max"] and plans and not any(x.get("broken") for x in queue)),
        }

    services = await asyncio.gather(*[one(sv) for sv in svcs])
    orders = [_mini_order_view(o, s) for o in reversed(s["orders"]) if o["uid"] == uid][:15]
    wlog = list(reversed((cu or {}).get("log") or []))[:15]
    zp = s["zp"]
    auto = s["auto"]
    return {
        "enabled": s["enabled"],
        "balance": (cu or {}).get("balance", 0),
        "known": True,
        "welcome": s["welcome"],
        "support": s["support"],
        "plans": plans,
        "services": services,
        "orders": orders,
        "log": wlog,
        "bot": await _mini_bot_name(s["token"]),
        "test": shop.test_available() and not (cu or {}).get("test"),
        "now": int(time.time()),
        "cfg": {
            "min_topup": s["min_topup"],
            "max_topup": s["max_topup"],
            "has_cards": bool(s["cards"]),
            "has_codes": any(d["active"] for d in s["codes"].values()),
            "zp_ok": Z.shop_ready(zp),
            "zp_min": Z.MIN_TOMAN,
            "zp_max": zp["max_amount"],
            "auto_ok": bool(auto["enabled"] and s["cards"]),
            "auto_max": auto["max_amount"],
            "reserve_enabled": rsv_cfg["enabled"],
        },
    }


@app.post("/api/mini/code-check")
async def mini_code_check(r: MiniCodeReq):
    _s, uid, _cu = await _mini_auth(r.init)
    try:
        code, off, final = await asyncio.to_thread(shop.code_check, uid, r.code, r.plan_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "code": code, "disc": off, "final": final}


@app.post("/api/mini/order")
async def mini_order_create(r: MiniOrderReq):
    s, uid, _cu = await _mini_auth(r.init)
    if r.method == "wallet":
        try:
            o = await asyncio.to_thread(shop.order_pay_wallet, uid, r.kind, r.plan_id, r.username, r.code)
        except ValueError as e:
            raise HTTPException(400, str(e))
        async with Bot(s["token"]) as b:
            await shop.fulfil(b, o["id"])
        fresh_o = shop.order_get(o["id"]) or o
        fresh_cu = shop.customer_get(uid) or {}
        ov = await _mini_attach_sub(_mini_order_view(fresh_o, shop.shop_cfg()), fresh_o)
        return {"ok": True, "order": ov, "balance": fresh_cu.get("balance", 0)}

    if r.method == "zp":
        try:
            o = await asyncio.to_thread(shop.order_new, uid, r.kind, r.plan_id, r.amount, r.username, r.code, "zp")
        except ValueError as e:
            raise HTTPException(400, str(e))
        what = shop.KIND_FA[o["kind"]] + (f" — {o.get('pname')}" if o.get("pname") else "")
        try:
            auth, url = await Z.request_payment(o["amount"], f"{what} #{o['id']}")
            await asyncio.to_thread(Z.pay_new, "order", o["id"], uid, o["amount"], auth)
        except (Z.ZPError, ValueError) as e:
            log.warning("mini zarinpal start failed (order %s): %s", o["id"], e)
            try:
                await asyncio.to_thread(shop.order_cancel, o["id"], uid)
            except ValueError:
                pass
            await shop.zp_warn_admins(None, "start", f"⚠️ <b>ساخت پرداخت زرین‌پال ناموفق بود</b>\n{C.esc(e)}\n\nتنظیمات درگاه را در وب‌پنل ← فروشگاه ← زرین‌پال بررسی کنید.")
            raise HTTPException(502, "ساخت پرداخت آنلاین الان ممکن نشد. لطفاً دقایقی بعد دوباره امتحان کنید یا روش دیگری را انتخاب کنید.")
        return {"ok": True, "url": url, "order": _mini_order_view(o, shop.shop_cfg())}

    # کارت‌به‌کارت: auto یا manual
    try:
        o = await asyncio.to_thread(shop.order_new, uid, r.kind, r.plan_id, r.amount, r.username, r.code, r.method)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "order": _mini_order_view(o, shop.shop_cfg())}


@app.post("/api/mini/order/{oid}/status")
async def mini_order_status(oid: str, r: MiniReq):
    s, uid, _cu = await _mini_auth(r.init, allow_closed=True)
    o = shop.order_get(oid)
    if not o or o["uid"] != uid:
        raise HTTPException(404, "سفارش پیدا نشد.")
    if o["status"] == "new" and o.get("mode") == "zp":
        auth = o.get("zp") or next((p["auth"] for p in reversed(s["zp"]["pays"]) if p["kind"] == "order" and p["ref"] == oid and p["auth"]), "")
        if auth:
            res = await Z.finalize(auth, None)
        else:
            res = {"state": "missing"}
        if res["state"] in ("order_ok", "credited", "stuck"):
            async with Bot(s["token"]) as b:
                await shop.zp_after(b, res)
    fresh_o = shop.order_get(oid) or o
    fresh_cu = shop.customer_get(uid) or {}
    ov = await _mini_attach_sub(_mini_order_view(fresh_o, shop.shop_cfg()), fresh_o)
    return {"ok": True, "order": ov, "balance": fresh_cu.get("balance", 0)}


@app.post("/api/mini/order/{oid}/cancel")
async def mini_order_cancel(oid: str, r: MiniReq):
    _s, uid, _cu = await _mini_auth(r.init, allow_closed=True)
    try:
        await asyncio.to_thread(shop.order_cancel, oid, uid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/mini/order/{oid}/receipt")
async def mini_order_receipt(oid: str, r: MiniReceiptReq):
    import base64
    import io
    s, uid, _cu = await _mini_auth(r.init, allow_closed=True)
    o = shop.order_get(oid)
    if not o or o["uid"] != uid:
        raise HTTPException(404, "سفارش پیدا نشد.")
    if o["status"] != "new" or o.get("mode") == "zp":
        raise HTTPException(400, "این سفارش دیگر منتظر رسید نیست.")
    text = (r.text or "").strip()
    img_raw = (r.image_b64 or "").strip()
    if not img_raw and len(text) < 4:
        raise HTTPException(400, "لطفاً عکس رسید را انتخاب کنید یا شماره پیگیری (حداقل ۴ کاراکتر) بنویسید.")
    img_bytes = b""
    if img_raw:
        if "," in img_raw and img_raw.startswith("data:"):
            img_raw = img_raw.split(",", 1)[1]
        try:
            img_bytes = base64.b64decode(img_raw, validate=True)
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "فرمت تصویر نامعتبر است.")
        if len(img_bytes) < 64 or len(img_bytes) > 1_900_000:
            raise HTTPException(400, "حجم تصویر باید کمتر از ۱.۸ مگابایت باشد.")
        if not (img_bytes.startswith(b"\xff\xd8\xff") or img_bytes.startswith(b"\x89PNG") or (img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP") or img_bytes[:4] == b"GIF8"):
            raise HTTPException(400, "فقط تصویر (JPG/PNG/WEBP) مجاز است.")

    cfg = C.load_config_ro()
    admins = cfg.get("admin_ids") or []
    file_id = fuid = ""
    sent_first: list[list] = []
    async with Bot(s["token"]) as b:
        if img_bytes:
            if not admins:
                raise HTTPException(502, "ادمین برای دریافت رسید تنظیم نشده است.")
            preview = {**o, "status": "pending", "rts": int(time.time()), "text": text[:300]}
            cap = shop.order_text(preview)[:1020]
            kb = shop.order_kb(preview)
            for aid in admins:
                try:
                    bio = io.BytesIO(img_bytes)
                    bio.name = f"receipt_{oid}.jpg"
                    msg = await b.send_photo(aid, bio, caption=cap, parse_mode=shop.HTML, reply_markup=kb)
                    if msg.photo:
                        file_id = msg.photo[-1].file_id
                        fuid = msg.photo[-1].file_unique_id
                    sent_first.append([aid, msg.message_id, True])
                    break
                except TelegramError as e:
                    log.warning("mini receipt send_photo to %s failed: %s", aid, e)
            if not file_id:
                raise HTTPException(502, "ارسال تصویر رسید به تلگرام ناموفق بود؛ دوباره تلاش کنید.")
        try:
            o = await asyncio.to_thread(shop.order_receipt, oid, uid, file_id, fuid, text)
        except ValueError as e:
            for aid, mid, _ in sent_first:
                try:
                    await b.delete_message(aid, mid)
                except TelegramError:
                    pass
            raise HTTPException(400, str(e))
        if img_bytes:
            # ارسال به بقیه‌ی ادمین‌ها با file_id ثبت‌شده
            rem_sent = []
            for aid in admins:
                if any(x[0] == aid for x in sent_first):
                    continue
                try:
                    m2 = await b.send_photo(aid, file_id, caption=shop.order_text(o)[:1020], parse_mode=shop.HTML, reply_markup=shop.order_kb(o))
                    rem_sent.append([aid, m2.message_id, True])
                except TelegramError:
                    pass
            await asyncio.to_thread(shop.order_update, oid, adm=sent_first + rem_sent)
        else:
            sent = await shop._notify_admins(b, shop.order_text(o), shop.order_kb(o))
            await asyncio.to_thread(shop.order_update, oid, adm=sent)

    fresh_o = shop.order_get(oid) or o
    return {"ok": True, "order": _mini_order_view(fresh_o, shop.shop_cfg())}


@app.post("/api/mini/revoke")
async def mini_revoke(r: MiniRevokeReq):
    _s, uid, cu = await _mini_auth(r.init)
    sv = next((x for x in (cu or {}).get("services", []) if x["u"] == r.username), None)
    if not sv:
        raise HTTPException(404, "این سرویس متعلق به شما نیست.")
    wait = shop.rev_reserve(uid, sv["u"])
    if wait:
        raise HTTPException(429, f"لطفاً {wait} ثانیه صبر کنید و دوباره تلاش کنید.")
    cfg = C.load_config_ro()
    pid = sv["pid"] if sv["pid"] and C.get_panel(cfg, sv["pid"]) else cfg["active_panel"]
    api = C.get_api(pid)
    if not api.is_configured():
        shop.rev_release(uid, sv["u"])
        raise HTTPException(502, "پنل در دسترس نیست؛ کمی بعد دوباره امتحان کنید.")
    try:
        res = await asyncio.wait_for(api.request("POST", api.upath(sv["u"]) + "/revoke_sub"), 20)
    except Exception as e:  # noqa: BLE001
        shop.rev_release(uid, sv["u"])
        log.warning("mini revoke %s: %s", sv["u"], e)
        raise HTTPException(502, "تغییر لینک الان ممکن نشد؛ کمی بعد دوباره امتحان کنید.")
    C.audit_event("فروشگاه (مینی‌اپ)", "تغییر لینک اشتراک توسط مشتری", str(uid), f"{sv['u']} — لینک قبلی از کار افتاد", cat="user")
    raw_sub = (res if isinstance(res, dict) else {}).get("subscription_url", "")
    if not raw_sub:
        try:
            fresh_u = await asyncio.wait_for(api.request("GET", api.upath(sv["u"])), 15)
            if isinstance(fresh_u, dict):
                raw_sub = fresh_u.get("subscription_url", "")
        except Exception:  # noqa: BLE001
            pass
    sub = api.full_sub(raw_sub) or ""
    return {"ok": True, "sub": sub, "happ": C.happ_page_url(sub) if sub else ""}


@app.post("/api/mini/link")
async def mini_link(r: MiniLinkReq):
    _s, uid, _cu = await _mini_auth(r.init)
    if not shop.rate_allow(_mini_link_hits, uid, 5, 60):
        raise HTTPException(429, "تلاش‌های زیاد؛ یک دقیقه بعد دوباره امتحان کنید.")
    try:
        hit = await shop.find_service_by_link(r.link)
    except Exception:  # noqa: BLE001
        log.exception("mini link lookup")
        hit = None
    if not hit:
        raise HTTPException(404, "این لینک در سیستم پیدا نشد. لینک ساب کامل را وارد کنید.")
    pid, uname, _ = hit
    try:
        res = await asyncio.to_thread(shop.customer_link_service, uid, pid, uname)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if res == "taken":
        raise HTTPException(409, f"سرویس {uname} قبلاً به حساب دیگری وصل شده است؛ به پشتیبانی پیام بدهید.")
    return {"ok": True, "username": uname, "status": res}


@app.post("/api/mini/test")
async def mini_test(r: MiniReq):
    s, uid, _cu = await _mini_auth(r.init)
    cfg = C.load_config_ro()
    if not shop.test_available(cfg):
        raise HTTPException(400, "تست رایگان فعلاً فعال نیست.")
    claim = await asyncio.to_thread(shop._test_claim, uid, True)
    if claim == "used":
        raise HTTPException(400, "شما قبلاً تست رایگان گرفته‌اید (هر نفر فقط یک‌بار).")
    if claim == "off":
        raise HTTPException(400, "تست رایگان فعلاً فعال نیست.")
    try:
        res = await shop._create_test(uid)
    except shop.FulfilError as e:
        if e.clean:
            await asyncio.to_thread(shop._test_claim, uid, False)
            raise HTTPException(502, "ساخت تست الان ممکن نشد؛ کمی بعد دوباره امتحان کنید.")
        async with Bot(s["token"]) as b:
            await shop._notify_admins(b, f"⚠️ ساخت تست رایگان (مینی‌اپ) برای {shop.label(shop.customer_get(uid), uid)} نتیجه‌ی مبهم داشت ({C.esc(e)}).")
        raise HTTPException(502, "ساخت تست با مشکل روبه‌رو شد؛ پشتیبانی بررسی می‌کند.")
    except Exception:  # noqa: BLE001
        log.exception("mini give_test")
        raise HTTPException(502, "خطای غیرمنتظره؛ پشتیبانی بررسی می‌کند.")
    sub = res["results"][0]["sub"]
    async with Bot(s["token"]) as b:
        try:
            await C.send_results(b, uid, res["results"], res["header"], cfg["max_qr"], True)
            await b.send_message(uid, f"🎁 تست رایگان شما آماده است.\n⏳ اعتبار: {shop._hours_fa(cfg['shop']['test']['hours'])}")
        except Exception:  # noqa: BLE001
            log.exception("mini send test result")
        await shop._notify_admins(b, f"🎁 تست رایگان (مینی‌اپ): <code>{C.esc(res['username'])}</code> برای {shop.label(shop.customer_get(uid), uid)}")
    return {"ok": True, "username": res["username"], "sub": sub, "happ": C.happ_page_url(sub) if sub else "", "hours": cfg["shop"]["test"]["hours"]}


@app.post("/api/mini/qr")
async def mini_qr(r: MiniQrReq):
    await _mini_auth(r.init, allow_closed=True)                 # محدودیت تعداد + چک مسدودی (قبلاً فقط امضا چک می‌شد)
    png = await asyncio.to_thread(C.make_qr_png, r.text)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


# ═════════════════════════════ PWA (Manifest & Icon) ═════════════════════════════
_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#6366f1"/><stop offset="100%" stop-color="#22d3ee"/>'
    '</linearGradient></defs>'
    '<rect width="512" height="512" rx="120" fill="url(#g)"/>'
    '<text x="256" y="340" text-anchor="middle" font-family="system-ui,sans-serif" '
    'font-size="290" font-weight="800" fill="#ffffff">R</text></svg>'
)


@app.get("/icon.svg")
async def pwa_icon():
    return Response(_ICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/manifest.json")
async def pwa_manifest():
    return JSONResponse({
        "name": "پنل مدیریت ربکا",
        "short_name": "ربکا",
        "start_url": "/",
        "display": "standalone",
        "dir": "rtl",
        "lang": "fa",
        "background_color": "#090d16",
        "theme_color": "#6366f1",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
    }, headers={"Cache-Control": "public, max-age=3600"})


# ═════════════════════════════ عملیات دسته‌ای کاربران ═════════════════════════════
class BulkReq(BaseModel):
    names: list[str] = Field(min_length=1, max_length=100)
    action: str
    template: str | None = None
    service_id: int | None = None


@app.post("/api/bulk", dependencies=[Depends(guard)])
async def bulk_users(req: BulkReq, api: RebeccaClient = Depends(P)):
    if req.action not in C.BULK_ACTIONS:
        raise HTTPException(400, "عملیات نامعتبر است.")
    cfg = load_config()
    tpl = None
    if req.action == "renew":
        if not req.template or req.template not in cfg["templates"]:
            raise HTTPException(400, "تمپلت معتبر انتخاب کنید.")
        tpl = cfg["templates"][req.template]
    if req.action == "service" and req.service_id is None:
        raise HTTPException(400, "سرویس مقصد را انتخاب کنید.")
    names = list(dict.fromkeys(str(n).strip() for n in req.names if str(n).strip()))[:100]
    if not names:
        raise HTTPException(400, "هیچ کاربری انتخاب نشده است.")
    ok, failed = await C.bulk_apply(api, names, req.action, service_id=req.service_id, tpl=tpl)
    if req.action in ("enable", "disable") and ok:
        await asyncio.to_thread(C.unpaid_clear, api.pid, ok)
    _aud(f"عملیات دسته‌ای ({C.BULK_ACTIONS[req.action]})", f"{len(ok)} کاربر",
         f"پنل: {api.name}؛ موفق: {len(ok)}؛ ناموفق: {len(failed)}")
    return {"ok": ok, "failed": [{"username": n, "reason": r} for n, r in failed]}


# ═════════════════════════════ سلامت کانفیگ‌ها (Proxy Checker) ═════════════════════════════
class CheckerCfgReq(BaseModel):
    enabled: bool = True
    alerts: bool = True
    interval: int = Field(300, ge=60, le=3600)
    timeout: int = Field(6, ge=2, le=20)
    fails: int = Field(2, ge=1, le=10)
    panel: str = ""
    username: str = ""
    sub_url: str = ""
    links: str = ""
    ignore: str = ""


@app.get("/api/checker", dependencies=[Depends(guard)])
async def checker_get():
    cfg = checker.get_cfg()
    return {"cfg": cfg, "view": checker.view(), "has_source": checker.has_source(cfg)}


@app.post("/api/checker/run", dependencies=[Depends(guard)])
async def checker_run():
    res = await checker.run_check(alerts=False)
    return {"view": checker.view(), "skipped": res.get("skipped", "")}


@app.post("/api/checker/settings", dependencies=[Depends(guard)])
async def checker_save(req: CheckerCfgReq):
    data = req.model_dump()
    update_config(lambda c: c.__setitem__("checker", data))
    _aud("تنظیمات سلامت کانفیگ‌ها", "checker", f"فعال: {req.enabled}؛ بازه: {req.interval}ثانیه", cat="sys")
    cfg = checker.get_cfg()
    return {"ok": True, "cfg": cfg, "has_source": checker.has_source(cfg)}
