#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""تست امنیتی «از دید مهاجم» برای وب‌پنل ربکا (rebecca-bot).

این اسکریپت دقیقاً همان کارهایی را انجام می‌دهد که یک مهاجم بیرونی انجام می‌دهد:
  • گشتن دنبال مسیرهای API که بدون ورود جواب می‌دهند
  • دور زدن CSRF (ارسال درخواست تغییردهنده بدون هدر X-Requested-With)
  • حمله‌ی حدس رمز (brute-force) و بررسی قفل شدن نرخ
  • دست‌کاری کوکی نشست (تغییر امضا، جعل کاربر)
  • بررسی پرچم‌های کوکی (HttpOnly/SameSite/Secure) و هدرهای امنیتی (CSP/XFO/nosniff/...)
  • open redirect در /happ، path traversal در بکاپ‌ها، CSV injection، نشت رازها در JSON
  • جدا بودن نشست ادمین از نماینده و برعکس
  • تست قابلیت‌های تازه: مدیریت نشست‌ها (sessions) و نمره‌ی امنیت (posture)

دو حالت اجرا:
  1) درون‌فرآیندی (پیش‌فرض): یک کانفیگ موقت می‌سازد و خود webapp را با TestClient بالا می‌آورد:
         python security_audit.py
  2) روی سرور واقعی (از بیرون، مثل مهاجم):
         python security_audit.py --url https://panel.example.com
         python security_audit.py --url https://panel.example.com --user admin --password '...' --bruteforce

خروجی: جدول PASS/FAIL با شدت هر مورد. کد خروج ۱ اگر مورد FAIL وجود داشته باشد.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PUBLIC_API = ("/api/login", "/api/logout", "/api/me", "/api/rep/", "/api/mini/", "/api/shop/sms-hook", "/api/zp/callback")
PUBLIC_PAGES = ("/", "/login", "/happ", "/app", "/icon.svg", "/manifest.json")
CSRF = {"X-Requested-With": "rebecca"}

# مسیرهای حساسی که نباید بدون هدر CSRF تغییر کنند (برای حالت --url که لیست مسیرها در دسترس نیست)
SENSITIVE_POSTS = [
    "/api/settings", "/api/security/2fa/disable", "/api/security/2fa/begin", "/api/security/settings",
    "/api/reps/r1/wallet", "/api/reps/r1/delete", "/api/reps/r1/password", "/api/templates/delete",
    "/api/panels/delete", "/api/panels/active", "/api/cleanup", "/api/core/restart", "/api/bulk",
    "/api/backup/restore", "/api/backup/settings", "/api/backup/send", "/api/shop/settings",
    "/api/shop/orders/o1/approve", "/api/shop/orders/o1/reject", "/api/shop/orders/o1/credit",
    "/api/user/x1/reset", "/api/user/x1/revoke", "/api/user/x1/toggle", "/api/user/x1/edit",
    "/api/user/x1/renew", "/api/sessions/revoke-others", "/api/logout",
]

PUBLIC_GETS = [
    "/", "/login", "/app", "/icon.svg", "/manifest.json", "/happ",
    "/api/state", "/api/me", "/api/security", "/api/security/posture", "/api/sessions",
    "/api/settings", "/api/audit", "/api/backup", "/api/reps", "/api/shop", "/api/zp",
    "/api/rep/users", "/api/rep/wallet", "/api/rep/dashboard", "/api/users", "/api/report",
    "/api/health", "/api/ssl", "/api/live", "/api/notifications", "/api/templates", "/api/defaults",
]


class Result:
    def __init__(self, name: str, ok: bool, severity: str, detail: str, group: str = ""):
        self.name, self.ok, self.severity, self.detail, self.group = name, ok, severity, detail, group


