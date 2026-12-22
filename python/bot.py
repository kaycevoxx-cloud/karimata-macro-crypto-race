"""Karimata Macro — live crypto race bot for predicted-crypto-race-01.

Long-only spot basket on predicted.gg (paper), Coinbase public candles for
signals. Split-balanced MPPM(gamma=10) objective: bank a positive return in
each 12h UTC split, then stop (optimal stopping); size up modestly only when
behind late. Every race order is tagged mf1.<commit8>.<n>. Orders respect
predicted.gg's volume cap (<=10% of last-minute traded volume): capped
orders retry at 95% of max_qty and positions top up toward target over
later ticks; capped sells exit partially and retry the remainder.

Env: CT_API_KEY, RACE_COMMIT8, STATE_PATH (default ./state.json),
     PREDICTED_API_URL (default https://api.predicted.gg), ONCE=1 for one tick.
"""
from __future__ import annotations
import http.client, json, math, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "").lower()
STATE_PATH = Path(os.environ.get("STATE_PATH", "state.json"))
UNIVERSE = ["BTC-USD", "ETH-USD", "SOL-USD", "DOGE-USD", "XRP-USD", "LTC-USD", "LINK-USD", "AVAX-USD"]
OPEN_Z = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
SPLIT_Z = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
END_Z = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
START_EQUITY = 100000.0

def now():
    return datetime.now(timezone.utc)

def log(msg):
    print(f"[{now().isoformat()}] {msg}", flush=True)

def http_json(url, payload=None, auth=False, method=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data is not None else "GET"),
                                 headers={"Accept": "application/json", "Content-Type": ctype,
                                          "User-Agent": "karimata-macro/1.0"})
    if auth:
        req.add_header("Authorization", f"Bearer {KEY}")
    # predicted.gg frequently drops connections ("Remote end closed without
    # response"). GETs are safe to retry; POSTs (orders) are not -- an order
    # whose response was lost may still have landed, so never resend it.
    is_get = data is None
    for attempt in range(3 if is_get else 1):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read().decode()
                return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {e.code} {url}: {body[:300]}") from e
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            if attempt == 2 or not is_get:
                raise
            time.sleep(2 + 3 * attempt)

def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"seq": 0, "pos": {}, "cooldown": {}, "fills_est": 0, "split1_profit": None,
            "locked_split": 0, "last_lb": 0, "leader_profit": None, "orders": []}

def save_state(st):
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE_PATH)

def candles(sym, gran=300, count=300):
    end = now(); start = end - timedelta(seconds=gran * count)
    url = (f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity={gran}"
           f"&start={start.isoformat()}&end={end.isoformat()}")
    d = http_json(url)
    rows = sorted(d)  # time, low, high, open, close, volume
    return [float(r[4]) for r in rows]

def ema(vals, n):
    k = 2 / (n + 1); e = vals[0]
    for v in vals:
        e = v * k + e * (1 - k)
    return e

def signal(closes):
    p = closes[-1]
    e9, e21, e48 = ema(closes, 9), ema(closes, 21), ema(closes, 48)
    mom1 = p / closes[-13] - 1 if len(closes) > 13 else 0
    mom4 = p / closes[-49] - 1 if len(closes) > 49 else 0
    rets = [closes[i] / closes[i-1] - 1 for i in range(len(closes)-24, len(closes))]
    vol = math.sqrt(sum(r*r for r in rets) / len(rets)) if rets else 0.001
    dip = p <= min(closes[-13:-1]) * 1.0015 and mom4 > 0 and e21 > e48
    trend = mom4 > 0.0015 and e9 > e21 and mom1 > -0.0015 and p < e21 * 1.006
    bounce = mom1 > 0.006 and mom4 > -0.01 and e9 > e21 and p < e21 * 1.008
    trend = trend or bounce
    score = mom4 + 0.5 * mom1 - 2.0 * vol
    return {"price": p, "e9": e9, "e21": e21, "mom1": mom1, "mom4": mom4,
            "vol": vol, "enter": bool(trend or dip), "dip": bool(dip), "score": score}

def fmt_qty(qty):
    return f"{qty:.8f}".rstrip("0").rstrip(".")

