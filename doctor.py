#!/usr/bin/env python3
"""rebecca-bot doctor: بررسی سلامت نصب (بدون تغییر هیچ داده‌ای).

    rebecca-bot doctor            گزارش خوانا
    rebecca-bot doctor --json     خروجی ماشین‌خوان برای پایش (کد خروج: ۰ سالم، ۱ هشدار، ۲ خطا)
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys

import common as C
import secretbox

OK, WARN, FAIL = "ok", "warn", "fail"


def _mode(path: str) -> int | None:
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return None


def run() -> list[dict]:
    res: list[dict] = []

    def add(name: str, state: str, msg: str) -> None:
        res.append({"check": name, "state": state, "msg": msg})

    # --- کانفیگ
    try:
        cfg = C.load_config_ro()
        add("config", OK, f"خوانده شد ({len(cfg['panels'])} پنل، {len(cfg['reps'])} نماینده)")
    except Exception as e:  # noqa: BLE001
        add("config", FAIL, f"خواندن کانفیگ ناموفق: {e}")
        return res
    m = _mode(C.CONFIG_FILE)
    if m is not None and m & 0o077:
        add("config.perm", WARN, f"دسترسی config.json برابر {oct(m)} است؛ باید 600 باشد (chmod 600)")
    else:
        add("config.perm", OK, "دسترسی فایل کانفیگ 600 است")

    # --- Secretها
    try:
        raw = json.load(open(C.CONFIG_FILE, encoding="utf-8"))
        enc, plain = secretbox.count_plain(raw)
        if not secretbox.enabled():
            add("secrets", WARN, "رمزگذاری Secretها خاموش است (REBECCA_SECRETS=off)")
        elif plain:
            add("secrets", WARN, f"{plain} فیلد حساس هنوز متن‌ساده است؛ با اولین ذخیره‌ی کانفیگ (یا rotate-keys) رمز می‌شود")
        else:
            add("secrets", OK, f"{enc} فیلد حساس رمزشده است")
        kp = secretbox.key_path(C.CONFIG_FILE)
        if enc and not os.environ.get("REBECCA_MASTER_KEY"):
            km = _mode(kp)
            if km is None:
                add("secret.key", FAIL, f"کلید رمزگشایی پیدا نشد: {kp}")
            elif km & 0o077:
                add("secret.key", WARN, f"دسترسی {kp} برابر {oct(km)} است؛ باید 600 باشد")
            else:
                add("secret.key", OK, f"کلید در {kp} (از آن جدا از بکاپ‌ها هم نسخه نگه دارید)")
    except Exception as e:  # noqa: BLE001
        add("secrets", FAIL, str(e))

    # --- دفتر کل کیف پول
    try:
        r = C.ledger_check(cfg)
        if not r["ok"]:
            add("ledger", FAIL, f"زنجیره‌ی دفتر کل شکسته است (رکورد {r['broken_at']}): {r['reason']}")
        elif r["mismatch"]:
            add("ledger", WARN, f"{len(r['mismatch'])} نماینده موجودی‌شان با آخرین رکورد دفتر کل نمی‌خواند "
                f"(شارژ/کسر پیش از نصب این ویژگی؟ `common.py ledger backfill`): " + ", ".join(m["rid"] for m in r["mismatch"][:5]))
        else:
            add("ledger", OK, f"{r['count']} رکورد، زنجیره سالم")
    except Exception as e:  # noqa: BLE001
        add("ledger", FAIL, str(e))

    # --- لاگ فعالیت زنجیره‌ای
    try:
        r = C._auditlog.verify()
        add("audit", OK if r["ok"] else FAIL,
            f"{r['count']} رکورد، زنجیره سالم" if r["ok"] else f"زنجیره‌ی لاگ شکسته است (رکورد {r['broken_at']}): {r['reason']}")
    except Exception as e:  # noqa: BLE001
        add("audit", FAIL, str(e))

    # --- نشست‌ها و همکاران
    try:
        add("sessions", OK, f"{len(C.sessions_list())} نشست فعال؛ {len(C.staff_list())} همکار")
    except Exception as e:  # noqa: BLE001
        add("sessions", WARN, str(e))
    if not cfg["web"].get("hash"):
        add("web.password", FAIL, "رمز وب‌پنل تنظیم نشده (rebecca-bot passwd)")
    if not C.totp_enabled():
        add("2fa", WARN, "ورود دومرحله‌ای خاموش است")

    # --- دیسک
    try:
        du = shutil.disk_usage(os.path.dirname(os.path.abspath(C.CONFIG_FILE)))
        pct = du.free * 100 // du.total
        add("disk", OK if pct >= 10 else WARN, f"{pct}% آزاد ({du.free // 2**20} MB)")
    except OSError:
        pass
    return res


def main(argv: list[str]) -> int:
    res = run()
    code = 2 if any(r["state"] == FAIL for r in res) else 1 if any(r["state"] == WARN for r in res) else 0
    if "--json" in argv:
        print(json.dumps({"status": ["ok", "warn", "fail"][code], "checks": res}, ensure_ascii=False, indent=2))
    else:
        icon = {OK: "✅", WARN: "⚠️ ", FAIL: "❌"}
        for r in res:
            print(f"{icon[r['state']]} {r['check']:<12} {r['msg']}")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
