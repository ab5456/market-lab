"""F&O Options 2% Daily Move Scanner for NIFTY & BANKNIFTY.

Evaluates ITM / ATM / OTM Call (CE) and Put (PE) contracts for a configurable NET
option premium scalp (default +2.0% NET) after estimated flat F&O charges
(~Rs 55 per round-trip lot covering brokerage, STT, exchange, GST, stamp).

Upgrades (Phases 1-3):
- NSE-holiday-aware _session_window() via M.is_trading_day().
- Honest Session Mean (TWAP) label (no fake index VWAP), real daily_idx/bars range %,
  IV-vs-VIX skew check, hourly theta drag, Spot T1/SL levels, and exact 0-100 cap.
- Caps/flags Liquidity pillar as ESTIMATED when source != 'nse_live' so synthetic
  model OI/volume never inflates scores.
- Flags over_capital, over_risk, and high_charge_drag (>=2.5% of lot cost on cheap options).
- Tighter macro news regex + recency decay + 10-min cache (bypassed with force=True).
- Wider strike window (±2 steps default, top 3 CE + 3 PE per index), sorting, best_ready
  highlight, dynamic lot_sizes, and intraday scalp tracker in M.DATA/opt2_log.json.

HONEST DISCLAIMER: No scanner can guarantee 2% daily profit in options.
Option premiums decay daily (theta) and can swing sharply. Educational only —
NOT SEBI-registered investment advice.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from typing import Any

from . import feed as F
from . import market as M
from . import options as OPT

ROUND_TRIP_RS = 55.0   # Approx flat discount-broker round-trip F&O cost for 1 lot
TARGET_NET_PCT = 2.0   # Default scalp target: +2.0% net of charges

_POS_RE = re.compile(
    r"\b(rally|rallies|surge[sd]?|jump[sd]?|gain[sd]?|bullish|record high|fii inflow|dii inflow|"
    r"rate cut|strong growth|fii buying|breakout|outperform|upbeat|all-time high|stimulus)\b",
    re.I,
)
_NEG_RE = re.compile(
    r"\b(crash(?:es|ed)?|fall[sd]?|drop[sd]?|plunge[sd]?|selloff|sell-off|bearish|fii outflow|"
    r"fii sell(?:ing)?|inflation spike|tariff|war|recession|rate hike|repo hike|panic|slump[sd]?|downgrade[sd]?)\b",
    re.I,
)

_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 25.0
_MACRO_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_MACRO_TTL = 600.0
TRACKER_FILE = M.DATA / "opt2_log.json"
_TRACKER_LOCK = threading.Lock()


def _session_window() -> tuple[str, int, str]:
    now = M.now_ist()
    if not M.is_trading_day(now.date()):
        return "CLOSED", 0, "Weekend / NSE holiday — study plan for next open"
    mins = now.hour * 60 + now.minute
    if mins < 9 * 60 + 15 or mins > 15 * 60 + 30:
        return "CLOSED", 0, "Market closed (09:15–15:30 IST)"
    if mins < 9 * 60 + 30:
        return "OPEN_CHOP", -2, "Opening 15m whipsaw — wait for 09:30 stability"
    if mins <= 11 * 60 + 30:
        return "PRIME", 3, "Prime morning trend window (09:30–11:30 IST)"
    if mins < 13 * 60 + 30:
        return "MIDDAY", 0, "Midday range window — be selective"
    if mins <= 14 * 60 + 45:
        return "PRIME", 3, "Prime afternoon breakout window (13:30–14:45 IST)"
    return "CLOSE_DECAY", -3, "Closing 45m — high theta & sharp reversals"


def _index_tech_ctx(sym: str) -> dict[str, Any]:
    try:
        idx = (F.snapshot(paths=False).get("indices") or {}).get(sym) or {}
    except Exception:
        idx = {}
    bars = idx.get("bars") or []
    ltp = float(idx.get("ltp") or 0)
    rd = idx.get("read") or {}

    # Index bars have no volume in feed.py — compute honest unweighted Session Mean (TWAP)
    twap = None
    if bars:
        tps = [
            (float(b[1]) + float(b[2]) + float(b[3])) / 3.0
            for b in bars if len(b) >= 4
        ]
        if tps:
            twap = round(sum(tps) / len(tps), 2)
    twap_bias = "ABOVE" if (twap and ltp >= twap) else ("BELOW" if twap else "–")

    slope = 0.0
    if len(bars) >= 6:
        c_now = float(bars[-1][3])
        c_prev = float(bars[-6][3])
        if c_prev > 0:
            slope = round((c_now - c_prev) / c_prev * 100.0, 2)

    # Real avg daily range % from daily_idx when present, else current session bars, else fallback
    dly_idx = F.STATE.get("daily_idx", {}).get(sym) or {}
    range_source = "default"
    avg_range_pct = 1.1 if sym == "BANKNIFTY" else 0.85
    if dly_idx.get("range") and float(dly_idx["range"]) > 0.1:
        avg_range_pct = round(float(dly_idx["range"]), 2)
        range_source = "daily_20d"
    elif bars and ltp > 0:
        hi = max((float(b[1]) for b in bars if len(b) >= 4), default=0.0)
        lo = min((float(b[2]) for b in bars if len(b) >= 4), default=0.0)
        if hi > lo > 0:
            sess_rng = (hi - lo) / ltp * 100.0
            avg_range_pct = round(max(sess_rng, 0.55 if sym == "NIFTY" else 0.75), 2)
            range_source = "session"

    return {
        "disp": float(idx.get("disp") or 0),
        "twap": twap,
        "twap_bias": twap_bias,
        "vwap": twap,        # kept as alias for backward compat
        "vwap_bias": twap_bias,
        "slope": slope,
        "ob": rd.get("ob"),
        "fvg": rd.get("fvg"),
        "pdh": idx.get("pdh"),
        "pdl": idx.get("pdl"),
        "avg_range_pct": avg_range_pct,
        "range_source": range_source,
    }


def _headline_recency_weight(ts_val: Any) -> float:
    if not ts_val:
        return 0.8
    age_h = None
    try:
        if isinstance(ts_val, (int, float)) and ts_val > 1e9:
            age_h = (time.time() - float(ts_val)) / 3600.0
        elif isinstance(ts_val, str):
            s = ts_val.strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s[:19], fmt)
                    age_h = (time.time() - dt.timestamp()) / 3600.0
                    break
                except Exception:
                    continue
    except Exception:
        return 0.8
    if age_h is None or age_h < 0:
        return 0.8
    if age_h <= 24:
        return 1.0
    if age_h <= 72:
        return 0.7
    return 0.4


def _macro_news(force: bool = False) -> dict[str, Any]:
    now = time.time()
    if not force and _MACRO_CACHE["data"] is not None and (now - _MACRO_CACHE["ts"]) < _MACRO_TTL:
        return _MACRO_CACHE["data"]
    try:
        from sx import news as N
        raw = N.search('NIFTY OR BANKNIFTY OR RBI OR "stock market india"', days=7, limit=6) or []
    except Exception:
        raw = []
    pos = neg = 0
    w_pos = w_neg = 0.0
    ev = False
    items = []
    for h in raw[:5]:
        t = str(h.get("title") or "")
        w = _headline_recency_weight(h.get("time") or h.get("ts"))
        pm = len(_POS_RE.findall(t))
        nm = len(_NEG_RE.findall(t))
        if pm > nm:
            st, pos, w_pos = "POS", pos + 1, w_pos + w
        elif nm > pm:
            st, neg, w_neg = "NEG", neg + 1, w_neg + w
        else:
            st = "NEU"
        tag = str(h.get("tag") or "NEWS")
        if tag in ("POLICY", "RESULTS"):
            ev = True
        items.append({
            "title": t, "source": h.get("source") or "", "link": h.get("link") or "",
            "time": h.get("time") or "", "tag": tag, "sent": st,
        })
    sentiment = "POSITIVE" if pos > neg else ("NEGATIVE" if neg > pos else "NEUTRAL")
    data = {
        "sentiment": sentiment, "pos": pos, "neg": neg,
        "w_pos": round(w_pos, 2), "w_neg": round(w_neg, 2),
        "event_risk": ev, "items": items[:4],
    }
    _MACRO_CACHE["ts"] = now
    _MACRO_CACHE["data"] = data
    return data


def _score_contract(
    chain: dict[str, Any],
    row: dict[str, Any],
    opt_type: str,
    macro: dict[str, Any],
    risk_budget: float,
    capital: float,
    target_pct: float = TARGET_NET_PCT,
    custom_sl_pct: float = 0.0,
    tech_ctx: dict[str, Any] | None = None,
    session_info: tuple[str, int, str] | None = None,
) -> dict[str, Any]:
    sym = chain["symbol"]
    step = int(chain["step"])
    lot = int(chain["lot_size"])
    spot = float(chain["spot"])
    atm = int(chain["atm"])
    strike = int(row["strike"])
    leg = row["ce"] if opt_type == "CE" else row["pe"]
    ltp = max(1.0, float(leg["ltp"]))
    iv = float(leg.get("iv") or chain["vix"])
    delta = abs(float(leg.get("delta") or 0.5))
    theta = abs(float(leg.get("theta") or 0))
    theta_hr = round(theta / 6.25, 2)
    oi = int(leg.get("oi") or 0)
    chg_oi = int(leg.get("chg_oi") or 0)
    vol = int(leg.get("volume") or 0)
    spr_pct = leg.get("spread_pct")
    buildup = str(leg.get("buildup") or "Neutral")
    is_live_nse = chain.get("source") == "nse_live"

    fo = float(chain.get("from_open") or 0)
    pcr = float(chain.get("pcr") or 1.0)
    vix = float(chain.get("vix") or 13.5)
    iv_vs_vix = round(iv - vix, 1)
    dte = int(chain.get("dte") or 3)
    st = chain.get("structure") or {}
    st_dir = st.get("dir")
    cw = int(chain.get("call_wall") or atm + 2 * step)
    pw = int(chain.get("put_wall") or atm - 2 * step)
    tc = tech_ctx or {}
    sess_code, sess_pts, sess_note = session_info or _session_window()

    is_ce = opt_type == "CE"
    aligned_fo = fo > 0.12 if is_ce else fo < -0.12
    aligned_st = (st_dir == "bull") if is_ce else (st_dir == "bear")
    aligned_pcr = (pcr >= 1.05) if is_ce else (pcr <= 0.95)
    strong_pcr = (pcr >= 1.18) if is_ce else (pcr <= 0.82)
    ext_flag = "EXTENDED" if abs(fo) >= 1.35 else ("STRETCHED" if abs(fo) >= 0.8 else "FRESH")

    # 1. Technical & Smart Money Signals (/35)
    fo_pts = 8 if aligned_fo else (-4 if ((is_ce and fo < -0.25) or (not is_ce and fo > 0.25)) else 1)
    st_pts = 9 if aligned_st else (-4 if st_dir else 0)
    twap_b = tc.get("twap_bias")
    twap_ok = (twap_b == "ABOVE" and is_ce) or (twap_b == "BELOW" and not is_ce)
    twap_pts = 6 if twap_ok else (-3 if twap_b in ("ABOVE", "BELOW") else 2)
    ob = tc.get("ob") or {}
    fvg = tc.get("fvg") or {}
    ob_ok = (ob.get("dir") == 1 and is_ce) or (ob.get("dir") == -1 and not is_ce)
    fvg_ok = (fvg.get("dir") == 1 and is_ce) or (fvg.get("dir") == -1 and not is_ce)
    zone_pts = (4 if ob_ok else 0) + (3 if fvg_ok else 0)
    room_ok = (is_ce and spot < cw - step * 0.5) or (not is_ce and spot > pw + step * 0.5)
    wall_pts = 5 if room_ok else -2
    t_pts = max(0, min(35, fo_pts + st_pts + twap_pts + zone_pts + wall_pts))
    t_items = [
        {"label": "Spot Momentum & Open", "pts": fo_pts, "max": 8, "detail": f"Spot {fo:+.2f}% from open · slope {tc.get('slope', 0):+.2f}% (disp {tc.get('disp', 0):+.2f})"},
        {"label": "5m Smart Money Structure", "pts": st_pts, "max": 9, "detail": f"{st.get('type','–')} {str(st_dir or 'neutral').upper()}" if st else "Neutral / waiting"},
        {"label": "Session Mean (TWAP)", "pts": twap_pts, "max": 6, "detail": f"Spot {twap_b} TWAP" + (f" ({tc['twap']:,.1f})" if tc.get("twap") else "") + " (unweighted — index has no volume)"},
        {"label": "Index OB + FVG Confluence", "pts": zone_pts, "max": 7, "detail": f"OB {'aligned' if ob_ok else 'neutral'} · FVG {'aligned' if fvg_ok else 'neutral'}"},
        {"label": "Room to OI Wall", "pts": wall_pts, "max": 5, "detail": f"CW {cw:,} · PW {pw:,} ({'clear room' if room_ok else 'near wall!'})"},
    ]

    # 2. Greeks & Option Chain (/25)
    d_pts = 8 if 0.42 <= delta <= 0.65 else (5 if 0.30 <= delta < 0.42 or 0.65 < delta <= 0.78 else 2)
    pcr_pts = 7 if strong_pcr else (4 if aligned_pcr else 0)
    th_pct = (theta / max(ltp, 1.0)) * 100.0
    th_pts = 5 if th_pct <= 4.5 else (2 if th_pct <= 9.0 else -3)
    vix_pts = 3 if (10.5 <= vix <= 16.5 and iv_vs_vix < 5.0) else (-3 if (vix >= 22.0 or iv >= 25.0 or iv_vs_vix >= 7.0) else (0 if iv_vs_vix >= 5.0 else 1))
    dte_pts = 2 if dte >= 2 else (-2 if dte == 0 else 0)
    o_pts = max(0, min(25, d_pts + pcr_pts + th_pts + vix_pts + dte_pts))
    o_items = [
        {"label": "Delta Sweet Spot (0.42–0.65)", "pts": d_pts, "max": 8, "detail": f"Δ {delta:.2f} (best sensitivity & lower theta)"},
        {"label": "PCR Alignment", "pts": pcr_pts, "max": 7, "detail": f"PCR {pcr:.2f} ({chain.get('pcr_bias')})"},
        {"label": "Theta Decay Drag", "pts": th_pts, "max": 5, "detail": f"Θ ₹{theta:.1f}/d (~₹{theta_hr:.1f}/hr · {th_pct:.1f}% of premium)"},
        {"label": "VIX & IV Skew Check", "pts": vix_pts, "max": 3, "detail": f"VIX {vix:.1f} · IV {iv:.1f}% (skew {iv_vs_vix:+.1f})"},
        {"label": "Expiry / DTE Risk", "pts": dte_pts, "max": 2, "detail": f"{dte} DTE ({'0-DTE expiry swing!' if dte==0 else 'safer gamma'})"},
    ]

    # 3. Liquidity & Volume (/20) — cap & label ESTIMATED when not live NSE
    vol_oi_ratio = round(vol / max(oi, 1), 2) if oi > 0 else 0.0
    if is_live_nse:
        liq_estimated = False
        oi_pts = 6 if oi >= 1500000 else (4 if oi >= 500000 else (2 if oi >= 100000 else 0))
        vol_pts = 6 if vol >= 500000 else (4 if vol >= 100000 else (2 if vol >= 20000 else 0))
        b_pts = 4 if ("Short Covering" in buildup or "Long Buildup" in buildup) else (1 if buildup == "Neutral" else -2)
        act_pts = 2 if vol_oi_ratio >= 0.8 else (1 if vol_oi_ratio >= 0.3 else 0)
        if spr_pct is not None:
            sp_pts = 2 if spr_pct <= 0.4 else (1 if spr_pct <= 0.9 else -3)
            sp_detail = f"Spread {spr_pct:.2f}% (live NSE bid/ask)"
        else:
            sp_pts = 1
            sp_detail = "Est. slippage ~0.3–0.6% (verify live bid/ask)"
        l_pts = max(0, min(20, oi_pts + vol_pts + b_pts + act_pts + sp_pts))
        l_items = [
            {"label": "Open Interest Depth", "pts": oi_pts, "max": 6, "detail": f"OI {oi:,} (Chg {chg_oi:+,})"},
            {"label": "Traded Volume Liquidity", "pts": vol_pts, "max": 6, "detail": f"Vol {vol:,} contracts"},
            {"label": "Volume / OI Activity", "pts": act_pts, "max": 2, "detail": f"{vol_oi_ratio:.2f}× turnover ratio"},
            {"label": "OI Buildup Signal", "pts": b_pts, "max": 4, "detail": buildup},
            {"label": "Bid-Ask Spread Check", "pts": sp_pts, "max": 2, "detail": sp_detail},
        ]
    else:
        liq_estimated = True
        b_pts = 2 if ("Short Covering" in buildup or "Long Buildup" in buildup) else 0
        dist_atm = abs(strike - atm) // max(step, 1)
        prox_pts = 8 if dist_atm == 0 else (6 if dist_atm == 1 else 4)
        l_pts = min(12, prox_pts + b_pts)
        l_items = [
            {"label": "Estimated Liquidity (MODEL)", "pts": prox_pts, "max": 10, "detail": f"Live NSE chain unavailable — ATM+{dist_atm} proxy (capped at 12/20)"},
            {"label": "Model OI / Buildup Hint", "pts": b_pts, "max": 2, "detail": f"{buildup} · Verify real OI/volume & bid/ask in broker!"},
        ]

    # 4. Macro News, Timing & Session (/20)
    w_pos = float(macro.get("w_pos") or macro["pos"])
    w_neg = float(macro.get("w_neg") or macro["neg"])
    n_adj = int(round((min(6.0, w_pos * 3.0) - min(6.0, w_neg * 3.0)) if is_ce else (min(6.0, w_neg * 3.0) - min(6.0, w_pos * 3.0))))
    news_pts = max(0, min(6, 3 + n_adj))
    tm_pts = 8 if ext_flag == "FRESH" else (3 if ext_flag == "STRETCHED" else -4)
    base_m = 3
    ev_pts = -3 if macro["event_risk"] else 0
    m_pts = max(0, min(20, base_m + news_pts + tm_pts + sess_pts + ev_pts))
    macro_align = "ALIGNED" if ((is_ce and macro["sentiment"] == "POSITIVE") or (not is_ce and macro["sentiment"] == "NEGATIVE")) else (
        "CONFLICT" if ((is_ce and macro["sentiment"] == "NEGATIVE") or (not is_ce and macro["sentiment"] == "POSITIVE")) else "NEUTRAL"
    )
    m_items = [
        {"label": "Intraday Entry Timing", "pts": tm_pts, "max": 8, "detail": f"{ext_flag} ({fo:+.2f}% from open)"},
        {"label": "Macro Headline Alignment", "pts": news_pts, "max": 6, "detail": f"{macro_align} · mood {macro['sentiment']} ({macro['pos']}+ / {macro['neg']}-)"},
        {"label": "IST Session Window", "pts": sess_pts, "max": 3, "detail": f"{sess_code}: {sess_note}"},
        {"label": "Base / Event Risk Check", "pts": base_m + ev_pts, "max": 3, "detail": "Policy/Results risk active" if macro["event_risk"] else "Normal macro backdrop"},
    ]

    total = max(0, min(100, int(t_pts + o_pts + l_pts + m_pts)))

    # Trade Plan: custom net target % after ~Rs 55 round-trip charges per lot
    lot_cost = ltp * lot
    charge_pct = (ROUND_TRIP_RS / max(lot_cost, 1.0)) * 100.0
    high_charge_drag = charge_pct >= 2.5
    bep_opt = round(ltp * (1.0 + charge_pct / 100.0), 2)
    t1_gross_pct = round(target_pct + charge_pct, 2)
    t1 = round(ltp * (1.0 + t1_gross_pct / 100.0), 2)
    t2_gross_pct = round(max(target_pct * 2.0 + charge_pct, t1_gross_pct * 1.8), 2)
    t2 = round(ltp * (1.0 + t2_gross_pct / 100.0), 2)

    if custom_sl_pct > 0:
        sl_pct = round(custom_sl_pct, 2)
        sl_mode = "CUSTOM"
    else:
        sl_pct = 8.0 if delta >= 0.45 else 10.0
        sl_mode = "AUTO"
    stop = round(max(0.5, ltp * (1.0 - sl_pct / 100.0)), 2)

    risk_per_lot = (ltp - stop) * lot + ROUND_TRIP_RS
    over_capital = lot_cost > capital
    over_risk = risk_per_lot > risk_budget
    lots_by_cap = int(capital // max(lot_cost, 1.0))
    lots_by_risk = int(risk_budget // max(risk_per_lot, 1.0))
    lots = max(1, min(max(1, lots_by_cap), max(1, lots_by_risk)))
    qty = lots * lot
    cap_used = round(qty * ltp, 0)
    est_charges = round(lots * ROUND_TRIP_RS, 0)
    net_t1 = round(qty * (t1 - ltp) - est_charges, 0)
    net_t2 = round(qty * (t2 - ltp) - est_charges, 0)
    max_loss = round(qty * (ltp - stop) + est_charges, 0)
    rr_ratio = round(net_t1 / max(max_loss, 1.0), 2)
    rr_net = f"1:{rr_ratio:.2f}"

    # Spot levels matching BEP, T1, and SL
    d_eff = max(delta, 0.15)
    idx_pts_needed = round((t1 - ltp) / d_eff, 1)
    idx_pct_needed = round((idx_pts_needed / max(spot, 1.0)) * 100.0, 2)
    sl_idx_pts = round((ltp - stop) / d_eff, 1)
    bep_spot_move = round((bep_opt - ltp) / d_eff, 1)
    bep_spot = round(spot + bep_spot_move if is_ce else spot - bep_spot_move, 1)
    spot_t1 = round(spot + idx_pts_needed if is_ce else spot - idx_pts_needed, 1)
    spot_sl = round(spot - sl_idx_pts if is_ce else spot + sl_idx_pts, 1)

    avg_rng_pct = float(tc.get("avg_range_pct") or (1.1 if sym == "BANKNIFTY" else 0.85))
    feasibility = "HIGH" if idx_pct_needed <= avg_rng_pct * 0.45 else ("MODERATE" if idx_pct_needed <= avg_rng_pct * 0.85 else "STRETCH")

    status = "READY" if (ext_flag == "FRESH" and total >= 65 and th_pct <= 12.0 and sess_code not in ("CLOSE_DECAY",)) else ("LATE" if ext_flag == "EXTENDED" else "WATCH")
    cautions = []
    if over_capital:
        cautions.append(f"1 lot costs ₹{lot_cost:,.0f}, exceeding your ₹{capital:,.0f} capital")
    if over_risk:
        cautions.append(f"1 lot SL risk (₹{risk_per_lot:,.0f}) exceeds your ₹{risk_budget:,.0f} max risk")
    if high_charge_drag:
        cautions.append(f"Flat ₹55/lot charge is {charge_pct:.1f}% of premium — need +{t1_gross_pct:.1f}% gross for +{target_pct:g}% net!")
    if not is_live_nse:
        cautions.append("Estimated Black-Scholes premium/OI (verify live LTP & bid/ask in broker)")
    if iv_vs_vix >= 5.0:
        cautions.append(f"Contract IV ({iv:.1f}%) is {iv_vs_vix:+.1f} above VIX ({vix:.1f}) — elevated premium cost")
    if spr_pct is not None and spr_pct > 0.9:
        cautions.append(f"Wide bid-ask spread ({spr_pct:.2f}%) — use LIMIT order")
    if is_live_nse and vol > 0 and vol < 20000:
        cautions.append(f"Low option volume ({vol:,}) — slippage risk on exits")
    if th_pct >= 6.0:
        cautions.append(f"High theta (~₹{theta_hr:.1f}/hr · {th_pct:.1f}%/day) — exit fast if sideways")
    if dte == 0:
        cautions.append("0-DTE expiry day — extreme gamma swings & afternoon decay")
    if sess_code in ("OPEN_CHOP", "CLOSE_DECAY"):
        cautions.append(sess_note)
    if ext_flag != "FRESH":
        cautions.append(f"Index already moved {fo:+.2f}% from open — wait for pullback")
    if sl_pct < 3.0:
        cautions.append(f"Very tight SL (-{sl_pct:.1f}% ≈ {sl_idx_pts} idx pts) — noise can stop out")
    if feasibility == "STRETCH":
        cautions.append(f"+{target_pct:g}% net needs ~{idx_pts_needed} pts ({idx_pct_needed}%) vs ~{avg_rng_pct}% range")
    if rr_ratio < 0.45:
        cautions.append(f"Skewed R:R ({rr_net}) — need high win rate")

    moneyness = "ATM" if strike == atm else ("ITM" if ((is_ce and strike < atm) or (not is_ce and strike > atm)) else "OTM")
    next_step = (
        f"Watch {sym} spot {'above' if is_ce else 'below'} TWAP & {atm:,}. "
        f"Limit-buy {lots} lot ({qty}) ≈ ₹{ltp:.2f} · Spot T1 ≈ {spot_t1:,.0f} · Spot SL ≈ {spot_sl:,.0f} (+{target_pct:g}% net)."
        if status == "READY"
        else f"Wait for clean confirmation before {strike} {opt_type}. Strict SL ₹{stop:.2f} (-{sl_pct:g}% · {sl_mode}) ≈ Spot {spot_sl:,.0f}."
    )

    o_items.append({
        "label": "Break-Even & Spot Levels", "pts": 0, "max": 0,
        "detail": f"BEP ₹{bep_opt:.2f} (Spot {bep_spot:,.0f}) · T1 Spot {spot_t1:,.0f} · SL Spot {spot_sl:,.0f} · R:R {rr_net}",
    })

    return {
        "id": f"{sym}_{strike}_{opt_type}",
        "sym": sym,
        "contract": f"{sym} {strike} {opt_type}",
        "strike": strike,
        "opt_type": opt_type,
        "moneyness": moneyness,
        "action": f"BUY {opt_type}",
        "side": "BUY" if is_ce else "SELL",
        "expiry": chain["expiry"],
        "dte": dte,
        "lot_size": lot,
        "lots": lots,
        "qty": qty,
        "over_capital": over_capital,
        "over_risk": over_risk,
        "high_charge_drag": high_charge_drag,
        "source": chain["source"],
        "liq_estimated": liq_estimated,
        "status": status,
        "ext_flag": ext_flag,
        "score": total,
        "tech_pts": t_pts,
        "chain_pts": o_pts,
        "liq_pts": l_pts,
        "macro_pts": m_pts,
        "ltp": round(ltp, 2),
        "entry": round(ltp, 2),
        "bep_opt": bep_opt,
        "bep_spot": bep_spot,
        "spot_t1": spot_t1,
        "spot_sl": spot_sl,
        "stop": stop,
        "sl_pct": sl_pct,
        "sl_mode": sl_mode,
        "target1": t1,
        "t1_gross_pct": t1_gross_pct,
        "t1_net_pct": round(target_pct, 2),
        "target2": t2,
        "t2_gross_pct": t2_gross_pct,
        "cap_used": cap_used,
        "est_charges": est_charges,
        "net_profit_t1": net_t1,
        "net_profit_t2": net_t2,
        "max_loss_sl": max_loss,
        "rr_num": rr_ratio,
        "rr_net": rr_net,
        "charge_pct": round(charge_pct, 2),
        "idx_pts_needed": idx_pts_needed,
        "idx_pct_needed": idx_pct_needed,
        "sl_idx_pts": sl_idx_pts,
        "feasibility": feasibility,
        "twap_bias": twap_b,
        "vwap_bias": twap_b,
        "macro_align": macro_align,
        "session_window": sess_code,
        "greeks": {"delta": round(delta, 2), "theta": round(theta, 2), "theta_hr": theta_hr, "iv": round(iv, 1), "iv_vs_vix": iv_vs_vix, "theta_pct": round(th_pct, 1)},
        "oi": oi,
        "chg_oi": chg_oi,
        "volume": vol,
        "vol_oi_ratio": vol_oi_ratio,
        "spread_pct": spr_pct,
        "buildup": buildup,
        "score_breakdown": {
            "tech_total": t_pts, "tech_max": 35, "tech": t_items,
            "chain_total": o_pts, "chain_max": 25, "chain": o_items,
            "liq_total": l_pts, "liq_max": 20, "liq_estimated": liq_estimated, "liq": l_items,
            "macro_total": m_pts, "macro_max": 20, "macro": m_items,
        },
        "cautions": cautions[:4],
        "next_step": next_step,
    }


# ---------- Phase 3: Intraday Option Scalp Hit Tracker ----------
def _load_tracker() -> dict[str, Any]:
    try:
        if TRACKER_FILE.exists():
            d = json.loads(TRACKER_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {"days": {}}


def _save_tracker(data: dict[str, Any]) -> None:
    try:
        days = data.get("days") or {}
        if len(days) > 7:
            for k in sorted(days.keys())[:-7]:
                days.pop(k, None)
        TRACKER_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def reset_tracker() -> dict[str, Any]:
    today = M.now_ist().date().isoformat()
    with _TRACKER_LOCK:
        data = _load_tracker()
        data.setdefault("days", {})[today] = {"items": {}}
        _save_tracker(data)
    return {"ok": True, "day": today}


def _update_tracker(items_out: list[dict[str, Any]], allow_seed: bool) -> dict[str, Any]:
    today = M.now_ist().date().isoformat()
    now_lbl = M.now_ist().strftime("%H:%M")
    now_ts = int(time.time())
    live_map = {x["id"]: x for x in items_out}
    with _TRACKER_LOCK:
        data = _load_tracker()
        day_obj = data.setdefault("days", {}).setdefault(today, {"items": {}})
        items: dict[str, dict[str, Any]] = day_obj.setdefault("items", {})
        changed = False

        if allow_seed and len(items) < 10:
            cands = [x for x in items_out if x["status"] == "READY" or (x["score"] >= 64 and x["ext_flag"] == "FRESH")]
            for x in cands:
                if len(items) >= 10:
                    break
                if x["id"] in items:
                    continue
                items[x["id"]] = {
                    "id": x["id"], "contract": x["contract"], "sym": x["sym"], "score": x["score"],
                    "source": x["source"], "seen_at": now_lbl, "seen_ts": now_ts,
                    "entry": x["entry"], "stop": x["stop"], "target1": x["target1"], "target2": x["target2"],
                    "t1_net_pct": x["t1_net_pct"], "charge_pct": x["charge_pct"], "sl_pct": x["sl_pct"],
                    "last_ltp": x["ltp"], "status": "ACTIVE", "net_pct": 0.0,
                }
                changed = True

        for it in items.values():
            cur = live_map.get(it["id"])
            if not cur:
                continue
            ltp = float(cur.get("ltp") or 0)
            if ltp <= 0:
                continue
            it["last_ltp"] = round(ltp, 2)
            st = it.get("status", "ACTIVE")
            if st in ("HIT_T2", "HIT_SL"):
                continue
            entry, stop, t1, t2 = float(it["entry"]), float(it["stop"]), float(it["target1"]), float(it["target2"])
            chg = float(it.get("charge_pct") or 0.0)
            if ltp >= t2:
                it["status"], it["net_pct"] = "HIT_T2", round(((t2 - entry) / entry * 100.0) - chg, 2)
                changed = True
            elif ltp >= t1 and st != "HIT_T1":
                it["status"], it["net_pct"] = "HIT_T1", round(float(it.get("t1_net_pct") or 2.0), 2)
                changed = True
            elif ltp <= stop and st == "ACTIVE":
                it["status"], it["net_pct"] = "HIT_SL", round(-(float(it.get("sl_pct") or 8.0) + chg), 2)
                changed = True
            else:
                it["net_pct"] = round(((ltp - entry) / entry * 100.0) - chg, 2)

        if changed:
            _save_tracker(data)

        ilist = sorted(items.values(), key=lambda x: x.get("seen_ts", 0), reverse=True)
        h1 = sum(1 for x in ilist if x["status"] == "HIT_T1")
        h2 = sum(1 for x in ilist if x["status"] == "HIT_T2")
        hs = sum(1 for x in ilist if x["status"] == "HIT_SL")
        dec = h1 + h2 + hs
        wr = round(((h1 + h2) / dec) * 100.0, 1) if dec > 0 else None
        avg_net = round(sum(float(x.get("net_pct") or 0) for x in ilist) / len(ilist), 2) if ilist else 0.0
        return {
            "day": today, "items": ilist,
            "stats": {"total": len(ilist), "hit_t1": h1, "hit_t2": h2, "hit_sl": hs, "active": sum(1 for x in ilist if x["status"] == "ACTIVE"), "win_rate": wr, "avg_net_pct": avg_net},
        }


def generate(
    symbol: str = "ALL",
    capital: float = 25000.0,
    risk_budget: float = 1500.0,
    target_pct: float = TARGET_NET_PCT,
    sl_pct: float = 0.0,
    range_steps: int = 2,
    sort_by: str = "ready",
    force: bool = False,
) -> dict[str, Any]:
    sym_arg = symbol.upper() if symbol.upper() in ("NIFTY", "BANKNIFTY") else "ALL"
    capital = max(5000.0, min(float(capital or 25000.0), 5000000.0))
    risk_budget = max(300.0, min(float(risk_budget or 1500.0), 500000.0))
    target_pct = max(0.5, min(float(target_pct or TARGET_NET_PCT), 100.0))
    sl_val = float(sl_pct or 0.0)
    custom_sl = max(1.0, min(sl_val, 50.0)) if sl_val > 0 else 0.0
    range_steps = 1 if int(range_steps or 2) <= 1 else 2
    sort_by = (sort_by or "ready").lower()
    if sort_by not in ("ready", "score", "cost", "rr", "delta"):
        sort_by = "ready"

    ckey = (sym_arg, int(capital), int(risk_budget), int(round(target_pct * 10)), int(round(custom_sl * 10)), range_steps, sort_by)
    if not force:
        cached = _CACHE.get(ckey)
        if cached and (time.time() - cached[0]) < _CACHE_TTL:
            return cached[1]

    targets = ["NIFTY", "BANKNIFTY"] if sym_arg == "ALL" else [sym_arg]
    macro = _macro_news(force=force)
    sess_info = _session_window()
    items: list[dict[str, Any]] = []
    summaries: dict[str, Any] = {}
    lot_sizes: dict[str, int] = {}
    any_live_nse = False

    for sym in targets:
        ch = OPT.get_chain(sym)
        if ch.get("source") == "nse_live":
            any_live_nse = True
        tc = _index_tech_ctx(sym)
        atm = int(ch["atm"])
        step = int(ch["step"])
        lot_sizes[sym] = int(ch["lot_size"])
        summaries[sym] = {
            "spot": ch["spot"], "spot_pct": ch["spot_pct"], "from_open": ch["from_open"],
            "pcr": ch["pcr"], "pcr_bias": ch["pcr_bias"], "vix": ch["vix"],
            "expiry": ch["expiry"], "dte": ch["dte"], "source": ch["source"],
            "source_label": ch["source_label"], "nse_error": ch.get("nse_error", ""),
            "call_wall": ch["call_wall"], "put_wall": ch["put_wall"],
            "lot_size": ch["lot_size"], "twap_bias": tc.get("twap_bias"), "twap": tc.get("twap"),
            "vwap_bias": tc.get("twap_bias"), "vwap": tc.get("twap"),
            "avg_range_pct": tc.get("avg_range_pct"), "range_source": tc.get("range_source"),
        }
        near = [r for r in (ch.get("chain") or []) if abs(int(r["strike"]) - atm) <= range_steps * step]
        scored = []
        for r in near:
            scored.append(_score_contract(ch, r, "CE", macro, risk_budget, capital, target_pct, custom_sl, tc, sess_info))
            scored.append(_score_contract(ch, r, "PE", macro, risk_budget, capital, target_pct, custom_sl, tc, sess_info))
        per_side = 3 if range_steps >= 2 else 2
        top_ce = sorted([x for x in scored if x["opt_type"] == "CE"], key=lambda x: -x["score"])[:per_side]
        top_pe = sorted([x for x in scored if x["opt_type"] == "PE"], key=lambda x: -x["score"])[:per_side]
        items.extend(top_ce + top_pe)

    st_rank = {"READY": 0, "WATCH": 1, "LATE": 2}
    if sort_by == "score":
        items.sort(key=lambda x: (-x["score"], st_rank.get(x["status"], 1)))
    elif sort_by == "cost":
        items.sort(key=lambda x: (x["cap_used"], -x["score"]))
    elif sort_by == "rr":
        items.sort(key=lambda x: (-x["rr_num"], -x["score"]))
    elif sort_by == "delta":
        items.sort(key=lambda x: (-x["greeks"]["delta"], -x["score"]))
    else:
        items.sort(key=lambda x: (st_rank.get(x["status"], 1), -x["score"]))

    allow_seed = (sess_info[0] != "CLOSED") or any_live_nse
    tracker = _update_tracker(items, allow_seed=allow_seed)
    best_ready = [x for x in items if x["status"] == "READY"][:2]

    sl_label = f"-{custom_sl:g}% custom" if custom_sl > 0 else "Auto (8%/10% by delta)"
    out = {
        "ist_time": M.now_ist().strftime("%d %b %Y, %H:%M IST"),
        "symbol": sym_arg,
        "session_window": sess_info[0],
        "session_note": sess_info[2],
        "market_open": sess_info[0] != "CLOSED",
        "capital": round(capital, 0),
        "risk_budget": round(risk_budget, 0),
        "round_trip_rs": ROUND_TRIP_RS,
        "target_net_pct": round(target_pct, 2),
        "sl_input_pct": round(custom_sl, 2),
        "sl_mode": "CUSTOM" if custom_sl > 0 else "AUTO",
        "range_steps": range_steps,
        "sort_by": sort_by,
        "lot_sizes": lot_sizes,
        "ready_count": sum(1 for x in items if x["status"] == "READY"),
        "best_ready": best_ready,
        "tracker": tracker,
        "summaries": summaries,
        "macro": macro,
        "items": items,
        "disclaimer": (
            f"Target 1 aims for +{target_pct:g}% NET option premium gain after ~₹{ROUND_TRIP_RS:.0f}/lot est. F&O charges · SL: {sl_label}. "
            "Scored 0–100: Tech/TWAP/SMC (35) + Greeks/VIX/IV/DTE (25) + Liquidity (20, capped 12 if MODEL) + Macro/Session (20). "
            "No scanner can guarantee daily returns in options — educational only, NOT SEBI-registered advice."
        ),
    }
    _CACHE[ckey] = (time.time(), out)
    return out
