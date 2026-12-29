#!/usr/bin/env bash
# نصب کد محلی روی یک نصب موجود؛ داده‌ها و تنظیمات جابه‌جا نمی‌شوند.
set -Eeuo pipefail
shopt -s nullglob
DIR="$(cd "${DIR:-/opt/rebecca-bot}" && pwd)"
SRC="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/venv/bin/python3"
[ -f "$DIR/bot.py" ] && [ -x "$PY" ] || { echo "نصب ربات در $DIR پیدا نشد" >&2; exit 1; }
[ "$SRC" != "$DIR" ] || { echo "فایل‌ها را در پوشه‌ای جدا باز کنید" >&2; exit 1; }

for name in bot.py webapp.py run_web.py index.html login.html miniapp.html requirements.txt; do
  [ -f "$SRC/$name" ] || { echo "فایل لازم در نسخهٔ جدید نیست: $name" >&2; exit 1; }
done

files=() python_files=()
for file in "$SRC"/*.py "$SRC"/*.html "$SRC"/requirements.txt; do
  name="${file##*/}"
  case "$name" in patch_*|test_*|*_test.py) continue;; esac
  files+=("$name")
  case "$name" in *.py) python_files+=("$file");; esac
done
"$PY" -c 'import ast, pathlib, sys; [ast.parse(pathlib.Path(f).read_text(encoding="utf-8"), f) for f in sys.argv[1:]]' "${python_files[@]}"

OLD="$(mktemp -d "$DIR/backup-$(date +%Y%m%d-%H%M%S)-XXXXXX")"
new_files=()
for name in "${files[@]}"; do
  if [ -f "$DIR/$name" ]; then
    cp -p -- "$DIR/$name" "$OLD/$name"
  else
    new_files+=("$name")
  fi
done
if [ -f "$DIR/rebecca.db" ]; then
  (cd "$DIR" && "$PY" common.py export "$OLD/config.json" >/dev/null)
fi
printf 'بکاپ: %s\n' "$OLD"

services=(rebecca-webapp)
if systemctl is-active --quiet rebecca-bot; then services+=(rebecca-bot); fi
requirements_changed=0
if ! cmp -s "$SRC/requirements.txt" "$DIR/requirements.txt"; then requirements_changed=1; fi

rollback() {
  trap - ERR
  set +e
  echo 'به‌روزرسانی ناموفق بود؛ در حال بازگرداندن کد قبلی.' >&2
  local name failed=0
  for name in "${files[@]}"; do
    if [ -f "$OLD/$name" ]; then cp -p -- "$OLD/$name" "$DIR/$name" || failed=1; fi
  done
  for name in "${new_files[@]}"; do rm -f -- "$DIR/$name" || failed=1; done
  if [ "$requirements_changed" -eq 1 ] && [ -f "$OLD/requirements.txt" ]; then
    "$PY" -m pip install -q -r "$OLD/requirements.txt" || failed=1
  fi
  systemctl restart "${services[@]}" || failed=1
  if [ "$failed" -ne 0 ]; then printf 'بازیابی کامل نشد؛ بکاپ: %s\n' "$OLD" >&2; fi
  exit 1
}
trap rollback ERR

for name in "${files[@]}"; do cp -- "$SRC/$name" "$DIR/$name"; done
if [ "$requirements_changed" -eq 1 ]; then "$PY" -m pip install -q -r "$DIR/requirements.txt"; fi
systemctl restart "${services[@]}"
sleep 8
# systemctl is-active با چند سرویس ممکن است با فعال بودن فقط یکی موفق شود.
for service in "${services[@]}"; do systemctl is-active --quiet "$service"; done
trap - ERR
printf 'کد به‌روزرسانی شد و سرویس‌ها فعال‌اند: %s\n' "${services[*]}"
