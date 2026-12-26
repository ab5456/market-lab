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


_QCACHE: dict[str, tuple[float, float, str]] = {}
_MON_STARTED = False
_MON_LOCK = threading.Lock()
_MON_LAST_TS = 0


DEFAULT_SETTINGS: dict[str, Any] = {
    "strict_capital": True,
    "check_hours_only": True,
    "partial_t1": False,
    "auto_sq_off": False,
    "sq_off_time": "15:15",
}


def _default_state() -> dict[str, Any]:
    return {
        "starting_capital": DEFAULT_CAPITAL,
        "settings": dict(DEFAULT_SETTINGS),
        "positions": [],
        "closed": [],
        "events": [],
    }


def _load() -> dict[str, Any]:
    if FILE.exists():
        try:
            d = json.loads(FILE.read_text())
            if isinstance(d, dict):
                d.setdefault("starting_capital", DEFAULT_CAPITAL)
                d.setdefault("positions", [])
                d.setdefault("closed", [])
                d.setdefault("events", [])
                st_cfg = dict(DEFAULT_SETTINGS)
                if isinstance(d.get("settings"), dict):
                    st_cfg.update(d["settings"])
                d["settings"] = st_cfg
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
        sym = str(pos.get("sym") or "NIFTY").upper()
        lot = OPT.INDEX_CFG.get(sym, {}).get("lot_size")
        if not lot:
            try:
                from . import multistrat as MS
                lot = MS.MS_CFG.get(sym, {}).get("lot_size", 65)
            except Exception:
                lot = 65
        lots = max(1, int(round(int(pos.get("qty") or lot) / max(lot, 1))))
        return round(lots * OPT_LOT_COST, 2)
    turnover_val = float(pos.get("qty") or 1) * max(float(pos.get("entry") or exit_price), float(exit_price))
    return round(turnover_val * (EQ_COST_PCT / 100.0), 2)


def _live_price(pos: dict[str, Any], eq_map: dict[str, dict[str, Any]], opt_chains: dict[str, dict[str, Any]]) -> tuple[float | None, str]:
    if pos.get("kind") == "OPTION":
        sym = pos.get("sym", "NIFTY").upper()
        exp = str(pos.get("expiry") or "")
        ckey = f"{sym}:{exp}" if exp else sym
        if ckey not in opt_chains:
            try:
                if sym in OPT.INDEX_CFG and not exp:
                    opt_chains[ckey] = OPT.get_chain(sym)
                else:
                    from . import multistrat as MS
                    opt_chains[ckey] = MS.get_chain(sym, exp)
            except Exception:
                opt_chains[ckey] = {}
        ch = opt_chains.get(ckey) or {}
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
    # 1. Direct broker WebSocket tick (sub-second, zero HTTP cost)
    try:
        from lab import prices as AN
        if AN.STATUS.get("state") == "live" and AN.HUB:
            tick = AN.HUB.get(sym)
            if tick and tick.get("ltp"):
                return float(tick["ltp"]), "live_broker"
    except Exception:
        pass

    # 2. Cached fresh Yahoo 1m quote (10s TTL) for responsive SL monitoring on free data
    now = time.time()
    qc = _QCACHE.get(sym)
    if qc and (now - qc[0]) < 10.0:
        return qc[1], qc[2]
    try:
        q = F.quote(sym)
        if q and q.get("ltp"):
            src = "live_broker" if q.get("live") else "yahoo_1m"
            px = float(q["ltp"])
            _QCACHE[sym] = (now, px, src)
            return px, src
    except Exception:
        pass

    # 3. Fallback to Smart Money snapshot
    row = eq_map.get(sym)
    if row and row.get("ltp"):
        return float(row["ltp"]), "live_broker" if row.get("live") else "yahoo"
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
    st["closed"] = st["closed"][:200]
    ev_txt = f"{reason}: {pos.get('label') or pos['sym']} @ ₹{exit_px:.2f} ({'₹+' if net >= 0 else '₹'}{net:.0f} net)"
    st["events"].insert(0, {"time": M.now_ist().strftime("%H:%M IST"), "text": ev_txt, "ok": net >= 0})
    st["events"] = st["events"][:40]
    return closed


