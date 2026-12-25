#!/usr/bin/env python3
"""نقش‌ها و مجوزها برای همکاران وب‌پنل (غیر از مالک).

مالک (`owner`) همان ادمین فعلی وب‌پنل است و همه‌چیز را می‌تواند؛ رفتارش تغییر نکرده. همکار با یکی از نقش‌های
`finance` / `support` / `viewer` ساخته می‌شود. اصل: **هر مسیری که در جدول نیست فقط برای مالک است** (deny by default)،
پس مسیر تازه‌ای که بعدها اضافه شود تصادفاً به همکار باز نمی‌شود.
"""
from __future__ import annotations

import re

ROLES = {
    "owner": "مالک",
    "finance": "مالی",
    "support": "پشتیبان",
    "viewer": "مشاهده‌گر",
}
STAFF_ROLES = ("finance", "support", "viewer")

# اکشن‌ها
ACTIONS = (
    "users.read", "users.write", "users.delete",
    "reps.read", "reps.write", "wallet.write", "topups.resolve",
    "reports.read", "shop.read", "shop.write",
    "health.read", "audit.read",
)

MATRIX: dict[str, set[str]] = {
    "owner": set(ACTIONS) | {"*"},
    "finance": {"users.read", "reps.read", "wallet.write", "topups.resolve", "reports.read", "shop.read", "audit.read", "health.read"},
    "support": {"users.read", "users.write", "reps.read", "reports.read", "shop.read", "health.read"},
    "viewer": {"users.read", "reps.read", "reports.read", "shop.read", "health.read"},
}

# (متد یا *, الگوی مسیر) ← اکشن. اولین تطابق برنده است.
_R = lambda m, p, a: (m, re.compile(p), a)          # noqa: E731
ROUTES = [
    # --- فقط‌خواندنی
    _R("GET", r"^/api/(me|state|defaults|services|service-counts|stats|live|health|checker|pause)$", "health.read"),
    _R("GET", r"^/api/(users|next-name|qr|labels|expiring)$", "users.read"),
    _R("GET", r"^/api/user/[^/]+/history$", "users.read"),
    _R("GET", r"^/api/report(/[a-z]+)?$", "reports.read"),
    _R("GET", r"^/api/sales/target$", "reports.read"),
    _R("GET", r"^/api/reps$", "reps.read"),
    _R("GET", r"^/api/reps/[^/]+/log$", "reps.read"),
    _R("GET", r"^/api/topups/pending$", "reps.read"),
    _R("GET", r"^/api/shop/(summary|orders|customers|plans|codes)(/[^/]+(/receipt)?)?$", "shop.read"),
    _R("GET", r"^/api/audit(/export)?$", "audit.read"),
    # --- نوشتن کاربر (حذف کاربر و عملیات دسته‌ای فقط مالک)
    _R("POST", r"^/api/create$", "users.write"),
    _R("POST", r"^/api/user/[^/]+/(renew|save|note|service|next-plans|unpaid|paid|undo|labels)$", "users.write"),
    _R("POST", r"^/api/user/[^/]+/(reset|revoke|toggle|edit)$", "users.write"),
    # --- مالی
    _R("POST", r"^/api/reps/[^/]+/wallet$", "wallet.write"),
    _R("POST", r"^/api/topups/[^/]+$", "topups.resolve"),
    _R("POST", r"^/api/shop/orders/[^/]+/(approve|reject|retry|credit)$", "wallet.write"),
    _R("POST", r"^/api/shop/customers/[^/]+/wallet$", "wallet.write"),
]


def action_for(method: str, path: str) -> str | None:
    """اکشن لازم برای درخواست؛ None = فقط مالک."""
    m = method.upper()
    if m == "HEAD":
        m = "GET"
    for rm, rx, act in ROUTES:
        if rm in (m, "*") and rx.match(path):
            return act
    return None


def allowed(role: str, method: str, path: str) -> bool:
    if role == "owner":
        return True
    act = action_for(method, path)
    return bool(act) and act in MATRIX.get(role, set())


def actions_of(role: str) -> list[str]:
    return sorted(a for a in MATRIX.get(role, set()) if a != "*")
