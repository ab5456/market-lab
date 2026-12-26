"""F&O Options 2% Daily Move Scanner for NIFTY & BANKNIFTY.

Evaluates ATM / slightly ITM / slightly OTM Call (CE) and Put (PE) contracts
for a >= +2.0% NET option premium scalp after estimated flat F&O charges
(~Rs 55 per round-trip lot covering brokerage, STT, exchange, GST, stamp).

Reuses sm.options.get_chain() so live NSE Option Chain v3 data is used
automatically whenever available, and honestly labels Black-Scholes + real
India VIX estimates whenever NSE is unavailable.

HONEST DISCLAIMER: No scanner can guarantee 2% daily profit in options.
Option premiums decay daily (theta) and can swing sharply. Educational only —
NOT SEBI-registered investment advice.
"""
from __future__ import annotations

import re
import time
from typing import Any

from . import feed as F
from . import market as M
from . import options as OPT

ROUND_TRIP_RS = 55.0   # Approx flat discount-broker round-trip F&O cost for 1 lot (Rs 20+20+STT+taxes)
TARGET_NET_PCT = 2.0   # Default scalp target: +2.0% net of charges

_POS_RE = re.compile(r"\b(rally|surge|jump|gain|bullish|record high|inflow|rate cut|strong|boost|buying|breakout)\b", re.I)
_NEG_RE = re.compile(r"\b(crash|fall|drop|plunge|selloff|bearish|outflow|fii sell|inflation|tariff|war|weak|panic|hike)\b", re.I)

