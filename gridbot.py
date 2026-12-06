#!/usr/bin/env python3
"""
Paper grid bot on live Coinbase prices. Paper only: no account, no orders.

A grid bot places buy orders at fixed steps below the price and sell orders at fixed steps above it.
Every time the price dips through a level it buys; every rise through the next level up sells that coin again,
pocketing the step minus fees. It earns in sideways markets and suffers in strong trends.

Paper $10,000 split across BTC, ETH and SOL, each tested at two step sizes (1% and 2%), with Coinbase's
small-account fees: 0.40% for resting (maker) orders, 0.60% for the first market buy.
Compared against simply buying and holding the same coins.
  python3 gridbot.py --minutes 330
"""
import argparse
import asyncio
import json
import os
import time
from datetime import datetime, timezone

import fastbot   # reuses the live Coinbase price stream

COINS = ("BTC", "ETH", "SOL")
STEPS = (0.01, 0.02)
LEVELS = 8                 # levels above and below the start price
MAKER, TAKER = 0.004, 0.006
CAPITAL = 10000.0
STATE = "gridbot.json"


def new_grid(coin, step, price, capital):
    """Half the capital bought as coin at the start (market order); half kept as cash for the buy levels."""
    levels = [price * (1 + step) ** i for i in range(-LEVELS, LEVELS + 1)]
    per_level = capital / (2 * LEVELS)
    coin_bought = (capital / 2) * (1 - TAKER) / price
    g = dict(coin=coin, step=step, start_price=price, start=time.time(), capital=capital, cash=capital / 2,
             qty=coin_bought, fees=(capital / 2) * TAKER, cycles=0, levels=levels, orders={}, last=price,
             hold_qty=capital * (1 - TAKER) / price)   # benchmark: put it all in and hold
    sell_qty = coin_bought / LEVELS
    for i, lv in enumerate(levels):
        if lv < price * 0.9999:
            g["orders"][str(i)] = ["buy", per_level / lv]
        elif lv > price * 1.0001:
            g["orders"][str(i)] = ["sell", sell_qty]
    return g


def on_price(g, price):
    """Fill every resting order the price moved through since the last tick (limit orders fill at their level)."""
    lo, hi = min(g["last"], price), max(g["last"], price)
    for key in sorted(g["orders"], key=int):
        i = int(key)
        side, q = g["orders"][key]
        lv = g["levels"][i]
        if not lo <= lv <= hi:
            continue
        if side == "buy" and price <= lv and g["cash"] >= lv * q * (1 + MAKER):
            g["cash"] -= lv * q * (1 + MAKER)
            g["fees"] += lv * q * MAKER
            g["qty"] += q
            del g["orders"][key]
            if i + 1 < len(g["levels"]):
                g["orders"][str(i + 1)] = ["sell", q]      # sell it one step higher
        elif side == "sell" and price >= lv and g["qty"] >= q - 1e-12:
            g["cash"] += lv * q * (1 - MAKER)
            g["fees"] += lv * q * MAKER
            g["qty"] -= q
            g["cycles"] += 1
            del g["orders"][key]
            if i - 1 >= 0:
                g["orders"][str(i - 1)] = ["buy", q]       # buy it back one step lower
    g["last"] = price


def value(g, price):
    return g["cash"] + g["qty"] * price


