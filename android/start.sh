#!/data/data/com.termux/files/usr/bin/bash
set -e

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# Seed compact Swing Lab JSONs if running fresh on phone
mkdir -p "$ROOT/data"
for f in swing_summary.json classification.json; do
  if [ -f "$ROOT/android/seed_data/$f" ] && [ ! -f "$ROOT/data/$f" ]; then
    cp "$ROOT/android/seed_data/$f" "$ROOT/data/$f"
  fi
done

export PORT="${PORT:-8810}"
export TZ="Asia/Kolkata"

echo "Starting Market Lab on http://127.0.0.1:${PORT} (uses your phone IP for live NSE)..."
exec python3 app.py