def _validate_levels(side: str, entry: float, stop: float | None, t1: float | None, t2: float | None, allow_eq_stop: bool = False) -> None:
    if side == "BUY":
        if stop is not None:
            if (stop > entry) if allow_eq_stop else (stop >= entry):
                raise ValueError(f"BUY Stop-Loss (₹{stop:.2f}) must be below Entry (₹{entry:.2f}).")
        if t1 is not None and t1 <= entry:
            raise ValueError(f"BUY Target 1 (₹{t1:.2f}) must be above Entry (₹{entry:.2f}).")
        if t2 is not None and t2 <= entry:
            raise ValueError(f"BUY Target 2 (₹{t2:.2f}) must be above Entry (₹{entry:.2f}).")
        if t1 is not None and t2 is not None and t2 <= t1:
            raise ValueError(f"BUY Target 2 (₹{t2:.2f}) should be higher than Target 1 (₹{t1:.2f}).")
    else:
        if stop is not None:
            if (stop < entry) if allow_eq_stop else (stop <= entry):
                raise ValueError(f"SELL Stop-Loss (₹{stop:.2f}) must be above Entry (₹{entry:.2f}).")
        if t1 is not None and t1 >= entry:
            raise ValueError(f"SELL Target 1 (₹{t1:.2f}) must be below Entry (₹{entry:.2f}).")
        if t2 is not None and t2 >= entry:
            raise ValueError(f"SELL Target 2 (₹{t2:.2f}) must be below Entry (₹{entry:.2f}).")
        if t1 is not None and t2 is not None and t2 >= t1:
            raise ValueError(f"SELL Target 2 (₹{t2:.2f}) should be lower than Target 1 (₹{t1:.2f}).")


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
        probe = {
            "kind": kind,
            "sym": sym,
            "strike": int(body.get("strike") or 0),
            "opt_type": str(body.get("opt_type") or "CE").upper(),
            "expiry": str(body.get("expiry") or "").strip()[:12],
        }
        lp, _ = _live_price(probe, eq_map, opt_chains)
        if not lp or lp <= 0:
            raise ValueError(f"Could not fetch live price for {sym}.")
        entry = round(lp, 2)

    stop = float(body.get("stop") or 0) or None
    target1 = float(body.get("target1") or 0) or None
    target2 = float(body.get("target2") or 0) or None
    trail_pct = max(0.0, min(50.0, float(body.get("trail_pct") or 0.0)))
    note = str(body.get("note") or "").strip()[:160]
    _validate_levels(side, entry, stop, target1, target2, allow_eq_stop=False)

    strike = int(body.get("strike") or 0) if kind == "OPTION" else None
    opt_type = str(body.get("opt_type") or "CE").upper() if kind == "OPTION" else None
    expiry = str(body.get("expiry") or "").strip()[:12] if kind == "OPTION" else None
    capital = round(entry * qty, 2)
    source = str(body.get("source") or "Manual")[:24]
    basket_id = str(body.get("basket_id") or "").strip()[:24] or None

    label = str(body.get("label") or (f"{sym} {strike} {opt_type}" if kind == "OPTION" else f"{sym} {side}"))[:48]
    pos = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "sym": sym,
        "strike": strike,
        "opt_type": opt_type,
        "expiry": expiry or None,
        "side": side,
        "qty": qty,
        "entry": round(entry, 2),
        "ltp": round(entry, 2),
        "peak_ltp": round(entry, 2),
        "stop": round(stop, 2) if stop else None,
        "target1": round(target1, 2) if target1 else None,
        "target2": round(target2, 2) if target2 else None,
        "trail_pct": round(trail_pct, 2) if trail_pct > 0 else None,
        "t1_booked": False,
        "source": source,
        "basket_id": basket_id,
        "note": note,
        "label": label,
        "opened_at": M.now_ist().strftime("%d %b %H:%M IST"),
        "opened_ts": int(time.time()),
        "capital": capital,
    }

    with LOCK:
        st = _load()
        cfg = st.get("settings") or DEFAULT_SETTINGS
        realized = sum(float(c.get("net_pnl") or 0) for c in st["closed"])
        invested = sum(float(p.get("capital") or 0) for p in st["positions"])
        cash_avail = float(st["starting_capital"]) + realized - invested
        if cfg.get("strict_capital") and capital > cash_avail + 0.01:
            raise ValueError(
                f"Insufficient cash (need ₹{capital:,.0f}, available ₹{max(0.0, cash_avail):,.0f}). "
                f"Reduce qty, increase Reset capital, or disable Cash Guard."
            )
        st["positions"].insert(0, pos)
        st["events"].insert(0, {
            "time": M.now_ist().strftime("%H:%M IST"),
            "text": f"OPENED {label} · {qty} qty @ ₹{entry:.2f}",
            "ok": True,
        })
        st["events"] = st["events"][:40]
        _save(st)
    ensure_monitor()
    return {"ok": True, "position": pos, "state": get_state()}