def report(grids, out="gridbot.html"):
    rows, tot, tot_hold, start = [], 0.0, 0.0, None
    for key, g in sorted(grids.items()):
        p = g["last"]
        v, h = value(g, p), g["hold_qty"] * p
        tot += v / len(STEPS)          # each coin's capital is shared conceptually across step sizes
        tot_hold += h / len(STEPS)
        start = min(start or g["start"], g["start"])
        inside = g["levels"][0] <= p <= g["levels"][-1]
        rows.append(f"<tr><td>{g['coin']}</td><td>{g['step'] * 100:.0f}%</td><td>${v:,.2f}</td>"
                    f"<td class=\"{'pos' if v >= g['capital'] else 'neg'}\">{(v / g['capital'] - 1) * 100:+.2f}%</td>"
                    f"<td>{(h / g['capital'] - 1) * 100:+.2f}%</td>"
                    f"<td class=\"{'pos' if v >= h else 'neg'}\">${v - h:+,.2f}</td><td>{g['cycles']}</td>"
                    f"<td>${g['fees']:,.2f}</td><td>{'yes' if inside else 'NO: price left the grid'}</td></tr>")
    hours = (time.time() - start) / 3600 if start else 0
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Grid bot (paper)</title>
<style>
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:#1f2328; background:#f6f8fa; }}
main {{ max-width:900px; margin:0 auto; padding:20px 14px 60px; }} h1 {{ font-size:22px; margin:0 0 4px; }}
.muted {{ color:#656d76; font-size:12px; }} a {{ color:#0969da; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:14px 0; }}
.card {{ background:#fff; border:1px solid #d8dee4; border-radius:10px; padding:12px; }} .v {{ font-size:22px; font-weight:600; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid #d8dee4; border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #d8dee4; white-space:nowrap; }}
th {{ font-size:12px; color:#656d76; background:#fafbfc; }} tr:last-child td {{ border-bottom:0; }}
.pos {{ color:#1a7f37; font-weight:600; }} .neg {{ color:#cf222e; }}
</style></head><body><main>
<h1>Grid bot on Coinbase (paper $10,000)</h1>
<div class="muted">Live Coinbase prices, real small-account fees. Running {hours:.1f} hours.
Updated {datetime.now(timezone.utc):%b %d, %H:%M UTC}. <a href="./">Back to portfolio</a></div>
<div class="cards">
<div class="card"><div class="muted">Grid bot value</div><div class="v">${tot:,.2f}</div>
<div class="{'pos' if tot >= CAPITAL else 'neg'}">{(tot / CAPITAL - 1) * 100:+.2f}%</div></div>
<div class="card"><div class="muted">Just buying and holding</div><div class="v">${tot_hold:,.2f}</div>
<div class="{'pos' if tot_hold >= CAPITAL else 'neg'}">{(tot_hold / CAPITAL - 1) * 100:+.2f}%</div></div>
<div class="card"><div class="muted">Grid vs holding</div><div class="v {'pos' if tot >= tot_hold else 'neg'}">${tot - tot_hold:+,.2f}</div></div>
</div>
<p>Each coin gets a third of the $10,000, tested separately at a 1% and a 2% step between grid levels. A grid only beats
holding when prices bounce up and down without trending; the "price left the grid" column shows when a trend has
pushed it out of range (all cash after a big rise, all coin after a big drop).</p>
<div class="scroll"><table><tr><th>Coin</th><th>Step</th><th>Value</th><th>Grid</th><th>Hold</th><th>Grid vs hold</th>
<th>Round trips</th><th>Fees paid</th><th>In range</th></tr>{"".join(rows)}</table></div>
</main></body></html>"""
    with open(out, "w") as fh:
        fh.write(page)


async def main_loop(minutes):
    grids = json.load(open(STATE)) if os.path.exists(STATE) else {}
    asyncio.create_task(fastbot.coinbase_stream())
    end = time.time() + minutes * 60
    last_save = 0
    while time.time() < end:
        for coin in COINS:
            q = fastbot.prices[coin]
            if not q or time.time() - q[-1][0] > 10:
                continue
            p = q[-1][1]
            for step in STEPS:
                key = f"{coin}-{step}"
                if key not in grids:
                    grids[key] = new_grid(coin, step, p, CAPITAL / len(COINS))
                    print("started grid", key, "at", p)
                on_price(grids[key], p)
        if time.time() - last_save > 120 and grids:
            with open(STATE, "w") as fh:
                json.dump(grids, fh)
            report(grids)
            last_save = time.time()
        await asyncio.sleep(1)
    with open(STATE, "w") as fh:
        json.dump(grids, fh)
    report(grids)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=330)
    asyncio.run(main_loop(ap.parse_args().minutes))
