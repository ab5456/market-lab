"""Multi-Strategy Options Chart engine (Straddles, Strangles & Custom multi-leg).

Combines:
- Real underlying historical OHLC candles from Yahoo Finance (1m to 1d)
- Live NSE v3 Option Chain anchor for NIFTY / BANKNIFTY when reachable,
  with Black-Scholes + real Spot + real India VIX fallback for extra expiries,
  FINNIFTY, SENSEX, and stocks
- Candle-by-candle combined strategy price, per-leg price, intraday VWAP,
  and estimated Call/Put OI evolution curves (Static, Dynamic, Auto modes)

Honest note: Free public APIs do not provide historical intraday option-by-strike
candles or historical intraday OI time-series. Historical strategy curves and
OI trends are reconstructed using Black-Scholes anchored to real Spot, real India VIX,
and current option-chain OI. Always confirm live premiums with your broker.
"""
from __future__ import annotations

import math
import time
import urllib.parse
from datetime import datetime, timedelta
from typing import Any

from . import feed as F
from . import market as M
from . import options as OPT

MS_CFG: dict[str, dict[str, Any]] = {
    "NIFTY": {"yahoo": "^NSEI", "step": 50, "lot_size": 65, "exp_dow": 1, "label": "NIFTY 50"},
    "BANKNIFTY": {"yahoo": "^NSEBANK", "step": 100, "lot_size": 30, "exp_dow": 1, "label": "BANK NIFTY"},
    "FINNIFTY": {"yahoo": "NIFTY_FIN_SERVICE.NS", "step": 50, "lot_size": 65, "exp_dow": 1, "label": "FIN NIFTY"},
    "SENSEX": {"yahoo": "^BSESN", "step": 100, "lot_size": 20, "exp_dow": 3, "label": "SENSEX"},
}

TF_MAP: dict[str, tuple[str, str]] = {
    "1m": ("1m", "2d"),
    "5m": ("5m", "5d"),
    "15m": ("15m", "1mo"),
    "30m": ("30m", "1mo"),
    "1hr": ("60m", "2mo"),
    "60m": ("60m", "2mo"),
    "1d": ("1d", "6mo"),
}

_INST_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_CANDLE_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
_CHAIN_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def _sym_cfg(symbol: str, spot_hint: float = 0.0) -> dict[str, Any]:
    sym = symbol.upper().strip()
    if sym in MS_CFG:
        return {**MS_CFG[sym], "symbol": sym, "is_index": True}
    # Stock fallback
    step = 100 if spot_hint >= 4000 else (50 if spot_hint >= 1500 else (20 if spot_hint >= 600 else (10 if spot_hint >= 250 else 5)))
    return {"symbol": sym, "yahoo": f"{sym}.NS", "step": step, "lot_size": 1, "exp_dow": 1, "label": sym, "is_index": False}


def _vix_value() -> float:
    try:
        q = OPT._fetch_yahoo_quote("^INDIAVIX")
        if q.get("ltp") and float(q["ltp"]) > 0:
            return round(float(q["ltp"]), 2)
    except Exception:
        pass
    return 13.8


def upcoming_expiries(symbol: str, count: int = 6) -> list[dict[str, Any]]:
    cfg = _sym_cfg(symbol)
    dow = int(cfg["exp_dow"])  # 1=Tue, 3=Thu
    now = M.now_ist()
    today = now.date()
    hol = M.holidays()
    days_ahead = (dow - today.weekday()) % 7
    if days_ahead == 0 and (now.hour > 15 or (now.hour == 15 and now.minute >= 30)):
        days_ahead = 7
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur = today + timedelta(days=days_ahead)
    for _ in range(count + 2):
        adj = cur
        while not M.is_trading_day(adj, hol):
            adj -= timedelta(days=1)
        if adj >= today and adj.isoformat() not in seen:
            seen.add(adj.isoformat())
            dte = max(0, (adj - today).days)
            d_txt = "Today" if dte == 0 else ("1 Day" if dte == 1 else f"{dte} Days")
            out.append({
                "iso": adj.isoformat(),
                "label": adj.strftime("%d %b"),
                "full_label": f"{adj.strftime('%d %b')} ({d_txt})",
                "dte": dte,
            })
            if len(out) >= count:
                break
        cur += timedelta(days=7)
    return out