def place(st, sym, side, qty_str, price=0.0):
    """Place a market order, respecting predicted.gg's volume cap.

    An order may be at most 10% of the symbol's traded volume over the last
    minute (or the touch size if larger); oversize orders are refused 422
    volume_cap with details.max_qty. On refusal, retry at 95% of max_qty
    (fresh seq/tag each attempt). Buys capped below ~$400 are skipped as
    dust; sells always retry so a partial exit beats a stuck position.
    The returned order carries _sent_qty (what was actually accepted).
    """
    qty = float(qty_str)
    for attempt in range(3):
        qty_str = fmt_qty(qty)
        st["seq"] += 1
        cid = f"mf1.{COMMIT8}.{st['seq']}"
        save_state(st)  # persist seq before sending: idempotent, never reuse
        payload = {"client_order_id": cid, "symbol": sym, "asset_class": "crypto",
                   "side": side, "type": "market", "qty": qty_str, "time_in_force": "gtc"}
        try:
            res = http_json(f"{API}/v1/orders", payload, auth=True)
        except RuntimeError as e:
            m = re.search(r'"max_qty"\s*:\s*"([0-9.]+)"', str(e))
            if m and "volume_cap" in str(e) and attempt < 2:
                cap = float(m.group(1)) * 0.95
                if 0 < cap < qty:
                    if side == "buy" and price > 0 and cap * price < 400:
                        log(f"ORDER SKIP {side} {sym}: volume cap ${cap * price:.0f} < $400 dust floor")
                        st["orders"].append({"cid": cid, "sym": sym, "side": side,
                                             "qty": qty_str, "error": "volume_cap_dust"})
                        save_state(st)
                        return None
                    log(f"ORDER CAP {side} {sym} qty {qty_str} -> {fmt_qty(cap)} (volume_cap retry)")
                    qty = cap
                    continue
            log(f"ORDER FAIL {side} {sym} {qty_str} {cid}: {e}")
            st["orders"].append({"cid": cid, "sym": sym, "side": side, "qty": qty_str, "error": str(e)[:200]})
            save_state(st)
            return None
        order = res.get("order", {})
        order["_sent_qty"] = qty_str
        log(f"ORDER {side} {sym} qty={qty_str} cid={cid} status={order.get('status')} "
            f"filled={order.get('filled_qty')} avg={order.get('avg_fill_price')}")
        st["orders"].append({"cid": cid, "sym": sym, "side": side, "qty": qty_str,
                             "status": order.get("status"), "avg": order.get("avg_fill_price"),
                             "filled": order.get("filled_qty"), "t": now().isoformat()})
        # Market orders fill after the class delay, so filled_qty in the accept
        # response may still be 0; an accepted market order is a fill in flight.
        if str(order.get("status") or "").lower() not in ("rejected", "cancelled", "canceled", "expired"):
            st["fills_est"] += 1
        save_state(st)
        return order
    return None

def sell_all(st, sym, p, price=0.0):
    """Sell a whole holding; True only if the full qty was accepted.

    A volume-capped sell may accept only part of the holding -- callers must
    keep the position metadata then, so the remainder is retried next tick.
    """
    holding = float(p["qty"])
    order = place(st, sym, "sell", str(p["qty"]), price=price)
    if not order:
        return False
    sent = float(order.get("_sent_qty") or 0)
    if sent < holding * 0.999:
        log(f"PARTIAL SELL {sym}: sent {sent} of {holding}, remainder next tick")
        return False
    return True