_CACHE: dict[tuple[str, int, int, int, int], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 25.0


def _session_window() -> tuple[str, int, str]:
    now = M.now_ist()
    if now.weekday() >= 5:
        return "CLOSED", 0, "Weekend — study plan for next open"
    mins = now.hour * 60 + now.minute
    if mins < 9 * 60 + 15 or mins > 15 * 60 + 30:
        return "CLOSED", 0, "Market closed (9:15–15:30 IST)"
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
    vols = idx.get("vol") or []
    ltp = float(idx.get("ltp") or 0)
    rd = idx.get("read") or {}
    vwap = None
    if bars:
        pv = vv = 0.0
        for i, b in enumerate(bars):
            if len(b) < 4:
                continue
            tp = (float(b[1]) + float(b[2]) + float(b[3])) / 3.0
            v = float(vols[i]) if i < len(vols) and vols[i] else 1.0
            pv += tp * v
            vv += v
        if vv > 0:
            vwap = round(pv / vv, 2)
    vwap_bias = "ABOVE" if (vwap and ltp >= vwap) else ("BELOW" if vwap else "–")
    slope = 0.0
    if len(bars) >= 6:
        c_now = float(bars[-1][3])
        c_prev = float(bars[-6][3])
        if c_prev > 0:
            slope = round((c_now - c_prev) / c_prev * 100.0, 2)
    return {
        "disp": float(idx.get("disp") or 0),
        "vwap": vwap,
        "vwap_bias": vwap_bias,
        "slope": slope,
        "ob": rd.get("ob"),
        "fvg": rd.get("fvg"),
        "pdh": idx.get("pdh"),
        "pdl": idx.get("pdl"),
        "avg_range_pct": round(float(idx.get("atr_pct") or (1.1 if sym == "BANKNIFTY" else 0.85)), 2),
    }


def _macro_news() -> dict[str, Any]:
    try:
        from sx import news as N
        raw = N.search("NIFTY OR BANKNIFTY OR RBI OR \"stock market india\"", days=7, limit=6) or []
    except Exception:
        raw = []
    pos = neg = 0
    ev = False
    items = []
    for h in raw[:4]:
        t = str(h.get("title") or "")
        pm = len(_POS_RE.findall(t))
        nm = len(_NEG_RE.findall(t))
        st = "POS" if pm > nm else ("NEG" if nm > pm else "NEU")
        if st == "POS":
            pos += 1
        elif st == "NEG":
            neg += 1
        tag = str(h.get("tag") or "NEWS")
        if tag in ("POLICY", "RESULTS"):
            ev = True
        items.append({"title": t, "source": h.get("source") or "", "link": h.get("link") or "", "tag": tag, "sent": st})
    sentiment = "POSITIVE" if pos > neg else ("NEGATIVE" if neg > pos else "NEUTRAL")
    return {"sentiment": sentiment, "pos": pos, "neg": neg, "event_risk": ev, "items": items[:3]}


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
    oi = int(leg.get("oi") or 0)
    chg_oi = int(leg.get("chg_oi") or 0)
    vol = int(leg.get("volume") or 0)
    spr_pct = leg.get("spread_pct")
    buildup = str(leg.get("buildup") or "Neutral")

    fo = float(chain.get("from_open") or 0)
    pcr = float(chain.get("pcr") or 1.0)
    vix = float(chain.get("vix") or 13.5)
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
    vwap_b = tc.get("vwap_bias")
    vwap_ok = (vwap_b == "ABOVE" and is_ce) or (vwap_b == "BELOW" and not is_ce)
    vwap_pts = 6 if vwap_ok else (-3 if vwap_b in ("ABOVE", "BELOW") else 2)
    ob = tc.get("ob") or {}
    fvg = tc.get("fvg") or {}
    ob_ok = (ob.get("dir") == 1 and is_ce) or (ob.get("dir") == -1 and not is_ce)
    fvg_ok = (fvg.get("dir") == 1 and is_ce) or (fvg.get("dir") == -1 and not is_ce)
    zone_pts = (4 if ob_ok else 0) + (3 if fvg_ok else 0)
    room_ok = (is_ce and spot < cw - step * 0.5) or (not is_ce and spot > pw + step * 0.5)
    wall_pts = 5 if room_ok else -2
    t_pts = max(2, min(35, fo_pts + st_pts + vwap_pts + zone_pts + wall_pts))
    t_items = [
        {"label": "Spot Momentum & Open", "pts": fo_pts, "max": 8, "detail": f"Spot {fo:+.2f}% from open · slope {tc.get('slope', 0):+.2f}% (disp {tc.get('disp', 0):+.2f})"},
        {"label": "5m Smart Money Structure", "pts": st_pts, "max": 9, "detail": f"{st.get('type','–')} {str(st_dir or 'neutral').upper()}" if st else "Neutral / waiting"},
        {"label": "Session VWAP Alignment", "pts": vwap_pts, "max": 6, "detail": f"Spot {vwap_b} VWAP" + (f" ({tc['vwap']:,.1f})" if tc.get("vwap") else "")},
        {"label": "Index OB + FVG Confluence", "pts": zone_pts, "max": 7, "detail": f"OB {'aligned' if ob_ok else 'neutral'} · FVG {'aligned' if fvg_ok else 'neutral'}"},
        {"label": "Room to OI Wall", "pts": wall_pts, "max": 5, "detail": f"CW {cw:,} · PW {pw:,} ({'clear room' if room_ok else 'near wall!'})"},
    ]

    # 2. Greeks & Option Chain (/25)
    d_pts = 8 if 0.42 <= delta <= 0.65 else (5 if 0.30 <= delta < 0.42 or 0.65 < delta <= 0.78 else 2)
    pcr_pts = 7 if strong_pcr else (4 if aligned_pcr else 0)
    th_pct = (theta / max(ltp, 1.0)) * 100.0
    th_pts = 5 if th_pct <= 4.5 else (2 if th_pct <= 9.0 else -3)
    vix_pts = 3 if 10.5 <= vix <= 16.5 else (-3 if vix >= 22.0 or iv >= 25.0 else 1)
    dte_pts = 2 if dte >= 2 else (-2 if dte == 0 else 0)
    o_pts = max(2, min(25, d_pts + pcr_pts + th_pts + vix_pts + dte_pts))
    o_items = [
        {"label": "Delta Sweet Spot (0.42–0.65)", "pts": d_pts, "max": 8, "detail": f"Δ {delta:.2f} (best sensitivity & lower theta)"},
        {"label": "PCR Alignment", "pts": pcr_pts, "max": 7, "detail": f"PCR {pcr:.2f} ({chain.get('pcr_bias')})"},
        {"label": "Theta Decay Drag", "pts": th_pts, "max": 5, "detail": f"Θ ₹{theta:.1f}/day ({th_pct:.1f}% of premium)"},
        {"label": "India VIX / IV Regime", "pts": vix_pts, "max": 3, "detail": f"VIX {vix:.1f} · IV {iv:.1f}% ({'ideal' if vix_pts==3 else 'caution' if vix_pts<0 else 'normal'})"},
        {"label": "Expiry / DTE Risk", "pts": dte_pts, "max": 2, "detail": f"{dte} DTE ({'0-DTE expiry swing!' if dte==0 else 'safer gamma'})"},
    ]

    # 3. Liquidity & Volume (/20) — NEW dedicated pillar
    vol_oi_ratio = round(vol / max(oi, 1), 2) if oi > 0 else 0.0
    oi_pts = 6 if oi >= 1500000 else (4 if oi >= 500000 else (2 if oi >= 100000 else 0))
    vol_pts = 6 if vol >= 500000 else (4 if vol >= 100000 else (2 if vol >= 20000 else 0))
    b_pts = 4 if ("Short Covering" in buildup or "Long Buildup" in buildup) else (1 if buildup == "Neutral" else -2)
    act_pts = 2 if vol_oi_ratio >= 0.8 else (1 if vol_oi_ratio >= 0.3 else 0)
    if spr_pct is not None:
        sp_pts = 2 if spr_pct <= 0.4 else (1 if spr_pct <= 0.9 else -3)
        sp_detail = f"Spread {spr_pct:.2f}% (live NSE bid/ask)"
    else:
        sp_pts = 1 if chain["source"] == "nse_live" else 0
        sp_detail = "Est. slippage ~0.3–0.6% (verify live bid/ask)"
    l_pts = max(1, min(20, oi_pts + vol_pts + b_pts + act_pts + sp_pts))
    l_items = [
        {"label": "Open Interest Depth", "pts": oi_pts, "max": 6, "detail": f"OI {oi:,} (Chg {chg_oi:+,})"},
        {"label": "Traded Volume Liquidity", "pts": vol_pts, "max": 6, "detail": f"Vol {vol:,} contracts"},
        {"label": "Volume / OI Activity", "pts": act_pts, "max": 2, "detail": f"{vol_oi_ratio:.2f}× turnover ratio"},
        {"label": "OI Buildup Signal", "pts": b_pts, "max": 4, "detail": buildup},
        {"label": "Bid-Ask Spread Check", "pts": sp_pts, "max": 2, "detail": sp_detail},
    ]

    # 4. Macro News, Timing & Session (/20)
    pos_n, neg_n = macro["pos"], macro["neg"]
    n_adj = (min(6, pos_n * 3) - min(6, neg_n * 3)) if is_ce else (min(6, neg_n * 3) - min(6, pos_n * 3))
    news_pts = max(0, min(6, 3 + n_adj))
    tm_pts = 8 if ext_flag == "FRESH" else (3 if ext_flag == "STRETCHED" else -4)
    base_m = 3
    ev_pts = -3 if macro["event_risk"] else 0
    m_pts = max(1, min(20, base_m + news_pts + tm_pts + sess_pts + ev_pts))
    m_items = [
        {"label": "Intraday Entry Timing", "pts": tm_pts, "max": 8, "detail": f"{ext_flag} ({fo:+.2f}% from open)"},
        {"label": "Macro Headline Alignment", "pts": news_pts, "max": 6, "detail": f"Macro mood: {macro['sentiment']} ({pos_n}+ / {neg_n}-)"},
        {"label": "IST Session Window", "pts": sess_pts, "max": 3, "detail": f"{sess_code}: {sess_note}"},
        {"label": "Base / Event Risk Check", "pts": base_m + ev_pts, "max": 3, "detail": "Policy/Results risk active" if macro["event_risk"] else "Normal macro backdrop"},
    ]

    total = max(10, min(99, int(t_pts + o_pts + l_pts + m_pts)))

    # Trade Plan: custom net target % after approx Rs 55 round-trip charges per lot
    lot_cost = ltp * lot
    charge_pct = (ROUND_TRIP_RS / max(lot_cost, 1.0)) * 100.0
    bep_opt = round(ltp * (1.0 + charge_pct / 100.0), 2)
    t1_gross_pct = round(target_pct + charge_pct, 2)
    t1 = round(ltp * (1.0 + t1_gross_pct / 100.0), 2)
    t2_gross_pct = round(max(target_pct * 2.0 + charge_pct, t1_gross_pct * 1.8), 2)
    t2 = round(ltp * (1.0 + t2_gross_pct / 100.0), 2)

    # Stop-loss: user custom SL % or auto research-based (8% ATM/ITM, 10% lower delta)
    if custom_sl_pct > 0:
        sl_pct = round(custom_sl_pct, 2)
        sl_mode = "CUSTOM"
    else:
        sl_pct = 8.0 if delta >= 0.45 else 10.0
        sl_mode = "AUTO"
    stop = round(max(0.5, ltp * (1.0 - sl_pct / 100.0)), 2)

    lots_by_cap = int(capital // max(lot_cost, 1.0))
    risk_per_lot = (ltp - stop) * lot + ROUND_TRIP_RS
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

    # Approximate underlying index points & % needed for custom net option target
    idx_pts_needed = round((t1 - ltp) / max(delta, 0.15), 1)
    idx_pct_needed = round((idx_pts_needed / max(spot, 1.0)) * 100.0, 2)
    sl_idx_pts = round((ltp - stop) / max(delta, 0.15), 1)
    bep_spot_move = round((bep_opt - ltp) / max(delta, 0.15), 1)
    bep_spot = round(spot + bep_spot_move if is_ce else spot - bep_spot_move, 1)
    avg_rng_pct = float(tc.get("avg_range_pct") or (1.1 if sym == "BANKNIFTY" else 0.85))
    feasibility = "HIGH" if idx_pct_needed <= avg_rng_pct * 0.45 else ("MODERATE" if idx_pct_needed <= avg_rng_pct * 0.85 else "STRETCH")

    status = "READY" if (ext_flag == "FRESH" and total >= 65 and th_pct <= 12.0 and sess_code not in ("CLOSE_DECAY",)) else ("LATE" if ext_flag == "EXTENDED" else "WATCH")
    cautions = []
    if chain["source"] != "nse_live":
        cautions.append("Estimated Black-Scholes premium/OI (verify live option LTP & bid/ask spread on your broker before buying)")
    if spr_pct is not None and spr_pct > 0.9:
        cautions.append(f"Wide bid-ask spread ({spr_pct:.2f}%) — use LIMIT order, avoid market buying")
    if vol > 0 and vol < 20000:
        cautions.append(f"Low option volume ({vol:,}) — slippage risk on quick scalp exits")
    if th_pct >= 6.0:
        cautions.append(f"High theta decay (~{th_pct:.1f}%/day) — exit quickly if spot goes sideways")
    if dte == 0:
        cautions.append("0-DTE expiry day — extreme gamma swings & rapid afternoon decay")
    if sess_code in ("OPEN_CHOP", "CLOSE_DECAY"):
        cautions.append(sess_note)
    if ext_flag != "FRESH":
        cautions.append(f"Index already moved {fo:+.2f}% from open — wait for pullback before entry")
    if macro["event_risk"]:
        cautions.append("Policy/event headlines active — expect sharp two-way premium spikes")
    if sl_pct < 3.0:
        cautions.append(f"Very tight SL (-{sl_pct:.1f}% ≈ {sl_idx_pts} idx pts) — normal noise can trigger early stop-out")
    if feasibility == "STRETCH":
        cautions.append(f"+{target_pct:g}% net target needs ~{idx_pts_needed} pts ({idx_pct_needed}%) move vs ~{avg_rng_pct}% typical range")
    if rr_ratio < 0.45:
        cautions.append(f"Skewed R:R ({rr_net}) — need high win rate to cover SL loss vs +{target_pct:g}% target")

    moneyness = "ATM" if strike == atm else (
        f"ITM" if ((is_ce and strike < atm) or (not is_ce and strike > atm)) else "OTM"
    )
    next_step = (
        f"Confirm {sym} spot {'holding above' if is_ce else 'rejecting below'} VWAP & {atm:,} on 5m chart. "
        f"Limit-buy {lots} lot ({qty} qty) ≈ ₹{ltp:.2f} (BEP ₹{bep_opt:.2f} / spot {bep_spot:,.0f}); needs ~{idx_pts_needed} pts ({idx_pct_needed}%) for +{target_pct:g}% net."
        if status == "READY"
        else f"Wait for clean pullback/breakout confirmation before entering {strike} {opt_type}. Keep strict premium SL ₹{stop:.2f} (-{sl_pct:g}% · {sl_mode})."
    )

    o_items.append({
        "label": "Break-Even & Feasibility",
        "pts": 0,
        "max": 0,
        "detail": f"BEP ₹{bep_opt:.2f} (spot {bep_spot:,.0f}) · Target +{target_pct:g}% net (~{idx_pts_needed} pts, {feasibility}) · SL -{sl_pct:g}% ({sl_mode}) · R:R {rr_net}",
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
        "source": chain["source"],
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
        "rr_net": rr_net,
        "charge_pct": round(charge_pct, 2),
        "idx_pts_needed": idx_pts_needed,
        "idx_pct_needed": idx_pct_needed,
        "sl_idx_pts": sl_idx_pts,
        "feasibility": feasibility,
        "vwap_bias": vwap_b,
        "session_window": sess_code,
        "greeks": {"delta": round(delta, 2), "theta": round(theta, 2), "iv": round(iv, 1), "theta_pct": round(th_pct, 1)},
        "oi": oi,
        "chg_oi": chg_oi,
        "volume": vol,
        "vol_oi_ratio": vol_oi_ratio,
        "spread_pct": spr_pct,
        "buildup": buildup,
        "score_breakdown": {
            "tech_total": t_pts, "tech_max": 35, "tech": t_items,
            "chain_total": o_pts, "chain_max": 25, "chain": o_items,
            "liq_total": l_pts, "liq_max": 20, "liq": l_items,
            "macro_total": m_pts, "macro_max": 20, "macro": m_items,
        },
        "cautions": cautions[:4],
        "next_step": next_step,
    }


def generate(
    symbol: str = "ALL",
    capital: float = 25000.0,
    risk_budget: float = 1500.0,
    target_pct: float = TARGET_NET_PCT,
    sl_pct: float = 0.0,
) -> dict[str, Any]:
    sym_arg = symbol.upper() if symbol.upper() in ("NIFTY", "BANKNIFTY") else "ALL"
    capital = max(5000.0, min(float(capital or 25000.0), 5000000.0))
    risk_budget = max(300.0, min(float(risk_budget or 1500.0), 500000.0))
    target_pct = max(0.5, min(float(target_pct or TARGET_NET_PCT), 100.0))
    sl_val = float(sl_pct or 0.0)
    custom_sl = max(1.0, min(sl_val, 50.0)) if sl_val > 0 else 0.0

    ckey = (sym_arg, int(capital), int(risk_budget), int(round(target_pct * 10)), int(round(custom_sl * 10)))
    cached = _CACHE.get(ckey)
    if cached and (time.time() - cached[0]) < _CACHE_TTL:
        return cached[1]

    targets = ["NIFTY", "BANKNIFTY"] if sym_arg == "ALL" else [sym_arg]
    macro = _macro_news()
    sess_info = _session_window()
    items: list[dict[str, Any]] = []
    summaries: dict[str, Any] = {}

    for sym in targets:
        ch = OPT.get_chain(sym)
        tc = _index_tech_ctx(sym)
        atm = int(ch["atm"])
        step = int(ch["step"])
        summaries[sym] = {
            "spot": ch["spot"], "spot_pct": ch["spot_pct"], "from_open": ch["from_open"],
            "pcr": ch["pcr"], "pcr_bias": ch["pcr_bias"], "vix": ch["vix"],
            "expiry": ch["expiry"], "dte": ch["dte"], "source": ch["source"],
            "source_label": ch["source_label"], "nse_error": ch.get("nse_error", ""),
            "call_wall": ch["call_wall"], "put_wall": ch["put_wall"],
            "lot_size": ch["lot_size"], "vwap_bias": tc.get("vwap_bias"), "vwap": tc.get("vwap"),
        }
        near = [r for r in (ch.get("chain") or []) if abs(int(r["strike"]) - atm) <= step]
        scored = []
        for r in near:
            scored.append(_score_contract(ch, r, "CE", macro, risk_budget, capital, target_pct, custom_sl, tc, sess_info))
            scored.append(_score_contract(ch, r, "PE", macro, risk_budget, capital, target_pct, custom_sl, tc, sess_info))
        # Keep top 2 CE + top 2 PE per index for clean comparison
        top_ce = sorted([x for x in scored if x["opt_type"] == "CE"], key=lambda x: -x["score"])[:2]
        top_pe = sorted([x for x in scored if x["opt_type"] == "PE"], key=lambda x: -x["score"])[:2]
        items.extend(top_ce + top_pe)

    st_rank = {"READY": 0, "WATCH": 1, "LATE": 2}
    items.sort(key=lambda x: (st_rank.get(x["status"], 1), -x["score"]))

    sl_label = f"-{custom_sl:g}% custom" if custom_sl > 0 else "Auto (8%/10% by delta)"
    out = {
        "ist_time": M.now_ist().strftime("%d %b %Y, %H:%M IST"),
        "symbol": sym_arg,
        "session_window": sess_info[0],
        "session_note": sess_info[2],
        "capital": round(capital, 0),
        "risk_budget": round(risk_budget, 0),
        "round_trip_rs": ROUND_TRIP_RS,
        "target_net_pct": round(target_pct, 2),
        "sl_input_pct": round(custom_sl, 2),
        "sl_mode": "CUSTOM" if custom_sl > 0 else "AUTO",
        "ready_count": sum(1 for x in items if x["status"] == "READY"),
        "summaries": summaries,
        "macro": macro,
        "items": items,
        "disclaimer": (
            f"Target 1 aims for +{target_pct:g}% NET option premium gain after ~₹{ROUND_TRIP_RS:.0f}/lot est. flat F&O charges · SL: {sl_label}. "
            "Scored out of 100: Tech/VWAP/SMC (35) + Greeks/VIX/DTE (25) + Liquidity/Volume/Spread (20) + Macro/Timing (20). "
            "No scanner can guarantee daily returns in options — educational only, NOT SEBI-registered advice."
        ),
    }
    _CACHE[ckey] = (time.time(), out)
    return out
