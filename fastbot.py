#!/usr/bin/env python3
"""
Fast paper bot for Kalshi's hourly crypto price contracts (BTC, ETH, SOL, XRP). Paper only: no orders.

Kalshi settles "BTC above $X at 8am EST" on the AVERAGE of the CF Benchmarks index over the final 60 seconds.
This bot streams live prices from Coinbase (free, real-time), and in the last 10 minutes before each hourly
deadline it checks Kalshi's prices every 2 seconds. It works out the fair chance of each contract, including
the part of the 60-second average already locked in, and paper-buys 10 contracts at the real current ask
whenever that ask is at least 3 cents cheaper than fair after fees. Every trade is checked against the result.

  python3 fastbot.py --minutes 330
"""
import argparse
import asyncio
import json
import math
import sqlite3
import statistics
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone

import kalshi_paper as k

COINS = {"BTC": "KXBTCD", "ETH": "KXETHD", "SOL": "KXSOLD", "XRP": "KXXRPD"}
WINDOW_S = 600        # start watching 10 minutes before each deadline
POLL_S = 2.0          # Kalshi price check interval inside the window
MIN_EDGE = 0.03       # after fees
QTY = 10
TAIL = 1.10           # widen the model's uncertainty a little: crypto has fat tails
DB = "fastbot.db"

prices = {c: deque(maxlen=7200) for c in COINS}   # (unix_seconds, price), one per second, last 2 hours


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def fee(p, qty):
    return math.ceil(0.07 * qty * p * (1 - p) * 100 - 1e-9) / 100


def vol_per_sec(samples):
    """Volatility per sqrt(second), measured from 1-MINUTE price changes over the last 2 hours.
    Second-by-second trade prices bounce between buyers and sellers, which makes prices look jumpier
    than they are (the first version overestimated volatility and kept betting against confident markets)."""
    xs = [p for _, p in samples]
    mins = xs[::60]
    rets = [math.log(b / a) for a, b in zip(mins, mins[1:]) if a > 0 and b > 0]
    if len(rets) < 20:
        return None
    return (statistics.pstdev(rets) / math.sqrt(60)) or None


def settle_average_dist(spot, sigma_ret, tau, locked_avg=None, locked_s=0.0):
    """Mean and sd of the 60-second settlement average, tau seconds before the deadline.
    Outside the final minute, the whole average is still to come. Inside it, part is locked in."""
    s_abs = spot * sigma_ret * TAIL          # price units per sqrt(second)
    if tau > 60:
        mean = spot
        var = s_abs ** 2 * ((tau - 60) + 60 / 3)
    else:
        done = 60 - tau
        avg_done = locked_avg if locked_avg is not None else spot
        mean = (done * avg_done + tau * spot) / 60
        var = (tau / 60) ** 2 * s_abs ** 2 * (tau / 3)
    return mean, math.sqrt(max(var, 1e-12))


def fair_above(strike, mean, sd):
    return 1 - ncdf((strike - mean) / sd)


def decide(m, fair):
    """(side, price, edge) if the live ask is at least MIN_EDGE cheaper than fair after fees, else None."""
    best = None
    ya, na = m["yask"], m["nask"]
    if 0 < ya < 1 and m["yask_sz"] >= QTY:
        e = fair - ya - fee(ya, QTY) / QTY
        if e >= MIN_EDGE:
            best = ("yes", ya, e)
    if 0 < na < 1 and m["ybid_sz"] >= QTY:
        e = (1 - fair) - na - fee(na, QTY) / QTY
        if e >= MIN_EDGE and (best is None or e > best[2]):
            best = ("no", na, e)
    return best