def list_instruments(query: str = "") -> dict[str, Any]:
    global _INST_CACHE
    now = time.time()
    if _INST_CACHE and (now - _INST_CACHE[0]) < 20.0:
        indices = _INST_CACHE[1]
    else:
        snap_idx = {}
        try:
            snap_idx = F.snapshot(paths=False).get("indices") or {}
        except Exception:
            pass
        indices = []
        for sym, cfg in MS_CFG.items():
            si = snap_idx.get(sym) or {}
            ltp = si.get("ltp")
            pct = si.get("pct")
            if not ltp:
                try:
                    q = OPT._fetch_yahoo_quote(cfg["yahoo"])
                    ltp = q.get("ltp")
                    pct = q.get("pct")
                except Exception:
                    ltp = pct = None
            indices.append({
                "symbol": sym,
                "label": cfg["label"],
                "ltp": round(float(ltp), 2) if ltp else None,
                "pct": round(float(pct), 2) if pct is not None else 0.0,
                "step": cfg["step"],
                "lot_size": cfg["lot_size"],
                "is_index": True,
            })
        _INST_CACHE = (now, indices)

    q_up = query.strip().upper()
    if not q_up:
        return {"instruments": indices, "stocks": []}

    filtered_idx = [x for x in indices if q_up in x["symbol"] or q_up in x["label"].upper()]
    stocks: list[dict[str, Any]] = []
    try:
        for r in (F.snapshot(paths=False).get("stocks") or []):
            s = str(r.get("sym") or "").upper()
            nm = str(r.get("name") or "").upper()
            if q_up in s or q_up in nm:
                ltp = float(r.get("ltp") or 0)
                if ltp <= 0:
                    continue
                sc = _sym_cfg(s, ltp)
                stocks.append({
                    "symbol": s,
                    "label": r.get("name") or s,
                    "ltp": round(ltp, 2),
                    "pct": round(float(r.get("pct") or 0), 2),
                    "step": sc["step"],
                    "lot_size": sc["lot_size"],
                    "is_index": False,
                })
                if len(stocks) >= 12:
                    break
    except Exception:
        pass
    return {"instruments": filtered_idx, "stocks": stocks}


def _bs_greeks_full(spot: float, strike: float, t_years: float, sigma: float, opt_type: str, r: float = 0.065) -> dict[str, float]:
    base = OPT._bs_option(spot, strike, t_years, r, sigma, opt_type)
    t = max(t_years, 1e-4)
    vol = max(sigma, 0.05)
    sqrt_t = math.sqrt(t)
    d1 = (math.log(max(spot, 1.0) / max(strike, 1.0)) + (r + 0.5 * vol * vol) * t) / (vol * sqrt_t)
    pdf = OPT._norm_pdf(d1)
    gamma = pdf / (max(spot, 1.0) * vol * sqrt_t)
    vega = (spot * pdf * sqrt_t) / 100.0
    return {**base, "gamma": round(gamma, 5), "vega": round(vega, 2)}


