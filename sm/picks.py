"""Rule-based Today's Stock Setup Scanner (BUY / SELL) using live Smart Money data.

Generates educational technical setups (Entry, Stop-Loss, Target 1, Target 2, Risk:Reward)
strictly from the current system snapshot: displacement, BOS/CHoCH structure, Order Blocks,
Fair Value Gaps, sector breadth, momentum trail, and PDH/PDL levels.

NOT investment advice or SEBI-registered recommendations.
"""
from __future__ import annotations

from typing import Any

from . import feed as F
from . import market as M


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
    sector = r.get("sector") or "OTHERS"
    sec_info = sec_map.get(sector) or {}

    # Decide candidate direction from intraday displacement + structure
    buy_pts = 0
    sell_pts = 0
    buy_reasons: list[str] = []
    sell_reasons: list[str] = []
    buy_items: list[dict[str, Any]] = []
    sell_items: list[dict[str, Any]] = []
    cautions: list[str] = []

    # 1. Intraday move from open & displacement
    if fo > 0.15:
        p1 = 22 if abs_disp >= 0.7 else 15 if abs_disp >= 0.35 else 8
        buy_pts += p1
        buy_reasons.append(f"Intraday strength {fo:+.2f}% from open (disp {disp:+.2f})")
        buy_items.append({"label": "Intraday Move & Displacement", "pts": p1, "max": 22, "detail": f"{fo:+.2f}% from open · disp {disp:+.2f}"})
        sell_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 22, "detail": f"Move is bullish ({fo:+.2f}% from open)"})
    elif fo < -0.15:
        p1 = 22 if abs_disp >= 0.7 else 15 if abs_disp >= 0.35 else 8
        sell_pts += p1
        sell_reasons.append(f"Intraday weakness {fo:+.2f}% from open (disp {disp:+.2f})")
        sell_items.append({"label": "Intraday Move & Displacement", "pts": p1, "max": 22, "detail": f"{fo:+.2f}% from open · disp {disp:+.2f}"})
        buy_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 22, "detail": f"Move is bearish ({fo:+.2f}% from open)"})
    else:
        buy_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 22, "detail": f"Flat move ({fo:+.2f}% from open)"})
        sell_items.append({"label": "Intraday Move & Displacement", "pts": 0, "max": 22, "detail": f"Flat move ({fo:+.2f}% from open)"})

    # 2. Structure (BOS / CHoCH)
    if struct:
        st_type = struct.get("type", "")
        st_dir = struct.get("dir", "")
        st_time = struct.get("time", "")
        if st_dir == "bull":
            buy_pts += 22
            buy_reasons.append(f"Bullish {st_type} at {st_time}")
            buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 22, "max": 22, "detail": f"Bullish {st_type} at {st_time}"})
            sell_pts -= 8
            sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": -8, "max": 22, "detail": f"Opposing bullish {st_type} at {st_time}"})
        elif st_dir == "bear":
            sell_pts += 22
            sell_reasons.append(f"Bearish {st_type} at {st_time}")
            sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 22, "max": 22, "detail": f"Bearish {st_type} at {st_time}"})
            buy_pts -= 8
            buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": -8, "max": 22, "detail": f"Opposing bearish {st_type} at {st_time}"})
    else:
        buy_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 0, "max": 22, "detail": "No recent BOS/CHoCH"})
        sell_items.append({"label": "5m Market Structure (BOS/CHoCH)", "pts": 0, "max": 22, "detail": "No recent BOS/CHoCH"})

    # 3. Order Block alignment & proximity
    aligned_ob_buy = None
    aligned_ob_sell = None
    if ob:
        dist = abs(float(ob.get("dist_pct") or 0))
        tested = bool(ob.get("tested"))
        tag = "untested" if not tested else "retested"
        ob_p = 18 + (6 if not tested else 2) + (6 if dist <= 0.6 else 0)
        if ob.get("dir") == 1:
            aligned_ob_buy = ob
            buy_pts += ob_p
            buy_reasons.append(f"Bullish OB ₹{ob['lo']}–{ob['hi']} ({tag}, {dist:.2f}% away)")
            buy_items.append({"label": "Order Block Alignment", "pts": ob_p, "max": 30, "detail": f"Bullish OB ₹{ob['lo']}–{ob['hi']} · {tag} · {dist:.2f}% away"})
            sell_items.append({"label": "Order Block Alignment", "pts": 0, "max": 30, "detail": "Nearest OB is bullish"})
        elif ob.get("dir") == -1:
            aligned_ob_sell = ob
            sell_pts += ob_p
            sell_reasons.append(f"Bearish OB ₹{ob['lo']}–{ob['hi']} ({tag}, {dist:.2f}% away)")
            sell_items.append({"label": "Order Block Alignment", "pts": ob_p, "max": 30, "detail": f"Bearish OB ₹{ob['lo']}–{ob['hi']} · {tag} · {dist:.2f}% away"})
            buy_items.append({"label": "Order Block Alignment", "pts": 0, "max": 30, "detail": "Nearest OB is bearish"})
    else:
        buy_items.append({"label": "Order Block Alignment", "pts": 0, "max": 30, "detail": "No active Order Block"})
        sell_items.append({"label": "Order Block Alignment", "pts": 0, "max": 30, "detail": "No active Order Block"})

    # 4. Fair Value Gap alignment
    if fvg:
        f_status = fvg.get("status", "")
        fp = 12 if "untouched" in f_status else 7
        if fvg.get("dir") == 1:
            buy_pts += fp
            buy_reasons.append(f"Bullish FVG ₹{fvg['lo']}–{fvg['hi']} ({f_status})")
            buy_items.append({"label": "Fair Value Gap (FVG)", "pts": fp, "max": 12, "detail": f"Bullish ₹{fvg['lo']}–{fvg['hi']} ({f_status})"})
            sell_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 12, "detail": "Nearest FVG is bullish"})
        elif fvg.get("dir") == -1:
            sell_pts += fp
            sell_reasons.append(f"Bearish FVG ₹{fvg['lo']}–{fvg['hi']} ({f_status})")
            sell_items.append({"label": "Fair Value Gap (FVG)", "pts": fp, "max": 12, "detail": f"Bearish ₹{fvg['lo']}–{fvg['hi']} ({f_status})"})
            buy_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 12, "detail": "Nearest FVG is bearish"})
    else:
        buy_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 12, "detail": "No active FVG"})
        sell_items.append({"label": "Fair Value Gap (FVG)", "pts": 0, "max": 12, "detail": "No active FVG"})

    # 5. Sector breadth confirmation
    sec_n = max(int(sec_info.get("n") or 0), 1)
    sec_up = int(sec_info.get("up") or 0)
    sec_dn = int(sec_info.get("down") or 0)
    sec_pct = float(sec_info.get("pct") or 0)
    if sec_pct > 0.15 and sec_up / sec_n >= 0.55:
        buy_pts += 10
        buy_reasons.append(f"{sector} sector supportive ({sec_pct:+.2f}%, {sec_up}/{sec_n} up)")
        buy_items.append({"label": "Sector Breadth", "pts": 10, "max": 10, "detail": f"{sector} {sec_pct:+.2f}% ({sec_up}/{sec_n} up)"})
        sell_items.append({"label": "Sector Breadth", "pts": 0, "max": 10, "detail": f"{sector} supportive ({sec_pct:+.2f}%)"})
    elif sec_pct < -0.15 and sec_dn / sec_n >= 0.55:
        sell_pts += 10
        sell_reasons.append(f"{sector} sector weak ({sec_pct:+.2f}%, {sec_dn}/{sec_n} down)")
        sell_items.append({"label": "Sector Breadth", "pts": 10, "max": 10, "detail": f"{sector} {sec_pct:+.2f}% ({sec_dn}/{sec_n} down)"})
        buy_items.append({"label": "Sector Breadth", "pts": 0, "max": 10, "detail": f"{sector} weak ({sec_pct:+.2f}%)"})
    else:
        buy_items.append({"label": "Sector Breadth", "pts": 0, "max": 10, "detail": f"{sector} neutral ({sec_pct:+.2f}%)"})
        sell_items.append({"label": "Sector Breadth", "pts": 0, "max": 10, "detail": f"{sector} neutral ({sec_pct:+.2f}%)"})

    # 6. NIFTY alignment
    if nifty_fo > 0.1:
        buy_pts += 8
        buy_reasons.append(f"Aligned with NIFTY ({nifty_fo:+.2f}% from open)")
        buy_items.append({"label": "NIFTY 50 Alignment", "pts": 8, "max": 8, "detail": f"NIFTY {nifty_fo:+.2f}% from open"})
        sell_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 8, "detail": f"NIFTY bullish ({nifty_fo:+.2f}%)"})
    elif nifty_fo < -0.1:
        sell_pts += 8
        sell_reasons.append(f"Aligned with NIFTY ({nifty_fo:+.2f}% from open)")
        sell_items.append({"label": "NIFTY 50 Alignment", "pts": 8, "max": 8, "detail": f"NIFTY {nifty_fo:+.2f}% from open"})
        buy_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 8, "detail": f"NIFTY bearish ({nifty_fo:+.2f}%)"})
    else:
        buy_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 8, "detail": f"NIFTY flat ({nifty_fo:+.2f}%)"})
        sell_items.append({"label": "NIFTY 50 Alignment", "pts": 0, "max": 8, "detail": f"NIFTY flat ({nifty_fo:+.2f}%)"})

    # 7. Momentum continuation vs trail (15 min ago)
    if trail is not None:
        if fo > float(trail) + 0.05:
            buy_pts += 6
            buy_items.append({"label": "15m Momentum Trail", "pts": 6, "max": 6, "detail": f"Accelerating ({float(trail):+.2f}% → {fo:+.2f}%)"})
            sell_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 6, "detail": "Momentum pushing upward"})
        elif fo < float(trail) - 0.05:
            sell_pts += 6
            sell_items.append({"label": "15m Momentum Trail", "pts": 6, "max": 6, "detail": f"Weakening ({float(trail):+.2f}% → {fo:+.2f}%)"})
            buy_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 6, "detail": "Momentum pushing downward"})
        else:
            buy_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 6, "detail": f"Steady vs 15m ago ({float(trail):+.2f}%)"})
            sell_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 6, "detail": f"Steady vs 15m ago ({float(trail):+.2f}%)"})
    else:
        buy_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 6, "detail": "No trail snapshot yet"})
        sell_items.append({"label": "15m Momentum Trail", "pts": 0, "max": 6, "detail": "No trail snapshot yet"})

    # Pick dominant direction only if meaningful separation and score
    if buy_pts >= sell_pts + 10 and buy_pts >= 38:
        action = "BUY"
        raw_pts = buy_pts
        opp_pts = sell_pts
        score = min(98, max(0, buy_pts))
        reasons = buy_reasons
        ref_ob = aligned_ob_buy
        bd_items = buy_items
    elif sell_pts >= buy_pts + 10 and sell_pts >= 38:
        action = "SELL"
        raw_pts = sell_pts
        opp_pts = buy_pts
        score = min(98, max(0, sell_pts))
        reasons = sell_reasons
        ref_ob = aligned_ob_sell
        bd_items = sell_items
    else:
        return None  # Choppy / conflicted

    # Compute Entry, Stop-Loss, Target 1 (1:1.5), Target 2 (1:2.5)
    bar_atr = _avg_bar_range(bars, 14)
    buf = max(bar_atr * 0.35, ltp * 0.002)

    if action == "BUY":
        if ref_ob and float(ref_ob["hi"]) <= ltp * 1.004 and float(ref_ob["lo"]) >= ltp * 0.965:
            entry_low = round(float(ref_ob["lo"]), 2)
            entry_high = round(float(ref_ob["hi"]), 2)
            # If price is already right near the OB, trigger at LTP; otherwise zone top
            entry = round(ltp if ltp <= entry_high * 1.005 else entry_high, 2)
            stop = round(float(ref_ob["lo"]) - buf, 2)
            setup_type = "OB Pullback" if ltp > entry_high * 1.005 else "OB Reversal / Retest"
        else:
            entry = round(ltp, 2)
            entry_low = round(ltp * 0.998, 2)
            entry_high = round(ltp * 1.002, 2)
            sw_lo = _recent_swing(bars, "BUY", 12)
            stop = round((sw_lo - buf) if (sw_lo and sw_lo < entry) else (entry * 0.992), 2)
            setup_type = "Momentum Continuation"

        risk = entry - stop
        # Clamp unrealistic tiny/huge stops to healthy intraday range (0.35% - 2.5%)
        if risk < entry * 0.0035:
            stop = round(entry * 0.9965, 2)
            risk = entry - stop
        elif risk > entry * 0.025:
            stop = round(entry * 0.975, 2)
            risk = entry - stop

        target1 = round(entry + 1.5 * risk, 2)
        target2 = round(entry + 2.5 * risk, 2)

        if pdh:
            if ltp < float(pdh) <= target1:
                cautions.append(f"PDH resistance at ₹{pdh:.2f} sits before Target 1")
            elif ltp > float(pdh):
                reasons.append(f"Trading above PDH (₹{pdh:.2f})")
        if struct and struct.get("dir") == "bear":
            cautions.append("Recent intraday structure is bearish — confirm breakout")
    else:
        if ref_ob and float(ref_ob["lo"]) >= ltp * 0.996 and float(ref_ob["hi"]) <= ltp * 1.035:
            entry_low = round(float(ref_ob["lo"]), 2)
            entry_high = round(float(ref_ob["hi"]), 2)
            entry = round(ltp if ltp >= entry_low * 0.995 else entry_low, 2)
            stop = round(float(ref_ob["hi"]) + buf, 2)
            setup_type = "OB Pullback Short" if ltp < entry_low * 0.995 else "OB Rejection Short"
        else:
            entry = round(ltp, 2)
            entry_low = round(ltp * 0.998, 2)
            entry_high = round(ltp * 1.002, 2)
            sw_hi = _recent_swing(bars, "SELL", 12)
            stop = round((sw_hi + buf) if (sw_hi and sw_hi > entry) else (entry * 1.008), 2)
            setup_type = "Momentum Breakdown"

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
            if target1 <= float(pdl) < ltp:
                cautions.append(f"PDL support at ₹{pdl:.2f} sits before Target 1")
            elif ltp < float(pdl):
                reasons.append(f"Trading below PDL (₹{pdl:.2f})")
        if struct and struct.get("dir") == "bull":
            cautions.append("Recent intraday structure is bullish — confirm rejection")

    risk_val = round(abs(entry - stop), 2)
    risk_pct = round((risk_val / entry) * 100.0, 2) if entry > 0 else 0.0
    qty = max(1, int(risk_budget // risk_val)) if risk_val > 0 else 1
    est_capital = round(qty * entry, 0)
    confidence = "High" if score >= 70 else "Medium" if score >= 54 else "Watch"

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

    return {
        "sym": r["sym"],
        "name": r.get("name") or r["sym"],
        "sector": sector,
        "action": action,
        "setup_type": setup_type,
        "score": int(score),
        "confidence": confidence,
        "ext_flag": ext_flag,
        "ext_label": ext_label,
        "ext_reason": ext_reason,
        "next_step": next_step,
        "ltp": round(ltp, 2),
        "pct": round(pct, 2),
        "from_open": round(fo, 2),
        "disp": round(disp, 2),
        "entry": entry,
        "entry_zone": f"₹{entry_low:.2f}–{entry_high:.2f}",
        "stop": stop,
        "target1": target1,
        "target2": target2,
        "risk_per_share": risk_val,
        "risk_pct": risk_pct,
        "rr1": "1:1.5",
        "rr2": "1:2.5",
        "suggested_qty": qty,
        "est_capital": est_capital,
        "reward_t1": round(qty * 1.5 * risk_val, 0),
        "reward_t2": round(qty * 2.5 * risk_val, 0),
        "pdh": pdh,
        "pdl": pdl,
        "struct": struct,
        "ob": ob,
        "fvg": fvg,
        "reasons": reasons[:5],
        "cautions": cautions[:3],
        "score_breakdown": {
            "total": int(score),
            "raw_total": int(raw_pts),
            "opp_total": int(opp_pts),
            "max": 98,
            "capped": raw_pts > 98,
            "items": bd_items,
        },
        "src": r.get("src") or "yahoo",
    }


def generate(risk_budget: float = 1000.0, limit: int = 12) -> dict[str, Any]:
    """Compute Today's BUY/SELL picks from the live Smart Money snapshot."""
    risk_budget = max(100.0, min(float(risk_budget or 1000.0), 1000000.0))
    limit = max(3, min(int(limit or 12), 40))

    snap = F.snapshot(paths=False)
    stocks = snap.get("stocks") or []
    indices = snap.get("indices") or {}
    sectors = snap.get("sectors") or []
    sec_map = {s["name"]: s for s in sectors}

    nifty = indices.get("NIFTY") or {}
    bnf = indices.get("BANKNIFTY") or {}
    nifty_fo = float(nifty.get("from_open") or 0)
    nifty_pct = float(nifty.get("pct") or 0)

    buys: list[dict[str, Any]] = []
    sells: list[dict[str, Any]] = []
    skipped = 0

    for r in stocks:
        pick = _score_stock(r, sec_map, nifty_fo, risk_budget)
        if pick is None:
            skipped += 1
            continue
        if pick["action"] == "BUY":
            buys.append(pick)
        else:
            sells.append(pick)

    buys.sort(key=lambda x: (x["score"], abs(x["disp"])), reverse=True)
    sells.sort(key=lambda x: (x["score"], abs(x["disp"])), reverse=True)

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
        bias_note = "Mixed/choppy tape — favour high-score setups only with strict SL."

    all_scored = buys + sells
    return {
        "time": snap.get("time"),
        "ist_time": M.now_ist().strftime("%d %b %Y, %H:%M IST"),
        "market": snap.get("market"),
        "index_delay_sec": nifty.get("delay"),
        "risk_budget": round(risk_budget, 0),
        "bias": bias,
        "bias_note": bias_note,
        "nifty": {"ltp": nifty.get("ltp"), "pct": nifty_pct, "from_open": nifty_fo},
        "banknifty": {"ltp": bnf.get("ltp"), "pct": bnf.get("pct"), "from_open": bnf.get("from_open")},
        "breadth": {"adv": adv, "dec": dec, "total": len(stocks), "skipped_choppy": skipped},
        "buy_picks": buys[:limit],
        "sell_picks": sells[:limit],
        "buy_total": len(buys),
        "sell_total": len(sells),
        "extended_count": sum(1 for x in all_scored if x["ext_flag"] == "EXTENDED"),
        "stretched_count": sum(1 for x in all_scored if x["ext_flag"] == "STRETCHED"),
        "fresh_count": sum(1 for x in all_scored if x["ext_flag"] == "FRESH"),
        "disclaimer": (
            "Educational rule-based technical scanner using current system data (Yahoo Finance delayed "
            "or connected broker feed). NOT SEBI-registered investment advice or guaranteed calls. "
            "Always confirm prices and risk with your broker before trading."
        ),
    }