def update_position(
    pos_id: str,
    stop: Any = None,
    target1: Any = None,
    target2: Any = None,
    trail_pct: Any = None,
    note: Any = None,
) -> dict[str, Any]:
    with LOCK:
        st = _load()
        pos = next((p for p in st["positions"] if p.get("id") == pos_id), None)
        if pos is None:
            raise ValueError("Position not found.")
        new_sl = (round(float(stop or 0), 2) if float(stop or 0) > 0 else None) if stop is not None else pos.get("stop")
        new_t1 = (round(float(target1 or 0), 2) if float(target1 or 0) > 0 else None) if target1 is not None else pos.get("target1")
        new_t2 = (round(float(target2 or 0), 2) if float(target2 or 0) > 0 else None) if target2 is not None else pos.get("target2")
        # Allow SL == entry (Move SL to Cost / Breakeven)
        _validate_levels(pos["side"], float(pos["entry"]), new_sl, new_t1, new_t2, allow_eq_stop=True)
        changes = []
        if stop is not None:
            pos["stop"] = new_sl
            changes.append(f"SL ₹{new_sl:.2f}" if new_sl else "SL cleared")
        if target1 is not None:
            pos["target1"] = new_t1
            changes.append(f"T1 ₹{new_t1:.2f}" if new_t1 else "T1 cleared")
        if target2 is not None:
            pos["target2"] = new_t2
            changes.append(f"T2 ₹{new_t2:.2f}" if new_t2 else "T2 cleared")
        if trail_pct is not None:
            tv = max(0.0, min(50.0, float(trail_pct or 0.0)))
            pos["trail_pct"] = round(tv, 2) if tv > 0 else None
            changes.append(f"TSL {tv:.1f}%" if tv > 0 else "TSL off")
        if note is not None:
            pos["note"] = str(note or "").strip()[:160]
            changes.append("note saved")
        if changes:
            st["events"].insert(0, {
                "time": M.now_ist().strftime("%H:%M IST"),
                "text": f"UPDATED {pos.get('label') or pos['sym']}: {', '.join(changes)}",
                "ok": True,
            })
            st["events"] = st["events"][:40]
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