def open_db():
    db = sqlite3.connect(DB)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, ts REAL, coin TEXT, ticker TEXT, strike REAL,
      side TEXT, price REAL, qty INTEGER, fair REAL, edge REAL, tau REAL, spot REAL, sigma REAL,
      quote_age REAL, close TEXT, result TEXT, payout REAL, cost REAL);
    CREATE TABLE IF NOT EXISTS closes(event TEXT PRIMARY KEY, coin TEXT, close TEXT, cb_avg REAL);
    """)
    return db

# ---------------------------------------------------------------- live crypto prices


async def coinbase_stream():
    """Coinbase public ticker websocket. Falls back to polling the REST ticker if the socket fails."""
    import websockets
    last = {c: None for c in COINS}

    async def sampler():
        while True:
            now = int(time.time())
            for c in COINS:
                if last[c]:
                    q = prices[c]
                    if not q or q[-1][0] != now:
                        q.append((now, last[c]))
            await asyncio.sleep(0.25)
    asyncio.create_task(sampler())
    while True:
        try:
            async with websockets.connect("wss://ws-feed.exchange.coinbase.com", ping_interval=20) as ws:
                await ws.send(json.dumps({"type": "subscribe", "product_ids": [f"{c}-USD" for c in COINS],
                                          "channels": ["ticker"]}))
                async for msg in ws:
                    d = json.loads(msg)
                    if d.get("type") == "ticker" and d.get("price"):
                        last[d["product_id"].split("-")[0]] = float(d["price"])
        except Exception as e:
            print("websocket dropped, polling for a minute:", e)
            for _ in range(60):
                for c in COINS:
                    try:
                        r = await asyncio.to_thread(lambda c=c: json.load(urllib.request.urlopen(
                            urllib.request.Request(f"https://api.exchange.coinbase.com/products/{c}-USD/ticker",
                                                   headers={"User-Agent": "kalshi-paper"}), timeout=5)))
                        last[c] = float(r["price"])
                    except Exception:
                        pass
                await asyncio.sleep(1)

# ---------------------------------------------------------------- Kalshi side


def next_events():
    """{coin: (event_ticker, close_dt)} for the next hourly deadline of each coin (one request per coin)."""
    out = {}
    for coin, series in COINS.items():
        try:
            d = k.GET("/events", {"series_ticker": series, "status": "open", "limit": 50,
                                  "with_nested_markets": "true"})
        except Exception as e:
            print("event lookup failed", coin, e)
            continue
        best = None
        for ev in d.get("events") or []:
            ms = ev.get("markets") or []
            if not ms:
                continue
            close = k.parse_ts(ms[0].get("close_time") or "")
            if close and close.timestamp() > time.time() and (best is None or close < best[1]):
                best = (ev["event_ticker"], close)
        if best:
            out[coin] = best
    return out


def ladder(event):
    d = k.GET("/markets", {"event_ticker": event, "limit": 200})
    out = []
    for raw in d.get("markets") or []:
        if raw.get("strike_type") not in ("greater", "greater_or_equal") or raw.get("floor_strike") is None:
            continue
        m = k.norm(raw, {"event_ticker": event, "title": ""})
        m["strike"] = float(raw["floor_strike"])
        out.append(m)
    return out


async def watch_deadline(db, coin, event, close):
    """Poll this coin's ladder every 2 seconds until the deadline; paper-buy real mispricings."""
    traded = {r[0] for r in db.execute("SELECT ticker FROM trades WHERE ticker LIKE ?", (event + "%",))}
    close_ts = close.timestamp()
    while True:
        now = time.time()
        tau = close_ts - now
        if tau <= 1:
            break
        q = prices[coin]
        sigma = vol_per_sec(q)
        if not q or sigma is None or now - q[-1][0] > 5:
            await asyncio.sleep(POLL_S)
            continue
        spot = q[-1][1]
        locked = None
        if tau < 60:
            win = [p for s, p in q if s >= close_ts - 60]
            locked = sum(win) / len(win) if win else None
        mean, sd = settle_average_dist(spot, sigma, tau, locked)
        t0 = time.time()
        try:
            ms = await asyncio.to_thread(ladder, event)
        except Exception as e:
            print("ladder fetch failed", coin, e)
            await asyncio.sleep(POLL_S)
            continue
        quote_age = time.time() - t0
        for m in ms:
            if m["ticker"] in traded:
                continue
            fair = fair_above(m["strike"], mean, sd)
            d = decide(m, fair)
            if not d:
                continue
            side, price, edge = d
            cost = price * QTY + fee(price, QTY)
            db.execute("INSERT INTO trades(ts,coin,ticker,strike,side,price,qty,fair,edge,tau,spot,sigma,quote_age,"
                       "close,cost) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (time.time(), coin, m["ticker"], m["strike"], side, price, QTY, fair, edge, tau, spot,
                        sigma, quote_age, close.isoformat(), cost))
            db.commit()
            traded.add(m["ticker"])
            print(f"{coin} {tau:5.0f}s left: {side.upper()} {m['ticker']} @{price:.2f} fair {fair:.2f} edge {edge:+.2f}")
        await asyncio.sleep(max(0.2, POLL_S - (time.time() - t0)))
    # record our own 60-second Coinbase average, to compare with how Kalshi settles
    win = [p for s, p in prices[coin] if close_ts - 60 <= s <= close_ts]
    if win:
        db.execute("INSERT OR REPLACE INTO closes VALUES(?,?,?,?)", (event, coin, close.isoformat(), sum(win) / len(win)))
        db.commit()


