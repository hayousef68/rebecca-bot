#!/usr/bin/env python3
"""هسته‌ی ذخیره‌سازی: SQLite (WAL) به‌جای بازنویسی کل config.json در هر تغییر.

• هر کلید سطح‌اول کانفیگ یک ردیف در `sections` است؛ فقط بخش‌هایی که عوض شده‌اند نوشته و خوانده می‌شوند.
• لیست‌های بزرگ (تراکنش، لاگ، فروش) ردیف‌به‌ردیف در `items` هستند؛ افزودن یک رکورد = نوشتن همان رکورد.
• همه‌ی تغییرات یک ذخیره (موجودی + دفتر کل + لاگ) در یک تراکنش ثبت می‌شوند؛ یا همه، یا هیچ‌کدام.
• جدول `chain` دفترهای زنجیره‌ای `ledger` (موجودی‌ها) و `audit` (فعالیت‌ها) را نگه می‌دارد؛ دست‌کاری ردیف‌های قدیمی در verify پیدا می‌شود.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from chainlog import GENESIS, _digest

LIST_SECTIONS = ("rep_sales", "wallet_income", "wallet_tx", "audit_log", "login_log")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sections(name TEXT PRIMARY KEY, rev INTEGER NOT NULL, data TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS items(section TEXT NOT NULL, id INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(section, id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS chain(log TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(log, seq)) WITHOUT ROWID;
INSERT OR IGNORE INTO meta VALUES('rev', 0);
"""


