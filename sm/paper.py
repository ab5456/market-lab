"""Real-time Paper Trading Simulator (Equity + NIFTY/BANKNIFTY Options).

Persisted locally in data/paper_trades.json. Evaluates open positions against
live market prices (broker WebSocket ticks when connected, else Yahoo/NSE)
and auto-triggers Stop-Loss / Target 1 exits with estimated charges deducted.

100% simulated — NEVER places real broker orders.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any

from . import feed as F
from . import market as M
from . import options as OPT

FILE = M.DATA / "paper_trades.json"
LOCK = threading.Lock()
DEFAULT_CAPITAL = 100000.0
EQ_COST_PCT = 0.08
OPT_LOT_COST = 55.0


def _default_state() -> dict[str, Any]:
    return {"starting_capital": DEFAULT_CAPITAL, "positions": [], "closed": [], "events": []}


def _load() -> dict[str, Any]:
    if FILE.exists():
        try:
            d = json.loads(FILE.read_text())
            if isinstance(d, dict):
                d.setdefault("starting_capital", DEFAULT_CAPITAL)
                d.setdefault("positions", [])
                d.setdefault("closed", [])
                d.setdefault("events", [])
                return d
        except Exception:
            pass
    return _default_state()


def _save(d: dict[str, Any]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(FILE)


def _charges(pos: dict[str, Any], exit_price: float) -> float:
    if pos.get("kind") == "OPTION":
        lot = OPT.INDEX_CFG.get(pos.get("sym", "NIFTY"), {}).get("lot_size", 65)
        lots = max(1, int(round(int(pos.get("qty") or lot) / max(lot, 1))))
        return round(lots * OPT_LOT_COST, 2)
    turnover_val = float(pos.get("qty") or 1) * max(float(pos.get("entry") or exit_price), float(exit_price))
    return round(turnover_val * (EQ_COST_PCT / 100.0), 2)


def _live_price(pos: dict[str, Any], eq_map: dict[str, dict[str, Any]], opt_chains: dict[str, dict[str, Any]]) -> tuple[float | None, str]:
    if pos.get("kind") == "OPTION":
        sym = pos.get("sym", "NIFTY").upper()
        if sym not in opt_chains:
            try:
                opt_chains[sym] = OPT.get_chain(sym)
            except Exception:
                opt_chains[sym] = {}
        ch = opt_chains.get(sym) or {}
        strike = int(pos.get("strike") or 0)
        otype = str(pos.get("opt_type") or "CE").lower()
        for row in (ch.get("chain") or []):
            if int(row.get("strike") or 0) == strike:
                leg = row.get(otype) or {}
                ltp = leg.get("ltp")
                if ltp is not None:
                    return float(ltp), ch.get("source") or "model"
        return None, ch.get("source") or "model"

    sym = str(pos.get("sym") or "").upper()
    row = eq_map.get(sym)
    if row and row.get("ltp"):
        return float(row["ltp"]), "live_broker" if row.get("live") else "yahoo"
    try:
        q = F.quote(sym)
        if q and q.get("ltp"):
            return float(q["ltp"]), "live_broker" if q.get("live") else "yahoo"
    except Exception:
        pass
    return None, "unavailable"


def _pnl(side: str, entry: float, cur: float, qty: int) -> float:
    return (cur - entry) * qty if side.upper() == "BUY" else (entry - cur) * qty


def _close_pos(st: dict[str, Any], pos: dict[str, Any], exit_px: float, reason: str, src: str) -> dict[str, Any]:
    gross = _pnl(pos["side"], float(pos["entry"]), exit_px, int(pos["qty"]))
    chg = _charges(pos, exit_px)
    net = round(gross - chg, 2)
    pct = round(((exit_px - pos["entry"]) / max(pos["entry"], 0.01) * 100.0) * (1 if pos["side"] == "BUY" else -1), 2)
    closed = {
        **pos,
        "exit": round(exit_px, 2),
        "closed_at": M.now_ist().strftime("%d %b %H:%M IST"),
        "closed_ts": int(time.time()),
        "reason": reason,
        "exit_src": src,
        "gross_pnl": round(gross, 2),
        "charges": chg,
        "net_pnl": net,
        "pnl_pct": pct,
    }
    st["closed"].insert(0, closed)
    st["closed"] = st["closed"][:100]
    ev_txt = f"{reason}: {pos.get('label') or pos['sym']} @ ₹{exit_px:.2f} ({'₹+' if net >= 0 else '₹'}{net:.0f} net)"
    st["events"].insert(0, {"time": M.now_ist().strftime("%H:%M IST"), "text": ev_txt, "ok": net >= 0})
    st["events"] = st["events"][:20]
    return closed


def place_order(body: dict[str, Any]) -> dict[str, Any]:
    kind = str(body.get("kind") or "EQUITY").upper()
    sym = str(body.get("sym") or "").strip().upper()
    if not sym:
        raise ValueError("Symbol is required.")
    side = str(body.get("side") or "BUY").upper()
    if side not in ("BUY", "SELL"):
        side = "BUY"
    qty = max(1, int(float(body.get("qty") or 1)))
    entry = float(body.get("entry") or 0)
    if entry <= 0:
        # Resolve live price automatically when user doesn't type one
        eq_map = {r["sym"]: r for r in (F.snapshot(paths=False).get("stocks") or [])}
        opt_chains: dict[str, dict[str, Any]] = {}
        probe = {"kind": kind, "sym": sym, "strike": int(body.get("strike") or 0), "opt_type": str(body.get("opt_type") or "CE").upper()}
        lp, _ = _live_price(probe, eq_map, opt_chains)
        if not lp or lp <= 0:
            raise ValueError(f"Could not fetch live price for {sym}.")
        entry = round(lp, 2)

    stop = float(body.get("stop") or 0) or None
    target1 = float(body.get("target1") or 0) or None
    target2 = float(body.get("target2") or 0) or None
    strike = int(body.get("strike") or 0) if kind == "OPTION" else None
    opt_type = str(body.get("opt_type") or "CE").upper() if kind == "OPTION" else None

    label = str(body.get("label") or (f"{sym} {strike} {opt_type}" if kind == "OPTION" else f"{sym} {side}"))[:48]
    pos = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "sym": sym,
        "strike": strike,
        "opt_type": opt_type,
        "side": side,
        "qty": qty,
        "entry": round(entry, 2),
        "ltp": round(entry, 2),
        "stop": round(stop, 2) if stop else None,
        "target1": round(target1, 2) if target1 else None,
        "target2": round(target2, 2) if target2 else None,
        "source": str(body.get("source") or "Manual")[:24],
        "label": label,
        "opened_at": M.now_ist().strftime("%d %b %H:%M IST"),
        "opened_ts": int(time.time()),
        "capital": round(entry * qty, 2),
    }

    with LOCK:
        st = _load()
        st["positions"].insert(0, pos)
        st["events"].insert(0, {
            "time": M.now_ist().strftime("%H:%M IST"),
            "text": f"OPENED {label} · {qty} qty @ ₹{entry:.2f}",
            "ok": True,
        })
        st["events"] = st["events"][:20]
        _save(st)
    return {"ok": True, "position": pos, "state": get_state()}


def close_trade(pos_id: str) -> dict[str, Any]:
    with LOCK:
        st = _load()
        idx = next((i for i, p in enumerate(st["positions"]) if p.get("id") == pos_id), None)
        if idx is None:
            raise ValueError("Position not found.")
        pos = st["positions"].pop(idx)
        eq_map = {r["sym"]: r for r in (F.snapshot(paths=False).get("stocks") or [])}
        opt_chains: dict[str, dict[str, Any]] = {}
        lp, src = _live_price(pos, eq_map, opt_chains)
        exit_px = float(lp or pos.get("ltp") or pos["entry"])
        closed = _close_pos(st, pos, exit_px, "MANUAL EXIT", src)
        _save(st)
    return {"ok": True, "closed": closed, "state": get_state()}


def reset_account(starting_capital: float = DEFAULT_CAPITAL) -> dict[str, Any]:
    cap = max(10000.0, min(float(starting_capital or DEFAULT_CAPITAL), 100000000.0))
    with LOCK:
        st = _default_state()
        st["starting_capital"] = round(cap, 0)
        st["events"].append({"time": M.now_ist().strftime("%H:%M IST"), "text": f"Account reset to ₹{cap:,.0f}", "ok": True})
        _save(st)
    return {"ok": True, "state": get_state()}


def get_state() -> dict[str, Any]:
    with LOCK:
        st = _load()
        positions = list(st["positions"])
        changed = False
        if positions:
            snap = F.snapshot(paths=False)
            eq_map = {r["sym"]: r for r in (snap.get("stocks") or [])}
            opt_chains: dict[str, dict[str, Any]] = {}
            still_open: list[dict[str, Any]] = []
            for p in positions:
                lp, src = _live_price(p, eq_map, opt_chains)
                cur = float(lp if lp is not None else (p.get("ltp") or p["entry"]))
                p["ltp"] = round(cur, 2)
                p["price_src"] = src
                # Check SL / Target 1 auto-trigger
                trig = None
                side = p["side"]
                sl = p.get("stop")
                t1 = p.get("target1")
                if lp is not None and side == "BUY":
                    if sl is not None and cur <= float(sl):
                        trig = "SL HIT"
                    elif t1 is not None and cur >= float(t1):
                        trig = "TARGET 1 HIT"
                elif lp is not None and side == "SELL":
                    if sl is not None and cur >= float(sl):
                        trig = "SL HIT"
                    elif t1 is not None and cur <= float(t1):
                        trig = "TARGET 1 HIT"

                if trig:
                    _close_pos(st, p, cur, trig, src)
                    changed = True
                    continue

                gross = _pnl(side, float(p["entry"]), cur, int(p["qty"]))
                chg = _charges(p, cur)
                p["gross_pnl"] = round(gross, 2)
                p["charges"] = chg
                p["net_pnl"] = round(gross - chg, 2)
                p["pnl_pct"] = round(((cur - float(p["entry"])) / max(float(p["entry"]), 0.01) * 100.0) * (1 if side == "BUY" else -1), 2)
                still_open.append(p)
            st["positions"] = still_open
            if changed:
                _save(st)

        realized = round(sum(float(c.get("net_pnl") or 0) for c in st["closed"]), 2)
        unrealized = round(sum(float(p.get("net_pnl") or 0) for p in st["positions"]), 2)
        invested = round(sum(float(p.get("capital") or 0) for p in st["positions"]), 2)
        start_cap = float(st["starting_capital"])
        equity = round(start_cap + realized + unrealized, 2)
        cash = round(start_cap + realized - invested, 2)
        wins = sum(1 for c in st["closed"] if float(c.get("net_pnl") or 0) > 0)
        losses = sum(1 for c in st["closed"] if float(c.get("net_pnl") or 0) <= 0)
        total_closed = wins + losses
        win_rate = round((wins / total_closed) * 100.0, 1) if total_closed else None

        return {
            "ist_time": M.now_ist().strftime("%d %b %Y, %H:%M IST"),
            "starting_capital": round(start_cap, 0),
            "cash": cash,
            "invested": invested,
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "equity": equity,
            "return_pct": round(((equity / max(start_cap, 1.0)) - 1.0) * 100.0, 2),
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "positions": st["positions"],
            "closed": st["closed"],
            "events": st["events"],
        }
