#!/usr/bin/env python3
"""
Real-money bot, two small strategies, hard limits. Stateless: every decision is rebuilt from the Kalshi
account itself (resting orders, positions, today's fills), so nothing about the account is stored or
published anywhere. The repo is public, so this prints nothing and writes only a run status.

Mode comes from live_mode.txt in the repo: off | dry | on   (edit that file to stop everything)

  1. Hourly Bitcoin (KXBTCD): buy the side our spot/volatility model says is underpriced by 8c+ after fees,
     10-55 minutes before the hour. One position per market, at most $4 a trade, at most 6 trades a day.
     Uses only cash on the crypto shard (funded once, by hand); it never moves money there itself.
  2. Liquidity rewards: rest a YES bid and a NO bid at the best prices in up to 5 quiet reward markets,
     about $5 a side. Skips fast-news series. Stops quoting a market once anything there gets filled.
"""
import json
import sqlite3
import math
import os
import sys
import time
from datetime import datetime, timezone

import kalshi_paper as k
import models
import live

BTC = dict(series="KXBTCD", min_edge=0.08, max_cost=2.0, max_trades_day=60, max_per_hour=4, min_mins=10, max_mins=55,
           day_loss_stop=24.0)
LIPL = dict(markets=5, side_dollars=5.0, min_price=0.08, max_price=0.92, max_vol24=3000)
SKIP = ("TRUTH", "TRUMP", "MENTION", "SAY", "TWEET", "POST", "ELON", "MUSK", "GAME", "MATCH", "SPREAD",
        "TOTAL", "BTC", "ETH", "SOL", "XRP", "DOGE", "INX", "NASDAQ", "WEATHER", "HIGH", "LOW", "TEMP")
STATUS = {}


