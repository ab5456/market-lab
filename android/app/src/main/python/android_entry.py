"""Chaquopy entrypoint launched from MainActivity.kt on a background thread.

Binds Market Lab exclusively to 127.0.0.1 so the dashboard runs privately on
the user's own Android phone using their residential mobile/Wi-Fi IP for NSE.
"""
import os
import shutil
import threading
import traceback
from pathlib import Path

_STATE = {"status": "idle", "error": "", "port": 8810, "started": False}
_LOCK = threading.Lock()


def _seed_data(data_dir: Path, seed_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    if seed_dir.exists():
        for src in seed_dir.glob("*.json"):
            dst = data_dir / src.name
            if not dst.exists():
                shutil.copy2(src, dst)


def start(data_dir: str, web_dir: str, seed_dir: str = "", port: int = 8810) -> dict:
    with _LOCK:
        if _STATE["started"]:
            return dict(_STATE)
        _STATE["started"] = True
        _STATE["status"] = "starting"
        _STATE["error"] = ""
        _STATE["port"] = int(port)

    os.environ["ML_DATA_DIR"] = data_dir
    os.environ["ML_WEB_DIR"] = web_dir
    os.environ["PORT"] = str(port)
    os.environ["TZ"] = "Asia/Kolkata"
    os.environ["ML_ANDROID"] = "1"

    try:
        _seed_data(Path(data_dir), Path(seed_dir) if seed_dir else Path(data_dir) / "_none")
    except Exception as e:
        _STATE["error"] = f"seed error: {e}"

    def _run():
        try:
            import app as market_lab_app
            _STATE["status"] = "serving"
            market_lab_app.start_server(host="127.0.0.1", port=int(port))
        except Exception:
            _STATE["status"] = "error"
            _STATE["error"] = traceback.format_exc()[-1500:]

    t = threading.Thread(target=_run, name="marketlab-server", daemon=True)
    t.start()
    return dict(_STATE)


def get_status() -> str:
    return _STATE["status"]


def get_error() -> str:
    return _STATE["error"]


def get_port() -> int:
    return int(_STATE["port"])