def tick():
    st = load_state()
    t = now()
    if t < OPEN_Z:
        log("before open, idle"); return
    if t >= END_Z:
        log("race over"); return
    split = 1 if t < SPLIT_Z else 2
    acct = http_json(f"{API}/v1/account", auth=True)
    equity = float(acct.get("equity") or START_EQUITY)
    profit = equity - START_EQUITY
    if split == 2 and st.get("split1_profit") is None:
        st["split1_profit"] = profit  # approx: equity at first split-2 tick
        log(f"SPLIT1 profit approx ${profit:.2f}")
    split_profit = profit if split == 1 else profit - (st.get("split1_profit") or 0)
    pos_list = http_json(f"{API}/v1/positions", auth=True).get("items", [])
    positions = {p["symbol"]: p for p in pos_list if float(p.get("qty") or 0) > 0}
    log(f"tick split{split} equity=${equity:.2f} profit=${profit:.2f} split_profit=${split_profit:.2f} "
        f"pos={list(positions)} fills_est={st['fills_est']} seq={st['seq']}")

    # hourly leaderboard snapshot (field-aware stopping input)
    if time.time() - st.get("last_lb", 0) > 3600:
        st["last_lb"] = time.time()
        try:
            lb = http_json("https://make.fun/api/competitions/predicted-crypto-race-01/leaderboard")
            entries = lb.get("entries", [])
            if entries:
                st["leader_profit"] = entries[0]["values"].get("raw_profit_usd")
                log(f"LB entries={len(entries)} leader_profit={st['leader_profit']} "
                    f"leader_mppm={entries[0]['values'].get('mppm_gamma10')}")
        except Exception as e:
            log(f"LB fetch fail {e}")
        save_state(st)

    # signals
    sigs = {}
    for sym in UNIVERSE:
        try:
            closes = candles(sym)
            if len(closes) >= 60:
                sigs[sym] = signal(closes)
        except Exception as e:
            log(f"candle fail {sym}: {e}")

    mins_to_split_end = ((SPLIT_Z - t) if split == 1 else (END_Z - t)).total_seconds() / 60
    hours_left = (END_Z - t).total_seconds() / 3600

    # --- min-fills round trip: sell the insurance BTC bought last tick ---
    if st.get("minfill") and "BTC-USD" not in positions and \
            t - datetime.fromisoformat(st.get("minfill_t") or t.isoformat()) > timedelta(minutes=30):
        st["minfill"] = False  # insurance buy never landed / already flattened
    if st.get("minfill") and "BTC-USD" in positions:
        log("MINFILLS sell BTC (round trip)")
        if sell_all(st, "BTC-USD", positions["BTC-USD"]):
            st["minfill"] = False
            st["pos"].pop("BTC-USD", None)
            positions.pop("BTC-USD", None)
        save_state(st)

    # --- stopping rules (profit locks only once the >=10-fill gate is safe) ---
    lock = False
    fills_safe = st["fills_est"] >= 12
    if fills_safe and split_profit >= 230:
        lock = True; why = f"split{split} target banked"
    if fills_safe and split == 2 and (st.get("split1_profit") or 0) >= 180 and split_profit >= 180:
        lock = True; why = "both splits banked"
    if fills_safe and hours_left <= 3 and profit >= 450:
        lock = True; why = "ahead late, cash lock"
    if mins_to_split_end <= 20 and split_profit > 0:
        lock = True; why = "flatten into split close (positive)"
    if mins_to_split_end <= 15:
        lock = True; why = "flatten into boundary"
    if st.get("flatten_split") == split and positions:
        lock = True; why = "flatten retry (partial sell remainder)"
    if lock:
        st["flatten_split"] = split
        for sym, p in list(positions.items()):
            if sell_all(st, sym, p):
                st["pos"].pop(sym, None)
                positions.pop(sym, None)
        if not positions:
            st["locked_split"] = split
            st["flatten_split"] = 0
        save_state(st)
        log(f"LOCK split{split}: {why} remaining={list(positions)}")
        return
    if st.get("locked_split") == split:
        log(f"locked for split{split}, cash"); return

    # --- exits ---
    for sym, p in list(positions.items()):
        avg = float(p.get("avg_cost") or 0)
        price = sigs.get(sym, {}).get("price") or float(p.get("mark_price") or avg)
        if avg <= 0 or price <= 0:
            continue
        ret = price / avg - 1
        meta = st["pos"].setdefault(sym, {"entry_t": t.isoformat(), "best": ret})
        meta["best"] = max(meta.get("best", ret), ret)
        age_h = (t - datetime.fromisoformat(meta["entry_t"])).total_seconds() / 3600
        s = sigs.get(sym, {})
        reason = None
        if ret >= 0.0055: reason = "TP"
        elif ret <= -0.0030: reason = "SL"
        elif meta["best"] > 0.0035 and ret < meta["best"] - 0.0025: reason = "TRAIL"
        elif s and s["e9"] < s["e21"] and ret < 0.0005 and age_h > 0.5: reason = "FLIP"
        elif age_h > 3 and abs(ret) < 0.001: reason = "TIME"
        if reason:
            log(f"EXIT {sym} {reason} ret={ret*100:.3f}% age={age_h:.1f}h")
            if sell_all(st, sym, p, price=price):
                st["pos"].pop(sym, None)
                st["cooldown"][sym] = (t + timedelta(minutes=30 if reason == "SL" else 15)).isoformat()
                positions.pop(sym, None)
            else:
                # partial/failed sell: keep metadata, retry exit next tick;
                # cooldown now so entries do not top this position back up
                st["cooldown"][sym] = (t + timedelta(minutes=30)).isoformat()
    save_state(st)

    # --- sizing (tournament-aware) ---
    notional, maxpos = 14000.0, 3
    if split_profit <= -180:
        notional, maxpos = 8000.0, 2
    if hours_left <= 8 and profit < 120:
        notional = 18000.0
    if hours_left <= 3 and profit < 150:
        notional, maxpos = 20000.0, 2  # one/two jumpy coins while behind
    deployed = sum(float(p.get("qty") or 0) * float(p.get("mark_price") or p.get("avg_cost") or 0)
                   for p in positions.values())

    # --- entries (with top-ups: the volume cap often accepts only a slice
    # of the target notional, so accumulate toward target over later ticks
    # while the signal still holds) ---
    cands = []
    for sym, s in sigs.items():
        cd = st["cooldown"].get(sym)
        if cd and t < datetime.fromisoformat(cd):
            continue
        if not s["enter"]:
            continue
        held = 0.0
        if sym in positions:
            p = positions[sym]
            held = float(p["qty"]) * float(p.get("mark_price") or p.get("avg_cost") or s["price"])
            if held >= notional * 0.85:
                continue  # already at (near) target size
        cands.append((s["score"], sym, s, held))
    cands.sort(key=lambda x: -x[0])
    for score, sym, s, held in cands:
        want = notional - held
        if want < 400:
            continue
        if sym not in positions and len(positions) >= maxpos:
            continue
        if deployed + want > 50000:
            continue
        qty = want / s["price"]
        qty_str = fmt_qty(qty)
        log(f"ENTER {sym} want=${want:.0f} held=${held:.0f} target=${notional:.0f} "
            f"price={s['price']} mom4={s['mom4']*100:.2f}% "
            f"mom1={s['mom1']*100:.2f}% dip={s['dip']} score={score:.4f}")
        order = place(st, sym, "buy", qty_str, price=s["price"])
        if order:
            sent_notional = float(order.get("_sent_qty") or qty) * s["price"]
            if sym not in st["pos"]:
                st["pos"][sym] = {"entry_t": t.isoformat(), "best": 0.0}
            prev_qty = float(positions[sym]["qty"]) if sym in positions else 0.0
            positions[sym] = {"qty": fmt_qty(prev_qty + float(order.get("_sent_qty") or qty))}
            deployed += sent_notional
            save_state(st)

    # --- min-fills insurance: $2k BTC round trips (buy now, sell next tick)
    # whenever fills are short in the second half of either split ---
    if mins_to_split_end < 360 and st["fills_est"] < 12 and "BTC-USD" not in positions \
            and not st.get("minfill"):
        s = sigs.get("BTC-USD")
        if s:
            qty_str = fmt_qty(2000 / s["price"])
            log("MINFILLS buy BTC $2000")
            if place(st, "BTC-USD", "buy", qty_str, price=s["price"]):
                st["minfill"] = True; st["minfill_t"] = t.isoformat()
                st["pos"]["BTC-USD"] = {"entry_t": t.isoformat(), "best": 0.0}
                save_state(st)
    save_state(st)

def main():
    if not KEY or len(COMMIT8) != 8:
        print("CT_API_KEY and RACE_COMMIT8 required", file=sys.stderr); return 1
    if os.environ.get("ONCE") == "1":
        tick(); return 0
    while True:
        try:
            tick()
        except Exception as e:
            log(f"tick error: {e}")
        if now() >= END_Z + timedelta(minutes=5):
            log("done"); break
        time.sleep(180)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