def mode():
    """Read live_mode.txt from the latest main branch every minute, so editing it stops the bot fast."""
    import subprocess
    try:
        subprocess.run(["git", "fetch", "-q", "--depth=1", "origin", "main"], timeout=30, check=False)
        r = subprocess.run(["git", "show", "origin/main:live_mode.txt"], capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return r.stdout.strip().lower()
    except Exception:  # noqa: BLE001
        pass
    try:
        return open("live_mode.txt").read().strip().lower()
    except OSError:
        return "off"


def today_start():
    n = datetime.now(timezone.utc)
    return int(datetime(n.year, n.month, n.day, tzinfo=timezone.utc).timestamp())


def account(kc):
    """Resting orders, positions and today's fills, straight from Kalshi."""
    _, o = kc.req("GET", "/portfolio/orders", {"status": "resting", "limit": 200})
    _, p = kc.req("GET", "/portfolio/positions", {"limit": 200, "count_filter": "position"})
    _, f = kc.req("GET", "/portfolio/fills", {"min_ts": today_start(), "limit": 200})
    orders = o.get("orders") or []
    pos = {x["ticker"]: k.num(x.get("position_fp") or x.get("position")) for x in p.get("market_positions") or []}
    fills = f.get("fills") or []
    return orders, pos, fills


# ---------------------------------------------------------------- 1. hourly bitcoin

def fill_cost(x):
    """Dollars paid for one fill (a NO buy may be reported as a YES sell at 1 - price)."""
    def px(side):
        v = x.get(f"{side}_price_dollars")
        return k.num(v) if v not in (None, "") else k.num(x.get(f"{side}_price")) / 100
    n = k.num(x.get("count_fp") or x.get("count"))
    side, action = x.get("side"), x.get("action", "buy")
    if side in ("bid", "ask"):
        p = k.num(x.get("price") or x.get("yes_price_dollars"))
        return n * (p if side == "bid" else 1 - p)
    if action == "sell":
        return n * (1 - px(side))
    return n * px(side)


def _dollars(x, name):
    v = x.get(f"{name}_dollars")
    if v not in (None, ""):
        return k.num(v)
    v = x.get(name)
    return None if v in (None, "") else k.num(v) / 100


def btc_net_today(kc, fills):
    """Today's Bitcoin result from Kalshi's own settlement records (payout minus what those contracts
    cost), minus the cost of Bitcoin positions still open. Returns None, so nothing is stopped, whenever
    a field it needs is missing: a misread must never halt trading."""
    try:
        code, d = kc.req("GET", "/portfolio/settlements", {"min_ts": today_start(), "limit": 200})
        if code != 200:
            return None
        net = 0.0
        for x in d.get("settlements") or []:
            if not str(x.get("ticker", "")).startswith(BTC["series"]):
                continue
            rev = _dollars(x, "revenue")
            cost = sum(c for c in (_dollars(x, "yes_total_cost"), _dollars(x, "no_total_cost")) if c is not None)
            if rev is None or cost == 0:
                STATUS["btc_note"] = "settlement fields not read"
                return None
            net += rev - cost
        code, p = kc.req("GET", "/portfolio/positions", {"limit": 200, "count_filter": "position"})
        for x in (p.get("market_positions") or []) if code == 200 else []:
            if str(x.get("ticker", "")).startswith(BTC["series"]):
                ex = _dollars(x, "market_exposure")
                if ex is None:
                    return None
                net -= ex
        return net
    except Exception:  # noqa: BLE001
        return None


def btc(kc, live_on, pos, fills):
    trades_today = sum(1 for x in fills if str(x.get("ticker", "")).startswith(BTC["series"]))
    net = btc_net_today(kc, fills)
    if net is not None and net <= -BTC["day_loss_stop"]:
        STATUS["btc"] = "daily loss stop"
        return
    if trades_today >= BTC["max_trades_day"]:
        STATUS["btc"] = "daily cap reached"
        return
    per_event = {}
    for x in fills:
        t = str(x.get("ticker", ""))
        if t.startswith(BTC["series"]) and x.get("action") == "buy":
            per_event[t.rsplit("-", 1)[0]] = per_event.get(t.rsplit("-", 1)[0], 0) + 1
    state = models.coin_state("BTC")
    if not state:
        STATUS["btc"] = "no spot"
        return
    spot, vol = state
    d = k.GET("/markets", {"series_ticker": BTC["series"], "status": "open", "limit": 1000})
    now = datetime.now(timezone.utc)
    best = None
    for raw in d.get("markets") or []:
        m = k.norm(raw, {"event_ticker": raw.get("event_ticker", ""), "title": raw.get("title", "")})
        mins = k.days_until(m["close"], now) * 1440
        if not BTC["min_mins"] <= mins <= BTC["max_mins"] or m["ticker"] in pos:
            continue
        if per_event.get(m["ticker"].rsplit("-", 1)[0], 0) >= BTC["max_per_hour"]:   # same hour = same bet
            continue
        lo, st = m["floor"], m["strike_type"]
        if st not in ("greater", "greater_or_equal") or not lo:
            continue
        sd = vol * math.sqrt(mins)
        fair = 1 - models.ncdf(math.log(lo / spot) / sd)
        if not 0.05 <= fair <= 0.95:
            continue
        for side, price, ok in (("yes", m["yask"], k.can_buy_yes(m)), ("no", m["nask"], k.can_buy_no(m))):
            if not ok:
                continue
            p_win = fair if side == "yes" else 1 - fair
            edge = p_win - price - 0.07 * price * (1 - price)
            if edge >= BTC["min_edge"] and (best is None or edge > best[0]):
                best = (edge, m, side, price)
    if not best:
        STATUS["btc"] = "no edge"
        return
    edge, m, side, _ = best
    fm = models.fresh_quote(m)                        # confirm against a fresh price
    if not fm:
        return
    price = fm["yask"] if side == "yes" else fm["nask"]
    p_win = (1 - models.ncdf(math.log(m["floor"] / spot) / (vol * math.sqrt(max(k.days_until(m["close"], now) * 1440, 1)))))
    p_win = p_win if side == "yes" else 1 - p_win
    if not 0 < price < 1 or p_win - price - 0.07 * price * (1 - price) < BTC["min_edge"]:
        STATUS["btc"] = "edge gone on fresh quote"
        return
    qty = int(BTC["max_cost"] // price)
    if qty < 1:
        return
    STATUS["btc"] = "would buy" if not live_on else "bought"
    if live_on:
        health(*kc.buy(m["ticker"], side, qty, price, post_only=False, tag="btc", tif="immediate_or_cancel"))


# ---------------------------------------------------------------- 2. liquidity rewards

def order_bid(o):
    """(side we are bidding on, price) for a resting order, whichever way Kalshi reports it.
    A NO bid at p can show up as a YES sell at 1-p."""
    def px(s_):
        v = o.get(f"{s_}_price_dollars")
        return k.num(v) if v not in (None, "") else k.num(o.get(f"{s_}_price")) / 100
    side, action = o.get("side"), o.get("action", "buy")
    if side in ("bid", "ask"):                       # V2 shape: quoted on YES
        p = k.num(o.get("price") or o.get("yes_price_dollars"))
        return ("yes", p) if side == "bid" else ("no", round(1 - p, 4))
    if action == "sell":
        return ("no", round(1 - px("yes"), 4)) if side == "yes" else ("yes", round(1 - px("no"), 4))
    return side, px(side)

MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV",
                                      "DEC"), 1)}


# Kalshi blocks these categories for the state the bot's server sits in, so never quote them
BLOCKED_CATS = {"sports", "elections", "politics", "culture", "tech and science", "science and technology", "mentions",
                "entertainment", "social"}
_cats = {}


def restricted(ticker):
    series = ticker.split("-")[0]
    if series not in _cats:
        try:
            _cats[series] = ((k.GET(f"/series/{series}").get("series") or {}).get("category") or "").lower()
        except Exception:  # noqa: BLE001
            _cats[series] = "unknown"
    c = _cats[series]
    return c == "unknown" or any(b in c for b in BLOCKED_CATS)