class StoreError(Exception):
    """پایگاه داده خوانده یا نوشته نشد."""


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        self._tl = threading.local()

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def conn(self) -> sqlite3.Connection:
        """هر نخ اتصال خودش را دارد. اگر فایل جایگزین شده باشد (بازیابی دستی) اتصال تازه می‌شود."""
        try:
            ino = os.stat(self.path).st_ino
        except OSError:
            ino = None
        c = getattr(self._tl, "c", None)
        if c is not None and ino is not None and self._tl.ino == ino:
            return c
        if c is not None:
            c.close()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        # توجه: فایل پایگاه داده را هیچ‌جا با open() باز نکنید؛ بستن آن قفل‌های SQLite همین پروسه را آزاد می‌کند
        if ino is None:                                  # از همان ابتدا با دسترسی 600؛ فایل‌های wal/shm هم همین دسترسی را می‌گیرند
            try:
                os.close(os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:                      # نخ یا پروسه‌ی دیگر هم‌زمان ساخت
                pass
        try:
            c = sqlite3.connect(self.path, timeout=20, isolation_level=None)
            c.execute("PRAGMA busy_timeout=20000")
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")         # داده‌ی مالی: بعد از commit روی دیسک نشسته است
            if c.execute("PRAGMA user_version").fetchone()[0] < 1:
                c.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "PRAGMA user_version=1; COMMIT;")
        except sqlite3.DatabaseError as e:
            raise StoreError(f"پایگاه داده باز نشد ({self.path}): {e}") from e
        self._tl.c, self._tl.ino = c, os.stat(self.path).st_ino
        return c

    def rev(self) -> int:
        return self.conn().execute("SELECT v FROM meta WHERE k='rev'").fetchone()[0]

    def changes(self, since: int) -> tuple[int, dict[str, str | None]]:
        """(نسخه، {بخش: متن JSON یا None=حذف‌شده}) برای بخش‌های تغییرکرده بعد از `since`؛ در یک نمای یکدست."""
        c = self.conn()
        c.execute("BEGIN")
        try:
            rev = c.execute("SELECT v FROM meta WHERE k='rev'").fetchone()[0]
            out: dict[str, str | None] = {}
            for name, data in c.execute("SELECT name, data FROM sections WHERE rev>?", (since,)).fetchall():
                if data == "@items":
                    rows = c.execute("SELECT data FROM items WHERE section=? ORDER BY id", (name,))
                    data = "[" + ",".join(r[0] for r in rows) + "]"
                out[name] = data
            return rev, out
        finally:
            c.execute("COMMIT")

    # ------------------------------------------------------------ نوشتن
    @staticmethod
    def _write_list(c, name: str, new: list) -> list:
        """فقط تفاوت را می‌نویسد (حذف از ابتدا + افزودن به انتها). خروجی: رکوردهای تازه."""
        old = c.execute("SELECT id, data FROM items WHERE section=? ORDER BY id", (name,)).fetchall()
        txt = [dumps(x) for x in new]
        olds = [d for _, d in old]
        keep = 0
        if old and txt:
            try:
                keep_from = olds.index(txt[0])
            except ValueError:
                keep_from = len(old)
            n = len(old) - keep_from
            if n and n <= len(txt) and olds[keep_from:] == txt[:n]:
                if keep_from:
                    c.execute("DELETE FROM items WHERE section=? AND id<?", (name, old[keep_from][0]))
                keep = n
        if keep:
            nxt = old[-1][0] + 1
        else:
            same = [i for i in range(min(len(old), len(txt))) if olds[i] != txt[i]] if len(old) <= len(txt) else None
            if same is not None and old:                 # تغییر درجا (مثلاً وضعیت یک تراکنش)
                c.executemany("UPDATE items SET data=? WHERE section=? AND id=?", [(txt[i], name, old[i][0]) for i in same])
                keep, nxt = len(old), old[-1][0] + 1
            else:
                c.execute("DELETE FROM items WHERE section=?", (name,))
                nxt = 1
        c.executemany("INSERT INTO items VALUES(?,?,?)", [(name, nxt + i, t) for i, t in enumerate(txt[keep:])])
        seen = set(olds) if not keep else ()
        return [x for x, t in zip(new[keep:], txt[keep:]) if t not in seen]

    @staticmethod
    def _chain_add(c, log: str, fields: dict) -> None:
        row = c.execute("SELECT seq, data FROM chain WHERE log=? ORDER BY seq DESC LIMIT 1", (log,)).fetchone()
        seq, prev = (row[0], json.loads(row[1])["hash"]) if row else (0, GENESIS)
        rec = {**fields, "seq": seq + 1, "prev": prev}
        rec["hash"] = _digest(rec)
        c.execute("INSERT INTO chain VALUES(?,?,?)", (log, seq + 1, dumps(rec)))

    def _patch_list(self, c, name: str, p: dict) -> list:
        """تغییر آماده‌شده (حذف از ابتدا، تغییر درجا، افزودن) را بدون خواندن کل لیست اعمال می‌کند. خروجی: رکوردهای تازه."""
        if "was" in p:
            n, lo, hi = c.execute("SELECT COUNT(*), MIN(id), MAX(id) FROM items WHERE section=?", (name,)).fetchone()
            if n == p["was"] and n and hi - lo + 1 == n:             # شماره‌ها پیوسته‌اند و پایه همان است
                lo += p["drop"]
                c.execute("DELETE FROM items WHERE section=? AND id<?", (name, lo))
                c.executemany("UPDATE items SET data=? WHERE section=? AND id=?", [(dumps(x), name, lo + j) for j, x in p["edits"].items()])
                c.executemany("INSERT INTO items VALUES(?,?,?)", [(name, hi + 1 + j, dumps(x)) for j, x in enumerate(p["tail"])])
                return p["tail"]
        return self._write_list(c, name, p["value"])

    def write(self, changed: dict, removed=(), ledger=(), patches=None) -> int:
        """changed: {بخش: مقدار}. ledger: رکوردهای تغییر موجودی. نسخه‌ی جدید را برمی‌گرداند."""
        c = self.conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                rev = c.execute("SELECT v FROM meta WHERE k='rev'").fetchone()[0] + 1
                todo = {k: v for k, v in changed.items() if not (k in LIST_SECTIONS and isinstance(v, list))}
                lists = {**{k: {"value": v} for k, v in changed.items() if k not in todo}, **(patches or {})}
                for name, val in {**todo, **lists}.items():
                    data = "@items" if name in lists else dumps(val)
                    if name in lists:
                        fresh = self._patch_list(c, name, val)
                        if name == "audit_log":
                            for x in fresh:
                                self._chain_add(c, "audit", x)
                    c.execute("INSERT INTO sections VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET rev=excluded.rev, data=excluded.data", (name, rev, data))
                for name in removed:
                    c.execute("DELETE FROM items WHERE section=?", (name,))
                    c.execute("UPDATE sections SET rev=?, data=NULL WHERE name=?", (rev, name))
                for x in ledger:
                    self._chain_add(c, "ledger", x)
                c.execute("UPDATE meta SET v=? WHERE k='rev'", (rev,))
                c.execute("COMMIT")
                return rev
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
        except sqlite3.Error as e:
            raise StoreError(f"ذخیره در پایگاه داده ناموفق بود: {e}") from e

    # ------------------------------------------------------------ دفترهای زنجیره‌ای و سلامت
    def verify_chain(self, log: str) -> dict:
        prev, n = GENESIS, 0
        for seq, data in self.conn().execute("SELECT seq, data FROM chain WHERE log=? ORDER BY seq", (log,)):
            n += 1
            bad = ""
            try:
                r = json.loads(data)
                if seq != n or r.get("seq") != n:
                    bad = "ردیف حذف یا جابه‌جا شده"
                elif r.get("prev") != prev:
                    bad = "پیوند به رکورد قبلی شکسته است"
                elif _digest(r) != r.get("hash"):
                    bad = "محتوای رکورد تغییر کرده است"
            except ValueError:
                bad = "رکورد خراب است"
            if bad:
                return {"ok": False, "count": n, "broken_at": n, "reason": bad}
            prev = r["hash"]
        return {"ok": True, "count": n, "broken_at": None, "reason": ""}

    def chain_tail(self, log: str, n: int = 50) -> list[dict]:
        rows = self.conn().execute("SELECT data FROM chain WHERE log=? ORDER BY seq DESC LIMIT ?", (log, n)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def last_balances(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for (data,) in self.conn().execute("SELECT data FROM chain WHERE log='ledger' ORDER BY seq"):
            r = json.loads(data)
            out[r["who"]] = r["balance"]
        return out

    def integrity(self) -> str:
        return str(self.conn().execute("PRAGMA quick_check").fetchone()[0])


def ledger_rows(old: dict, new: dict) -> list[dict]:
    """رکوردهای دفتر کل برای هر موجودیِ تغییرکرده‌ی نماینده (rep:…) و مشتری فروشگاه (cust:…)."""
    now, rows = round(time.time(), 3), []
    for tag, a, b in (("rep", old.get("reps") or {}, new.get("reps") or {}),
                      ("cust", (old.get("shop") or {}).get("customers") or {}, (new.get("shop") or {}).get("customers") or {})):
        for k in list(b) + [x for x in a if x not in b]:
            was, cur = int((a.get(k) or {}).get("balance") or 0), int((b.get(k) or {}).get("balance") or 0)
            if was == cur:
                continue
            lg = (b.get(k) or {}).get("log") or []
            last = lg[-1] if lg and int(lg[-1].get("balance") or 0) == cur else {}
            rows.append({"ts": now, "who": f"{tag}:{k}", "delta": cur - was, "balance": cur,
                         "kind": str(last.get("type") or ("removed" if k not in b else "adjust")), "note": str(last.get("note") or "")[:120]})
    return rows
