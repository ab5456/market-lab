"""1% Daily Move Setup Scanner (Technical + Fundamental + News).

Ranks liquid F&O stocks for realistic >= target NET% intraday moves (default +1.00% NET)
after estimated round-trip charges (MIS 5x ~0.08% or CNC 1x ~0.25% with minimum brokerage floor).

Upgrades (Phases 1-3):
- Exact 50 + 25 + 25 = 100 scoring with NO double-counting (50-DMA & 60d volume live only
  in Fundamental; Technical uses Picks v1.0.16 score incl. VWAP/RVOL/15m HTF + Day Range/Room).
- Custom Target Net %, MIS 5x vs CNC 1x mode, Remaining Day Room check, PDH/PDL path blocker
  check, EOD time-left caution, wider candidate pre-screen, and force-refresh cache bypass.
- Tighter news regex, recency decay, explicit STOCK vs SECTOR fallback tagging, and
  ALIGNED / CONFLICT wording so bearish news on SELL picks isn't misread as bad.
- Intraday 1% Hit Tracker persisted in M.DATA/daily1_log.json.

HONEST DISCLAIMER: No scanner or strategy can guarantee 1% daily profit.
Educational software only — NOT SEBI-registered investment advice.
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

from . import feed as F
from . import market as M
from . import picks as PK

COST_MIS_PCT = 0.08    # Estimated NSE intraday MIS round-trip costs
COST_CNC_PCT = 0.25    # Estimated NSE delivery CNC round-trip costs
T2_EXTRA_PCT = 0.77    # Runner extension above T1

_POS_RE = re.compile(
    r"\b(surge[sd]?|jump[sd]?|rally|rallies|rallied|soar[sd]?|gain[sd]?|order win|bagged?|bags|"
    r"contract win|upgrade[sd]?|outperform|buy rating|target raised|beat[sd]?|record high|record profit|"
    r"profit up|revenue up|strong q[1-4]|growth|dividend|usfda approval|approved|launch(?:es|ed)?|"
    r"expansion|buyback|bonus|stake buy|block buy|deal win|partnership|bullish|breakout)\b",
    re.I,
)
_NEG_RE = re.compile(
    r"\b(crash(?:es|ed)?|plung(?:es?|ed)|slump[sd]?|fall[sd]?|drop[sd]?|tank[sd]?|net loss|"
    r"downgrade[sd]?|underperform|sell rating|target cut|miss(?:es|ed)?|probe|raid|sebi order|"
    r"penalty|fine[sd]?|recall|warning letter|litigation|lawsuit|resign(?:s|ed|ation)?|"
    r"pledge hike|stake sale|margin pressure|weak q[1-4]|bearish|loan default|fraud|show.?cause|f&o ban)\b",
    re.I,
)

_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 25.0
TRACKER_FILE = M.DATA / "daily1_log.json"
_TRACKER_LOCK = threading.Lock()


def _avg_range_pct(sym: str, r: dict[str, Any]) -> float:
    dly = F.STATE.get("daily", {}).get(sym) or {}
    if dly.get("range") and float(dly["range"]) > 0:
        return round(float(dly["range"]), 2)
    fo = float(r.get("from_open") or 0)
    disp = float(r.get("disp") or 0)
    if abs(disp) >= 0.08 and abs(fo) >= 0.05:
        est = abs(fo / disp)
        if 0.4 <= est <= 12.0:
            return round(est, 2)
    return 2.0


def _headline_recency_weight(ts_val: Any) -> float:
    """Weight breaking headlines (<=24h) higher than older articles."""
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


def _load_fundamental(sym: str, ltp: float, action: str) -> dict[str, Any]:
    """Read cached full research report if available, else exact 0-25 live snapshot."""
    try:
        from sx import live as L
        from sx import universe as U
    except Exception:
        return {
            "source": "none", "label": "Pending", "pts": 10, "notes": [],
            "pe": None, "mcap_cr": None, "delivery": None, "grade": None,
            "total": None, "above50": None, "vol_ratio": None,
        }

    p = M.DATA / "research" / f"{sym}.json"
    st = U.stats(sym) or {}
    cls_d = (U.U.get("cls") or {}).get(sym) or {}
    lq = (L.S.get("stocks") or {}).get(sym) or {}
    above50 = (ltp > st["dma50"]) if (ltp and st.get("dma50")) else None
    vol_ratio = round((lq.get("volume") or 0) / st["vol60"], 2) if st.get("vol60") and lq.get("volume") else None
    from_52h = round((ltp / st["high52"] - 1.0) * 100.0, 1) if (ltp and st.get("high52")) else None

    if p.exists() and (time.time() - p.stat().st_mtime) < 7 * 86400:
        try:
            rep = json.loads(p.read_text(encoding="utf-8"))
            total = rep.get("total")
            pts = int(round(max(0.0, min(25.0, float(total) * 0.25)))) if total is not None else 12
            ttm = rep.get("ttm") or {}
            notes: list[str] = []
            if rep.get("grade"):
                notes.append(f"Research score {total}/100 ({rep['grade']})")
            if ttm.get("g_pat") is not None:
                notes.append(f"Profit YoY {ttm['g_pat']:+.0f}%")
            if ttm.get("g_inc") is not None:
                notes.append(f"Sales YoY {ttm['g_inc']:+.0f}%")
            if rep.get("pe") and rep.get("sector_pe"):
                notes.append(f"P/E {rep['pe']}× vs sector ~{rep['sector_pe']}×")
            if rep.get("balance", {}).get("de") is not None and not rep.get("financial"):
                notes.append(f"D/E {rep['balance']['de']:.2f}×")
            return {
                "source": "filings",
                "label": f"Filings {total}/100 ({rep.get('grade') or '–'})",
                "pts": pts,
                "total": total,
                "grade": rep.get("grade"),
                "pe": rep.get("pe"),
                "sector_pe": rep.get("sector_pe"),
                "mcap_cr": rep.get("mcap_cr"),
                "delivery": rep.get("delivery"),
                "g_pat": ttm.get("g_pat"),
                "g_inc": ttm.get("g_inc"),
                "above50": above50,
                "vol_ratio": vol_ratio,
                "from_52h": from_52h,
                "notes": notes[:4],
            }
        except Exception:
            pass

    # Exact 0-25 snapshot scale:
    # 9 (baseline) + 4 (MCap) + 4 (50-DMA vs action) + 3 (Delivery) + 2 (P/E) + 3 (60d Vol) = 25
    mcap_raw = cls_d.get("mcap") or lq.get("ffmc") or 0
    mcap_cr = round(float(mcap_raw) / 1e7) if mcap_raw else None
    pe = cls_d.get("pe")
    delivery = cls_d.get("delivery")
    pts = 9
    notes = []
    if mcap_cr:
        if mcap_cr >= 50000:
            pts += 4
            notes.append(f"Large-cap ₹{mcap_cr:,} cr")
        elif mcap_cr >= 15000:
            pts += 2
            notes.append(f"Mid/Large-cap ₹{mcap_cr:,} cr")
        else:
            notes.append(f"MCap ₹{mcap_cr:,} cr")
    if above50 is True:
        pts += 4 if action == "BUY" else -2
        notes.append("Above 50-DMA")
    elif above50 is False:
        pts += 4 if action == "SELL" else -2
        notes.append("Below 50-DMA")
    if delivery is not None:
        if float(delivery) >= 45:
            pts += 3
            notes.append(f"Delivery {float(delivery):.0f}% (strong)")
        else:
            notes.append(f"Delivery {float(delivery):.0f}%")
    if pe:
        p_v = float(pe)
        pts += 2 if 5 <= p_v <= 45 else (-1 if p_v > 80 else 0)
        notes.append(f"P/E {p_v:.1f}×")
    if vol_ratio is not None:
        if vol_ratio >= 1.3:
            pts += 3
            notes.append(f"Vol {vol_ratio:.1f}× 60d avg")
        elif vol_ratio >= 1.0:
            pts += 1
            notes.append(f"Vol {vol_ratio:.1f}× 60d avg")
    if from_52h is not None:
        notes.append(f"{from_52h:+.1f}% vs 52W high")

    pts = max(0, min(25, pts))
    return {
        "source": "snapshot",
        "label": "Snapshot (open chart for filings)",
        "pts": pts,
        "total": None,
        "grade": None,
        "pe": round(float(pe), 1) if pe else None,
        "sector_pe": None,
        "mcap_cr": mcap_cr,
        "delivery": round(float(delivery), 1) if delivery is not None else None,
        "g_pat": None,
        "g_inc": None,
        "above50": above50,
        "vol_ratio": vol_ratio,
        "from_52h": from_52h,
        "notes": notes[:4],
    }


def _fetch_stock_news(sym: str, company: str, sector_name: str) -> tuple[list[dict[str, Any]], str]:
    """Return (items, scope) where scope is 'STOCK', 'SECTOR', or 'NONE'."""
    try:
        from sx import news as N
        items = N.stock(sym, company) or []
        if items:
            return items, "STOCK"
        if sector_name:
            sec_items = N.sector(sector_name.title(), wait=False) or []
            if sec_items:
                return sec_items, "SECTOR"
        return [], "NONE"
    except Exception:
        return [], "NONE"


def _score_headlines(headlines: list[dict[str, Any]], action: str, scope: str = "STOCK") -> dict[str, Any]:
    """Score real headlines with recency weighting, scope awareness & clear alignment."""
    if not headlines:
        return {
            "pts": 12, "sentiment": "NEUTRAL", "alignment": "NEUTRAL",
            "scope": "NONE", "pos": 0, "neg": 0, "event_risk": False,
            "sent_adj": 0, "items": [],
        }

    scope_mul = 0.5 if scope == "SECTOR" else 1.0
    pos = 0
    neg = 0
    w_pos = 0.0
    w_neg = 0.0
    event_risk = False
    enriched: list[dict[str, Any]] = []
    for h in headlines[:5]:
        title = str(h.get("title") or "")
        w = _headline_recency_weight(h.get("time") or h.get("ts"))
        pm = len(_POS_RE.findall(title))
        nm = len(_NEG_RE.findall(title))
        if pm > nm:
            st = "POS"
            pos += 1
            w_pos += w
        elif nm > pm:
            st = "NEG"
            neg += 1
            w_neg += w
        else:
            st = "NEU"
        tag = str(h.get("tag") or "NEWS")
        if tag in ("RESULTS", "POLICY") and scope == "STOCK":
            event_risk = True
        enriched.append({
            "title": title,
            "source": h.get("source") or "",
            "link": h.get("link") or "",
            "time": h.get("time") or "",
            "tag": tag,
            "scope": scope,
            "sent": st,
        })

    if pos > neg:
        sentiment = "POSITIVE"
    elif neg > pos:
        sentiment = "NEGATIVE"
    else:
        sentiment = "NEUTRAL"

    raw_adj = (min(10.0, w_pos * 4.0) - min(10.0, w_neg * 5.0)) if action == "BUY" else (min(10.0, w_neg * 4.0) - min(10.0, w_pos * 5.0))
    sent_adj = int(round(raw_adj * scope_mul))
    pts = 12 + sent_adj - (2 if event_risk else 0)
    pts = max(0, min(25, pts))

    if (action == "BUY" and sentiment == "POSITIVE") or (action == "SELL" and sentiment == "NEGATIVE"):
        alignment = "ALIGNED"
    elif (action == "BUY" and sentiment == "NEGATIVE") or (action == "SELL" and sentiment == "POSITIVE"):
        alignment = "CONFLICT"
    else:
        alignment = "NEUTRAL"

    return {
        "pts": pts,
        "sentiment": sentiment,
        "alignment": alignment,
        "scope": scope,
        "pos": pos,
        "neg": neg,
        "event_risk": event_risk,
        "sent_adj": sent_adj,
        "items": enriched[:3],
    }


def _technical_score(
    pick: dict[str, Any],
    avg_range: float,
    remaining_room: float,
    t1_gross_pct: float,
) -> tuple[int, int, int, list[str]]:
    """Exact 0-50 Technical Score (no double-counting 50-DMA or 60d volume):
    - Picks v1.0.16 confluence (incl. VWAP/RVOL/15m HTF): 0..40
    - Day range & remaining room vs target: 0..10 (penalties allowed)
    - Entry timing penalty: 0 / -3 / -8
    """
    picks_pts = round(float(pick.get("score") or 0) * 0.40, 1)  # 0..40 exact
    notes: list[str] = []

    if avg_range >= 1.8:
        range_pts = 6
        notes.append(f"Avg daily range {avg_range:.2f}% (good room)")
    elif avg_range >= 1.3:
        range_pts = 4
        notes.append(f"Avg daily range {avg_range:.2f}% (fits target)")
    else:
        range_pts = -6
        notes.append(f"Low daily range {avg_range:.2f}% (hard to hit +{t1_gross_pct:.2f}%)")

    if remaining_room >= t1_gross_pct:
        room_pts = 4
        notes.append(f"~{remaining_room:.2f}% est. room left today")
    elif remaining_room >= t1_gross_pct * 0.6:
        room_pts = 1
    else:
        room_pts = -4
        notes.append(f"Only ~{remaining_room:.2f}% est. range left today")

    timing_pen = -8 if pick["ext_flag"] == "EXTENDED" else (-3 if pick["ext_flag"] == "STRETCHED" else 0)
    total = int(round(max(0.0, min(50.0, picks_pts + range_pts + room_pts + timing_pen))))
    return total, int(round(range_pts + room_pts)), timing_pen, notes


def _build_plan(
    pick: dict[str, Any],
    capital: float,
    risk_budget: float,
    avg_range: float,
    leverage: float,
    target_net_pct: float,
    cost_pct: float,
) -> dict[str, Any]:
    action = pick["action"]
    ltp = float(pick["ltp"])
    entry = float(pick["entry"])
    raw_stop = float(pick["stop"])
    t1_gross_pct = round(target_net_pct + cost_pct, 2)
    t2_gross_pct = round(t1_gross_pct + T2_EXTRA_PCT, 2)

    # Keep SL realistic (0.45% .. 1.20% range; warn if natural swing SL was wider)
    min_risk = entry * 0.0045
    max_risk = entry * 0.0120
    raw_dist = abs(entry - raw_stop)
    wide_sl = raw_dist > entry * 0.0125
    risk_dist = max(min_risk, min(max_risk, raw_dist))

    if action == "BUY":
        stop = round(entry - risk_dist, 2)
        t1 = round(entry * (1.0 + t1_gross_pct / 100.0), 2)
        t2 = round(entry * (1.0 + max(t2_gross_pct / 100.0, (risk_dist * 2.5) / entry)), 2)
    else:
        stop = round(entry + risk_dist, 2)
        t1 = round(entry * (1.0 - t1_gross_pct / 100.0), 2)
        t2 = round(entry * (1.0 - max(t2_gross_pct / 100.0, (risk_dist * 2.5) / entry)), 2)

    sl_pct = round((risk_dist / entry) * 100.0, 2)
    actual_t1_gross = round((abs(t1 - entry) / entry) * 100.0, 2)
    actual_t1_net = round(actual_t1_gross - cost_pct, 2)
    actual_t2_gross = round((abs(t2 - entry) / entry) * 100.0, 2)
    actual_t2_net = round(actual_t2_gross - cost_pct, 2)

    rr_num = round((actual_t1_net / max(sl_pct + cost_pct, 0.1)), 2)

    # Sizing by BOTH max risk budget and buying power (capital * leverage)
    qty_by_risk = int(risk_budget // max(risk_dist, 0.01))
    buying_power = capital * leverage
    qty_by_cap = int(buying_power // max(entry, 1.0))
    cap_limited = qty_by_cap < qty_by_risk
    qty = max(1, min(qty_by_risk, qty_by_cap)) if qty_by_cap >= 1 else 1
    cap_used = round(qty * entry, 0)
    margin_used = round(cap_used / max(leverage, 1.0), 0)

    # Minimum brokerage floor for small capital
    min_chg = 12.0 if leverage > 1.0 else 18.0
    est_charges = round(max(min_chg, cap_used * (cost_pct / 100.0)), 0)
    net_profit_t1 = round(qty * abs(t1 - entry) - est_charges, 0)
    net_profit_t2 = round(qty * abs(t2 - entry) - est_charges, 0)
    max_loss_sl = round(qty * risk_dist + est_charges, 0)

    fo = abs(float(pick.get("from_open") or 0))
    remaining_room_pct = round(max(0.0, avg_range - fo), 2)

    # PDH/PDL path-blocker check
    blocker = None
    pdh = pick.get("pdh")
    pdl = pick.get("pdl")
    if action == "BUY" and pdh:
        pdh_f = float(pdh)
        if entry < pdh_f < t1:
            room_pct = round((pdh_f - entry) / entry * 100.0, 2)
            blocker = f"PDH ₹{pdh_f:.2f} sits at +{room_pct:.2f}% (before T1 +{actual_t1_gross:.2f}%)"
    elif action == "SELL" and pdl:
        pdl_f = float(pdl)
        if t1 < pdl_f < entry:
            room_pct = round((entry - pdl_f) / entry * 100.0, 2)
            blocker = f"PDL ₹{pdl_f:.2f} sits at -{room_pct:.2f}% (before T1 -{actual_t1_gross:.2f}%)"

    return {
        "entry": round(entry, 2),
        "entry_zone": pick["entry_zone"],
        "entry_mode": pick.get("entry_mode") or "MARKET",
        "dist_to_entry_pct": pick.get("dist_to_entry_pct") or 0.0,
        "stop": stop,
        "sl_pct": sl_pct,
        "target1": t1,
        "t1_gross_pct": actual_t1_gross,
        "t1_net_pct": actual_t1_net,
        "target2": t2,
        "t2_gross_pct": actual_t2_gross,
        "t2_net_pct": actual_t2_net,
        "cost_pct": cost_pct,
        "rr_num": rr_num,
        "rr_net": f"1:{rr_num:.2f}",
        "qty": qty,
        "cap_limited": cap_limited,
        "cap_used": cap_used,
        "margin_used": margin_used,
        "est_charges": est_charges,
        "net_profit_t1": net_profit_t1,
        "net_profit_t2": net_profit_t2,
        "max_loss_sl": max_loss_sl,
        "wide_sl": wide_sl,
        "avg_range_pct": avg_range,
        "remaining_room_pct": remaining_room_pct,
        "blocker": blocker,
        "ltp": round(ltp, 2),
    }


def _build_breakdown(
    c: dict[str, Any],
    avg_range: float,
    remaining_room: float,
    fund: dict[str, Any],
    nw: dict[str, Any],
    tech_pts: int,
    room_pts: int,
    timing_pen: int,
    t1_gross_pct: float,
) -> dict[str, Any]:
    """Transparent point-by-point criteria summing cleanly to 50 + 25 + 25 = 100."""
    action = c["action"]
    fo = float(c.get("from_open") or 0)
    disp = float(c.get("disp") or 0)
    st = c.get("struct") or {}
    ob = c.get("ob") or {}
    fvg = c.get("fvg") or {}
    vwap = c.get("vwap")
    rvol = c.get("rvol")
    htf = c.get("htf")

    tech_items = [
        {"label": "Picks v1.0.16 Confluence (×0.40)", "pts": round(float(c.get("score") or 0) * 0.40, 1), "max": 40, "detail": f"Base score {c.get('score')}/100 · move {fo:+.2f}% open (disp {disp:+.2f})"},
        {"label": "Structure (BOS / CHoCH)", "pts": None, "max": None, "detail": f"{st.get('type','–')} {st.get('dir','').upper()} at {st.get('time','–')}" if st else "No recent break"},
        {"label": "Order Block / FVG", "pts": None, "max": None, "detail": (f"OB ₹{ob.get('lo')}–{ob.get('hi')} ({'tested' if ob.get('tested') else 'untested'})" if ob else "No OB") + (f" · FVG {fvg.get('status','')}" if fvg else "")},
        {"label": "VWAP / RVOL / 15m HTF", "pts": None, "max": None, "detail": f"VWAP {'₹'+str(vwap) if vwap is not None else '–'} ({'✓' if c.get('vwap_aligned') else '✗' if c.get('vwap_aligned') is False else '–'}) · RVOL {str(rvol)+'x' if rvol is not None else '–'} · 15m {htf or '–'}"},
        {"label": "Avg Range & Remaining Room", "pts": room_pts, "max": 10, "detail": f"20d avg {avg_range:.2f}% · ~{remaining_room:.2f}% est. room left vs +{t1_gross_pct:.2f}% target"},
        {"label": "Entry Timing Penalty", "pts": timing_pen, "max": 0, "detail": f"{c.get('ext_flag')} · {c.get('ext_reason') or ''}"},
    ]

    if fund.get("source") == "filings":
        fund_items = [{"label": "NSE Quarterly Research Score", "pts": fund["pts"], "max": 25, "detail": f"{fund.get('total')}/100 ({fund.get('grade') or '–'}) scaled ×0.25"}]
        if fund.get("g_pat") is not None:
            fund_items.append({"label": "Profit Growth (YoY)", "pts": None, "max": None, "detail": f"{fund['g_pat']:+.0f}%"})
        if fund.get("g_inc") is not None:
            fund_items.append({"label": "Sales Growth (YoY)", "pts": None, "max": None, "detail": f"{fund['g_inc']:+.0f}%"})
        if fund.get("pe"):
            fund_items.append({"label": "Valuation (P/E vs Sector)", "pts": None, "max": None, "detail": f"{fund['pe']}× vs ~{fund.get('sector_pe') or '–'}×"})
    else:
        mcap = fund.get("mcap_cr")
        a50 = fund.get("above50")
        dlv = fund.get("delivery")
        pe = fund.get("pe")
        vr = fund.get("vol_ratio")
        p50 = (4 if action == "BUY" else -2) if a50 is True else ((4 if action == "SELL" else -2) if a50 is False else 0)
        fund_items = [
            {"label": "F&O Liquidity Baseline", "pts": 9, "max": 9, "detail": "Liquid NSE F&O stock"},
            {"label": "Market Cap Size", "pts": 4 if (mcap and mcap >= 50000) else (2 if (mcap and mcap >= 15000) else 0), "max": 4, "detail": f"₹{mcap:,} cr" if mcap else "MCap pending"},
            {"label": f"50-DMA vs {action}", "pts": p50, "max": 4, "detail": "Above 50-DMA" if a50 is True else ("Below 50-DMA" if a50 is False else "Pending")},
            {"label": "Delivery % Holding", "pts": 3 if (dlv is not None and dlv >= 45) else 0, "max": 3, "detail": f"{dlv:.0f}%" if dlv is not None else "Pending"},
            {"label": "P/E Valuation Check", "pts": (2 if 5 <= pe <= 45 else (-1 if pe > 80 else 0)) if pe else 0, "max": 2, "detail": f"P/E {pe}×" if pe else "Pending"},
            {"label": "Volume vs 60d Avg", "pts": (3 if vr >= 1.3 else (1 if vr >= 1.0 else 0)) if vr is not None else 0, "max": 3, "detail": f"{vr}× normal" if vr is not None else "Pending"},
        ]

    scope_note = " (sector fallback · 0.5× weight)" if nw.get("scope") == "SECTOR" else ""
    news_items = [
        {"label": "Neutral News Baseline", "pts": 12, "max": 12, "detail": "No-news stocks stay neutral"},
        {"label": f"Headline Alignment ({action})", "pts": nw.get("sent_adj", 0), "max": 10, "detail": f"{nw.get('pos',0)} pos · {nw.get('neg',0)} neg → {nw.get('alignment')}{scope_note}"},
        {"label": "Event Risk (Results / Policy)", "pts": -2 if nw.get("event_risk") else 0, "max": 0, "detail": "Stock Results/Policy headline found" if nw.get("event_risk") else "No immediate event tag"},
    ]
    return {
        "tech_total": tech_pts, "tech_max": 50, "tech": tech_items,
        "fund_total": fund["pts"], "fund_max": 25, "fund_source": fund.get("source"), "fund": fund_items,
        "news_total": nw["pts"], "news_max": 25, "news": news_items,
    }


# ---------- Phase 3: Intraday 1% Hit Tracker ----------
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
        data.setdefault("days", {})[today] = {"items": {}}
        _save_tracker(data)
    return {"ok": True, "day": today}


def _update_tracker(items_out: list[dict[str, Any]], raw_map: dict[str, dict[str, Any]], allow_seed: bool) -> dict[str, Any]:
    today = M.now_ist().date().isoformat()
    now_lbl = M.now_ist().strftime("%H:%M")
    now_ts = int(time.time())
    with _TRACKER_LOCK:
        data = _load_tracker()
        day_obj = data.setdefault("days", {}).setdefault(today, {"items": {}})
        items: dict[str, dict[str, Any]] = day_obj.setdefault("items", {})
        changed = False

        if allow_seed and len(items) < 10:
            cands = [x for x in items_out if x["status"] == "READY" or (x["score"] >= 62 and x["ext_flag"] in ("FRESH", "STRETCHED"))]
            for x in cands:
                if len(items) >= 10:
                    break
                k = f"{x['sym']}:{x['action']}"
                if k in items:
                    continue
                p = x["plan"]
                is_lim = p.get("entry_mode") == "LIMIT_PULLBACK"
                items[k] = {
                    "sym": x["sym"], "action": x["action"], "score": x["score"],
                    "status_at_seed": x["status"], "seen_at": now_lbl, "seen_ts": now_ts,
                    "entry": p["entry"], "stop": p["stop"], "target1": p["target1"], "target2": p["target2"],
                    "cost_pct": p["cost_pct"], "t1_net_pct": p["t1_net_pct"], "t2_net_pct": p["t2_net_pct"],
                    "sl_pct": p["sl_pct"], "last_ltp": p["ltp"],
                    "status": "PENDING" if is_lim else "ACTIVE", "net_pct": 0.0,
                }
                changed = True

        for it in items.values():
            st = raw_map.get(it["sym"])
            if not st:
                continue
            ltp = float(st.get("ltp") or 0)
            if ltp <= 0:
                continue
            it["last_ltp"] = round(ltp, 2)
            status = it.get("status", "ACTIVE")
            if status in ("HIT_T2", "HIT_SL"):
                continue
            entry, stop, t1, t2 = float(it["entry"]), float(it["stop"]), float(it["target1"]), float(it["target2"])
            cost_pct = float(it.get("cost_pct") or COST_MIS_PCT)
            is_buy = it["action"] == "BUY"

            if status == "PENDING":
                if (ltp <= entry * 1.001) if is_buy else (ltp >= entry * 0.999):
                    it["status"] = "ACTIVE"
                    status = "ACTIVE"
                    changed = True

            if status in ("ACTIVE", "HIT_T1"):
                gross = ((ltp - entry) / entry * 100.0) if is_buy else ((entry - ltp) / entry * 100.0)
                if is_buy:
                    if ltp >= t2:
                        it["status"], it["net_pct"] = "HIT_T2", round(float(it["t2_net_pct"]), 2)
                        changed = True
                    elif ltp >= t1 and status != "HIT_T1":
                        it["status"], it["net_pct"] = "HIT_T1", round(float(it["t1_net_pct"]), 2)
                        changed = True
                    elif ltp <= stop and status == "ACTIVE":
                        it["status"], it["net_pct"] = "HIT_SL", round(-(float(it["sl_pct"]) + cost_pct), 2)
                        changed = True
                    else:
                        it["net_pct"] = round(gross - cost_pct, 2)
                else:
                    if ltp <= t2:
                        it["status"], it["net_pct"] = "HIT_T2", round(float(it["t2_net_pct"]), 2)
                        changed = True
                    elif ltp <= t1 and status != "HIT_T1":
                        it["status"], it["net_pct"] = "HIT_T1", round(float(it["t1_net_pct"]), 2)
                        changed = True
                    elif ltp >= stop and status == "ACTIVE":
                        it["status"], it["net_pct"] = "HIT_SL", round(-(float(it["sl_pct"]) + cost_pct), 2)
                        changed = True
                    else:
                        it["net_pct"] = round(gross - cost_pct, 2)

        if changed:
            _save_tracker(data)

        item_list = sorted(items.values(), key=lambda x: x.get("seen_ts", 0), reverse=True)
        hit_t1 = sum(1 for x in item_list if x["status"] == "HIT_T1")
        hit_t2 = sum(1 for x in item_list if x["status"] == "HIT_T2")
        hit_sl = sum(1 for x in item_list if x["status"] == "HIT_SL")
        decided = hit_t1 + hit_t2 + hit_sl
        win_rate = round(((hit_t1 + hit_t2) / decided) * 100.0, 1) if decided > 0 else None
        pct_vals = [float(x.get("net_pct") or 0) for x in item_list if x["status"] != "PENDING"]
        avg_net = round(sum(pct_vals) / len(pct_vals), 2) if pct_vals else 0.0
        return {
            "day": today, "items": item_list,
            "stats": {
                "total": len(item_list), "hit_t1": hit_t1, "hit_t2": hit_t2, "hit_sl": hit_sl,
                "active": sum(1 for x in item_list if x["status"] == "ACTIVE"),
                "pending": sum(1 for x in item_list if x["status"] == "PENDING"),
                "win_rate": win_rate, "avg_net_pct": avg_net,
            },
        }


def generate(
    capital: float = 50000.0,
    risk_budget: float = 500.0,
    limit: int = 10,
    leverage: float = 5.0,
    target_net_pct: float = 1.0,
    sort_by: str = "ready",
    force: bool = False,
) -> dict[str, Any]:
    capital = max(5000.0, min(float(capital or 50000.0), 10000000.0))
    risk_budget = max(100.0, min(float(risk_budget or 500.0), 500000.0))
    limit = max(3, min(int(limit or 10), 20))
    leverage = 5.0 if float(leverage or 5.0) >= 2.0 else 1.0
    target_net_pct = round(max(0.5, min(float(target_net_pct or 1.0), 3.0)), 2)
    cost_pct = COST_MIS_PCT if leverage > 1.0 else COST_CNC_PCT
    t1_gross_pct = round(target_net_pct + cost_pct, 2)
    sort_by = (sort_by or "ready").lower()
    if sort_by not in ("ready", "score", "room", "rr", "range"):
        sort_by = "ready"

    ckey = (int(capital), int(risk_budget), limit, leverage, target_net_pct, sort_by)
    if not force:
        cached = _CACHE.get(ckey)
        if cached and (time.time() - cached[0]) < _CACHE_TTL:
            return cached[1]

    pk_data = PK.generate(risk_budget=risk_budget, limit=25, max_cap=capital, leverage=leverage, sort_by="timing")
    snap = F.snapshot(paths=False)
    raw_map = {r["sym"]: r for r in (snap.get("stocks") or []) if r.get("sym")}
    mkt = pk_data.get("market") or M.market_status()
    mkt_open = (str(mkt).lower() == "open") if not isinstance(mkt, dict) else bool(mkt.get("open"))
    now_ist = M.now_ist()
    mins_ist = now_ist.hour * 60 + now_ist.minute
    late_session = mkt_open and mins_ist >= 14 * 60 + 30  # after 14:30 IST

    # Wider pre-screen using timing + score + room estimate before fetching news
    candidates = (pk_data.get("buy_picks") or []) + (pk_data.get("sell_picks") or [])
    ext_rank = {"FRESH": 0, "STRETCHED": 1, "EXTENDED": 2}
    def _pre_key(x: dict[str, Any]) -> tuple[Any, ...]:
        rng = _avg_range_pct(x["sym"], raw_map.get(x["sym"]) or {})
        room_ok = 0 if (rng - abs(float(x.get("from_open") or 0))) >= t1_gross_pct * 0.8 else 1
        return (ext_rank.get(x["ext_flag"], 1), room_ok, -int(x["score"]))
    candidates.sort(key=_pre_key)
    shortlist = candidates[:min(limit + 4, 18)]

    news_map: dict[str, tuple[list[dict[str, Any]], str]] = {}
    if shortlist:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {
                pool.submit(_fetch_stock_news, c["sym"], c.get("name") or c["sym"], c.get("sector") or ""): c["sym"]
                for c in shortlist
            }
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    news_map[sym] = fut.result()
                except Exception:
                    news_map[sym] = ([], "NONE")

    items: list[dict[str, Any]] = []
    for c in shortlist:
        sym = c["sym"]
        r = raw_map.get(sym) or {}
        avg_range = _avg_range_pct(sym, r)
        plan = _build_plan(c, capital, risk_budget, avg_range, leverage, target_net_pct, cost_pct)
        fund = _load_fundamental(sym, float(c["ltp"]), c["action"])
        tech_pts, room_pts, timing_pen, tech_extra = _technical_score(c, avg_range, plan["remaining_room_pct"], t1_gross_pct)
        hl_list, hl_scope = news_map.get(sym) or ([], "NONE")
        nw = _score_headlines(hl_list, c["action"], hl_scope)

        total_score = max(0, min(100, int(tech_pts + fund["pts"] + nw["pts"])))
        news_conflict = (nw["alignment"] == "CONFLICT") and (nw["scope"] == "STOCK")

        if c["ext_flag"] == "EXTENDED":
            status = "LATE"
        elif news_conflict:
            status = "WATCH"
        elif (
            c["ext_flag"] == "FRESH"
            and total_score >= 60
            and avg_range >= 1.25
            and plan["remaining_room_pct"] >= t1_gross_pct * 0.75
            and not nw["event_risk"]
        ):
            status = "READY"
        else:
            status = "WATCH"

        cautions = list(c.get("cautions") or [])
        if plan["blocker"]:
            cautions.insert(0, plan["blocker"])
        if plan["remaining_room_pct"] < t1_gross_pct:
            cautions.insert(0, f"Only ~{plan['remaining_room_pct']:.2f}% est. room left of {avg_range:.2f}% avg range")
        if avg_range < 1.25:
            cautions.insert(0, f"Low volatility ({avg_range:.2f}% avg day range)")
        if plan["wide_sl"]:
            cautions.insert(0, "Natural swing SL was >1.25% — capped to 1.20%; confirm on 5m chart")
        if news_conflict:
            cautions.insert(0, f"Stock news ({nw['sentiment']}) conflicts with {c['action']} signal")
        if nw["event_risk"]:
            cautions.append("Recent Results/Policy headline — expect intraday whipsaws")
        if late_session:
            cautions.append("Late session (>14:30 IST) — limited time left before square-off")

        if status == "READY":
            next_step = (
                f"Confirm {'bullish' if c['action']=='BUY' else 'bearish'} 5m candle near {plan['entry_zone']}. "
                f"Place SL ₹{plan['stop']:.2f} (-{plan['sl_pct']:.2f}%) & T1 ₹{plan['target1']:.2f} (+{target_net_pct:.2f}% net est.)."
            )
        elif status == "LATE":
            next_step = f"Already moved {c['from_open']:+.2f}% from open. Do NOT chase — wait for pullback near {plan['entry_zone']} or skip."
        elif news_conflict:
            next_step = f"Stock news conflicts with {c['action']}. Wait for clean confirmation or pick a READY stock."
        else:
            next_step = f"Keep on watchlist. Trigger only on volume confirmation near {plan['entry_zone']} with SL ₹{plan['stop']:.2f}."

        breakdown = _build_breakdown(c, avg_range, plan["remaining_room_pct"], fund, nw, tech_pts, room_pts, timing_pen, t1_gross_pct)

        items.append({
            "sym": sym,
            "name": c.get("name") or sym,
            "sector": c.get("sector") or "OTHERS",
            "action": c["action"],
            "setup_type": c["setup_type"],
            "status": status,
            "ext_flag": c["ext_flag"],
            "score": total_score,
            "tech_pts": tech_pts,
            "fund_pts": fund["pts"],
            "news_pts": nw["pts"],
            "score_breakdown": breakdown,
            "ltp": plan["ltp"],
            "pct": c["pct"],
            "from_open": c["from_open"],
            "disp": c["disp"],
            "vwap": c.get("vwap"),
            "vwap_aligned": c.get("vwap_aligned"),
            "rvol": c.get("rvol"),
            "htf": c.get("htf"),
            "htf_aligned": c.get("htf_aligned"),
            "plan": plan,
            "fundamental": fund,
            "news": nw,
            "reasons": (list(c.get("reasons") or []) + tech_extra)[:5],
            "cautions": cautions[:4],
            "next_step": next_step,
            "live": bool(r.get("live")),
        })

    st_rank = {"READY": 0, "WATCH": 1, "LATE": 2}
    if sort_by == "score":
        items.sort(key=lambda x: (-x["score"], st_rank.get(x["status"], 1)))
    elif sort_by == "room":
        items.sort(key=lambda x: (-x["plan"]["remaining_room_pct"], -x["score"]))
    elif sort_by == "rr":
        items.sort(key=lambda x: (-x["plan"]["rr_num"], -x["score"]))
    elif sort_by == "range":
        items.sort(key=lambda x: (-x["plan"]["avg_range_pct"], -x["score"]))
    else:
        items.sort(key=lambda x: (st_rank.get(x["status"], 1), -x["score"]))

    items = items[:limit]
    tracker = _update_tracker(items, raw_map, allow_seed=len(raw_map) >= 20)

    feed_source = pk_data.get("feed_source") or "yahoo"
    broker_count = int(pk_data.get("broker_count") or 0)
    ready_items = [x for x in items if x["status"] == "READY"]
    out = {
        "time": pk_data.get("time"),
        "ist_time": pk_data.get("ist_time"),
        "market": mkt,
        "market_open": mkt_open,
        "late_session": late_session,
        "bias": pk_data.get("bias"),
        "bias_note": pk_data.get("bias_note"),
        "nifty": pk_data.get("nifty"),
        "capital": round(capital, 0),
        "risk_budget": round(risk_budget, 0),
        "leverage": leverage,
        "target_net_pct": target_net_pct,
        "cost_pct": cost_pct,
        "t1_gross_pct": t1_gross_pct,
        "sort_by": sort_by,
        "feed_source": feed_source,
        "broker_count": broker_count,
        "live_feed": feed_source == "broker",
        "ready_count": len(ready_items),
        "buy_count": sum(1 for x in items if x["action"] == "BUY"),
        "sell_count": sum(1 for x in items if x["action"] == "SELL"),
        "avg_range_pct": round(sum(x["plan"]["avg_range_pct"] for x in items) / len(items), 2) if items else 0.0,
        "total_scanned": (pk_data.get("breadth") or {}).get("total", 0),
        "sectors_list": sorted({x["sector"] for x in items}),
        "best_ready": ready_items[:3],
        "tracker": tracker,
        "items": items,
        "disclaimer": (
            f"Target 1 aims for +{target_net_pct:.2f}% NET (+{t1_gross_pct:.2f}% gross assuming ~{cost_pct:.2f}% "
            f"{'MIS' if leverage > 1 else 'CNC'} charges with min brokerage floor). "
            "No scanner can guarantee daily profit. Rule-based educational tool — NOT SEBI-registered advice."
        ),
    }
    _CACHE[ckey] = (time.time(), out)
    return out
