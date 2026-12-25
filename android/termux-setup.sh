#!/data/data/com.termux/files/usr/bin/bash
set -e

echo "=== Market Lab Android (Termux) Installer ==="
pkg update -y
pkg install -y python git python-numpy python-pandas

# Pure-Python deps only (numpy & pandas come prebuilt from Termux)
pip install --no-deps tzdata websocket-client

echo ""
echo "Setup complete!"
echo "Start Market Lab anytime with: bash android/start.sh"
echo "Then open Chrome -> http://127.0.0.1:8810 -> Menu (⋮) -> Install app / Add to Home screen"