class Auditor:
    def __init__(self, client, live: bool = False):
        self.c = client
        self.live = live
        self.res: list[Result] = []
        self.admin_cookie: dict = {}
        self.rep_cookie: dict = {}
        self.user = "admin"
        self.pw = "Audit!Passw0rd#2026"
        self.base_url = ""
        self.bruteforce = False

    # ---------------------------------------------------------------- helpers
    def add(self, name: str, ok: bool, detail: str = "", severity: str = "HIGH", group: str = "") -> None:
        self.res.append(Result(name, bool(ok), severity, detail, group))

    def run(self, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — یک تست خراب نباید بقیه را متوقف کند
            self.add(getattr(fn, "__name__", "test"), False, f"خطای غیرمنتظره: {type(e).__name__}: {e}", "HIGH", "crash")

    def _reset_fails(self) -> None:
        if not self.live:
            try:
                import webapp as W
                W._fails.clear()
                W._fails_user.clear()
                W._fails_all.clear()
            except Exception:  # noqa: BLE001
                pass

    def _login(self, user: str, pw: str) -> "object":
        rr = self.c.post("/api/login", json={"user": user, "password": pw, "remember": False}, headers=CSRF)
        try:
            self.c.cookies.clear()      # کوکی در jar کلاینت نماند؛ هر تست کوکی را خودش دستی می‌فرستد (وگرنه تست‌های «بدون ورود» واقعاً وارد می‌شوند)
        except Exception:  # noqa: BLE001
            pass
        return rr

    # ---------------------------------------------------------------- tests
    def t_unauth_api_blocked(self) -> None:
        """هیچ مسیر API مدیریتی نباید بدون نشست جواب ۲۰۰ بدهد."""
        leaks = []
        if not self.live:
            import webapp as W
            targets = []
            for r in W.app.routes:
                p = getattr(r, "path", "")
                if not p.startswith("/api/") or p in PUBLIC_API or any(p.startswith(x) for x in PUBLIC_API if x.endswith("/")):
                    continue
                if p == "/api/rep" or p.startswith("/api/rep/"):
                    continue
                for m in sorted(getattr(r, "methods", {"GET"}) or {"GET"}):
                    if m in ("HEAD", "OPTIONS"):
                        continue
                    targets.append((m, p))
        else:
            targets = [("GET", p) for p in PUBLIC_GETS if p.startswith("/api/") and p not in PUBLIC_API]
        for m, p in sorted(set(targets)):
            url = p.replace("{", "x").replace("}", "")
            try:
                rr = self.c.request(m, url, headers=CSRF, json={} if m == "POST" else None, follow_redirects=False)
            except Exception as e:  # noqa: BLE001
                leaks.append(f"{m} {url} → {type(e).__name__}")
                continue
            if rr.status_code in (200, 201, 204):
                leaks.append(f"{m} {url} → {rr.status_code}")
            elif rr.status_code >= 500:
                leaks.append(f"{m} {url} → {rr.status_code} (خطای سرور)")
        self.add("دسترسی بدون ورود به APIهای مدیریتی مسدود است", not leaks,
                 f"{len(leaks)} مسیر نشت کرد: {', '.join(leaks[:6])}" if leaks else "همه‌ی مسیرها ۴۰۱/۴۰۳ دادند", "CRITICAL", "auth")

    def t_index_requires_login(self) -> None:
        rr = self.c.get("/", follow_redirects=False)
        ok = rr.status_code in (302, 303, 307) and "/login" in rr.headers.get("location", "")
        self.add("صفحه‌ی اصلی بدون ورود به /login هدایت می‌شود", ok, f"status={rr.status_code} location={rr.headers.get('location', '')}", "HIGH", "auth")

    def t_login_csrf_required(self) -> None:
        rr = self.c.post("/api/login", json={"user": self.user, "password": self.pw, "remember": False})
        ok = rr.status_code == 403 and not rr.cookies.get("rb_session")
        self.add("ورود بدون هدر CSRF رد می‌شود", ok, f"status={rr.status_code}", "HIGH", "csrf")

    def t_login_wrong_password(self) -> None:
        self._reset_fails()
        rr = self._login(self.user, "definitely-wrong-password")
        ok = rr.status_code == 401 and "rb_session" not in rr.cookies and "rb_session" not in rr.headers.get("set-cookie", "")
        self.add("رمز اشتباه: ۴۰۱ و بدون کوکی نشست", ok, f"status={rr.status_code}", "HIGH", "auth")
        self._reset_fails()

    def t_login_bruteforce(self) -> None:
        if self.live and not getattr(self, "bruteforce", False):
            self.add("قفل نرخ بعد از ۵ تلاش ناموفق (۴۲۹)", True, "در حالت --url بدون --bruteforce انجام نشد", "HIGH", "ratelimit")
            return
        self._reset_fails()
        codes = []
        for _ in range(6):
            codes.append(self._login(self.user, "wrong-" + secrets.token_hex(3)).status_code)
        ok = codes[-1] == 429 and 401 in codes
        self.add("قفل نرخ بعد از ۵ تلاش ناموفق (۴۲۹)", ok, f"کدها: {codes}", "HIGH", "ratelimit")
        self._reset_fails()

    def t_xff_spoof(self) -> None:
        if self.live and not getattr(self, "bruteforce", False):
            self.add("جعل X-Forwarded-For قفل نرخ را دور نمی‌زند", True, "در حالت --url بدون --bruteforce انجام نشد", "HIGH", "ratelimit")
            return
        self._reset_fails()
        codes = []
        for i in range(20):               # با چرخش XFF/IP، قفلِ IP دور می‌خورد ولی قفلِ نام کاربری (۱۵ در ۵ دقیقه) باید بگیرد
            r = self.c.post("/api/login", json={"user": self.user, "password": "bad"}, headers={**CSRF, "X-Forwarded-For": f"203.0.113.{i + 10}"})
            codes.append(r.status_code)
            if r.status_code == 429:
                break
        ok = codes[-1] == 429
        self.add("جعل X-Forwarded-For قفل نرخ را دور نمی‌زند", ok, f"تلاش‌ها: {len(codes)} — کد آخر: {codes[-1]}", "HIGH", "ratelimit")
        self._reset_fails()

    def t_login_cookie_flags(self) -> None:
        self._reset_fails()
        rr = self._login(self.user, self.pw)
        sc = rr.headers.get("set-cookie", "")
        low = sc.lower()
        need_secure = (not self.live) or self.base_url.startswith("https://")
        ok = (rr.status_code == 200 and "rb_session=" in sc and "httponly" in low and "samesite=strict" in low
              and "path=/" in low and ("secure" in low or not need_secure))
        self.add("کوکی نشست: HttpOnly + SameSite=Strict + Secure + Path=/", ok,
                 (sc.split(";", 1)[1].strip() if ";" in sc else f"status={rr.status_code} no-set-cookie")
                 + ("" if need_secure else " (روی http تست شد؛ Secure فقط با HTTPS ست می‌شود)"), "HIGH", "session")
        if rr.status_code == 200:
            self.admin_cookie = {"rb_session": rr.cookies.get("rb_session") or ""}

    def t_session_tamper(self) -> None:
        if not self.admin_cookie.get("rb_session"):
            self.add("دست‌کاری کوکی نشست رد می‌شود", False, "ورود موفق انجام نشد", "HIGH", "session")
            return
        tok = self.admin_cookie["rb_session"]
        bad1 = tok[:-1] + ("0" if tok[-1] != "0" else "1")             # امضا دست‌کاری
        bad2 = tok.replace("|", "|evil|", 1)                           # جعل نام کاربر
        c1 = self.c.get("/api/state", cookies={"rb_session": bad1})
        c2 = self.c.get("/api/state", cookies={"rb_session": bad2})
        ok = c1.status_code == 401 and c2.status_code == 401
        self.add("دست‌کاری کوکی نشست رد می‌شود", ok, f"امضای دست‌کاری‌شده={c1.status_code} کاربر جعلی={c2.status_code}", "CRITICAL", "session")

    def t_authenticated_state(self) -> None:
        rr = self.c.get("/api/state", cookies=self.admin_cookie)
        ok = rr.status_code == 200 and rr.headers.get("content-type", "").startswith("application/json")
        self.add("نشست معتبر ادمین به /api/state دسترسی دارد", ok, f"status={rr.status_code}", "HIGH", "session")

    def t_logout_csrf(self) -> None:
        rr = self.c.post("/api/logout", cookies=self.admin_cookie)
        ok = rr.status_code == 403
        self.add("خروج (logout) بدون هدر CSRF رد می‌شود", ok, f"status={rr.status_code}", "MEDIUM", "csrf")

    def t_csrf_all_mutations(self) -> None:
        fails = []
        for p in SENSITIVE_POSTS:
            rr = self.c.post(p, json={}, cookies=self.admin_cookie, follow_redirects=False)
            if rr.status_code != 403:
                fails.append(f"{p}→{rr.status_code}")
        self.add("همه‌ی POSTهای حساس بدون هدر CSRF رد می‌شوند", not fails,
                 ("موارد عبورکرده: " + ", ".join(fails[:8])) if fails else f"{len(SENSITIVE_POSTS)} مسیر بررسی شد", "HIGH", "csrf")

    def t_security_headers(self) -> None:
        rr = self.c.get("/login")
        h = {k.lower(): v for k, v in rr.headers.items()}
        need = {
            "content-security-policy": lambda v: "default-src 'self'" in v and "frame-ancestors 'none'" in v and "'unsafe-eval'" not in v,
            "x-frame-options": lambda v: v.upper() == "DENY",
            "x-content-type-options": lambda v: v.lower() == "nosniff",
            "referrer-policy": lambda v: v.lower() in ("no-referrer", "same-origin", "strict-origin", "strict-origin-when-cross-origin"),
            "permissions-policy": lambda v: "camera=()" in v and "microphone=()" in v,
            "cross-origin-opener-policy": lambda v: v.lower() == "same-origin",
            "cache-control": lambda v: "no-store" in v.lower(),
        }
        miss = [k for k, fn in need.items() if k not in h or not fn(h[k])]
        self.add("هدرهای امنیتی صفحه‌ی ورود کامل‌اند", not miss, ("ناقص/ناموجود: " + ", ".join(miss)) if miss else "CSP/XFO/nosniff/referrer/permissions/COOP/no-store", "HIGH", "headers")

    def t_extra_headers(self) -> None:
        rr = self.c.get("/login")
        h = {k.lower(): v for k, v in rr.headers.items()}
        miss = []
        if h.get("cross-origin-resource-policy", "").lower() != "same-origin":
            miss.append("cross-origin-resource-policy")
        if h.get("x-permitted-cross-domain-policies", "").lower() != "none":
            miss.append("x-permitted-cross-domain-policies")
        self.add("هدرهای سخت‌سازی تکمیلی (CORP / X-Permitted-Cross-Domain)", not miss, ("ناقص: " + ", ".join(miss)) if miss else "ok", "LOW", "headers")

    def t_api_no_store(self) -> None:
        rr = self.c.get("/api/state", cookies=self.admin_cookie)
        ok = "no-store" in rr.headers.get("cache-control", "").lower()
        self.add("پاسخ‌های API کش نمی‌شوند (no-store)", ok, f"cache-control={rr.headers.get('cache-control', '')}", "MEDIUM", "headers")

    def t_mini_csp(self) -> None:
        rr = self.c.get("/app")
        csp = rr.headers.get("content-security-policy", "")
        ok = rr.status_code == 200 and "frame-ancestors" in csp and "telegram.org" in csp and "x-frame-options" not in {k.lower() for k in rr.headers}
        self.add("CSP مینی‌اپ فقط فریم تلگرام را مجاز می‌کند", ok, csp or f"status={rr.status_code}", "MEDIUM", "headers")

    def t_happ_open_redirect(self) -> None:
        bad = base64.urlsafe_b64encode(b"https://evil.example/phish").decode().rstrip("=")
        rr = self.c.get("/happ", params={"u": bad})
        good_sub = base64.urlsafe_b64encode(b"https://panel.example.com:443/sub").decode().rstrip("=")
        r2 = self.c.get("/happ", params={"u": good_sub})
        ok = rr.status_code == 400 and r2.status_code in (200, 400)
        self.add("open redirect در /happ بسته است", ok, f"دامنه‌ی بیگانه={rr.status_code} دامنه‌ی ناشناخته={r2.status_code}", "HIGH", "redirect")

    def t_snapshot_traversal(self) -> None:
        codes = []
        for p in ("/api/backup/snapshots/..%2Fconfig.json", "/api/backup/snapshots/..%5Cconfig.json", "/api/backup/snapshots/%2e%2e%2fconfig.json", "/api/backup/snapshots/config.json"):
            rr = self.c.get(p, cookies=self.admin_cookie)
            codes.append(rr.status_code)
        ok = all(c in (400, 404) for c in codes)
        self.add("path traversal در دانلود بکاپ بسته است", ok, f"کدها: {codes}", "CRITICAL", "files")

    def t_csv_injection(self) -> None:
        if self.live:
            self.add("محافظت CSV injection", True, "فقط در حالت درون‌فرآیندی", "MEDIUM", "files")
            return
        import webapp as W
        payload = ["=cmd|' /C calc'!A0", "+1+1", "-2+3", "@SUM(A1:A9)", "\t=1+1", "ok"]
        rr = W._csv_response([payload], ["c1", "c2", "c3", "c4", "c5", "c6"], "t.csv")
        text = rr.body.decode("utf-8").splitlines()
        row = text[1].split(",")
        ok = all(c.startswith("'") for c in row[:5]) and row[5] == "ok"
        self.add("مقادیر فرمول‌مانند در CSV خنثی می‌شوند (CSV injection)", ok, f"سطر خروجی: {row[:5]}", "MEDIUM", "files")

    def t_admin_cookie_rep_api(self) -> None:
        rr = self.c.get("/api/rep/users", cookies=self.admin_cookie)
        ok = rr.status_code == 401
        self.add("کوکی ادمین به APIهای نماینده دسترسی ندارد", ok, f"status={rr.status_code}", "HIGH", "authz")

    def t_rep_session_isolation(self) -> None:
        if self.live:
            self.add("جداسازی نشست نماینده", True, "در حالت --url فقط با --user/--password", "HIGH", "authz")
            return
        self._reset_fails()
        rr = self._login("auditrep", "Rep!Passw0rd#2026")
        if rr.status_code != 200:
            self.add("جداسازی نشست نماینده", False, f"ورود نماینده ناموفق: {rr.status_code}", "HIGH", "authz")
            return
        rc = {"rb_rep": rr.cookies.get("rb_rep") or ""}
        a = self.c.get("/api/state", cookies=rc)
        b = self.c.get("/api/rep/wallet", cookies=rc)
        c3 = self.c.post("/api/rep/note", json={"username": "x", "note": "y"}, cookies=rc)
        ok = a.status_code == 401 and b.status_code == 200 and c3.status_code == 403
        self.add("نشست نماینده به API ادمین راه ندارد و CSRF دارد", ok, f"state={a.status_code} wallet={b.status_code} note-no-csrf={c3.status_code}", "HIGH", "authz")
        self._reset_fails()

    def t_no_secrets_in_state(self) -> None:
        rr = self.c.get("/api/state", cookies=self.admin_cookie)
        body = rr.text
        leaked = [k for k in ("bot_token", "password", "\"hash\"", "\"salt\"", "totp", "secret") if k in body.lower()]
        ok = rr.status_code == 200 and not leaked
        self.add("پاسخ /api/state راز (توکن/هش/2FA) لو نمی‌دهد", ok, ("کلیدهای مشکوک: " + ", ".join(leaked)) if leaked else "پاک", "HIGH", "leak")

    def t_no_secrets_in_settings(self) -> None:
        rr = self.c.get("/api/settings", cookies=self.admin_cookie)
        if rr.status_code != 200:
            self.add("پاسخ /api/settings راز لو نمی‌دهد", False, f"status={rr.status_code}", "HIGH", "leak")
            return
        j = rr.json()
        bad = []
        for k in ("hash", "salt", "secret", "recovery"):
            if k in j:
                bad.append(k)
        if j.get("totp") not in (True, False, None):
            bad.append("totp-secret")
        tok = str(j.get("bot_token") or "")
        if tok and "…" not in tok:
            bad.append("bot_token-not-masked")
        self.add("پاسخ /api/settings راز (توکن/هش/2FA) لو نمی‌دهد", not bad, (", ".join(bad) if bad else "پاک"), "HIGH", "leak")

    def t_method_not_allowed(self) -> None:
        rr = self.c.put("/api/state", json={}, cookies=self.admin_cookie, headers=CSRF)
        ok = rr.status_code == 405
        self.add("متد غیرمجاز روی مسیر (PUT) ۴۰۵ می‌دهد", ok, f"status={rr.status_code}", "LOW", "misc")

    def t_oversized_login(self) -> None:
        rr = self.c.post("/api/login", json={"user": "a" * 500, "password": "x" * 5000}, headers=CSRF)
        ok = rr.status_code in (400, 401, 413, 422) and rr.status_code != 500
        self.add("بدنه‌ی خیلی بزرگ ورود: خطای تمیز (نه ۵۰۰)", ok, f"status={rr.status_code}", "MEDIUM", "misc")

    def t_mini_initdata(self) -> None:
        rr = self.c.post("/api/mini/me", json={"init": "user=%7B%22id%22%3A1%7D&auth_date=1&hash=deadbeef"})
        ok = rr.status_code in (401, 403)
        self.add("initData جعلی مینی‌اپ رد می‌شود", ok, f"status={rr.status_code}", "HIGH", "auth")

    def t_sms_hook_secret(self) -> None:
        rr = self.c.post("/api/shop/sms-hook", json={"text": "واریز ۱۰۰۰۰۰", "secret": "wrong"})
        ok = rr.status_code in (403, 429)
        self.add("وب‌هوک پیامک با رمز اشتباه رد می‌شود", ok, f"status={rr.status_code}", "HIGH", "auth")

    def t_zp_callback_bad(self) -> None:
        rr = self.c.get("/api/zp/callback", params={"Authority": "!!bad!!", "Status": "OK"})
        ok = rr.status_code == 400
        self.add("بازگشت درگاه با Authority نامعتبر ۴۰۰ می‌دهد", ok, f"status={rr.status_code}", "LOW", "misc")

    # ---- قابلیت‌های تازه
    def t_sessions_feature(self) -> None:
        rr = self.c.get("/api/sessions", cookies=self.admin_cookie)
        if rr.status_code != 200:
            self.add("مدیریت نشست‌ها: فهرست نشست‌های فعال", False, f"status={rr.status_code}", "MEDIUM", "feature")
            return
        j = rr.json()
        items = j.get("items") if isinstance(j, dict) else j
        ok = isinstance(items, list) and len(items) >= 1 and any(x.get("current") for x in items)
        self.add("مدیریت نشست‌ها: فهرست نشست‌های فعال با نشانه‌ی نشست جاری", ok, f"{len(items or [])} نشست", "MEDIUM", "feature")
        # ورود دوم (دستگاه دوم) و ابطال آن از نشست اول
        before = {x["id"] for x in self.c.get("/api/sessions", cookies=self.admin_cookie).json().get("items", [])}
        self._reset_fails()
        r2 = self._login(self.user, self.pw)
        c2 = {"rb_session": r2.cookies.get("rb_session") or ""}
        self._reset_fails()
        sid2 = None
        lst = self.c.get("/api/sessions", cookies=self.admin_cookie).json().get("items", [])
        for x in lst:
            if x.get("id") not in before and not x.get("current"):
                sid2 = x.get("id")
        if not sid2:
            self.add("مدیریت نشست‌ها: ابطال نشست دیگر دستگاه‌ها", False, "نشست دوم در فهرست پیدا نشد", "MEDIUM", "feature")
            return
        rv = self.c.post(f"/api/sessions/{sid2}/revoke", cookies=self.admin_cookie, headers=CSRF)
        after = self.c.get("/api/state", cookies=c2)
        ok2 = rv.status_code == 200 and after.status_code == 401
        self.add("مدیریت نشست‌ها: ابطال نشست دیگر دستگاه‌ها فوراً اعمال می‌شود", ok2, f"revoke={rv.status_code} state-after={after.status_code}", "HIGH", "feature")

    def t_posture_feature(self) -> None:
        rr = self.c.get("/api/security/posture", cookies=self.admin_cookie)
        if rr.status_code != 200:
            self.add("نمره‌ی امنیت (posture) در دسترس است", False, f"status={rr.status_code}", "MEDIUM", "feature")
            return
        j = rr.json()
        ok = isinstance(j.get("score"), int) and 0 <= j["score"] <= 100 and isinstance(j.get("checks"), list) and len(j["checks"]) >= 5
        self.add("نمره‌ی امنیت (posture): امتیاز ۰..۱۰۰ و چک‌لیست", ok, f"score={j.get('score')} checks={len(j.get('checks') or [])}", "MEDIUM", "feature")

    def t_server_header(self) -> None:
        rr = self.c.get("/login")
        srv = rr.headers.get("server", "")
        ok = "uvicorn" not in srv.lower()
        self.add("هدر Server نام نرم‌افزار را لو نمی‌دهد", ok, f"server={srv or '(خالی)'}", "LOW", "headers")

    # ---------------------------------------------------------------- run all
    def run_all(self) -> None:
        tests = [
            self.t_unauth_api_blocked, self.t_index_requires_login, self.t_login_csrf_required,
            self.t_login_wrong_password, self.t_login_bruteforce, self.t_xff_spoof,
            self.t_login_cookie_flags, self.t_session_tamper, self.t_authenticated_state,
            self.t_logout_csrf, self.t_csrf_all_mutations, self.t_security_headers, self.t_extra_headers,
            self.t_api_no_store, self.t_mini_csp, self.t_happ_open_redirect, self.t_snapshot_traversal,
            self.t_csv_injection, self.t_admin_cookie_rep_api, self.t_rep_session_isolation,
            self.t_no_secrets_in_state, self.t_no_secrets_in_settings, self.t_method_not_allowed,
            self.t_oversized_login, self.t_mini_initdata, self.t_sms_hook_secret, self.t_zp_callback_bad,
            self.t_sessions_feature, self.t_posture_feature, self.t_server_header,
        ]
        if self.live:                      # در حالت زنده تست‌های قفل نرخ آخر اجرا می‌شوند تا IP تست‌کننده وسط کار بلاک نشود
            last = [self.t_login_bruteforce, self.t_xff_spoof]
            tests = [t for t in tests if t not in last] + last
        for fn in tests:
            self.run(fn)


def run_inprocess() -> Auditor:
    tmp = tempfile.mkdtemp(prefix="rebecca-audit-")
    os.environ["REBECCA_CONFIG"] = os.path.join(tmp, "config.json")
    import common as C
    C.load_config()
    pw = "Audit!Passw0rd#2026"
    C.update_config(lambda c: c["web"].update(C.hash_password(pw), user="admin", secret=secrets.token_hex(32)))
    try:
        C.create_rep("auditrep", "Rep!Passw0rd#2026")
    except ValueError:
        pass
    import webapp as W
    from fastapi.testclient import TestClient
    client = TestClient(W.app, base_url="https://testserver", raise_server_exceptions=False)
    a = Auditor(client, live=False)
    a.pw = pw
    return a


def run_live(url: str, user: str, pw: str, bruteforce: bool) -> Auditor:
    import httpx
    client = httpx.Client(base_url=url.rstrip("/"), timeout=20, follow_redirects=False, verify=False)  # noqa: S501
    a = Auditor(client, live=True)
    a.user, a.pw, a.bruteforce, a.base_url = user, pw, bruteforce, url.rstrip("/")
    if user and pw:
        a._reset_fails()
        rr = a._login(user, pw)
        if rr.status_code == 200:
            a.admin_cookie = {"rb_session": rr.cookies.get("rb_session") or ""}
    return a


def main() -> int:
    ap = argparse.ArgumentParser(description="تست امنیتی مهاجمانه وب‌پنل ربکا")
    ap.add_argument("--url", default="", help="آدرس سرور واقعی؛ خالی = اجرای درون‌فرآیندی")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="")
    ap.add_argument("--bruteforce", action="store_true", help="در حالت --url تست قفل نرخ هم اجرا شود (IP شما ۵ دقیقه بلاک می‌شود)")
    ap.add_argument("--json", default="", help="مسیر ذخیره‌ی گزارش JSON")
    args = ap.parse_args()

    if args.url:
        a = run_live(args.url, args.user, args.password, args.bruteforce)
        mode = f"LIVE {args.url}"
    else:
        a = run_inprocess()
        mode = "IN-PROCESS (TestClient)"
    a.run_all()

    print("=" * 78)
    print(f"گزارش تست امنیتی — {mode}")
    print("=" * 78)
    bad = 0
    for r in a.res:
        mark = "PASS" if r.ok else "FAIL"
        if not r.ok:
            bad += 1
        print(f"[{mark}] ({r.severity:<8}) {r.name}")
        if not r.ok or r.detail:
            print(f"        ↳ {r.detail}")
    total = len(a.res)
    passed = total - bad
    print("-" * 78)
    print(f"نتیجه: {passed}/{total} قبول — {bad} مورد نیازمند اصلاح")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"mode": mode, "passed": passed, "total": total,
                       "results": [{"name": r.name, "ok": r.ok, "severity": r.severity, "detail": r.detail} for r in a.res]},
                      f, ensure_ascii=False, indent=2)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
