"""NIFTY & BANKNIFTY F&O Option Chain & Screener engine.

1. Attempts live NSE Option Chain API first (works on residential/local IPs).
2. On HTTP 403 / timeout (e.g., Cloud Run GCP IPs), falls back cleanly to a
   clearly labeled Black-Scholes + real India VIX + real spot model anchored
   to Yahoo Finance (^NSEI, ^NSEBANK, ^INDIAVIX) and Smart Money structure.

NOT SEBI-registered investment advice. Always verify live option premiums,
OI, IV, and lot sizes with your broker before placing any trade.
"""
from __future__ import annotations

import gzip
import http.cookiejar
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from typing import Any

from . import feed as F
from . import market as M

INDEX_CFG: dict[str, dict[str, Any]] = {
    "NIFTY": {"yahoo": "^NSEI", "step": 50, "lot_size": 65, "label": "NIFTY 50 (Weekly Tue)"},
    "BANKNIFTY": {"yahoo": "^NSEBANK", "step": 100, "lot_size": 30, "label": "BANK NIFTY (Monthly Tue)"},
}

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 25.0


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bs_option(spot: float, strike: float, t_years: float, r: float, sigma: float, opt_type: str) -> dict[str, float]:
    """Black-Scholes price, delta, and daily theta for CE or PE."""
    t = max(t_years, 1e-4)
    vol = max(sigma, 0.05)
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * vol * vol) * t) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t

    if opt_type == "CE":
        price = spot * _norm_cdf(d1) - strike * math.exp(-r * t) * _norm_cdf(d2)
        delta = _norm_cdf(d1)
        theta_yr = (-(spot * _norm_pdf(d1) * vol) / (2.0 * sqrt_t) - r * strike * math.exp(-r * t) * _norm_cdf(d2))
    else:
        price = strike * math.exp(-r * t) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
        theta_yr = (-(spot * _norm_pdf(d1) * vol) / (2.0 * sqrt_t) + r * strike * math.exp(-r * t) * _norm_cdf(-d2))

    return {
        "ltp": round(max(0.5, price), 2),
        "delta": round(delta, 2),
        "theta": round(theta_yr / 365.0, 2),
        "iv": round(vol * 100.0, 1),
    }