def close_all_trades(kind: str = "ALL") -> dict[str, Any]:
    filt = str(kind or "ALL").upper()
    if filt not in ("ALL", "EQUITY", "OPTION"):
        filt = "ALL"
    closed_list: list[dict[str, Any]] = []
    with LOCK:
        st = _load()
        positions = list(st.get("positions") or [])
        if not positions:
            return {"ok": True, "closed_count": 0, "total_net_pnl": 0.0, "closed": [], "state": get_state()}
        keep: list[dict[str, Any]] = []
        to_close: list[dict[str, Any]] = []
        for p in positions:
            if filt == "ALL" or str(p.get("kind") or "EQUITY").upper() == filt:
                to_close.append(p)
            else:
                keep.append(p)
        if not to_close:
            return {"ok": True, "closed_count": 0, "total_net_pnl": 0.0, "closed": [], "state": get_state()}
        eq_map = {r["sym"]: r for r in (F.snapshot(paths=False).get("stocks") or [])}
        opt_chains: dict[str, dict[str, Any]] = {}
        for pos in to_close:
            lp, src = _live_price(pos, eq_map, opt_chains)
            exit_px = float(lp or pos.get("ltp") or pos["entry"])
            closed_list.append(_close_pos(st, pos, exit_px, "EXIT ALL", src))
        st["positions"] = keep
        total_net = round(sum(float(c.get("net_pnl") or 0) for c in closed_list), 2)
        st["events"].insert(0, {
            "time": M.now_ist().strftime("%H:%M IST"),
            "text": f"EXIT ALL ({len(closed_list)} trades) · {'₹+' if total_net >= 0 else '₹'}{total_net:.0f} net",
            "ok": total_net >= 0,
        })
        st["events"] = st["events"][:20]
        _save(st)
    return {
        "ok": True,
        "closed_count": len(closed_list),
        "total_net_pnl": total_net,
        "closed": closed_list,
        "state": get_state(),
    }


def close_basket(key: str) -> dict[str, Any]:
    target = str(key or "").strip()
    if not target:
        raise ValueError("Basket key is required.")
    closed_list: list[dict[str, Any]] = []
    with LOCK:
        st = _load()
        keep: list[dict[str, Any]] = []
        to_close: list[dict[str, Any]] = []
        for p in (st.get("positions") or []):
            pkey = str(p.get("basket_id") or p.get("source") or "Manual")
            if pkey == target or str(p.get("source") or "") == target:
                to_close.append(p)
            else:
                keep.append(p)
        if not to_close:
            return {"ok": True, "closed_count": 0, "total_net_pnl": 0.0, "closed": [], "state": get_state()}
        eq_map = {r["sym"]: r for r in (F.snapshot(paths=False).get("stocks") or [])}
        opt_chains: dict[str, dict[str, Any]] = {}
        for pos in to_close:
            lp, src = _live_price(pos, eq_map, opt_chains)
            exit_px = float(lp or pos.get("ltp") or pos["entry"])
            closed_list.append(_close_pos(st, pos, exit_px, "BASKET EXIT", src))
        st["positions"] = keep
        total_net = round(sum(float(c.get("net_pnl") or 0) for c in closed_list), 2)
        st["events"].insert(0, {
            "time": M.now_ist().strftime("%H:%M IST"),
            "text": f"BASKET EXIT [{target}] ({len(closed_list)} legs) · {'₹+' if total_net >= 0 else '₹'}{total_net:.0f} net",
            "ok": total_net >= 0,
        })
        st["events"] = st["events"][:40]
        _save(st)
    return {
        "ok": True,
        "closed_count": len(closed_list),
        "total_net_pnl": total_net,
        "closed": closed_list,
        "state": get_state(),
    }


def update_settings(body: dict[str, Any]) -> dict[str, Any]:
    with LOCK:
        st = _load()
        cfg = dict(DEFAULT_SETTINGS)
        if isinstance(st.get("settings"), dict):
            cfg.update(st["settings"])
        for bkey in ("strict_capital", "check_hours_only", "partial_t1", "auto_sq_off"):
            if bkey in body:
                cfg[bkey] = bool(body[bkey])
        if "sq_off_time" in body:
            val = str(body["sq_off_time"] or "15:15").strip()
            if len(val) == 5 and ":" in val:
                cfg["sq_off_time"] = val
        st["settings"] = cfg
        st["events"].insert(0, {"time": M.now_ist().strftime("%H:%M IST"), "text": "Updated Paper Simulator settings", "ok": True})
        st["events"] = st["events"][:40]
        _save(st)
    return {"ok": True, "settings": cfg, "state": get_state()}


