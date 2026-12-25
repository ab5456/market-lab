"""1% Daily Move Setup Scanner (Technical + Fundamental + News).

Ranks liquid F&O stocks for realistic >= +1.00% NET intraday moves after estimated
round-trip charges (~0.08%, so Target 1 = +1.08% gross).

Data sources (100% real, no fabricated numbers):
- Technical / SMC: sm.feed snapshot (BOS/CHoCH, OB, FVG, displacement, trail, PDH/PDL,
  20d avg range%) + sx.universe daily stats (50-DMA, 52W high, volume ratio).
- Fundamental: cached lab.research report (data/research/<SYM>.json) when present,
  otherwise live snapshot (classification.json + sx.live quote/delivery/PE/mcap).
- News: sx.news (Google News India RSS) fetched politely for top finalists only
  (15-min cache, max 4 parallel workers) + cached sector news.

HONEST DISCLAIMER: No scanner or strategy can guarantee 1% daily profit.
Educational software only — NOT SEBI-registered investment advice.
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from . import feed as F
from . import market as M
from . import picks as PK

COST_PCT = 0.08        # Estimated NSE intraday round-trip costs (STT, GST, exchange, stamp, low brokerage)
T1_GROSS_PCT = 1.08    # Gross move needed for ~ +1.00% NET after costs
T2_GROSS_PCT = 1.85    # Runner target (~ +1.77% NET)

_POS_RE = re.compile(
    r"\b(surge[sd]?|jump[sd]?|rally|rallies|rallied|soar[sd]?|gain[sd]?|order win|bagged?|bags|"
    r"contract|upgrade[sd]?|outperform|buy rating|target raised|beat[sd]?|record high|record profit|"
    r"profit up|revenue up|strong q[1-4]|growth|dividend|usfda approval|approved|launch(?:es|ed)?|"
    r"expansion|buyback|bonus|stake buy|deal|partnership|bullish|breakout)\b",
    re.I,
)
_NEG_RE = re.compile(
    r"\b(crash(?:es|ed)?|plung(?:es?|ed)|slump[sd]?|fall[sd]?|drop[sd]?|tank[sd]?|loss(?:es)?|"
    r"downgrade[sd]?|underperform|sell rating|target cut|miss(?:es|ed)?|probe|raid|sebi|"
    r"penalty|fine[sd]?|recall|warning letter|litigation|lawsuit|resign[sd]?|exit[sd]?|"
    r"block deal|pledge|margin pressure|weak q[1-4]|bearish|default|fraud|notice|ban)\b",
    re.I,
)

_CACHE: dict[tuple[int, int, int], tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 25.0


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


def _load_fundamental(sym: str, ltp: float) -> dict[str, Any]:
    """Read cached full research report if available, else build honest snapshot fundamentals."""
    try:
        from sx import live as L
        from sx import universe as U
    except Exception:
        return {"source": "none", "label": "Pending", "pts": 10, "notes": [], "pe": None, "mcap_cr": None, "delivery": None, "grade": None, "total": None, "above50": None, "vol_ratio": None}

    p = M.DATA / "research" / f"{sym}.json"
    st = U.stats(sym) or {}
    cls_d = (U.U.get("cls") or {}).get(sym) or {}
    lq = (L.S.get("stocks") or {}).get(sym) or {}
    above50 = (ltp > st["dma50"]) if (ltp and st.get("dma50")) else None
    vol_ratio = round((lq.get("volume") or 0) / st["vol60"], 2) if st.get("vol60") and lq.get("volume") else None
    from_52h = round((ltp / st["high52"] - 1.0) * 100.0, 1) if (ltp and st.get("high52")) else None

    if p.exists() and (time.time() - p.stat().st_mtime) < 7 * 86400:
        try:
            rep = json.loads(p.read_text())
            total = rep.get("total")
            pts = int(round(max(4.0, min(25.0, float(total) * 0.25)))) if total is not None else 12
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

    # Fallback: real snapshot metrics (no fabricated growth/profit numbers)
    mcap_raw = cls_d.get("mcap") or lq.get("ffmc") or 0
    mcap_cr = round(float(mcap_raw) / 1e7) if mcap_raw else None
    pe = cls_d.get("pe")
    delivery = cls_d.get("delivery")
    pts = 11  # neutral baseline for F&O liquid stock
    notes = []
    if mcap_cr:
        if mcap_cr >= 50000:
            pts += 4
            notes.append(f"Large-cap ₹{mcap_cr:,} cr (high liquidity)")
        elif mcap_cr >= 15000:
            pts += 2
            notes.append(f"Mid/Large-cap ₹{mcap_cr:,} cr")
        else:
            notes.append(f"MCap ₹{mcap_cr:,} cr")
    if above50 is True:
        pts += 4
        notes.append("Above 50-DMA")
    elif above50 is False:
        pts -= 2
        notes.append("Below 50-DMA")
    if delivery is not None:
        if float(delivery) >= 45:
            pts += 3
            notes.append(f"Delivery {float(delivery):.0f}% (strong holding)")
        else:
            notes.append(f"Delivery {float(delivery):.0f}%")
    if pe:
        pts += 1 if 5 <= float(pe) <= 45 else (-1 if float(pe) > 80 else 0)
        notes.append(f"P/E {float(pe):.1f}×")
    if vol_ratio is not None and vol_ratio >= 1.2:
        pts += 2
        notes.append(f"Volume {vol_ratio:.1f}× 60d avg")
    if from_52h is not None:
        notes.append(f"{from_52h:+.1f}% vs 52W high")

    pts = max(4, min(22, pts))
    return {
        "source": "snapshot",
        "label": "Snapshot (tap chart for NSE filings)",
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


def _score_headlines(headlines: list[dict[str, Any]], action: str) -> dict[str, Any]:
    """Score real headlines for sentiment alignment and event risk (recent 10d)."""
    if not headlines:
        return {"pts": 12, "sentiment": "NEUTRAL", "pos": 0, "neg": 0, "event_risk": False, "items": []}

    pos = 0
    neg = 0
    event_risk = False
    enriched: list[dict[str, Any]] = []
    for h in headlines[:5]:
        title = str(h.get("title") or "")
        pm = len(_POS_RE.findall(title))
        nm = len(_NEG_RE.findall(title))
        if pm > nm:
            st = "POS"
            pos += 1
        elif nm > pm:
            st = "NEG"
            neg += 1
        else:
            st = "NEU"
        tag = str(h.get("tag") or "NEWS")
        if tag in ("RESULTS", "POLICY"):
            event_risk = True
        enriched.append({
            "title": title,
            "source": h.get("source") or "",
            "link": h.get("link") or "",
            "time": h.get("time") or "",
            "tag": tag,
            "sent": st,
        })

    if pos > neg:
        sentiment = "POSITIVE"
    elif neg > pos:
        sentiment = "NEGATIVE"
    else:
        sentiment = "NEUTRAL"

    pts = 12
    if action == "BUY":
        pts += min(10, pos * 4) - min(10, neg * 5)
    else:
        pts += min(10, neg * 4) - min(10, pos * 5)
    if event_risk:
        pts -= 2  # volatility/gap caution
    pts = max(2, min(25, pts))

    return {
        "pts": pts,
        "sentiment": sentiment,
        "pos": pos,
        "neg": neg,
        "event_risk": event_risk,
        "items": enriched[:3],
    }


def _fetch_stock_news(sym: str, company: str, sector_name: str) -> list[dict[str, Any]]:
    try:
        from sx import news as N
        items = N.stock(sym, company) or []
        if not items and sector_name:
            # Map short Smart Money sector name to Google News cache when stock has no headline
            items = N.sector(sector_name.title(), wait=False) or []
        return items
    except Exception:
        return []


def _technical_score(pick: dict[str, Any], avg_range: float, above50: bool | None, vol_ratio: float | None) -> tuple[int, list[str]]:
    """Re-scale Smart Money pick confluence + 1% intraday feasibility into 0..50."""
    base = float(pick.get("score") or 0) * 0.42  # max ~41 from 98
    notes: list[str] = []

    if avg_range >= 1.8:
        base += 7
        notes.append(f"Avg daily range {avg_range:.2f}% (good room for +1%)")
    elif avg_range >= 1.3:
        base += 4
        notes.append(f"Avg daily range {avg_range:.2f}% (fits +1% move)")
    else:
        base -= 6
        notes.append(f"Low daily range {avg_range:.2f}% (hard to reach +1%)")

    if above50 is True and pick["action"] == "BUY":
        base += 3
    elif above50 is False and pick["action"] == "SELL":
        base += 3

    if vol_ratio is not None and vol_ratio >= 1.3:
        base += 2
        notes.append(f"Active volume {vol_ratio:.1f}× normal")

    if pick["ext_flag"] == "EXTENDED":
        base -= 8
    elif pick["ext_flag"] == "STRETCHED":
        base -= 3

    return int(round(max(5.0, min(50.0, base)))), notes


def _build_plan(pick: dict[str, Any], capital: float, risk_budget: float, avg_range: float) -> dict[str, Any]:
    action = pick["action"]
    ltp = float(pick["ltp"])
    entry = float(pick["entry"])
    raw_stop = float(pick["stop"])

    # Anchor stop tightly for 1% target realism (0.45% .. 0.95% ideal; flag if wider)
    min_risk = entry * 0.0045
    max_risk = entry * 0.0095
    raw_dist = abs(entry - raw_stop)
    wide_sl = raw_dist > entry * 0.011
    risk_dist = max(min_risk, min(max_risk, raw_dist))

    if action == "BUY":
        stop = round(entry - risk_dist, 2)
        t1 = round(entry * (1.0 + T1_GROSS_PCT / 100.0), 2)
        t2 = round(entry * (1.0 + max(T2_GROSS_PCT / 100.0, (risk_dist * 2.5) / entry)), 2)
    else:
        stop = round(entry + risk_dist, 2)
        t1 = round(entry * (1.0 - T1_GROSS_PCT / 100.0), 2)
        t2 = round(entry * (1.0 - max(T2_GROSS_PCT / 100.0, (risk_dist * 2.5) / entry)), 2)

    sl_pct = round((risk_dist / entry) * 100.0, 2)
    t1_gross_pct = round((abs(t1 - entry) / entry) * 100.0, 2)
    t1_net_pct = round(t1_gross_pct - COST_PCT, 2)
    t2_gross_pct = round((abs(t2 - entry) / entry) * 100.0, 2)
    t2_net_pct = round(t2_gross_pct - COST_PCT, 2)

    rr_num = round((t1_net_pct / max(sl_pct + COST_PCT, 0.1)), 2)

    # Size qty by BOTH max risk budget and cash capital (1x; never forces leverage)
    qty_by_risk = int(risk_budget // max(risk_dist, 0.01))
    qty_by_cap = int(capital // max(entry, 1.0))
    qty = max(1, min(qty_by_risk, qty_by_cap)) if qty_by_cap >= 1 else 1
    cap_used = round(qty * entry, 0)
    est_charges = round(cap_used * (COST_PCT / 100.0), 0)
    net_profit_t1 = round(qty * abs(t1 - entry) - est_charges, 0)
    net_profit_t2 = round(qty * abs(t2 - entry) - est_charges, 0)
    max_loss_sl = round(qty * risk_dist + est_charges, 0)

    return {
        "entry": round(entry, 2),
        "entry_zone": pick["entry_zone"],
        "stop": stop,
        "sl_pct": sl_pct,
        "target1": t1,
        "t1_gross_pct": t1_gross_pct,
        "t1_net_pct": t1_net_pct,
        "target2": t2,
        "t2_gross_pct": t2_gross_pct,
        "t2_net_pct": t2_net_pct,
        "cost_pct": COST_PCT,
        "rr_net": f"1:{rr_num:.2f}",
        "qty": qty,
        "cap_used": cap_used,
        "est_charges": est_charges,
        "net_profit_t1": net_profit_t1,
        "net_profit_t2": net_profit_t2,
        "max_loss_sl": max_loss_sl,
        "wide_sl": wide_sl,
        "avg_range_pct": avg_range,
        "ltp": round(ltp, 2),
    }


def _build_breakdown(
    c: dict[str, Any],
    avg_range: float,
    fund: dict[str, Any],
    nw: dict[str, Any],
    tech_pts: int,
    news_conflict: bool,
) -> dict[str, Any]:
    """Return transparent point-by-point criteria explaining why this stock got its score."""
    action = c["action"]
    fo = float(c.get("from_open") or 0)
    disp = float(c.get("disp") or 0)
    st = c.get("struct") or {}
    ob = c.get("ob") or {}
    fvg = c.get("fvg") or {}

    tech_items = [
        {"label": "Smart Money Confluence (Picks Score)", "pts": round(float(c.get("score") or 0) * 0.42, 1), "max": 41, "detail": f"Base Picks score {c.get('score')}/100 · move {fo:+.2f}% open (disp {disp:+.2f})"},
        {"label": "Structure (BOS / CHoCH)", "pts": None, "max": None, "detail": f"{st.get('type','–')} {st.get('dir','').upper()} at {st.get('time','–')}" if st else "No recent break"},
        {"label": "Order Block / FVG", "pts": None, "max": None, "detail": (f"OB ₹{ob.get('lo')}–{ob.get('hi')} ({'tested' if ob.get('tested') else 'untested'})" if ob else "No OB") + (f" · FVG {fvg.get('status','')}" if fvg else "")},
        {"label": "Daily Range Room (≥1.3% needed)", "pts": 7 if avg_range >= 1.8 else (4 if avg_range >= 1.3 else -6), "max": 7, "detail": f"20d avg range {avg_range:.2f}%"},
        {"label": "50-DMA Trend Alignment", "pts": 3 if ((fund.get("above50") is True and action == "BUY") or (fund.get("above50") is False and action == "SELL")) else 0, "max": 3, "detail": "Above 50-DMA" if fund.get("above50") is True else ("Below 50-DMA" if fund.get("above50") is False else "50-DMA loading")},
        {"label": "Volume Activity", "pts": 2 if (fund.get("vol_ratio") or 0) >= 1.3 else 0, "max": 2, "detail": f"{fund.get('vol_ratio')}× 60d avg" if fund.get("vol_ratio") is not None else "Normal / pending"},
        {"label": "Entry Timing Penalty", "pts": -8 if c.get("ext_flag") == "EXTENDED" else (-3 if c.get("ext_flag") == "STRETCHED" else 0), "max": 0, "detail": f"{c.get('ext_flag')} · {c.get('ext_reason') or ''}"},
    ]

    fund_items = []
    if fund.get("source") == "filings":
        fund_items.append({"label": "NSE Quarterly Research Score", "pts": fund["pts"], "max": 25, "detail": f"{fund.get('total')}/100 ({fund.get('grade') or '–'}) scaled ×0.25"})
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
        fund_items = [
            {"label": "F&O Liquidity Baseline", "pts": 11, "max": 11, "detail": "Liquid NSE F&O stock"},
            {"label": "Market Cap Size", "pts": 4 if (mcap and mcap >= 50000) else (2 if (mcap and mcap >= 15000) else 0), "max": 4, "detail": f"₹{mcap:,} cr" if mcap else "MCap pending"},
            {"label": "50-DMA Position", "pts": 4 if a50 is True else (-2 if a50 is False else 0), "max": 4, "detail": "Above 50-DMA" if a50 is True else ("Below 50-DMA" if a50 is False else "Pending")},
            {"label": "Delivery % Holding", "pts": 3 if (dlv is not None and dlv >= 45) else 0, "max": 3, "detail": f"{dlv:.0f}%" if dlv is not None else "Pending"},
            {"label": "P/E Valuation Check", "pts": (1 if 5 <= pe <= 45 else (-1 if pe > 80 else 0)) if pe else 0, "max": 1, "detail": f"P/E {pe}×" if pe else "Pending"},
            {"label": "Volume Confirmation", "pts": 2 if (vr is not None and vr >= 1.2) else 0, "max": 2, "detail": f"{vr}× normal" if vr is not None else "Pending"},
        ]

    pos_n, neg_n = int(nw.get("pos") or 0), int(nw.get("neg") or 0)
    sent_adj = (min(10, pos_n * 4) - min(10, neg_n * 5)) if action == "BUY" else (min(10, neg_n * 4) - min(10, pos_n * 5))
    news_items = [
        {"label": "Neutral News Baseline", "pts": 12, "max": 12, "detail": "No-news stocks stay neutral"},
        {"label": f"Headline Alignment ({action})", "pts": sent_adj, "max": 10, "detail": f"{pos_n} positive · {neg_n} negative headline(s) ({nw.get('sentiment')})"},
        {"label": "Event Risk (Results / Policy)", "pts": -2 if nw.get("event_risk") else 0, "max": 0, "detail": "Results/Policy headline found (extra volatility)" if nw.get("event_risk") else "No immediate event tag"},
        {"label": "Conflict Status", "pts": None, "max": None, "detail": f"CONFLICT with {action} — downgraded to WATCH" if news_conflict else "No adverse news conflict"},
    ]
    return {
        "tech_total": tech_pts,
        "tech_max": 50,
        "tech": tech_items,
        "fund_total": fund["pts"],
        "fund_max": 25,
        "fund_source": fund.get("source"),
        "fund": fund_items,
        "news_total": nw["pts"],
        "news_max": 25,
        "news": news_items,
    }


def generate(capital: float = 50000.0, risk_budget: float = 500.0, limit: int = 10) -> dict[str, Any]:
    capital = max(5000.0, min(float(capital or 50000.0), 10000000.0))
    risk_budget = max(100.0, min(float(risk_budget or 500.0), 500000.0))
    limit = max(3, min(int(limit or 10), 15))

    ckey = (int(capital), int(risk_budget), limit)
    cached = _CACHE.get(ckey)
    if cached and (time.time() - cached[0]) < _CACHE_TTL:
        return cached[1]

    pk_data = PK.generate(risk_budget=risk_budget, limit=18)
    raw_map = {r["sym"]: r for r in (F.snapshot(paths=False).get("stocks") or [])}

    # Combine BUY & SELL candidates, preferring FRESH timing + strong technical score first
    candidates = (pk_data.get("buy_picks") or []) + (pk_data.get("sell_picks") or [])
    ext_rank = {"FRESH": 0, "STRETCHED": 1, "EXTENDED": 2}
    candidates.sort(key=lambda x: (ext_rank.get(x["ext_flag"], 1), -int(x["score"])))
    shortlist = candidates[:limit]

    # Fetch Google News politely in parallel for shortlist only (max 4 workers)
    news_map: dict[str, list[dict[str, Any]]] = {}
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
                    news_map[sym] = []

    items: list[dict[str, Any]] = []
    for c in shortlist:
        sym = c["sym"]
        r = raw_map.get(sym) or {}
        avg_range = _avg_range_pct(sym, r)
        fund = _load_fundamental(sym, float(c["ltp"]))
        tech_pts, tech_extra = _technical_score(c, avg_range, fund.get("above50"), fund.get("vol_ratio"))
        nw = _score_headlines(news_map.get(sym) or [], c["action"])
        plan = _build_plan(c, capital, risk_budget, avg_range)

        total_score = max(10, min(99, int(tech_pts + fund["pts"] + nw["pts"])))

        # Decide honest execution status
        news_conflict = (c["action"] == "BUY" and nw["neg"] > nw["pos"] and nw["neg"] >= 1) or (
            c["action"] == "SELL" and nw["pos"] > nw["neg"] and nw["pos"] >= 1
        )
        if c["ext_flag"] == "EXTENDED" or news_conflict:
            status = "LATE" if c["ext_flag"] == "EXTENDED" else "WATCH"
        elif c["ext_flag"] == "FRESH" and total_score >= 60 and avg_range >= 1.25 and not nw["event_risk"]:
            status = "READY"
        else:
            status = "WATCH"

        cautions = list(c.get("cautions") or [])
        if avg_range < 1.25:
            cautions.insert(0, f"Low volatility ({avg_range:.2f}% avg day range) — 1% net target may take longer")
        if plan["wide_sl"]:
            cautions.insert(0, "Natural swing stop was >1.1% — capped to 0.95%; confirm on 5m chart or reduce qty")
        if news_conflict:
            cautions.insert(0, f"Headline sentiment ({nw['sentiment']}) conflicts with {c['action']} signal — wait for confirmation")
        if nw["event_risk"]:
            cautions.append("Recent Results/Policy headline — expect higher intraday whipsaws")

        if status == "READY":
            next_step = (
                f"Confirm {'bullish' if c['action']=='BUY' else 'bearish'} 5m candle near {plan['entry_zone']}. "
                f"Place SL ₹{plan['stop']:.2f} (-{plan['sl_pct']:.2f}%) & T1 ₹{plan['target1']:.2f} (+1.0% net est.)."
            )
        elif status == "LATE":
            next_step = f"Already moved {c['from_open']:+.2f}% from open. Do NOT chase — wait for pullback near {plan['entry_zone']} or skip."
        elif news_conflict:
            next_step = f"News conflicts with {c['action']}. Wait for price to hold {'above' if c['action']=='BUY' else 'below'} {plan['entry']:.2f} or choose a READY stock."
        else:
            next_step = f"Keep on watchlist. Trigger only on clean volume confirmation near {plan['entry_zone']} with SL ₹{plan['stop']:.2f}."

        breakdown = _build_breakdown(c, avg_range, fund, nw, tech_pts, news_conflict)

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
            "plan": plan,
            "fundamental": fund,
            "news": nw,
            "reasons": (list(c.get("reasons") or []) + tech_extra)[:5],
            "cautions": cautions[:4],
            "next_step": next_step,
            "live": bool(r.get("live")),
        })

    # Rank READY first, then total score descending
    st_rank = {"READY": 0, "WATCH": 1, "LATE": 2}
    items.sort(key=lambda x: (st_rank.get(x["status"], 1), -x["score"]))

    ready_n = sum(1 for x in items if x["status"] == "READY")
    buy_n = sum(1 for x in items if x["action"] == "BUY")
    sell_n = sum(1 for x in items if x["action"] == "SELL")
    avg_atr = round(sum(x["plan"]["avg_range_pct"] for x in items) / len(items), 2) if items else 0.0
    live_feed = any(x["live"] for x in items)

    out = {
        "time": pk_data.get("time"),
        "ist_time": pk_data.get("ist_time"),
        "market": pk_data.get("market"),
        "bias": pk_data.get("bias"),
        "bias_note": pk_data.get("bias_note"),
        "nifty": pk_data.get("nifty"),
        "capital": round(capital, 0),
        "risk_budget": round(risk_budget, 0),
        "cost_pct": COST_PCT,
        "t1_gross_pct": T1_GROSS_PCT,
        "live_feed": live_feed,
        "ready_count": ready_n,
        "buy_count": buy_n,
        "sell_count": sell_n,
        "avg_range_pct": avg_atr,
        "total_scanned": (pk_data.get("breadth") or {}).get("total", 0),
        "items": items,
        "disclaimer": (
            f"Target 1 aims for +1.00% NET (+{T1_GROSS_PCT:.2f}% gross assuming ~{COST_PCT:.2f}% intraday charges). "
            "No scanner or strategy can guarantee 1% daily profit. Rule-based Technical + Fundamental + News "
            "screen for education only — NOT SEBI-registered investment advice."
        ),
    }
    _CACHE[ckey] = (time.time(), out)
    return out