def _fetch_yahoo_quote(yahoo_sym: str) -> dict[str, float | None]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_sym)}?interval=1d&range=5d"
    d = M.get_json(url, timeout=10)["chart"]["result"][0]
    m = d.get("meta") or {}
    q = ((d.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [c for c in (q.get("close") or []) if c is not None]
    opens = [o for o in (q.get("open") or []) if o is not None]
    ltp = m.get("regularMarketPrice") or (closes[-1] if closes else None)
    if len(closes) >= 2:
        prev = closes[-2]
    else:
        prev = m.get("previousClose") or m.get("chartPreviousClose")
    return {
        "ltp": ltp,
        "prev": prev,
        "open": opens[-1] if opens else None,
        "time": m.get("regularMarketTime"),
    }


def _http_get_decoded(opener: urllib.request.OpenerDirector, url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in enc:
            data = gzip.decompress(data)
        elif "deflate" in enc:
            try:
                data = zlib.decompress(data)
            except zlib.error:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
        return resp.status, data


def _try_nse_chain(symbol: str) -> tuple[dict[str, Any] | None, str]:
    """Attempt live NSE Option Chain (cookie warmup + v3 API, then legacy fallback).
    Returns (payload_or_none, error_reason)."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "en-IN,en;q=0.9,en-US;q=0.8",
        "Accept-Encoding": "gzip, deflate",
    }
    html_headers = {
        **base_headers,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    api_headers = {
        **base_headers,
        "Accept": "application/json,text/plain,*/*",
        "Referer": "https://www.nseindia.com/option-chain",
    }
    errors: list[str] = []

    try:
        _http_get_decoded(opener, "https://www.nseindia.com/option-chain", html_headers, timeout=7)
    except Exception as e:
        errors.append(f"warmup: {str(e)[:40]}")

    # 1. Try current NSE Option Chain v3 API (contract-info -> option-chain-v3)
    try:
        info_url = f"https://www.nseindia.com/api/option-chain-contract-info?symbol={urllib.parse.quote(symbol)}"
        _, info_bytes = _http_get_decoded(opener, info_url, api_headers, timeout=7)
        info = json.loads(info_bytes.decode("utf-8", errors="replace"))
        expiries = info.get("expiryDates") or []
        if expiries:
            expiry = expiries[0]
            v3_url = (
                f"https://www.nseindia.com/api/option-chain-v3?type=Indices"
                f"&symbol={urllib.parse.quote(symbol)}&expiry={urllib.parse.quote(expiry)}"
            )
            _, v3_bytes = _http_get_decoded(opener, v3_url, api_headers, timeout=9)
            raw = json.loads(v3_bytes.decode("utf-8", errors="replace"))
            records = raw.get("records") or {}
            data = records.get("data") or []
            spot = float(records.get("underlyingValue") or 0)
            if data and spot > 0:
                records.setdefault("expiryDates", expiries)
                return {"records": records, "expiry": expiry, "spot": spot, "endpoint": "v3"}, ""
            errors.append("v3: empty records")
        else:
            errors.append("v3: no expiryDates")
    except urllib.error.HTTPError as e:
        errors.append(f"v3: HTTP {e.code}")
    except Exception as e:
        errors.append(f"v3: {str(e)[:40]}")

    # 2. Legacy option-chain-indices endpoint fallback
    try:
        leg_url = f"https://www.nseindia.com/api/option-chain-indices?symbol={urllib.parse.quote(symbol)}"
        _, leg_bytes = _http_get_decoded(opener, leg_url, api_headers, timeout=8)
        raw = json.loads(leg_bytes.decode("utf-8", errors="replace"))
        records = raw.get("records") or {}
        data = records.get("data") or []
        expiries = records.get("expiryDates") or []
        spot = float(records.get("underlyingValue") or 0)
        if data and expiries and spot > 0:
            return {"records": records, "expiry": expiries[0], "spot": spot, "endpoint": "legacy"}, ""
        errors.append("legacy: empty records")
    except urllib.error.HTTPError as e:
        errors.append(f"legacy: HTTP {e.code}")
    except Exception as e:
        errors.append(f"legacy: {str(e)[:40]}")

    return None, "; ".join(errors[-2:]) if errors else "unavailable"


def probe_nse(symbol: str = "NIFTY") -> dict[str, Any]:
    """Quick connectivity check used by /api/nse/check."""
    data, err = _try_nse_chain(symbol)
    if data:
        return {
            "option_chain": True,
            "oc_status": 200,
            "oc_endpoint": data.get("endpoint") or "v3",
            "oc_expiry": data.get("expiry"),
        }
    return {
        "option_chain": False,
        "oc_error": err or "blocked",
    }


def _compute_max_pain(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    best_strike = int(rows[len(rows) // 2]["strike"])
    best_loss = float("inf")
    for test in rows:
        k = float(test["strike"])
        total_loss = 0.0
        for r in rows:
            s = float(r["strike"])
            if k > s:
                total_loss += (k - s) * float(r["ce"]["oi"])
            elif k < s:
                total_loss += (s - k) * float(r["pe"]["oi"])
        if total_loss < best_loss:
            best_loss = total_loss
            best_strike = int(k)
    return best_strike


def _build_from_nse(symbol: str, nse: dict[str, Any], vix: float, sm_idx: dict[str, Any]) -> tuple[list[dict[str, Any]], float, str, int]:
    cfg = INDEX_CFG[symbol]
    step = cfg["step"]
    spot = float(nse["spot"])
    expiry_str = nse["expiry"]
    atm = int(round(spot / step) * step)
    try:
        exp_dt = datetime.strptime(expiry_str, "%d-%b-%Y").date()
        dte = max(1, (exp_dt - M.now_ist().date()).days)
        expiry_iso = exp_dt.isoformat()
    except Exception:
        dte = 4
        expiry_iso = expiry_str

    t_years = dte / 365.0
    by_strike: dict[int, dict[str, Any]] = {}
    for item in nse["records"]["data"]:
        item_exp = item.get("expiryDate") or expiry_str
        if item_exp != expiry_str:
            continue
        k = int(item.get("strikePrice") or 0)
        if abs(k - atm) > step * 10:
            continue
        ce_raw = item.get("CE") or {}
        pe_raw = item.get("PE") or {}
        ce_iv = float(ce_raw.get("impliedVolatility") or vix) / 100.0
        pe_iv = float(pe_raw.get("impliedVolatility") or vix) / 100.0
        ce_g = _bs_option(spot, k, t_years, 0.068, ce_iv, "CE")
        pe_g = _bs_option(spot, k, t_years, 0.068, pe_iv, "PE")

        def _buildup(chg_oi: float, px_chg: float) -> str:
            if chg_oi > 0 and px_chg > 0:
                return "Long Buildup"
            if chg_oi > 0 and px_chg < 0:
                return "Short Buildup"
            if chg_oi < 0 and px_chg > 0:
                return "Short Covering"
            if chg_oi < 0 and px_chg < 0:
                return "Long Unwinding"
            return "Neutral"

        ce_oi = int(ce_raw.get("openInterest") or 0)
        ce_chg = int(ce_raw.get("changeinOpenInterest") or 0)
        pe_oi = int(pe_raw.get("openInterest") or 0)
        pe_chg = int(pe_raw.get("changeinOpenInterest") or 0)

        def _spread_meta(raw: dict[str, Any], ltp: float) -> tuple[float, float, float | None]:
            bid = float(raw.get("buyPrice1") or raw.get("bidprice") or raw.get("bidPrice") or 0)
            ask = float(raw.get("sellPrice1") or raw.get("askPrice") or raw.get("askprice") or 0)
            if bid > 0 and ask > bid and ltp > 0:
                return round(bid, 2), round(ask, 2), round((ask - bid) / ltp * 100.0, 2)
            return round(bid, 2), round(ask, 2), None

        ce_ltp = round(float(ce_raw.get("lastPrice") or ce_g["ltp"]), 2)
        pe_ltp = round(float(pe_raw.get("lastPrice") or pe_g["ltp"]), 2)
        ce_bid, ce_ask, ce_spr = _spread_meta(ce_raw, ce_ltp)
        pe_bid, pe_ask, pe_spr = _spread_meta(pe_raw, pe_ltp)

        by_strike[k] = {
            "strike": k,
            "is_atm": k == atm,
            "ce": {
                "ltp": ce_ltp,
                "bid": ce_bid,
                "ask": ce_ask,
                "spread_pct": ce_spr,
                "iv": round(ce_iv * 100.0, 1),
                "delta": ce_g["delta"],
                "theta": ce_g["theta"],
                "oi": ce_oi,
                "chg_oi": ce_chg,
                "volume": int(ce_raw.get("totalTradedVolume") or 0),
                "buildup": _buildup(ce_chg, float(ce_raw.get("change") or 0)),
                "itm": k < spot,
            },
            "pe": {
                "ltp": pe_ltp,
                "bid": pe_bid,
                "ask": pe_ask,
                "spread_pct": pe_spr,
                "iv": round(pe_iv * 100.0, 1),
                "delta": pe_g["delta"],
                "theta": pe_g["theta"],
                "oi": pe_oi,
                "chg_oi": pe_chg,
                "volume": int(pe_raw.get("totalTradedVolume") or 0),
                "buildup": _buildup(pe_chg, float(pe_raw.get("change") or 0)),
                "itm": k > spot,
            },
        }
    rows = [by_strike[k] for k in sorted(by_strike)]
    return rows, spot, expiry_iso, dte


def _build_modeled_chain(symbol: str, spot: float, vix: float, sm_idx: dict[str, Any]) -> tuple[list[dict[str, Any]], str, int]:
    """Black-Scholes + real India VIX estimated option chain when NSE returns 403."""
    cfg = INDEX_CFG[symbol]
    step = cfg["step"]
    atm = int(round(spot / step) * step)
    expiry_iso = F.next_expiry(symbol) or M.now_ist().date().isoformat()
    try:
        dte = max(1, (datetime.strptime(expiry_iso, "%Y-%m-%d").date() - M.now_ist().date()).days)
    except Exception:
        dte = 4

    t_years = dte / 365.0
    base_iv = max(0.08, min(0.45, vix / 100.0))
    fo = float(sm_idx.get("from_open") or 0)
    # Slight directional skew reflecting live spot move from open
    skew = -0.04 if fo < -0.2 else (0.02 if fo > 0.2 else 0.0)

    # Anchor estimated OI walls around round strikes + intraday move
    ce_wall_offset = 4 if fo >= 0 else 2
    pe_wall_offset = 2 if fo >= 0 else 4
    ce_wall_k = atm + ce_wall_offset * step
    pe_wall_k = atm - pe_wall_offset * step

    rows: list[dict[str, Any]] = []
    for n in range(-10, 11):
        k = atm + n * step
        dist = abs(n)
        # Volatility smile: slightly steeper on put wing
        ce_iv = base_iv * (1.0 + 0.022 * dist + (0.03 if n > 0 else 0.0) - skew * 0.5)
        pe_iv = base_iv * (1.0 + 0.028 * dist + (0.06 if n < 0 else 0.0) + skew * 0.5)
        ce_bs = _bs_option(spot, k, t_years, 0.068, ce_iv, "CE")
        pe_bs = _bs_option(spot, k, t_years, 0.068, pe_iv, "PE")

        # Round-number magnet weight (500/1000 strikes carry heavier OI on NSE)
        round_mult = 1.45 if k % (step * 10) == 0 else (1.18 if k % (step * 2) == 0 else 0.92)
        base_oi = 1200000 if symbol == "NIFTY" else 550000

        ce_prox = math.exp(-0.18 * abs((k - ce_wall_k) / step))
        pe_prox = math.exp(-0.18 * abs((k - pe_wall_k) / step))
        ce_oi = int(base_oi * (0.35 + 1.15 * ce_prox) * round_mult)
        pe_oi = int(base_oi * (0.35 + 1.15 * pe_prox) * round_mult)

        # Estimate directional OI change bias from spot move from open
        ce_chg = int(ce_oi * (0.14 if fo < -0.25 and k >= atm else (-0.06 if fo > 0.25 and k <= atm else 0.03)))
        pe_chg = int(pe_oi * (0.14 if fo > 0.25 and k <= atm else (-0.06 if fo < -0.25 and k >= atm else 0.03)))
        ce_vol = int(ce_oi * (0.85 if dist <= 2 else 0.35))
        pe_vol = int(pe_oi * (0.85 if dist <= 2 else 0.35))

        ce_buildup = "Short Buildup" if (ce_chg > 0 and fo < -0.1) else ("Short Covering" if ce_chg < 0 else "Long Buildup" if fo > 0.1 else "Neutral")
        pe_buildup = "Short Buildup" if (pe_chg > 0 and fo > 0.1) else ("Short Covering" if pe_chg < 0 else "Long Buildup" if fo < -0.1 else "Neutral")

        rows.append({
            "strike": k,
            "is_atm": k == atm,
            "ce": {**ce_bs, "oi": ce_oi, "chg_oi": ce_chg, "volume": ce_vol, "buildup": ce_buildup, "itm": k < spot},
            "pe": {**pe_bs, "oi": pe_oi, "chg_oi": pe_chg, "volume": pe_vol, "buildup": pe_buildup, "itm": k > spot},
        })

    return rows, expiry_iso, dte


def _build_setups(
    symbol: str,
    spot: float,
    vix: float,
    dte: int,
    lot_size: int,
    atm: int,
    step: int,
    rows: list[dict[str, Any]],
    pcr: float,
    call_wall: int,
    put_wall: int,
    sm_idx: dict[str, Any],
) -> list[dict[str, Any]]:
    by_k = {r["strike"]: r for r in rows}
    atm_row = by_k.get(atm) or rows[len(rows) // 2]
    fo = float(sm_idx.get("from_open") or 0)
    rd = sm_idx.get("read") or {}
    st = rd.get("struct") or {}
    st_dir = st.get("dir")
    st_label = f"{st.get('type', '')} {st_dir.upper()}" if st else "Neutral"

    # Decide bias combining spot move + structure + PCR
    bull_votes = int(fo > 0.15) + int(st_dir == "bull") + int(pcr >= 1.08)
    bear_votes = int(fo < -0.15) + int(st_dir == "bear") + int(pcr <= 0.92)
    is_bull = bull_votes > bear_votes
    is_bear = bear_votes > bull_votes
    ext_flag = "EXTENDED" if abs(fo) >= 1.5 else ("STRETCHED" if abs(fo) >= 0.9 else "FRESH")

    setups: list[dict[str, Any]] = []

    if is_bear or not is_bull:
        # 1. Primary Directional Option Buy (PE)
        pe = atm_row["pe"]
        entry = pe["ltp"]
        sl = round(max(1.0, entry * 0.72), 2)
        risk = entry - sl
        t1 = round(entry + 1.5 * risk, 2)
        t2 = round(entry + 2.5 * risk, 2)
        setups.append({
            "id": "pe_buy",
            "title": f"{symbol} {atm} PE — Option Buy",
            "action": "BUY PE",
            "side": "SELL",
            "style": "Intraday Momentum",
            "strikes": f"{atm} PE",
            "entry": entry,
            "stop": sl,
            "target1": t1,
            "target2": t2,
            "rr1": "1:1.5",
            "rr2": "1:2.5",
            "capital_1lot": round(entry * lot_size, 0),
            "max_risk_1lot": round(risk * lot_size, 0),
            "reward_t1_1lot": round(1.5 * risk * lot_size, 0),
            "greeks": f"Δ {pe['delta']} · Θ {pe['theta']}/day · IV {pe['iv']}%",
            "ext_flag": ext_flag,
            "reasons": [
                f"Spot {fo:+.2f}% from open · Structure: {st_label}",
                f"PCR {pcr:.2f} {'supports downside' if pcr < 1 else 'is mixed/neutral'}",
                f"Put Wall support at {put_wall:,} (target zone if broken)",
            ],
            "next_step": (
                f"Move is already stretched ({fo:+.2f}%). Wait for bounce toward {atm + step} resistance before buying PE."
                if ext_flag != "FRESH"
                else f"Confirm bearish candle below ATM {atm:,} on 5m chart. Keep strict premium SL ₹{sl:.2f} (theta ₹{abs(pe['theta']):.1f}/day)."
            ),
        })

        # 2. Defined-Risk Bear Put Spread
        hedge_k = atm - 2 * step
        hedge_pe = (by_k.get(hedge_k) or atm_row)["pe"]
        debit = round(max(5.0, pe["ltp"] - hedge_pe["ltp"]), 2)
        max_width = abs(atm - hedge_k)
        max_prof = round(max(1.0, max_width - debit), 2)
        setups.append({
            "id": "bear_spread",
            "title": f"{symbol} {atm}/{hedge_k} Bear Put Spread",
            "action": "DEBIT SPREAD",
            "side": "SELL",
            "style": "Lower Theta · Swing/Intraday",
            "strikes": f"Buy {atm} PE + Sell {hedge_k} PE",
            "entry": debit,
            "stop": round(debit * 0.55, 2),
            "target1": round(min(max_width, debit * 1.65), 2),
            "target2": round(max_width * 0.9, 2),
            "rr1": f"1:{round((min(max_width, debit * 1.65) - debit) / max(debit * 0.45, 1), 1)}",
            "rr2": f"1:{round((max_prof) / max(debit, 1), 1)}",
            "capital_1lot": round(debit * lot_size, 0),
            "max_risk_1lot": round(debit * lot_size, 0),
            "reward_t1_1lot": round(max_prof * lot_size, 0),
            "greeks": f"Net Δ {round(pe['delta'] - hedge_pe['delta'], 2)} · Lower Θ decay",
            "ext_flag": "FRESH" if ext_flag != "EXTENDED" else "STRETCHED",
            "reasons": [
                f"Hedged downside play reduces India VIX ({vix:.1f}) & time decay drag",
                f"Breakeven at {round(atm - debit):,} (expires in {dte}d)",
                f"Max risk strictly capped to ₹{round(debit * lot_size):,}/lot (debit paid)",
            ],
            "next_step": f"Safer alternative to naked PE buying when DTE is {dte}d. Place exit if spot reclaims Call Wall / intraday VWAP.",
        })
    else:
        # 1. Primary Directional Option Buy (CE)
        ce = atm_row["ce"]
        entry = ce["ltp"]
        sl = round(max(1.0, entry * 0.72), 2)
        risk = entry - sl
        t1 = round(entry + 1.5 * risk, 2)
        t2 = round(entry + 2.5 * risk, 2)
        setups.append({
            "id": "ce_buy",
            "title": f"{symbol} {atm} CE — Option Buy",
            "action": "BUY CE",
            "side": "BUY",
            "style": "Intraday Momentum",
            "strikes": f"{atm} CE",
            "entry": entry,
            "stop": sl,
            "target1": t1,
            "target2": t2,
            "rr1": "1:1.5",
            "rr2": "1:2.5",
            "capital_1lot": round(entry * lot_size, 0),
            "max_risk_1lot": round(risk * lot_size, 0),
            "reward_t1_1lot": round(1.5 * risk * lot_size, 0),
            "greeks": f"Δ {ce['delta']} · Θ {ce['theta']}/day · IV {ce['iv']}%",
            "ext_flag": ext_flag,
            "reasons": [
                f"Spot {fo:+.2f}% from open · Structure: {st_label}",
                f"PCR {pcr:.2f} supports upside",
                f"Call Wall resistance at {call_wall:,}",
            ],
            "next_step": (
                f"Move is already stretched ({fo:+.2f}%). Wait for pullback toward {atm - step} support before buying CE."
                if ext_flag != "FRESH"
                else f"Confirm bullish hold above ATM {atm:,} on 5m chart. Keep strict SL ₹{sl:.2f} (theta ₹{abs(ce['theta']):.1f}/day)."
            ),
        })

        # 2. Defined-Risk Bull Call Spread
        hedge_k = atm + 2 * step
        hedge_ce = (by_k.get(hedge_k) or atm_row)["ce"]
        debit = round(max(5.0, ce["ltp"] - hedge_ce["ltp"]), 2)
        max_width = abs(hedge_k - atm)
        max_prof = round(max(1.0, max_width - debit), 2)
        setups.append({
            "id": "bull_spread",
            "title": f"{symbol} {atm}/{hedge_k} Bull Call Spread",
            "action": "DEBIT SPREAD",
            "side": "BUY",
            "style": "Lower Theta · Swing/Intraday",
            "strikes": f"Buy {atm} CE + Sell {hedge_k} CE",
            "entry": debit,
            "stop": round(debit * 0.55, 2),
            "target1": round(min(max_width, debit * 1.65), 2),
            "target2": round(max_width * 0.9, 2),
            "rr1": f"1:{round((min(max_width, debit * 1.65) - debit) / max(debit * 0.45, 1), 1)}",
            "rr2": f"1:{round(max_prof / max(debit, 1), 1)}",
            "capital_1lot": round(debit * lot_size, 0),
            "max_risk_1lot": round(debit * lot_size, 0),
            "reward_t1_1lot": round(max_prof * lot_size, 0),
            "greeks": f"Net Δ {round(ce['delta'] - hedge_ce['delta'], 2)} · Lower Θ decay",
            "ext_flag": "FRESH" if ext_flag != "EXTENDED" else "STRETCHED",
            "reasons": [
                f"Cuts theta decay vs naked CE buy (DTE {dte}d)",
                f"Breakeven at {round(atm + debit):,}",
                f"Max risk capped to ₹{round(debit * lot_size):,}/lot",
            ],
            "next_step": f"Best for steady upside toward Call Wall {call_wall:,} without rapid premium erosion.",
        })

    # 3. Range / OI Wall Credit Strategy Watch
    cw_ce = (by_k.get(call_wall) or rows[-1])["ce"]
    pw_pe = (by_k.get(put_wall) or rows[0])["pe"]
    credit = round(cw_ce["ltp"] + pw_pe["ltp"], 2)
    setups.append({
        "id": "range_condor",
        "title": f"{symbol} {put_wall}/{call_wall} Short Strangle Watch",
        "action": "RANGE / THETA",
        "side": "NEUTRAL",
        "style": "Expiry Theta Decay",
        "strikes": f"Sell {put_wall} PE + Sell {call_wall} CE",
        "entry": credit,
        "stop": round(credit * 1.6, 2),
        "target1": round(credit * 0.5, 2),
        "target2": round(credit * 0.25, 2),
        "rr1": "0.8:1",
        "rr2": "1.2:1",
        "capital_1lot": round(credit * lot_size, 0),
        "max_risk_1lot": round(credit * 0.6 * lot_size, 0),
        "reward_t1_1lot": round(credit * 0.5 * lot_size, 0),
        "greeks": f"Θ +{round(abs(cw_ce['theta'] + pw_pe['theta']), 1)}/day · VIX {vix:.1f}",
        "ext_flag": "FRESH" if 0.85 <= pcr <= 1.2 else "STRETCHED",
        "reasons": [
            f"Combined credit ≈ ₹{credit:.2f} inside Put Wall ({put_wall:,}) – Call Wall ({call_wall:,})",
            f"Low/moderate VIX ({vix:.1f}) favours defined range if walls hold",
            "Always hedge both wings (Iron Condor) to cap margin & gap risk",
        ],
        "next_step": f"Exit/adjust immediately if spot closes outside {put_wall:,}–{call_wall:,}. Note: Naked selling needs ~₹1.4–2.0L margin; buy protective wings.",
    })

    return setups


def get_chain(symbol: str = "NIFTY") -> dict[str, Any]:
    sym = symbol.upper() if symbol.upper() in INDEX_CFG else "NIFTY"
    cached = _CACHE.get(sym)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        return cached[1]

    cfg = INDEX_CFG[sym]
    sm_snap = F.snapshot(paths=False)
    sm_idx = (sm_snap.get("indices") or {}).get(sym) or {}

    try:
        vix_q = _fetch_yahoo_quote("^INDIAVIX")
        vix = round(float(vix_q.get("ltp") or 13.5), 2)
        vix_prev = float(vix_q.get("prev") or vix)
        vix_pct = round(((vix / vix_prev) - 1.0) * 100.0, 2) if vix_prev else 0.0
    except Exception:
        vix, vix_pct = 13.5, 0.0

    # Try live NSE Option Chain first (v3 API, then legacy fallback)
    delay_sec = sm_idx.get("delay")
    from_open = float(sm_idx.get("from_open") or 0)
    nse, nse_err = _try_nse_chain(sym)
    if nse and nse.get("spot"):
        source = "nse_live"
        ep = nse.get("endpoint") or "v3"
        source_label = f"LIVE NSE OPTION CHAIN ({ep.upper()})"
        rows, spot, expiry_iso, dte = _build_from_nse(sym, nse, vix, sm_idx)
        prev_close = float(sm_idx.get("prev") or spot)
        spot_pct = float(sm_idx.get("pct") or 0)
    else:
        source = "model"
        source_label = "MODEL / ESTIMATED (Real Spot + India VIX · Black-Scholes)"
        yq = _fetch_yahoo_quote(cfg["yahoo"])
        spot = float(sm_idx.get("ltp") or yq.get("ltp") or 0)
        prev_close = float(yq.get("prev") or spot)
        spot_pct = round(((spot / prev_close) - 1.0) * 100.0, 2) if prev_close else float(sm_idx.get("pct") or 0)
        if not from_open and yq.get("open") and spot:
            from_open = ((spot / float(yq["open"])) - 1.0) * 100.0
        if delay_sec is None and yq.get("time"):
            delay_sec = max(0, int(time.time() - float(yq["time"])))
        idx_ctx = dict(sm_idx)
        if idx_ctx.get("from_open") is None:
            idx_ctx["from_open"] = from_open
        rows, expiry_iso, dte = _build_modeled_chain(sym, spot, vix, idx_ctx)

    step = cfg["step"]
    atm = int(round(spot / step) * step)
    total_ce_oi = sum(r["ce"]["oi"] for r in rows)
    total_pe_oi = sum(r["pe"]["oi"] for r in rows)
    pcr = round(total_pe_oi / max(total_ce_oi, 1), 2)
    pcr_bias = "Bullish" if pcr >= 1.15 else ("Bearish" if pcr <= 0.85 else "Neutral")

    call_wall = max(rows, key=lambda r: r["ce"]["oi"])["strike"] if rows else atm + step
    put_wall = max(rows, key=lambda r: r["pe"]["oi"])["strike"] if rows else atm - step
    max_pain = _compute_max_pain(rows)

    atm_row = next((r for r in rows if r["is_atm"]), rows[len(rows) // 2])
    straddle = round(atm_row["ce"]["ltp"] + atm_row["pe"]["ltp"], 2)
    exp_low = round(spot - straddle, 0)
    exp_high = round(spot + straddle, 0)

    setup_ctx = dict(sm_idx)
    if not setup_ctx.get("from_open") and from_open:
        setup_ctx["from_open"] = from_open
    setups = _build_setups(sym, spot, vix, dte, cfg["lot_size"], atm, step, rows, pcr, call_wall, put_wall, setup_ctx)

    is_android = os.environ.get("ML_ANDROID") == "1" or "com.marketlab.app" in str(M.DATA)
    is_cloud_run = bool(os.environ.get("K_SERVICE"))
    if source == "nse_live":
        disclaimer = (
            f"Live exchange OI, LTP & IV fetched directly from NSE Option Chain API ({nse.get('endpoint') or 'v3'}). "
            "Educational only — NOT SEBI-registered advice."
        )
    elif is_android:
        disclaimer = (
            f"Live NSE Option Chain could not be loaded right now ({nse_err or 'blocked/unavailable'}), "
            "so OI/LTP/Greeks above are Black-Scholes estimates derived from real Spot + real India VIX. "
            "NSE may return errors on holidays, closed hours, or mobile network restrictions. "
            "Educational only — NOT SEBI-registered advice."
        )
    elif is_cloud_run:
        disclaimer = (
            f"On Cloud Run (GCP IPs), NSE blocks direct option-chain requests ({nse_err or 'HTTP 403'}), "
            "so OI/LTP/Greeks above are Black-Scholes estimates derived from real Spot + real India VIX. "
            "Educational only — NOT SEBI-registered advice."
        )
    else:
        disclaimer = (
            f"Live NSE Option Chain unavailable right now ({nse_err or 'unavailable'}), "
            "so OI/LTP/Greeks above are Black-Scholes estimates derived from real Spot + real India VIX. "
            "Educational only — NOT SEBI-registered advice."
        )

    out = {
        "symbol": sym,
        "label": cfg["label"],
        "source": source,
        "source_label": source_label,
        "nse_error": nse_err if source == "model" else "",
        "ist_time": M.now_ist().strftime("%d %b %Y, %H:%M IST"),
        "spot": round(spot, 2),
        "prev_close": round(prev_close, 2),
        "spot_pct": round(spot_pct, 2),
        "from_open": round(from_open, 2),
        "delay_sec": delay_sec,
        "vix": vix,
        "vix_pct": vix_pct,
        "expiry": expiry_iso,
        "dte": dte,
        "step": step,
        "lot_size": cfg["lot_size"],
        "atm": atm,
        "pcr": pcr,
        "pcr_bias": pcr_bias,
        "total_ce_oi": total_ce_oi,
        "total_pe_oi": total_pe_oi,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "max_pain": max_pain,
        "straddle": straddle,
        "expected_range": [exp_low, exp_high],
        "structure": (sm_idx.get("read") or {}).get("struct"),
        "setups": setups,
        "chain": rows,
        "disclaimer": disclaimer,
    }
    _CACHE[sym] = (time.time(), out)
    return out
