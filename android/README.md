# Market Lab — Android App (`android-app` branch)

Runs the full **Market Lab Python engine** (`Today's Picks`, `Options F&O`, `Smart Money`, `Sector Map`, `Swing Lab`) **directly on your own Android phone**, using your mobile/Wi-Fi IP so NSE endpoints (Option Chain, Nifty 500, F&O list, filings, quotes) aren't blocked by cloud datacenter IPs.

Includes:
- Custom **Market Lab app logo** & Android adaptive icon (`ic_launcher`, `ic_launcher_round`, `splash_logo`)
- Native **OLED dark splash screen** + animated loading splash inside the app
- Standalone fullscreen **WebView** (no browser bar, dark system bars, hardware Back support)
- PWA `manifest.json` + service worker (`sw.js`) + `Install App` prompt

---

## Option 1 — Standalone Android APK (Recommended)

A GitHub Actions workflow (`.github/workflows/build-android-apk.yml`) automatically builds a real `.apk` with **embedded Python 3.13 (Chaquopy 17.2)**, `numpy`, `pandas`, `tzdata`, and `websocket-client`.

1. Open your GitHub repo **Actions** tab:
   `https://github.com/ab5456/market-lab/actions`
2. Click the latest **Build Android APK** run on branch `android-app`.
3. Under **Artifacts**, tap **`MarketLab-debug-apk`** to download the zip.
4. Unzip `MarketLab-debug.apk` and tap it on your Android phone (allow *"Install unknown apps"* if prompted).
5. Launch **Market Lab** from your home screen — wait a few seconds on the splash screen on first boot while Python initializes `127.0.0.1:8810`.

> **Compatibility:** 64-bit Android (`arm64-v8a`), Android 7.0+ (`minSdk 24`). Works on Android 15/16 devices with 16 KB page sizes.

---

## Option 2 — Termux + Chrome Install App (Fallback)

If you want to tweak Python code directly on your phone without rebuilding an APK:

1. Install **Termux** from F-Droid (not the outdated Play Store version).
2. Run:
   ```bash
   pkg install -y git
   git clone -b android-app https://github.com/ab5456/market-lab.git
   cd market-lab
   bash android/termux-setup.sh
   bash android/start.sh
   ```
3. Open **Chrome** → `http://127.0.0.1:8810` → tap **⋮** → **Add to Home screen / Install app**.
   It launches fullscreen with the Market Lab icon and splash screen!

---

> **Disclaimer:** Educational software only — not SEBI-registered investment advice. Always verify live quotes, option premiums, and lot sizes with your broker before trading.
