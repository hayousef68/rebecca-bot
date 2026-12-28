#!/usr/bin/env bash
# نصب کد جدید روی /opt/rebecca-bot (دیتابیس و تنظیمات دست نمی‌خورند)
set -euo pipefail
DIR="${DIR:-/opt/rebecca-bot}"
SRC="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/venv/bin/python3"
[ -f "$DIR/bot.py" ] && [ -x "$PY" ] || { echo "نصب ربات در $DIR پیدا نشد"; exit 1; }
[ "$SRC" != "$DIR" ] || { echo "فایل‌ها را در پوشه جدا باز کنید"; exit 1; }

"$PY" -c 'import ast,glob,sys; [ast.parse(open(f,encoding="utf-8").read(),f) for f in glob.glob(sys.argv[1]+"/*.py")]' "$SRC"

OLD="$DIR/backup-$(date +%Y%m%d-%H%M%S)"
mkdir -m 700 "$OLD"
cp -p "$DIR"/*.py "$DIR"/*.html "$DIR"/requirements.txt "$OLD"/
if [ -f "$DIR/rebecca.db" ]; then (cd "$DIR" && "$PY" common.py export "$OLD/config.json" >/dev/null); fi
echo "بکاپ: $OLD"

rollback() {
  echo "خطا؛ کد قبلی برمی‌گردد"
  cp -p "$OLD"/*.py "$OLD"/*.html "$OLD"/requirements.txt "$DIR"/
  systemctl restart rebecca-bot rebecca-webapp || true
  exit 1
}
trap rollback ERR

cp "$SRC"/*.py "$SRC"/*.html "$SRC"/requirements.txt "$DIR"/
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
systemctl restart rebecca-bot rebecca-webapp
sleep 8
systemctl is-active rebecca-bot rebecca-webapp
echo "pre_exists = $(grep -c pre_exists "$DIR/shop.py")  (باید 3 باشد)"