def lot_info(sym: str) -> dict[str, Any]:
    s = str(sym or "NIFTY").upper().strip() or "NIFTY"
    lot = OPT.INDEX_CFG.get(s, {}).get("lot_size")
    expiries: list[dict[str, Any]] = []
    spot = None
    try:
        from . import multistrat as MS
        if not lot:
            lot = MS.MS_CFG.get(s, {}).get("lot_size", 65)
        expiries = MS.upcoming_expiries(s, 6)
        ch = MS.get_chain(s, expiries[0]["iso"] if expiries else "")
        spot = ch.get("spot")
    except Exception:
        lot = lot or 65
    return {"sym": s, "lot_size": int(lot), "expiries": expiries, "spot": spot}


def export_csv() -> str:
    import csv
    import io
    with LOCK:
        closed = list(_load().get("closed") or [])
    buf = io.StringIO()
    cols = ["closed_at", "sym", "label", "kind", "side", "qty", "entry", "exit", "reason", "gross_pnl", "charges", "net_pnl", "pnl_pct", "source", "note"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for c in closed:
        w.writerow({k: c.get(k, "") for k in cols})
    return buf.getvalue()


def reset_account(starting_capital: float = DEFAULT_CAPITAL) -> dict[str, Any]:
    cap = max(10000.0, min(float(starting_capital or DEFAULT_CAPITAL), 100000000.0))
    with LOCK:
        prev_cfg = dict(_load().get("settings") or DEFAULT_SETTINGS)
        st = _default_state()
        st["starting_capital"] = round(cap, 0)
        st["settings"] = prev_cfg
        st["events"].append({"time": M.now_ist().strftime("%H:%M IST"), "text": f"Account reset to ₹{cap:,.0f}", "ok": True})
        _save(st)
    return {"ok": True, "state": get_state()}


def _monitor_loop() -> None:
    global _MON_LAST_TS
    while True:
        try:
            with LOCK:
                has_open = bool(_load().get("positions"))
            if has_open:
                get_state()
                _MON_LAST_TS = int(time.time())
                time.sleep(3.0 if M.is_open() else 20.0)
            else:
                time.sleep(8.0)
        except Exception:
            time.sleep(5.0)


def ensure_monitor() -> None:
    global _MON_STARTED
    with _MON_LOCK:
        if _MON_STARTED:
            return
        _MON_STARTED = True
        t = threading.Thread(target=_monitor_loop, name="paper-sl-monitor", daemon=True)
        t.start()


def get_state() -> dict[str, Any]:
    global _MON_LAST_TS
    ensure_monitor()
    with LOCK:
        st = _load()
        cfg = dict(DEFAULT_SETTINGS)
        if isinstance(st.get("settings"), dict):
            cfg.update(st["settings"])
        positions = list(st["positions"])
        changed = False
        has_broker_live = False
        mkt_open = M.is_open()
        can_auto_exit = (not cfg.get("check_hours_only", True)) or mkt_open
        now_t = M.now_ist()
        now_mins = now_t.hour * 60 + now_t.minute
        try:
            sh, sm = (int(x) for x in str(cfg.get("sq_off_time") or "15:15").split(":"))
            sq_mins = sh * 60 + sm
        except Exception:
            sq_mins = 915

        if positions:
            snap = F.snapshot(paths=False)
            eq_map = {r["sym"]: r for r in (snap.get("stocks") or [])}
            opt_chains: dict[str, dict[str, Any]] = {}
            still_open: list[dict[str, Any]] = []
            for p in positions:
                lp, src = _live_price(p, eq_map, opt_chains)
                if src == "live_broker":
                    has_broker_live = True
                cur = float(lp if lp is not None else (p.get("ltp") or p["entry"]))
                p["ltp"] = round(cur, 2)
                p["price_src"] = src
                side = p["side"]
                entry_px = float(p["entry"])

                # Track peak price for Trailing SL
                prev_peak = float(p.get("peak_ltp") or entry_px)
                if lp is not None:
                    if side == "BUY" and cur > prev_peak:
                        p["peak_ltp"] = round(cur, 2)
                        changed = True
                    elif side == "SELL" and cur < prev_peak:
                        p["peak_ltp"] = round(cur, 2)
                        changed = True

                # Ratchet Trailing SL only when market is open / auto-exits allowed
                tsl = float(p.get("trail_pct") or 0.0)
                sl = p.get("stop")
                if tsl > 0 and can_auto_exit and lp is not None:
                    peak = float(p.get("peak_ltp") or cur)
                    if side == "BUY":
                        cand = round(peak * (1.0 - tsl / 100.0), 2)
                        if sl is None or cand > float(sl):
                            p["stop"] = cand
                            sl = cand
                            changed = True
                    else:
                        cand = round(peak * (1.0 + tsl / 100.0), 2)
                        if sl is None or cand < float(sl):
                            p["stop"] = cand
                            sl = cand
                            changed = True

                # Auto-trigger SL / Target 1 / Partial T1 / Target 2 / Intraday Square-Off
                trig = None
                t1 = p.get("target1")
                t2 = p.get("target2")
                if can_auto_exit and cfg.get("auto_sq_off") and mkt_open and now_mins >= sq_mins:
                    trig = "AUTO SQ-OFF"
                elif can_auto_exit and lp is not None:
                    if side == "BUY":
                        if sl is not None and cur <= float(sl):
                            trig = "SL HIT"
                        elif t2 is not None and cur >= float(t2):
                            trig = "TARGET 2 HIT"
                        elif t1 is not None and not p.get("t1_booked") and cur >= float(t1):
                            trig = "TARGET 1 HIT"
                    else:
                        if sl is not None and cur >= float(sl):
                            trig = "SL HIT"
                        elif t2 is not None and cur <= float(t2):
                            trig = "TARGET 2 HIT"
                        elif t1 is not None and not p.get("t1_booked") and cur <= float(t1):
                            trig = "TARGET 1 HIT"

                if trig == "TARGET 1 HIT" and cfg.get("partial_t1") and t2 is not None and not p.get("t1_booked") and int(p.get("qty") or 0) >= 2:
                    qty_now = int(p["qty"])
                    half = max(1, qty_now // 2)
                    rem = qty_now - half
                    if rem >= 1:
                        part = dict(p)
                        part["qty"] = half
                        part["id"] = f"{p['id']}_t1"
                        part["capital"] = round(entry_px * half, 2)
                        _close_pos(st, part, cur, "PARTIAL T1 HIT", src)
                        p["qty"] = rem
                        p["capital"] = round(entry_px * rem, 2)
                        p["stop"] = round(entry_px, 2)
                        p["t1_booked"] = True
                        sl = p["stop"]
                        changed = True
                        st["events"].insert(0, {
                            "time": M.now_ist().strftime("%H:%M IST"),
                            "text": f"PARTIAL T1: {p.get('label') or p['sym']} booked {half}, SL → Cost ₹{entry_px:.2f}",
                            "ok": True,
                        })
                        st["events"] = st["events"][:40]
                        trig = None

                if trig:
                    _close_pos(st, p, cur, trig, src)
                    changed = True
                    continue

                gross = _pnl(side, entry_px, cur, int(p["qty"]))
                chg = _charges(p, cur)
                p["gross_pnl"] = round(gross, 2)
                p["charges"] = chg
                p["net_pnl"] = round(gross - chg, 2)
                p["pnl_pct"] = round(((cur - entry_px) / max(entry_px, 0.01) * 100.0) * (1 if side == "BUY" else -1), 2)
                if sl is not None:
                    d_sl = ((cur - float(sl)) if side == "BUY" else (float(sl) - cur)) / max(cur, 0.01) * 100.0
                    p["dist_sl_pct"] = round(max(0.0, d_sl), 2)
                else:
                    p["dist_sl_pct"] = None
                if t1 is not None:
                    d_t1 = ((float(t1) - cur) if side == "BUY" else (cur - float(t1))) / max(cur, 0.01) * 100.0
                    p["dist_t1_pct"] = round(max(0.0, d_t1), 2)
                else:
                    p["dist_t1_pct"] = None
                still_open.append(p)
            st["positions"] = still_open
            _MON_LAST_TS = int(time.time())
            if changed:
                _save(st)

        # Build grouped baskets summary (for Multi-Strategy Merge or sources with >=2 open legs)
        bmap: dict[str, dict[str, Any]] = {}
        for p in st["positions"]:
            bkey = str(p.get("basket_id") or p.get("source") or "Manual")
            b = bmap.setdefault(bkey, {"key": bkey, "label": bkey, "count": 0, "net_pnl": 0.0, "invested": 0.0, "sym": p.get("sym")})
            b["count"] += 1
            b["net_pnl"] = round(b["net_pnl"] + float(p.get("net_pnl") or 0), 2)
            b["invested"] = round(b["invested"] + float(p.get("capital") or 0), 2)
        baskets = [v for v in bmap.values() if v["count"] >= 2 or v["key"].startswith("Multi-Strat")]

        # Analytics & Equity Curve from closed trades (oldest -> newest)
        closed_all = list(st["closed"])
        start_cap = float(st["starting_capital"])
        run_eq = start_cap
        peak_eq = start_cap
        max_dd = 0.0
        eq_curve = [{"t": "Start", "eq": round(start_cap, 2)}]
        for c in reversed(closed_all):
            run_eq += float(c.get("net_pnl") or 0)
            if run_eq > peak_eq:
                peak_eq = run_eq
            dd = peak_eq - run_eq
            if dd > max_dd:
                max_dd = dd
            eq_curve.append({"t": c.get("closed_at") or "", "eq": round(run_eq, 2)})

        realized = round(sum(float(c.get("net_pnl") or 0) for c in closed_all), 2)
        total_charges = round(sum(float(c.get("charges") or 0) for c in closed_all), 2)
        unrealized = round(sum(float(p.get("net_pnl") or 0) for p in st["positions"]), 2)
        invested = round(sum(float(p.get("capital") or 0) for p in st["positions"]), 2)
        equity = round(start_cap + realized + unrealized, 2)
        cash = round(start_cap + realized - invested, 2)

        win_vals = [float(c.get("net_pnl") or 0) for c in closed_all if float(c.get("net_pnl") or 0) > 0]
        loss_vals = [float(c.get("net_pnl") or 0) for c in closed_all if float(c.get("net_pnl") or 0) <= 0]
        wins, losses = len(win_vals), len(loss_vals)
        total_closed = wins + losses
        win_rate = round((wins / total_closed) * 100.0, 1) if total_closed else None
        avg_win = round(sum(win_vals) / wins, 2) if wins else 0.0
        avg_loss = round(sum(loss_vals) / losses, 2) if losses else 0.0
        sum_loss_abs = abs(sum(loss_vals))
        profit_factor = round(sum(win_vals) / sum_loss_abs, 2) if sum_loss_abs > 0 else (None if not win_vals else 99.0)

        return {
            "ist_time": now_t.strftime("%d %b %Y, %H:%M:%S IST"),
            "market_open": mkt_open,
            "starting_capital": round(start_cap, 0),
            "cash": cash,
            "cash_warning": cash < 0,
            "invested": invested,
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "total_charges": total_charges,
            "equity": equity,
            "return_pct": round(((equity / max(start_cap, 1.0)) - 1.0) * 100.0, 2),
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_factor": profit_factor,
            "max_drawdown": round(max_dd, 2),
            "equity_curve": eq_curve[-60:],
            "baskets": baskets,
            "settings": cfg,
            "monitor_active": bool(st["positions"]),
            "monitor_live_broker": has_broker_live,
            "monitor_last_ts": _MON_LAST_TS,
            "positions": st["positions"],
            "closed_total": total_closed,
            "closed": closed_all,
            "events": st["events"],
        }
