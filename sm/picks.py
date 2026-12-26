"""Rule-based Today's Stock Setup Scanner (BUY / SELL) using live Smart Money data.

Generates educational technical setups (Entry, Stop-Loss, Target 1, Target 2, Risk:Reward)
strictly from the current system snapshot: displacement, BOS/CHoCH structure, Order Blocks,
Fair Value Gaps, VWAP, Relative Volume (RVOL), 15m HTF bias, sector breadth, momentum trail,
and PDH/PDL levels.

Includes exact 0-100 scoring, capital/leverage-aware sizing, net-of-charges checks,
PDH/PDL-capped R:R cautions, Best Fresh shortlist, sector concentration warnings, and an
intraday pick tracker persisted in M.DATA/picks_log.json.

NOT investment advice or SEBI-registered recommendations.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

from . import feed as F
from . import market as M

TRACKER_FILE = M.DATA / "picks_log.json"
_TRACKER_LOCK = threading.Lock()


def _recent_swing(bars: list[list[float]], side: str, lookback: int = 12) -> float | None:
    if not bars:
        return None
    window = bars[-lookback:] if len(bars) >= lookback else bars
    if side == "BUY":
        return min(float(b[2]) for b in window)
    return max(float(b[1]) for b in window)


def _avg_bar_range(bars: list[list[float]], lookback: int = 14) -> float:
    if not bars:
        return 0.0
    window = bars[-lookback:] if len(bars) >= lookback else bars
    ranges = [max(0.0, float(b[1]) - float(b[2])) for b in window]
    return sum(ranges) / len(ranges) if ranges else 0.0


def _score_stock(
    r: dict[str, Any],
    sec_map: dict[str, dict[str, Any]],
    nifty_fo: float,
    risk_budget: float,
    max_cap: float,
    leverage: float,
) -> dict[str, Any] | None:
    ltp = float(r.get("ltp") or 0)
    if ltp <= 0:
        return None

    fo = float(r.get("from_open") or 0)
    pct = float(r.get("pct") or 0)
    disp = float(r.get("disp") or 0)
    abs_disp = abs(disp)
    bars = r.get("bars") or []
    rd = r.get("read") or {}
    struct = rd.get("struct")
    ob = rd.get("ob")
    fvg = rd.get("fvg")
    trail = r.get("trail")
    pdh = r.get("pdh")
    pdl = r.get("pdl")
    vwap = r.get("vwap")
    rvol = r.get("rvol")
    htf = r.get("htf")
    sector = r.get("sector") or "OTHERS"
    sec_info = sec_map.get(sector) or {}

    # Exact 0-100 positive scale:
    # 16 (Move/Disp) + 18 (Structure) + 22 (OB) + 8 (FVG) + 10 (VWAP)
    # + 8 (RVOL) + 6 (15m HTF) + 6 (Sector) + 4 (NIFTY) + 2 (Trail) = 100
    buy_pts = 0
    sell_pts = 0
    buy_reasons: list[str] = []
    sell_reasons: list[str] = []
    buy_items: list[dict[str, Any]] = []
    sell_items: list[dict[str, Any]] = []
    cautions: list[str] = []

    # 1. Intraday move from open & displacement (max 16)
    if fo > 0.15:
        p1 = 16 if abs_disp >= 0.7 else 11 if abs_disp >= 0.35 else 6
        buy_pts += p1
        buy_reasons.append(f"Intraday strength {fo:+.2f}% from open (disp {disp:+.2f})")
        buy_items.append({"label": "Intraday Move & Displacement", "pts": p1, "max": 16, "detail": f"{fo:+.2f}% from open · disp {disp:+.2f}"})
        sell_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 16, "detail": f"Move is bullish ({fo:+.2f}% from open)"})
    elif fo < -0.15:
        p1 = 16 if abs_disp >= 0.7 else 11 if abs_disp >= 0.35 else 6
        sell_pts += p1
        sell_reasons.append(f"Intraday weakness {fo:+.2f}% from open (disp {disp:+.2f})")
        sell_items.append({"label": "Intraday Move & Displacement", "pts": p1, "max": 16, "detail": f"{fo:+.2f}% from open · disp {disp:+.2f}"})
        buy_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 16, "detail": f"Move is bearish ({fo:+.2f}% from open)"})
    else:
        buy_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 16, "detail": f"Flat move ({fo:+.2f}% from open)"})
        sell_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 16, "detail": f"Flat move ({fo:+.2f}% from open)"})

    # 2. Structure (BOS / CHoCH) (max 18, opposing -8)
    if struct:
        st_type = struct.get("type", "")
        st_dir = struct.get("dir", "")
        st_time = struct.get("time", "")
        if st_dir == "bull":
            buy_pts += 18
            buy_reasons.append(f"Bullish {st_type} at {st_time}")
            buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 18, "max": 18, "detail": f"Bullish {st_type} at {st_time}"})
            sell_pts -= 8
            sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": -8, "max": 18, "detail": f"Opposing bullish {st_type} at {st_time}"})
        elif st_dir == "bear":
            sell_pts += 18
            sell_reasons.append(f"Bearish {st_type} at {st_time}")
            sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 18, "max": 18, "detail": f"Bearish {st_type} at {st_time}"})
            buy_pts -= 8
            buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": -8, "max": 18, "detail": f"Opposing bearish {st_type} at {st_time}"})
        else:
            buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 0, "max": 18, "detail": "Neutral structure"})
            sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 0, "max": 18, "detail": "Neutral structure"})
    else:
        buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 0, "max": 18, "detail": "No recent BOS/CHoCH"})
        sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 0, "max": 18, "detail": "No recent BOS/CHoCH"})

    # 3. Order Block alignment & proximity (max 22)
    aligned_ob_buy = None
    aligned_ob_sell = None
    if ob:
        dist = abs(float(ob.get("dist_pct") or 0))
        tested = bool(ob.get("tested"))
        tag = "untested" if not tested else "retested"
        ob_p = 12 + (5 if not tested else 2) + (5 if dist <= 0.6 else 0)
        if ob.get("dir") == 1:
            aligned_ob_buy = ob
            buy_pts += ob_p
            buy_reasons.append(f"Bullish OB ₹{ob['lo']}–{ob['hi']} ({tag}, {dist:.2f}% away)")
            buy_items.append({"label": "Order Block Alignment", "pts": ob_p, "max": 22, "detail": f"Bullish OB ₹{ob['lo']}–{ob['hi']} · {tag} · {dist:.2f}% away"})
            sell_items.append({"label": "Order Block Alignment", "pts": 0, "max": 22, "detail": "Nearest OB is bullish"})
        elif ob.get("dir") == -1:
            aligned_ob_sell = ob
            sell_pts += ob_p
            sell_reasons.append(f"Bearish OB ₹{ob['lo']}–{ob['hi']} ({tag}, {dist:.2f}% away)")
            sell_items.append({"label": "Order Block Alignment", "pts": ob_p, "max": 22, "detail": f"Bearish OB ₹{ob['lo']}–{ob['hi']} · {tag} · {dist:.2f}% away"})
            buy_items.append({"label": "Order Block Alignment", "pts": 0, "max": 22, "detail": "Nearest OB is bearish"})
        else:
            buy_items.append({"label": "Order Block Alignment", "pts": 0, "max": 22, "detail": "No aligned Order Block"})
            sell_items.append({"label": "Order Block Alignment", "pts": 0, "max": 22, "detail": "No aligned Order Block"})
    else:
        buy_items.append({"label": "Order Block Alignment", "pts": 0, "max": 22, "detail": "No active Order Block"})
        sell_items.append({"label": "Order Block Alignment", "pts": 0, "max": 22, "detail": "No active Order Block"})

    # 4. Fair Value Gap alignment (max 8)
    if fvg:
        f_status = fvg.get("status", "")
        fp = 8 if "untouched" in f_status else 5
        if fvg.get("dir") == 1:
            buy_pts += fp
            buy_reasons.append(f"Bullish FVG ₹{fvg['lo']}–{fvg['hi']} ({f_status})")
            buy_items.append({"label": "Fair Value Gap (FVG)", "pts": fp, "max": 8, "detail": f"Bullish ₹{fvg['lo']}–{fvg['hi']} ({f_status})"})
            sell_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 8, "detail": "Nearest FVG is bullish"})
        elif fvg.get("dir") == -1:
            sell_pts += fp
            sell_reasons.append(f"Bearish FVG ₹{fvg['lo']}–{fvg['hi']} ({f_status})")
            sell_items.append({"label": "Fair Value Gap (FVG)", "pts": fp, "max": 8, "detail": f"Bearish ₹{fvg['lo']}–{fvg['hi']} ({f_status})"})
            buy_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 8, "detail": "Nearest FVG is bearish"})
        else:
            buy_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 8, "detail": "No aligned FVG"})
            sell_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 8, "detail": "No aligned FVG"})
    else:
        buy_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 8, "detail": "No active FVG"})
        sell_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 8, "detail": "No active FVG"})

    # 5. VWAP Alignment (max 10, counter -5)
    vwap_buy_ok = None
    vwap_sell_ok = None
    if vwap is not None and float(vwap) > 0:
        vw = float(vwap)
        vw_diff = (ltp - vw) / vw * 100.0
        if vw_diff >= 0.0:
            vwap_buy_ok, vwap_sell_ok = True, False
            buy_pts += 10
            buy_reasons.append(f"Trading above VWAP ₹{vw:.2f} ({vw_diff:+.2f}%)")
            buy_items.append({"label": "Intraday VWAP Bias", "pts": 10, "max": 10, "detail": f"Above VWAP ₹{vw:.2f} ({vw_diff:+.2f}%)"})
            sp = -5 if vw_diff >= 0.25 else 0
            sell_pts += sp
            sell_items.append({"label": "Intraday VWAP Bias", "pts": sp, "max": 10, "detail": f"Counter-VWAP (above ₹{vw:.2f}, {vw_diff:+.2f}%)"})
        else:
            vwap_buy_ok, vwap_sell_ok = False, True
            sell_pts += 10
            sell_reasons.append(f"Trading below VWAP ₹{vw:.2f} ({vw_diff:+.2f}%)")
            sell_items.append({"label": "Intraday VWAP Bias", "pts": 10, "max": 10, "detail": f"Below VWAP ₹{vw:.2f} ({vw_diff:+.2f}%)"})
            bp = -5 if vw_diff <= -0.25 else 0
            buy_pts += bp
            buy_items.append({"label": "Intraday VWAP Bias", "pts": bp, "max": 10, "detail": f"Counter-VWAP (below ₹{vw:.2f}, {vw_diff:+.2f}%)"})
    else:
        buy_items.append({"label": "Intraday VWAP Bias", "pts": 0, "max": 10, "detail": "VWAP unavailable"})
        sell_items.append({"label": "Intraday VWAP Bias", "pts": 0, "max": 10, "detail": "VWAP unavailable"})

    # 6. Relative Volume (RVOL) (max 8, low-vol -4)
    rvol_val = float(rvol) if rvol is not None else None
    if rvol_val is not None:
        if rvol_val >= 1.8:
            rv_p, rv_txt = 8, f"Strong participation ({rvol_val:.2f}x avg)"
            buy_reasons.append(f"High RVOL {rvol_val:.2f}x average volume")
            sell_reasons.append(f"High RVOL {rvol_val:.2f}x average volume")
        elif rvol_val >= 1.2:
            rv_p, rv_txt = 5, f"Above-avg volume ({rvol_val:.2f}x)"
        elif rvol_val >= 0.85:
            rv_p, rv_txt = 2, f"Normal volume ({rvol_val:.2f}x)"
        elif rvol_val < 0.7:
            rv_p, rv_txt = -4, f"Thin volume ({rvol_val:.2f}x) — fakeout risk"
        else:
            rv_p, rv_txt = 0, f"Slightly low volume ({rvol_val:.2f}x)"
        buy_pts += rv_p
        sell_pts += rv_p
        buy_items.append({"label": "Relative Volume (RVOL)", "pts": rv_p, "max": 8, "detail": rv_txt})
        sell_items.append({"label": "Relative Volume (RVOL)", "pts": rv_p, "max": 8, "detail": rv_txt})
    else:
        buy_items.append({"label": "Relative Volume (RVOL)", "pts": 0, "max": 8, "detail": "RVOL baseline building"})
        sell_items.append({"label": "Relative Volume (RVOL)", "pts": 0, "max": 8, "detail": "RVOL baseline building"})

    # 7. 15m HTF Trend Bias (max 6, opposing -4)
    if htf == "bull":
        buy_pts += 6
        sell_pts -= 4
        buy_items.append({"label": "15m HTF Trend Bias", "pts": 6, "max": 6, "detail": "15m candle bullish (aligned)"})
        sell_items.append({"label": "15m HTF Trend Bias", "pts": -4, "max": 6, "detail": "Opposing 15m bullish trend"})
    elif htf == "bear":
        sell_pts += 6
        buy_pts -= 4
        sell_items.append({"label": "15m HTF Trend Bias", "pts": 6, "max": 6, "detail": "15m candle bearish (aligned)"})
        buy_items.append({"label": "15m HTF Trend Bias", "pts": -4, "max": 6, "detail": "Opposing 15m bearish trend"})
    else:
        buy_items.append({"label": "15m HTF Trend Bias", "pts": 0, "max": 6, "detail": f"15m bias {htf or 'building'}"})
        sell_items.append({"label": "15m HTF Trend Bias", "pts": 0, "max": 6, "detail": f"15m bias {htf or 'building'}"})

    # 8. Sector breadth confirmation (max 6)
    sec_n = max(int(sec_info.get("n") or 0), 1)
    sec_up = int(sec_info.get("up") or 0)
    sec_dn = int(sec_info.get("down") or 0)
    sec_pct = float(sec_info.get("pct") or 0)
    if sec_pct > 0.15 and sec_up / sec_n >= 0.55:
        buy_pts += 6
        buy_reasons.append(f"{sector} sector supportive ({sec_pct:+.2f}%, {sec_up}/{sec_n} up)")
        buy_items.append({"label": "Sector Breadth", "pts": 6, "max": 6, "detail": f"{sector} {sec_pct:+.2f}% ({sec_up}/{sec_n} up)"})
        sell_items.append({"label": "Sector Breadth", "pts": 0, "max": 6, "detail": f"{sector} supportive ({sec_pct:+.2f}%)"})
    elif sec_pct < -0.15 and sec_dn / sec_n >= 0.55:
        sell_pts += 6
        sell_reasons.append(f"{sector} sector weak ({sec_pct:+.2f}%, {sec_dn}/{sec_n} down)")
        sell_items.append({"label": "Sector Breadth", "pts": 6, "max": 6, "detail": f"{sector} {sec_pct:+.2f}% ({sec_dn}/{sec_n} down)"})
        buy_items.append({"label": "Sector Breadth", "pts": 0, "max": 6, "detail": f"{sector} weak ({sec_pct:+.2f}%)"})
    else:
        buy_items.append({"label": "Sector Breadth", "pts": 0, "max": 6, "detail": f"{sector} neutral ({sec_pct:+.2f}%)"})
        sell_items.append({"label": "Sector Breadth", "pts": 0, "max": 6, "detail": f"{sector} neutral ({sec_pct:+.2f}%)"})

    # 9. NIFTY alignment (max 4)
    if nifty_fo > 0.1:
        buy_pts += 4
        buy_items.append({"label": "NIFTY 50 Alignment", "pts": 4, "max": 4, "detail": f"NIFTY {nifty_fo:+.2f}% from open"})
        sell_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 4, "detail": f"NIFTY bullish ({nifty_fo:+.2f}%)"})
    elif nifty_fo < -0.1:
        sell_pts += 4
        sell_items.append({"label": "NIFTY 50 Alignment", "pts": 4, "max": 4, "detail": f"NIFTY {nifty_fo:+.2f}% from open"})
        buy_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 4, "detail": f"NIFTY bearish ({nifty_fo:+.2f}%)"})
    else:
        buy_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 4, "detail": f"NIFTY flat ({nifty_fo:+.2f}%)"})
        sell_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 4, "detail": f"NIFTY flat ({nifty_fo:+.2f}%)"})

    # 10. Momentum continuation vs trail (15 min ago) (max 2)
    if trail is not None:
        if fo > float(trail) + 0.05:
            buy_pts += 2
            buy_items.append({"label": "15m Momentum Trail", "pts": 2, "max": 2, "detail": f"Accelerating ({float(trail):+.2f}% → {fo:+.2f}%)"})
            sell_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 2, "detail": "Momentum pushing upward"})
        elif fo < float(trail) - 0.05:
            sell_pts += 2
            sell_items.append({"label": "15m Momentum Trail", "pts": 2, "max": 2, "detail": f"Weakening ({float(trail):+.2f}% → {fo:+.2f}%)"})
            buy_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 2, "detail": "Momentum pushing downward"})
        else:
            buy_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 2, "detail": f"Steady vs 15m ago ({float(trail):+.2f}%)"})
            sell_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 2, "detail": f"Steady vs 15m ago ({float(trail):+.2f}%)"})
    else:
        buy_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 2, "detail": "No trail snapshot yet"})
        sell_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 2, "detail": "No trail snapshot yet"})

    # Pick dominant direction only if meaningful separation and score
    if buy_pts >= sell_pts + 10 and buy_pts >= 36:
        action = "BUY"
        raw_pts = buy_pts
        opp_pts = max(0, sell_pts)
        score = min(100, max(0, buy_pts))
        reasons = buy_reasons
        ref_ob = aligned_ob_buy
        bd_items = buy_items
        vwap_aligned = vwap_buy_ok
        htf_aligned = True if htf == "bull" else (False if htf == "bear" else None)
    elif sell_pts >= buy_pts + 10 and sell_pts >= 36:
        action = "SELL"
        raw_pts = sell_pts
        opp_pts = max(0, buy_pts)
        score = min(100, max(0, sell_pts))
        reasons = sell_reasons
        ref_ob = aligned_ob_sell
        bd_items = sell_items
        vwap_aligned = vwap_sell_ok
        htf_aligned = True if htf == "bear" else (False if htf == "bull" else None)
    else:
        return None  # Choppy / conflicted

    # Quality cautions for newly integrated signals
    if vwap_aligned is False:
        cautions.append(f"Counter-VWAP setup ({action} while LTP is {'below' if action == 'BUY' else 'above'} ₹{float(vwap):.2f})")
    if rvol_val is not None and rvol_val < 0.7:
        cautions.append(f"Low volume ({rvol_val:.2f}x avg) — higher fakeout risk")
    if htf_aligned is False:
        cautions.append(f"Counter 15m HTF trend ({htf})")

    # Compute Entry, Stop-Loss, Target 1 (1:1.5), Target 2 (1:2.5)
    bar_atr = _avg_bar_range(bars, 14)
    buf = max(bar_atr * 0.35, ltp * 0.002)
    pdh_pdl_rr = None

    if action == "BUY":
        if ref_ob and float(ref_ob["hi"]) <= ltp * 1.004 and float(ref_ob["lo"]) >= ltp * 0.965:
            entry_low = round(float(ref_ob["lo"]), 2)
            entry_high = round(float(ref_ob["hi"]), 2)
            is_pullback = ltp > entry_high * 1.005
            entry = round(entry_high if is_pullback else ltp, 2)
            stop = round(float(ref_ob["lo"]) - buf, 2)
            setup_type = "OB Pullback" if is_pullback else "OB Reversal / Retest"
            entry_mode = "LIMIT_PULLBACK" if is_pullback else "AT_ZONE"
        else:
            entry = round(ltp, 2)
            entry_low = round(ltp * 0.998, 2)
            entry_high = round(ltp * 1.002, 2)
            sw_lo = _recent_swing(bars, "BUY", 12)
            stop = round((sw_lo - buf) if (sw_lo and sw_lo < entry) else (entry * 0.992), 2)
            setup_type = "Momentum Continuation"
            entry_mode = "MARKET"

        risk = entry - stop
        if risk < entry * 0.0035:
            stop = round(entry * 0.9965, 2)
            risk = entry - stop
        elif risk > entry * 0.025:
            stop = round(entry * 0.975, 2)
            risk = entry - stop

        target1 = round(entry + 1.5 * risk, 2)
        target2 = round(entry + 2.5 * risk, 2)

        if pdh:
            pdh_f = float(pdh)
            if entry < pdh_f < target1 and risk > 0:
                pdh_pdl_rr = round((pdh_f - entry) / risk, 2)
                cautions.append(f"PDH ₹{pdh_f:.2f} sits before T1 (only {pdh_pdl_rr:.1f}R room)")
            elif ltp > pdh_f:
                reasons.append(f"Trading above PDH (₹{pdh_f:.2f})")
        if struct and struct.get("dir") == "bear":
            cautions.append("Recent intraday structure is bearish — confirm breakout")
    else:
        if ref_ob and float(ref_ob["lo"]) >= ltp * 0.996 and float(ref_ob["hi"]) <= ltp * 1.035:
            entry_low = round(float(ref_ob["lo"]), 2)
            entry_high = round(float(ref_ob["hi"]), 2)
            is_pullback = ltp < entry_low * 0.995
            entry = round(entry_low if is_pullback else ltp, 2)
            stop = round(float(ref_ob["hi"]) + buf, 2)
            setup_type = "OB Pullback Short" if is_pullback else "OB Rejection Short"
            entry_mode = "LIMIT_PULLBACK" if is_pullback else "AT_ZONE"
        else:
            entry = round(ltp, 2)
            entry_low = round(ltp * 0.998, 2)
            entry_high = round(ltp * 1.002, 2)
            sw_hi = _recent_swing(bars, "SELL", 12)
            stop = round((sw_hi + buf) if (sw_hi and sw_hi > entry) else (entry * 1.008), 2)
            setup_type = "Momentum Breakdown"
            entry_mode = "MARKET"

        risk = stop - entry
        if risk < entry * 0.0035:
            stop = round(entry * 1.0035, 2)
            risk = stop - entry
        elif risk > entry * 0.025:
            stop = round(entry * 1.025, 2)
            risk = stop - entry

        target1 = round(entry - 1.5 * risk, 2)
        target2 = round(entry - 2.5 * risk, 2)

        if pdl:
            pdl_f = float(pdl)
            if target1 < pdl_f < entry and risk > 0:
                pdh_pdl_rr = round((entry - pdl_f) / risk, 2)
                cautions.append(f"PDL ₹{pdl_f:.2f} sits before T1 (only {pdh_pdl_rr:.1f}R room)")
            elif ltp < pdl_f:
                reasons.append(f"Trading below PDL (₹{pdl_f:.2f})")
        if struct and struct.get("dir") == "bull":
            cautions.append("Recent intraday structure is bullish — confirm rejection")

    risk_val = round(abs(entry - stop), 2)
    risk_pct = round((risk_val / entry) * 100.0, 2) if entry > 0 else 0.0
    dist_to_entry_pct = round(((ltp - entry) / entry) * 100.0, 2) if entry > 0 else 0.0

    # Capital & leverage-aware position sizing
    qty_by_risk = int(risk_budget // risk_val) if risk_val > 0 else 1
    buying_power = max_cap * leverage
    qty_by_cap = int(buying_power // entry) if entry > 0 else 1
    cap_limited = qty_by_cap < qty_by_risk
    qty = max(1, min(qty_by_risk, qty_by_cap)) if qty_by_cap >= 1 else 1
    est_capital = round(qty * entry, 0)
    est_margin = round(est_capital / leverage, 0) if leverage > 0 else est_capital
    actual_risk = round(qty * risk_val, 0)

    # Round-trip brokerage/STT/charges estimate
    chg_rate = 0.0008 if leverage > 1.0 else 0.0025
    min_chg = 10.0 if leverage > 1.0 else 15.0
    est_charges = round(max(min_chg, est_capital * chg_rate), 0)
    reward_t1 = round(qty * 1.5 * risk_val, 0)
    reward_t2 = round(qty * 2.5 * risk_val, 0)
    net_t1 = round(reward_t1 - est_charges, 0)
    charges_ratio = round((est_charges / reward_t1) * 100.0, 1) if reward_t1 > 0 else 100.0
    if charges_ratio >= 25.0:
        cautions.append(f"Est. charges ₹{int(est_charges)} take ~{charges_ratio:.0f}% of T1 profit (tight SL)")

    confidence = "High" if score >= 70 else "Medium" if score >= 52 else "Watch"

    # Extended / late-move timing flag + actionable next step
    abs_fo = abs(fo)
    ob_dist = abs(float(ref_ob.get("dist_pct") or 0)) if ref_ob else None
    ob_zone_txt = f"₹{float(ref_ob['lo']):.2f}–{float(ref_ob['hi']):.2f}" if ref_ob else f"₹{entry_low:.2f}–{entry_high:.2f}"
    if abs_fo >= 2.5 or abs_disp >= 1.2:
        ext_flag = "EXTENDED"
        ext_label = "Extended · Late Move"
        ext_reason = f"Already moved {fo:+.2f}% from open (disp {disp:+.2f})"
        next_step = (
            f"Do NOT chase at market. Wait for a pullback into {ob_zone_txt} with rejection confirmation, "
            f"or skip and pick a Fresh setup."
        )
        cautions.insert(0, f"Extended move ({fo:+.2f}% from open) — strong trend, but late entry risk")
    elif abs_fo >= 1.8 or abs_disp >= 0.85 or (ob_dist is not None and ob_dist >= 1.0):
        ext_flag = "STRETCHED"
        ext_label = "Getting Stretched"
        if ob_dist is not None and ob_dist >= 1.0:
            ext_reason = f"Price is {ob_dist:.2f}% away from OB zone ({fo:+.2f}% from open)"
        else:
            ext_reason = f"Already moved {fo:+.2f}% from open (disp {disp:+.2f})"
        next_step = (
            f"Prefer a limit/pullback entry near {ob_zone_txt} instead of market price. "
            f"Consider half size and respect SL ₹{stop:.2f}."
        )
    else:
        ext_flag = "FRESH"
        ext_label = "Fresh Timing"
        ext_reason = f"Reasonable move from open ({fo:+.2f}%, disp {disp:+.2f})"
        next_step = (
            f"Early/healthy timing. Open the 5m chart, confirm {'bullish' if action == 'BUY' else 'bearish'} "
            f"hold near {ob_zone_txt}, then place SL ₹{stop:.2f} before entry."
        )

    bar_hi = max((float(b[1]) for b in bars), default=ltp)
    bar_lo = min((float(b[2]) for b in bars), default=ltp)
    timing_bonus = 12 if ext_flag == "FRESH" else (3 if ext_flag == "STRETCHED" else -6)

    return {
        "sym": r["sym"],
        "name": r.get("name") or r["sym"],
        "sector": sector,
        "action": action,
        "setup_type": setup_type,
        "entry_mode": entry_mode,
        "dist_to_entry_pct": dist_to_entry_pct,
        "score": int(score),
        "timing_rank": int(score + timing_bonus),
        "confidence": confidence,
        "ext_flag": ext_flag,
        "ext_label": ext_label,
        "ext_reason": ext_reason,
        "next_step": next_step,
        "ltp": round(ltp, 2),
        "pct": round(pct, 2),
        "from_open": round(fo, 2),
        "disp": round(disp, 2),
        "vwap": round(float(vwap), 2) if vwap is not None else None,
        "vwap_aligned": vwap_aligned,
        "rvol": round(rvol_val, 2) if rvol_val is not None else None,
        "htf": htf,
        "htf_aligned": htf_aligned,
        "entry": entry,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "entry_zone": f"₹{entry_low:.2f}–{entry_high:.2f}",
        "stop": stop,
        "target1": target1,
        "target2": target2,
        "risk_per_share": risk_val,
        "risk_pct": risk_pct,
        "rr1": "1:1.5",
        "rr2": "1:2.5",
        "pdh_pdl_rr": pdh_pdl_rr,
        "suggested_qty": qty,
        "cap_limited": cap_limited,
        "est_capital": est_capital,
        "est_margin": est_margin,
        "actual_risk": actual_risk,
        "est_charges": est_charges,
        "charges_ratio": charges_ratio,
        "net_t1": net_t1,
        "reward_t1": reward_t1,
        "reward_t2": reward_t2,
        "pdh": pdh,
        "pdl": pdl,
        "struct": struct,
        "ob": ob,
        "fvg": fvg,
        "reasons": reasons[:5],
        "cautions": cautions[:4],
        "score_breakdown": {
            "total": int(score),
            "raw_total": int(raw_pts),
            "opp_total": int(opp_pts),
            "max": 100,
            "capped": raw_pts > 100 or raw_pts < 0,
            "items": bd_items,
        },
        "src": "broker" if r.get("live") else (r.get("src") or "yahoo"),
        "_bar_hi": bar_hi,
        "_bar_lo": bar_lo,
    }


# ---------- Phase 3: Intraday Pick Tracker ----------
def _load_tracker() -> dict[str, Any]:
    try:
        if TRACKER_FILE.exists():
            data = json.loads(TRACKER_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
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
        days = data.setdefault("days", {})
        days[today] = {"items": {}}
        _save_tracker(data)
    return {"ok": True, "day": today}


def _update_tracker(
    all_picks: list[dict[str, Any]],
    stock_map: dict[str, dict[str, Any]],
    allow_seed: bool,
) -> dict[str, Any]:
    today = M.now_ist().date().isoformat()
    now_lbl = M.now_ist().strftime("%H:%M")
    now_ts = int(time.time())
    with _TRACKER_LOCK:
        data = _load_tracker()
        days = data.setdefault("days", {})
        day_obj = days.setdefault(today, {"items": {}})
        items: dict[str, dict[str, Any]] = day_obj.setdefault("items", {})

        changed = False
        # Seed up to 12 high-quality picks per day on first sight
        if allow_seed and len(items) < 12:
            cands = sorted(
                [p for p in all_picks if p["score"] >= 52 and p["ext_flag"] in ("FRESH", "STRETCHED")],
                key=lambda x: (x["timing_rank"], x["score"]),
                reverse=True,
            )
            for p in cands:
                if len(items) >= 12:
                    break
                key = f"{p['sym']}:{p['action']}"
                if key in items:
                    continue
                is_limit = p["entry_mode"] == "LIMIT_PULLBACK"
                items[key] = {
                    "sym": p["sym"],
                    "action": p["action"],
                    "setup_type": p["setup_type"],
                    "score": p["score"],
                    "ext_flag": p["ext_flag"],
                    "seen_at": now_lbl,
                    "seen_ts": now_ts,
                    "entry": p["entry"],
                    "stop": p["stop"],
                    "target1": p["target1"],
                    "target2": p["target2"],
                    "risk": p["risk_per_share"],
                    "last_ltp": p["ltp"],
                    "status": "PENDING" if is_limit else "ACTIVE",
                    "exit_px": None,
                    "r_mult": 0.0,
                }
                changed = True

        # Update active/pending items from latest live quotes
        for it in items.values():
            st = stock_map.get(it["sym"])
            if not st:
                continue
            ltp = float(st.get("ltp") or 0)
            if ltp <= 0:
                continue
            it["last_ltp"] = round(ltp, 2)
            status = it.get("status", "ACTIVE")
            if status in ("HIT_T2", "HIT_SL"):
                continue

            entry = float(it["entry"])
            stop = float(it["stop"])
            t1 = float(it["target1"])
            t2 = float(it["target2"])
            risk = max(0.01, float(it.get("risk") or abs(entry - stop)))
            is_buy = it["action"] == "BUY"

            if status == "PENDING":
                entered = (ltp <= entry * 1.001) if is_buy else (ltp >= entry * 0.999)
                if entered:
                    it["status"] = "ACTIVE"
                    status = "ACTIVE"
                    changed = True

            if status in ("ACTIVE", "HIT_T1"):
                if is_buy:
                    if ltp >= t2:
                        it["status"], it["exit_px"], it["r_mult"] = "HIT_T2", round(t2, 2), 2.5
                        changed = True
                    elif ltp >= t1 and status != "HIT_T1":
                        it["status"], it["exit_px"], it["r_mult"] = "HIT_T1", round(t1, 2), 1.5
                        changed = True
                    elif ltp <= stop and status == "ACTIVE":
                        it["status"], it["exit_px"], it["r_mult"] = "HIT_SL", round(stop, 2), -1.0
                        changed = True
                    else:
                        it["r_mult"] = round((ltp - entry) / risk, 2)
                else:
                    if ltp <= t2:
                        it["status"], it["exit_px"], it["r_mult"] = "HIT_T2", round(t2, 2), 2.5
                        changed = True
                    elif ltp <= t1 and status != "HIT_T1":
                        it["status"], it["exit_px"], it["r_mult"] = "HIT_T1", round(t1, 2), 1.5
                        changed = True
                    elif ltp >= stop and status == "ACTIVE":
                        it["status"], it["exit_px"], it["r_mult"] = "HIT_SL", round(stop, 2), -1.0
                        changed = True
                    else:
                        it["r_mult"] = round((entry - ltp) / risk, 2)

        if changed:
            _save_tracker(data)

        item_list = sorted(items.values(), key=lambda x: x.get("seen_ts", 0), reverse=True)
        hit_t1 = sum(1 for x in item_list if x["status"] == "HIT_T1")
        hit_t2 = sum(1 for x in item_list if x["status"] == "HIT_T2")
        hit_sl = sum(1 for x in item_list if x["status"] == "HIT_SL")
        active = sum(1 for x in item_list if x["status"] == "ACTIVE")
        pending = sum(1 for x in item_list if x["status"] == "PENDING")
        decided = hit_t1 + hit_t2 + hit_sl
        win_rate = round(((hit_t1 + hit_t2) / decided) * 100.0, 1) if decided > 0 else None
        r_vals = [float(x.get("r_mult") or 0) for x in item_list if x["status"] != "PENDING"]
        avg_r = round(sum(r_vals) / len(r_vals), 2) if r_vals else 0.0

        return {
            "day": today,
            "items": item_list,
            "stats": {
                "total": len(item_list),
                "active": active,
                "pending": pending,
                "hit_t1": hit_t1,
                "hit_t2": hit_t2,
                "hit_sl": hit_sl,
                "win_rate": win_rate,
                "avg_r": avg_r,
            },
        }


def _sort_picks(picks: list[dict[str, Any]], sort_by: str) -> None:
    if sort_by == "score":
        picks.sort(key=lambda x: (x["score"], abs(x["disp"])), reverse=True)
    elif sort_by == "rvol":
        picks.sort(key=lambda x: (x["rvol"] if x["rvol"] is not None else -1, x["score"]), reverse=True)
    elif sort_by == "move":
        picks.sort(key=lambda x: (abs(x["from_open"]), x["score"]), reverse=True)
    elif sort_by == "risk":
        picks.sort(key=lambda x: (x["risk_pct"], -x["score"]))
    else:  # "timing" default: boost Fresh over Extended
        picks.sort(key=lambda x: (x["timing_rank"], x["score"], abs(x["disp"])), reverse=True)


def generate(
    risk_budget: float = 1000.0,
    limit: int = 20,
    max_cap: float = 100000.0,
    leverage: float = 1.0,
    sort_by: str = "timing",
) -> dict[str, Any]:
    """Compute Today's BUY/SELL picks from the live Smart Money snapshot."""
    risk_budget = max(100.0, min(float(risk_budget or 1000.0), 1000000.0))
    limit = max(3, min(int(limit or 20), 40))
    max_cap = max(5000.0, min(float(max_cap or 100000.0), 50000000.0))
    leverage = max(1.0, min(float(leverage or 1.0), 5.0))
    sort_by = (sort_by or "timing").lower()
    if sort_by not in ("timing", "score", "rvol", "move", "risk"):
        sort_by = "timing"

    snap = F.snapshot(paths=False)
    stocks = snap.get("stocks") or []
    stock_map = {r["sym"]: r for r in stocks if r.get("sym")}
    indices = snap.get("indices") or {}
    sectors = snap.get("sectors") or []
    sec_map = {s["name"]: s for s in sectors}
    mkt = snap.get("market") or M.market_status()
    mkt_open = (str(mkt).lower() == "open") if not isinstance(mkt, dict) else bool(mkt.get("open"))

    nifty = indices.get("NIFTY") or {}
    bnf = indices.get("BANKNIFTY") or {}
    nifty_fo = float(nifty.get("from_open") or 0)
    nifty_pct = float(nifty.get("pct") or 0)

    buys: list[dict[str, Any]] = []
    sells: list[dict[str, Any]] = []
    skipped = 0

    for r in stocks:
        pick = _score_stock(r, sec_map, nifty_fo, risk_budget, max_cap, leverage)
        if pick is None:
            skipped += 1
            continue
        pick.pop("_bar_hi", None)
        pick.pop("_bar_lo", None)
        if pick["action"] == "BUY":
            buys.append(pick)
        else:
            sells.append(pick)

    _sort_picks(buys, sort_by)
    _sort_picks(sells, sort_by)

    all_scored = buys + sells

    # Best Fresh top shortlist (3 max) — avoid counter-VWAP & thin-volume setups
    fresh_pool = [
        p for p in all_scored
        if p["ext_flag"] == "FRESH"
        and p["vwap_aligned"] is not False
        and (p["rvol"] is None or p["rvol"] >= 0.85)
    ]
    fresh_strong = [p for p in fresh_pool if p["rvol"] is None or p["rvol"] >= 1.1]
    best_src = fresh_strong if fresh_strong else fresh_pool
    best_fresh = sorted(best_src, key=lambda x: (x["score"], x["rvol"] or 0), reverse=True)[:3]

    # Sector concentration check across top 10 setups
    top10 = sorted(all_scored, key=lambda x: x["score"], reverse=True)[:10]
    sec_counts: dict[str, int] = {}
    for p in top10:
        sec_counts[p["sector"]] = sec_counts.get(p["sector"], 0) + 1
    sector_warnings = [
        {"sector": sec, "count": cnt}
        for sec, cnt in sorted(sec_counts.items(), key=lambda kv: -kv[1])
        if cnt >= 3
    ]

    # Phase 3 intraday tracker (seed only when enough stocks loaded)
    tracker = _update_tracker(all_scored, stock_map, allow_seed=len(stocks) >= 20)

    adv = sum(1 for r in stocks if float(r.get("from_open") or 0) > 0)
    dec = sum(1 for r in stocks if float(r.get("from_open") or 0) < 0)

    if nifty_fo >= 0.2 and adv > dec * 1.2:
        bias = "BULLISH"
        bias_note = "Market & breadth favour BUY pullback setups."
    elif nifty_fo <= -0.2 and dec > adv * 1.2:
        bias = "BEARISH"
        bias_note = "Market & breadth favour SELL rejection setups."
    else:
        bias = "MIXED"
        bias_note = "Mixed/choppy tape — favour high-score Fresh setups only with strict SL."

    return {
        "time": snap.get("time"),
        "ist_time": M.now_ist().strftime("%d %b %Y, %H:%M IST"),
        "market": mkt,
        "market_open": mkt_open,
        "feed_source": snap.get("feed_source") or "yahoo",
        "broker_count": int(snap.get("broker_count") or 0),
        "index_delay_sec": nifty.get("delay"),
        "risk_budget": round(risk_budget, 0),
        "max_cap": round(max_cap, 0),
        "leverage": leverage,
        "sort_by": sort_by,
        "bias": bias,
        "bias_note": bias_note,
        "nifty": {"ltp": nifty.get("ltp"), "pct": nifty_pct, "from_open": nifty_fo},
        "banknifty": {"ltp": bnf.get("ltp"), "pct": bnf.get("pct"), "from_open": bnf.get("from_open")},
        "breadth": {"adv": adv, "dec": dec, "total": len(stocks), "skipped_choppy": skipped},
        "buy_picks": buys[:limit],
        "sell_picks": sells[:limit],
        "buy_total": len(buys),
        "sell_total": len(sells),
        "best_fresh": best_fresh,
        "sector_warnings": sector_warnings,
        "sectors_list": sorted({p["sector"] for p in all_scored}),
        "tracker": tracker,
        "extended_count": sum(1 for x in all_scored if x["ext_flag"] == "EXTENDED"),
        "stretched_count": sum(1 for x in all_scored if x["ext_flag"] == "STRETCHED"),
        "fresh_count": sum(1 for x in all_scored if x["ext_flag"] == "FRESH"),
        "disclaimer": (
            "Educational rule-based technical scanner using current system data (Yahoo Finance delayed "
            "or connected broker feed). NOT SEBI-registered investment advice or guaranteed calls. "
            "Always confirm prices, charges, and risk with your broker before trading."
        ),
    }