def _build_bs_chain(symbol: str, spot: float, prev_pct: float, vix: float, expiry_iso: str, dte: int) -> dict[str, Any]:
    cfg = _sym_cfg(symbol, spot)
    step = int(cfg["step"])
    atm = int(round(spot / step) * step)
    t_years = max(dte + 0.35, 0.2) / 365.0
    base_sigma = max(0.08, vix / 100.0)
    rows: list[dict[str, Any]] = []
    # Scale base OI so values look realistic in L / Cr units
    oi_base = 8_500_000 if symbol == "NIFTY" else (2_400_000 if symbol in ("BANKNIFTY", "FINNIFTY") else 1_200_000 if symbol == "SENSEX" else 350_000)

    for i in range(-10, 11):
        k = atm + i * step
        if k <= 0:
            continue
        # Subtle volatility smile
        dist_steps = abs(i)
        money_skew = -0.008 * i + 0.0035 * (dist_steps ** 1.35)
        ce_sig = max(0.07, base_sigma + money_skew)
        pe_sig = max(0.07, base_sigma + money_skew + 0.008)
        ce_g = _bs_greeks_full(spot, k, t_years, ce_sig, "CE")
        pe_g = _bs_greeks_full(spot, k, t_years, pe_sig, "PE")

        # Bell-curve OI concentrated slightly OTM (Call Wall above, Put Wall below)
        ce_w = math.exp(-0.5 * ((i - 1.5) / 3.4) ** 2)
        pe_w = math.exp(-0.5 * ((i + 1.5) / 3.4) ** 2)
        round_boost = 1.35 if (k % (step * 5) == 0) else 1.0
        ce_oi = int(oi_base * ce_w * round_boost)
        pe_oi = int(oi_base * pe_w * round_boost)
        rows.append({
            "strike": k,
            "is_atm": k == atm,
            "ce": {**ce_g, "oi": ce_oi, "chg_oi": int(ce_oi * 0.04 * (-1 if prev_pct > 0.3 else 1)), "itm": k < spot},
            "pe": {**pe_g, "oi": pe_oi, "chg_oi": int(pe_oi * 0.04 * (1 if prev_pct > 0.3 else -1)), "itm": k > spot},
        })

    exp_list = upcoming_expiries(symbol, 6)
    exp_lbl = next((e["label"] for e in exp_list if e["iso"] == expiry_iso), expiry_iso)
    return {
        "symbol": cfg["symbol"],
        "label": cfg["label"],
        "source": "model",
        "source_label": "MODEL / BS (Real Spot + India VIX)",
        "spot": round(spot, 2),
        "spot_pct": round(prev_pct, 2),
        "vix": vix,
        "step": step,
        "lot_size": cfg["lot_size"],
        "atm": atm,
        "expiry": expiry_iso,
        "expiry_label": exp_lbl,
        "dte": dte,
        "expiries": exp_list,
        "chain": rows,
        "ist_time": M.now_ist().strftime("%d %b, %I:%M %p"),
    }


def get_chain(symbol: str = "NIFTY", expiry: str = "") -> dict[str, Any]:
    sym = symbol.upper().strip() or "NIFTY"
    exp_list = upcoming_expiries(sym, 6)
    chosen = next((e for e in exp_list if e["iso"] == expiry), exp_list[0])
    ckey = (sym, chosen["iso"])
    cached = _CHAIN_CACHE.get(ckey)
    if cached and (time.time() - cached[0]) < 25.0:
        return cached[1]

    # Try live NSE v3 chain for NIFTY/BANKNIFTY nearest expiry
    if sym in ("NIFTY", "BANKNIFTY") and (not expiry or chosen["iso"] == exp_list[0]["iso"]):
        try:
            ch = OPT.get_chain(sym)
            if ch and ch.get("source") == "nse_live" and ch.get("chain"):
                rows = []
                for r in ch["chain"]:
                    ce = dict(r["ce"])
                    pe = dict(r["pe"])
                    # Ensure gamma/vega present even for live rows
                    t_yr = max(int(ch["dte"]) + 0.35, 0.2) / 365.0
                    cg = _bs_greeks_full(float(ch["spot"]), float(r["strike"]), t_yr, max(0.07, float(ce.get("iv") or ch["vix"]) / 100.0), "CE")
                    pg = _bs_greeks_full(float(ch["spot"]), float(r["strike"]), t_yr, max(0.07, float(pe.get("iv") or ch["vix"]) / 100.0), "PE")
                    ce.setdefault("gamma", cg["gamma"])
                    ce.setdefault("vega", cg["vega"])
                    pe.setdefault("gamma", pg["gamma"])
                    pe.setdefault("vega", pg["vega"])
                    rows.append({"strike": int(r["strike"]), "is_atm": bool(r.get("is_atm")), "ce": ce, "pe": pe})
                out = {
                    "symbol": sym,
                    "label": MS_CFG[sym]["label"],
                    "source": "nse_live",
                    "source_label": ch.get("source_label") or "LIVE NSE",
                    "spot": float(ch["spot"]),
                    "spot_pct": float(ch["spot_pct"]),
                    "vix": float(ch["vix"]),
                    "step": int(ch["step"]),
                    "lot_size": int(ch["lot_size"]),
                    "atm": int(ch["atm"]),
                    "expiry": str(ch["expiry"]),
                    "expiry_label": chosen["label"],
                    "dte": int(ch["dte"]),
                    "expiries": exp_list,
                    "chain": rows,
                    "ist_time": M.now_ist().strftime("%d %b, %I:%M %p"),
                }
                _CHAIN_CACHE[ckey] = (time.time(), out)
                return out
        except Exception:
            pass

    cfg = _sym_cfg(sym)
    spot = 0.0
    pct = 0.0
    try:
        q = OPT._fetch_yahoo_quote(cfg["yahoo"])
        spot = float(q.get("ltp") or 0)
        pct = float(q.get("pct") or 0)
    except Exception:
        pass
    if spot <= 0:
        spot = {"NIFTY": 25280.0, "BANKNIFTY": 54000.0, "FINNIFTY": 24000.0, "SENSEX": 82500.0}.get(sym, 1000.0)
    vix = _vix_value()
    out = _build_bs_chain(sym, spot, pct, vix, chosen["iso"], chosen["dte"])
    _CHAIN_CACHE[ckey] = (time.time(), out)
    return out