def period_over(ticker):
    """True when the ticker's date code (e.g. 26DEC06) is today or earlier: the thing being measured has
    already happened and someone may know the answer before it's published. Those markets are the worst
    place to rest orders."""
    import re
    for part in ticker.split("-")[1:]:
        m = re.match(r"(\d{2})([A-Z]{3})(\d{2})", part)
        if m and m.group(2) in MONTHS:
            try:
                d = datetime(2000 + int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)), tzinfo=timezone.utc)
            except ValueError:
                return False
            return d.date() <= datetime.now(timezone.utc).date()
    return False


def lip(kc, live_on, orders, pos, fills):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
    progs = models.liquidity_programs(db, datetime.now(timezone.utc))
    mine = {}
    for o in orders:
        if str(o.get("client_order_id", "")).startswith("lip"):
            mine.setdefault(o["ticker"], []).append(o)
    filled = {x.get("ticker") for x in fills} | set(pos)
    # candidates: quiet, mid-priced, not fast news, ranked by reward per day
    cands = []
    for pr in progs:
        t = pr.get("market_ticker") or ""
        if any(w in t.upper() for w in SKIP) or period_over(t) or restricted(t):
            continue
        st, en = k.parse_ts(pr.get("start_date")), k.parse_ts(pr.get("end_date"))
        days = max((en - st).total_seconds(), 1) / 86400
        cands.append((k.num(pr.get("period_reward")) / 10000 / days, t, pr))
    cands.sort(reverse=True)
    keep, placed, cancelled, events_used = set(), 0, 0, set()
    for per_day, t, pr in cands:
        if len(keep) >= LIPL["markets"]:
            break
        if t in filled:                                # filled before: hold to settlement, stop quoting
            continue
        ev = t.rsplit("-", 1)[0]
        if ev in events_used:                          # one market per event: spread the risk
            continue
        try:
            mk = (k.GET(f"/markets/{t}").get("market") or {})
            ob = k.GET(f"/markets/{t}/orderbook", {"depth": 10}).get("orderbook_fp") or {}
        except Exception:
            continue
        if k.num(mk.get("volume_24h_fp")) > LIPL["max_vol24"]:
            continue
        yes = [(k.num(p), k.num(q)) for p, q in ob.get("yes_dollars") or []]
        no = [(k.num(p), k.num(q)) for p, q in ob.get("no_dollars") or []]
        if not yes or not no:
            continue
        yb, nb = max(p for p, _ in yes), max(p for p, _ in no)
        if not (LIPL["min_price"] <= yb <= LIPL["max_price"] and LIPL["min_price"] <= nb <= LIPL["max_price"]):
            continue
        if yb + nb >= 1:
            continue
        keep.add(t)
        events_used.add(ev)
        want = {"yes": yb, "no": nb}
        have = {}
        for o in mine.get(t, []):
            side, price = order_bid(o)
            if side in have or abs(price - want[side]) > 1e-6:   # duplicate or no longer at the best price
                cancelled += 1
                if live_on:
                    kc.cancel(o["order_id"])
            else:
                have[side] = o
        for side, price in want.items():
            if side in have:
                continue
            qty = int(LIPL["side_dollars"] // price)
            if qty >= 1:
                placed += 1
                if live_on:
                    health(*kc.buy(t, side, qty, price, post_only=True, tag="lip"))
    for t, os_ in mine.items():                        # markets we no longer want
        if t not in keep:
            for o in os_:
                cancelled += 1
                if live_on:
                    kc.cancel(o["order_id"])
    STATUS["lip"] = dict(markets=len(keep), placed=placed, cancelled=cancelled)
    STATUS["lip_markets"] = sorted(keep)


def health(code, r):
    """Order health only (did Kalshi accept it, and if not why): no tickers, prices or amounts."""
    if code in (200, 201):
        STATUS["accepted"] = STATUS.get("accepted", 0) + 1
    else:
        err = (r or {}).get("error")
        STATUS.setdefault("rejected", []).append(err.get("code") if isinstance(err, dict) else str(code))


def run_once():
    md = mode()
    STATUS.clear()
    STATUS.update(ts=datetime.now(timezone.utc).isoformat(timespec="seconds"), mode=md)
    if md not in ("dry", "on"):
        if md == "off":
            try:
                live.Kalshi().cancel_all()             # off means nothing left resting
            except Exception:
                pass
        return
    kc = live.Kalshi()
    orders, pos, fills = account(kc)
    for name, fn in (("btc", lambda: btc(kc, md == "on", pos, fills)),
                     ("lip", lambda: lip(kc, md == "on", orders, pos, fills))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            STATUS[name + "_error"] = type(e).__name__
    models._spot.clear()


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 0
    end = time.time() + minutes * 60
    while True:
        run_once()
        # dry runs may publish what they would do; live runs publish only that they ran
        out = dict(STATUS) if STATUS.get("mode") == "dry" else {x: STATUS.get(x) for x in ("ts", "mode", "accepted", "rejected", "btc", "btc_note")}
        out["errors"] = [x for x in STATUS if x.endswith("_error")]
        json.dump(out, open("live_status.json", "w"))
        if time.time() >= end:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