def fetch_results(tickers):
    """Network part only (safe to run in a background thread): {ticker: 'yes'/'no'} for settled markets."""
    res = {}
    for i in range(0, len(tickers), 50):
        d = k.GET("/markets", {"tickers": ",".join(tickers[i:i + 50]), "limit": 100})
        for m in d.get("markets") or []:
            if m.get("result") in ("yes", "no"):
                res[m["ticker"]] = m["result"]
    return res


async def settle(db):
    """Database work stays on the main thread (SQLite rule); only the lookup runs in the background."""
    rows = db.execute("SELECT id, ticker, side, qty FROM trades WHERE result IS NULL AND close < ?",
                      (datetime.fromtimestamp(time.time() - 120, timezone.utc).isoformat(),)).fetchall()
    if not rows:
        return
    try:
        res = await asyncio.to_thread(fetch_results, sorted({r[1] for r in rows}))
    except Exception as e:
        print("settle lookup failed:", e)
        return
    for tid, tk, side, qty in rows:
        if tk in res:
            db.execute("UPDATE trades SET result=?, payout=? WHERE id=?", (res[tk], qty if res[tk] == side else 0, tid))
    db.commit()


# ---------------------------------------------------------------- report


def report(db, out="fastbot.html"):
    rows = db.execute("SELECT coin, side, price, qty, fair, edge, tau, quote_age, result, payout, cost FROM trades").fetchall()
    settled = [r for r in rows if r[8] in ("yes", "no")]
    pnl = sum(r[9] - r[10] for r in settled)
    spent = sum(r[10] for r in settled)
    won = sum(1 for r in settled if r[9] > r[10])

    def group(label, fn):
        g = {}
        for r in settled:
            g.setdefault(fn(r), []).append(r)
        body = "".join(
            f"<tr><td>{key}</td><td>{len(v)}</td><td>{sum(1 for r in v if r[9] > r[10])}</td>"
            f"<td class=\"{'pos' if sum(r[9]-r[10] for r in v) >= 0 else 'neg'}\">${sum(r[9]-r[10] for r in v):+.2f}</td>"
            f"<td>{sum(r[9]-r[10] for r in v) / max(sum(r[10] for r in v), 1e-9) * 100:+.1f}%</td>"
            f"<td>{statistics.mean(r[4] for r in v) * 100:.0f}% vs won {sum(1 for r in v if r[9] > 0) / len(v) * 100:.0f}%</td></tr>"
            for key, v in sorted(g.items()))
        return (f"<h2>{label}</h2><div class='scroll'><table><tr><th>Group</th><th>Trades</th><th>Won</th><th>P&amp;L</th>"
                f"<th>ROI</th><th>Model said vs actual</th></tr>{body}</table></div>")

    def tau_band(r):
        t = r[6]
        return "a: last 60 seconds" if t <= 60 else "b: 1-3 minutes" if t <= 180 else "c: 3-10 minutes"

    def edge_band(r):
        e = r[5]
        return "a: 3-5c" if e < 0.05 else "b: 5-10c" if e < 0.10 else "c: 10c+"
    closes = db.execute("SELECT COUNT(*) FROM closes").fetchone()[0]
    qa = [r[7] for r in rows]
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Fast crypto paper bot</title>
<style>
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:#1f2328; background:#f6f8fa; }}
main {{ max-width:900px; margin:0 auto; padding:20px 14px 60px; }} h1 {{ font-size:22px; margin:0 0 4px; }}
h2 {{ font-size:17px; margin:24px 0 8px; }} .muted {{ color:#656d76; font-size:12px; }} a {{ color:#0969da; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:14px 0; }}
.card {{ background:#fff; border:1px solid #d8dee4; border-radius:10px; padding:12px; }} .v {{ font-size:22px; font-weight:600; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid #d8dee4; border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #d8dee4; white-space:nowrap; }}
th {{ font-size:12px; color:#656d76; background:#fafbfc; }} tr:last-child td {{ border-bottom:0; }}
.pos {{ color:#1a7f37; font-weight:600; }} .neg {{ color:#cf222e; }}
</style></head><body><main>
<h1>Fast crypto paper bot</h1>
<div class="muted">Hourly BTC/ETH/SOL/XRP contracts, last 10 minutes before each deadline, prices checked every 2 seconds.
Updated {datetime.now(timezone.utc):%b %d, %H:%M UTC}. <a href="./">Back to portfolio</a></div>
<div class="cards">
<div class="card"><div class="muted">P&amp;L (settled)</div><div class="v {'pos' if pnl >= 0 else 'neg'}">${pnl:+.2f}</div>
<div class="muted">ROI {pnl / spent * 100 if spent else 0:+.1f}%</div></div>
<div class="card"><div class="muted">Trades</div><div class="v">{len(rows)}</div><div class="muted">{len(settled)} settled, {won} won</div></div>
<div class="card"><div class="muted">Deadlines watched</div><div class="v">{closes}</div></div>
<div class="card"><div class="muted">Kalshi price fetch</div><div class="v">{statistics.median(qa) if qa else 0:.2f}s</div><div class="muted">median quote age at decision</div></div>
</div>
<p>Each trade paper-buys 10 contracts at Kalshi's real ask, fetched seconds before the decision, only when the model's fair
price beats it by 3&cent;+ after fees. A live bot would also need its order to arrive before the price moves, so treat
small edges with caution.</p>
{group("By time before the deadline", tau_band)}
{group("By edge size", edge_band)}
{group("By coin", lambda r: r[0])}
</main></body></html>"""
    with open(out, "w") as fh:
        fh.write(page)

# ---------------------------------------------------------------- main loop


async def main_loop(minutes):
    db = open_db()
    asyncio.create_task(coinbase_stream())
    end = time.time() + minutes * 60
    watching, events, last_lookup, last_settle = {}, {}, 0, 0
    while time.time() < end:
        now = time.time()
        if now - last_lookup > 120:
            events = await asyncio.to_thread(next_events)
            last_lookup = now
        for coin, (event, close) in events.items():
            tau = close.timestamp() - now
            if 0 < tau <= WINDOW_S and event not in watching:
                watching[event] = asyncio.create_task(watch_deadline(db, coin, event, close))
                print(f"watching {coin} {event}, {tau:.0f}s to deadline")
        for ev in [e for e, t in watching.items() if t.done()]:
            exc = watching[ev].exception()
            if exc:
                print("watcher error", ev, exc)
            del watching[ev]
            last_lookup = 0   # move on to the next deadline
        if now - last_settle > 300:
            await settle(db)
            report(db)
            last_settle = now
        await asyncio.sleep(1)
    await settle(db)
    report(db)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=330)
    a = ap.parse_args()
    asyncio.run(main_loop(a.minutes))