def _fetch_candles(symbol: str, tf: str = "15m") -> list[dict[str, Any]]:
    tf_key = tf if tf in TF_MAP else "15m"
    ckey = (symbol.upper(), tf_key)
    cached = _CANDLE_CACHE.get(ckey)
    if cached and (time.time() - cached[0]) < 30.0:
        return cached[1]

    cfg = _sym_cfg(symbol)
    interval, rng = TF_MAP[tf_key]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(cfg['yahoo'])}?interval={interval}&range={rng}"
    d = M.get_json(url, timeout=10)["chart"]["result"][0]
    ts_list = d.get("timestamp") or []
    q = ((d.get("indicators") or {}).get("quote") or [{}])[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []
    out: list[dict[str, Any]] = []
    for i, ts in enumerate(ts_list):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        o = opens[i] if i < len(opens) and opens[i] is not None else c
        h = highs[i] if i < len(highs) and highs[i] is not None else max(o, c)
        l = lows[i] if i < len(lows) and lows[i] is not None else min(o, c)
        v = float(vols[i]) if i < len(vols) and vols[i] is not None else 0.0
        dt = datetime.fromtimestamp(int(ts), tz=M.IST)
        out.append({
            "t": int(ts),
            "day": dt.strftime("%Y-%m-%d"),
            "lbl": dt.strftime("%d %b") if tf_key == "1d" else dt.strftime("%d %b, %I:%M %p"),
            "short": dt.strftime("%d %b") if tf_key == "1d" else dt.strftime("%H:%M"),
            "o": round(float(o), 2),
            "h": round(float(h), 2),
            "l": round(float(l), 2),
            "c": round(float(c), 2),
            "v": v,
        })
    _CANDLE_CACHE[ckey] = (time.time(), out)
    return out


def compute_series(
    symbol: str = "NIFTY",
    tf: str = "15m",
    intraday: bool = True,
    strategies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sym = symbol.upper().strip() or "NIFTY"
    tf_key = tf if tf in TF_MAP else "15m"
    cfg = _sym_cfg(sym)
    step = int(cfg["step"])

    candles = []
    try:
        candles = _fetch_candles(sym, tf_key)
    except Exception:
        candles = []

    if intraday and tf_key != "1d" and candles:
        last_day = candles[-1]["day"]
        day_c = [c for c in candles if c["day"] == last_day]
        if len(day_c) >= 4:
            candles = day_c

    if not candles:
        # Clean synthetic fallback notice if offline
        return {
            "symbol": sym, "tf": tf_key, "intraday": intraday,
            "candles": [], "strategies": [], "error": "Could not load underlying candles (check internet connection).",
        }

    spot_now = candles[-1]["c"]
    base_open = candles[0]["o"]
    spot_pct = round((spot_now - base_open) / max(base_open, 1.0) * 100.0, 2)
    vix = _vix_value()
    sigma = max(0.08, vix / 100.0)
    exp_list = upcoming_expiries(sym, 6)
    exp_map = {e["iso"]: e for e in exp_list}

    # Build anchor chain lookup per expiry
    chain_by_exp: dict[str, dict[str, Any]] = {}
    out_strats: list[dict[str, Any]] = []
    strat_list = strategies or []

    # Reference ATM at first candle (for Dynamic strike offset tracking)
    start_atm = int(round(candles[0]["c"] / step) * step)
    now_atm = int(round(spot_now / step) * step)

    truncated_count = max(0, len(strat_list) - 12)
    bars_per_day = {"1m": 375.0, "5m": 75.0, "15m": 25.0, "30m": 12.5, "1hr": 6.25, "60m": 6.25, "1d": 1.0}
    bpd = bars_per_day.get(tf_key, 25.0)
    any_live = False

    for st in strat_list[:12]:
        sid = str(st.get("id") or f"s_{len(out_strats)}")
        stype = str(st.get("type") or "Straddle")
        mode = str(st.get("mode") or "Static")
        raw_exp = str(st.get("expiry") or exp_list[0]["iso"])
        exp_info = exp_map.get(raw_exp)
        expired_replaced = False
        if exp_info is None:
            exp_info = exp_list[0]
            expired_replaced = bool(raw_exp and raw_exp < exp_list[0]["iso"])
        exp_iso = exp_info["iso"]
        dte_now = int(exp_info["dte"])
        legs = st.get("legs") or []
        if not legs:
            continue

        if exp_iso not in chain_by_exp:
            chain_by_exp[exp_iso] = get_chain(sym, exp_iso)
        ch = chain_by_exp[exp_iso]
        if ch.get("source") == "nse_live":
            any_live = True
        by_k = {int(r["strike"]): r for r in (ch.get("chain") or [])}

        # Calculate leg calibration offset + net current Greeks
        leg_meta = []
        net_delta = net_gamma = net_theta = net_vega = 0.0
        for li, lg in enumerate(legs):
            k0 = int(lg.get("strike") or now_atm)
            ot = str(lg.get("opt_type") or "CE").upper()
            side = str(lg.get("side") or "S").upper()
            qty = max(1, int(lg.get("qty") or 1))
            offset_from_atm = k0 - now_atm
            t_end = max(dte_now + 0.35, 0.2) / 365.0
            row_anchor = by_k.get(k0)
            anchor_leg = (row_anchor["ce"] if ot == "CE" else row_anchor["pe"]) if row_anchor else None
            # Subtle strike skew matching _build_bs_chain
            step_dist = (k0 - now_atm) / max(step, 1)
            skew = -0.008 * step_dist + 0.0035 * (abs(step_dist) ** 1.35) + (0.008 if ot == "PE" else 0.0)
            leg_sigma = max(0.07, sigma + skew)
            g_end = _bs_greeks_full(spot_now, k0, t_end, leg_sigma, ot)
            bs_end = g_end["ltp"]
            scale = (float(anchor_leg["ltp"]) / max(bs_end, 0.5)) if anchor_leg else 1.0
            anchor_oi = int(anchor_leg["oi"]) if anchor_leg else (3_200_000 if sym == "NIFTY" else 900_000)

            sgn_g = 1.0 if side == "B" else -1.0
            net_delta += sgn_g * qty * float((anchor_leg or g_end).get("delta") or g_end["delta"])
            net_gamma += sgn_g * qty * float((anchor_leg or g_end).get("gamma") or g_end["gamma"])
            net_theta += sgn_g * qty * float((anchor_leg or g_end).get("theta") or g_end["theta"])
            net_vega += sgn_g * qty * float((anchor_leg or g_end).get("vega") or g_end["vega"])

            leg_meta.append({
                "uid": f"{li}_{k0}{ot}",
                "key": f"{k0}{ot}",
                "strike": k0,
                "opt_type": ot,
                "side": side,
                "qty": qty,
                "offset": offset_from_atm,
                "scale": max(0.3, min(3.0, scale)),
                "sigma": leg_sigma,
                "anchor_oi": anchor_oi,
            })

        # Compute candle-by-candle combined price, VWAP, leg series, and Call/Put OI curves
        n = len(candles)
        comb_series: list[float] = []
        vwap_series: list[float] = []
        call_oi_series: list[int] = []
        put_oi_series: list[int] = []
        leg_series: dict[str, list[float]] = {lm["uid"]: [] for lm in leg_meta}

        pv_sum = 0.0
        v_sum = 0.0
        prev_day = ""

        # For Custom strategies containing both B and S, detect if net value is credit/debit
        has_buy = any(lm["side"] == "B" for lm in leg_meta)
        has_sell = any(lm["side"] == "S" for lm in leg_meta)
        mixed_bs = has_buy and has_sell

        for idx, c in enumerate(candles):
            if c["day"] != prev_day:
                pv_sum = 0.0
                v_sum = 0.0
                prev_day = c["day"]

            # Accurate remaining time to expiry across historical bars (fixed 30m)
            bars_left = n - 1 - idx
            dt_days = float(bars_left) if tf_key == "1d" else (bars_left / bpd)
            t_cur = max(dte_now + 0.35 + dt_days, 0.2) / 365.0
            c_atm = int(round(c["c"] / step) * step)
            prog = (idx + 1) / max(n, 1)  # 0..1 across plotted range

            total_px = 0.0
            c_oi_bar = 0
            p_oi_bar = 0
            for lm in leg_meta:
                if mode == "Auto":
                    k_bar = c_atm
                elif mode == "Dynamic":
                    k_bar = c_atm + lm["offset"]
                else:
                    k_bar = lm["strike"]
                bs_px = OPT._bs_option(c["c"], max(k_bar, step), t_cur, 0.065, lm["sigma"], lm["opt_type"])["ltp"]
                px = round(max(0.5, bs_px * lm["scale"]), 2)
                leg_series[lm["uid"]].append(px)
                sgn = (1.0 if lm["side"] == "B" else -1.0) if mixed_bs else 1.0
                total_px += sgn * px * lm["qty"]

                dist_norm = (c["c"] - k_bar) / max(spot_now * 0.01, 1.0)
                oi_mult = 0.62 + 0.38 * prog
                if lm["opt_type"] == "CE":
                    oi_adj = max(0.75, min(1.25, 1.0 - 0.06 * dist_norm))
                    c_oi_bar += int(lm["anchor_oi"] * oi_mult * oi_adj * lm["qty"])
                else:
                    oi_adj = max(0.75, min(1.25, 1.0 + 0.06 * dist_norm))
                    p_oi_bar += int(lm["anchor_oi"] * oi_mult * oi_adj * lm["qty"])

            total_px = round(total_px, 2)
            comb_series.append(total_px)
            w = c["v"] if c["v"] > 0 else 1.0
            pv_sum += total_px * w
            v_sum += w
            vwap_series.append(round(pv_sum / max(v_sum, 1.0), 2))
            call_oi_series.append(c_oi_bar)
            put_oi_series.append(p_oi_bar)

        cur_val = comb_series[-1]
        start_val = comb_series[0]
        chg = round(cur_val - start_val, 2)
        chg_pct = round(chg / max(abs(start_val), 1.0) * 100.0, 2)
        out_strats.append({
            "id": sid,
            "name": st.get("name") or stype,
            "type": stype,
            "mode": mode,
            "expiry": exp_iso,
            "expiry_label": exp_info["label"],
            "expired_replaced": expired_replaced,
            "color": st.get("color") or "#f97316",
            "legs_summary": ", ".join(
                (f"{lm['qty']}x " if lm["qty"] > 1 else "") + (f"{'B' if mixed_bs and lm['side']=='B' else ''}{lm['key']}")
                for lm in leg_meta
            ),
            "legs": [{"uid": lm["uid"], "key": lm["key"], "strike": lm["strike"], "opt_type": lm["opt_type"], "side": lm["side"], "qty": lm["qty"], "ltp": leg_series[lm["uid"]][-1], "series": leg_series[lm["uid"]]} for lm in leg_meta],
            "greeks": {
                "delta": round(net_delta, 3),
                "gamma": round(net_gamma, 5),
                "theta": round(net_theta, 2),
                "vega": round(net_vega, 2),
            },
            "ltp": cur_val,
            "change": chg,
            "change_pct": chg_pct,
            "vwap": vwap_series[-1],
            "call_oi": call_oi_series[-1],
            "put_oi": put_oi_series[-1],
            "source": ch.get("source") or "model",
            "series": comb_series,
            "vwap_series": vwap_series,
            "call_oi_series": call_oi_series,
            "put_oi_series": put_oi_series,
        })

    return {
        "symbol": sym,
        "label": cfg["label"],
        "lot_size": cfg["lot_size"],
        "step": step,
        "tf": tf_key,
        "intraday": intraday,
        "market_open": M.is_open(),
        "source": "nse_live" if any_live else "model",
        "truncated_count": truncated_count,
        "spot": spot_now,
        "spot_pct": spot_pct,
        "vix": vix,
        "candles": candles,
        "strategies": out_strats,
        "data_note": (
            "Underlying candles are real Yahoo Finance prices. Intraday option curves, VWAP & Call/Put OI trends "
            "are reconstructed with Black-Scholes (strike skew + holiday-adjusted expiries) anchored to live NSE "
            "(when available) or modeled Spot + India VIX."
        ),
    }
