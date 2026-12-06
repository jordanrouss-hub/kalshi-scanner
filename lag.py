#!/usr/bin/env python3
"""
Lag study: once a market is effectively decided, how long does its price take to catch up?

For each recently settled market, read 1-minute price history for the final hours. Find the moment the
eventual winner's YES-side price first reached 90c and stayed there to the end (the outcome was effectively
known), then measure how many minutes it took for the winner to cost 99c (nothing left to win), and how
much a buyer could have made in between. Also counts "false alarms": a side hit 90c, then lost.

Grouped by market type (series), so we can see where a slower, smaller trader could still get there first.
  python3 lag.py --days 10 --max 5000
"""
import argparse
import html
import json
import os
import random
import time
import urllib.error
from datetime import datetime, timezone

import kalshi_paper as k
import calibrate

HOURS = 6          # look at the final 6 hours before the market's expected resolution
TRIGGER = 0.90     # winner's price first reaching this...
DONE = 0.99        # ...until it costs this much (nothing left to win)


def minute_prices(m):
    """[(ts, yes_bid, yes_ask)] per minute for the final HOURS before expected resolution."""
    series = m["event_ticker"].split("-")[0]
    close = k.parse_ts(m.get("close_time") or "")
    ref = k.parse_ts(m.get("expected_expiration_time") or "") or close
    if not ref:
        return []
    if close and ref > close:
        ref = close
    end = int(ref.timestamp()) + 30 * 60          # a little past expected resolution
    d = k.GET(f"/series/{series}/markets/{m['ticker']}/candlesticks",
              {"start_ts": end - HOURS * 3600, "end_ts": end, "period_interval": 1})
    out = []
    for c in sorted(d.get("candlesticks") or [], key=lambda c: c.get("end_period_ts", 0)):
        yb = k.num((c.get("yes_bid") or {}).get("close_dollars"))
        ya = k.num((c.get("yes_ask") or {}).get("close_dollars"))
        if yb > 0 or 0 < ya < 1:
            out.append((c["end_period_ts"], yb, ya))
    return out


def analyze(prices, result):
    """Winner-side view: when did it first hit TRIGGER and stay; minutes to DONE; profit available."""
    if len(prices) < 10:
        return None
    # convert to the winner's side: its bid and ask
    side = []
    for ts, yb, ya in prices:
        if result == "yes":
            side.append((ts, yb, ya if 0 < ya < 1 else None))
        else:
            side.append((ts, 1 - ya if 0 < ya < 1 else 0, 1 - yb if yb > 0 else None))
    # first index from which the winner's bid stays >= TRIGGER for good
    start = None
    for i in range(len(side)):
        if all(b >= TRIGGER for _, b, _ in side[i:]):
            start = i
            break
    if start is None:
        return None
    window, profits = 0, []
    for ts, b, a in side[start:]:
        if a is not None and a >= DONE:
            break
        window += 1
        if a is not None:
            profits.append(1 - a - 0.07 * a * (1 - a))   # buy the winner at its ask, after fees
    return {"minutes": window, "best": max(profits) if profits else 0.0,
            "avg": sum(profits) / len(profits) if profits else 0.0}


def false_alarm(prices, result):
    """Did the eventual LOSER's price sit at >= TRIGGER for 10+ minutes at some point?"""
    run = 0
    for ts, yb, ya in prices:
        loser_bid = yb if result == "no" else (1 - ya if 0 < ya < 1 else 0)
        run = run + 1 if loser_bid >= TRIGGER else 0
        if run >= 10:
            return True
    return False


def collect(days, limit, existing):
    have = {r["ticker"] for r in existing}
    cats = {}
    try:
        cats = {s["ticker"]: s.get("category") or "Other" for s in k.GET("/series").get("series") or []}
    except Exception as e:
        print("category lookup failed:", e)
    markets = [m for m in calibrate.settled_markets(days, limit) if m["ticker"] not in have]
    print(f"{len(markets)} new settled markets")
    out = list(existing)
    for i, m in enumerate(markets):
        try:
            prices = minute_prices(m)
        except urllib.error.HTTPError:
            continue
        except Exception as e:
            print("skip", m["ticker"], e)
            continue
        series = m["event_ticker"].split("-")[0]
        a = analyze(prices, m["result"])
        out.append(dict(ticker=m["ticker"], series=series, title=(m.get("title") or "")[:100],
                        cat=k.refine_category(cats.get(series, "Other"), m.get("title") or "", m["ticker"]),
                        decided=bool(a), minutes=a["minutes"] if a else None,
                        best=a["best"] if a else None, avg=a["avg"] if a else None,
                        false_alarm=false_alarm(prices, m["result"]), close=m.get("close_time", "")))
        if i % 250 == 0:
            print(f"  {i}/{len(markets)}")
        time.sleep(0.08)
    return out


def summarize(rows):
    n = len(rows)
    dec = [r for r in rows if r["decided"]]
    fa = sum(r["false_alarm"] for r in rows)
    mins = sorted(r["minutes"] for r in dec)
    slow = [r for r in dec if r["minutes"] >= 5]
    return dict(n=n, decided=len(dec), false=fa, median_min=mins[len(mins) // 2] if mins else 0,
                slow=len(slow), avg_profit=sum(r["avg"] for r in slow) / len(slow) if slow else 0.0,
                title=rows[0]["title"], cat=rows[0]["cat"])


def render(rows):
    groups = {}
    for r in rows:
        groups.setdefault(r["series"], []).append(r)
    stats = [(s, summarize(rs)) for s, rs in groups.items() if len(rs) >= 15]
    # most promising first: many slow windows, real money left, few false alarms
    stats.sort(key=lambda x: -(x[1]["slow"] / x[1]["n"]) * x[1]["avg_profit"] * (1 - x[1]["false"] / x[1]["n"]))
    body = []
    for s, st in stats[:60]:
        fa_rate = st["false"] / st["n"]
        slow_rate = st["slow"] / st["n"]
        good = slow_rate >= 0.2 and st["avg_profit"] >= 0.02 and fa_rate <= 0.03
        body.append(f"<tr class=\"{'hl' if good else ''}\"><td><b>{html.escape(s)}</b>"
                    f"<div class='muted'>{html.escape(st['title'][:60])}</div></td><td>{html.escape(st['cat'])}</td>"
                    f"<td>{st['n']}</td><td>{slow_rate * 100:.0f}%</td><td>{st['median_min']}</td>"
                    f"<td>{st['avg_profit'] * 100:.1f}&cent;</td><td>{fa_rate * 100:.1f}%</td></tr>")
    cats = {}
    for r in rows:
        cats.setdefault(r["cat"], []).append(r)
    cat_rows = []
    for c, rs in sorted(cats.items(), key=lambda x: -len(x[1])):
        st = summarize(rs)
        cat_rows.append(f"<tr><td>{html.escape(c)}</td><td>{st['n']}</td><td>{st['slow'] / st['n'] * 100:.0f}%</td>"
                        f"<td>{st['median_min']}</td><td>{st['avg_profit'] * 100:.1f}&cent;</td>"
                        f"<td>{st['false'] / st['n'] * 100:.1f}%</td></tr>")
    head = ("<tr><th>Market type</th><th>Category</th><th>Markets</th><th>Slow to catch up</th>"
            "<th>Median minutes</th><th>Left on table</th><th>False alarms</th></tr>")
    chead = ("<tr><th>Category</th><th>Markets</th><th>Slow to catch up</th><th>Median minutes</th>"
             "<th>Left on table</th><th>False alarms</th></tr>")
    updated = datetime.now(timezone.utc).strftime("%b %d, %Y %H:%M UTC")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Kalshi lag study</title>
<style>
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:#1f2328; background:#f6f8fa; }}
main {{ max-width:1000px; margin:0 auto; padding:20px 14px 60px; }} h1 {{ font-size:22px; margin:0 0 4px; }}
h2 {{ font-size:17px; margin:26px 0 8px; }} .muted {{ color:#656d76; font-size:12px; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid #d8dee4; border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #d8dee4; }}
th {{ font-size:12px; color:#656d76; background:#fafbfc; white-space:nowrap; }} tr:last-child td {{ border-bottom:0; }}
.hl {{ background:#dafbe1; }} a {{ color:#0969da; }}
</style></head><body><main>
<h1>Lag study: who's slow to catch up?</h1>
<div class="muted">{len(rows):,} settled markets. Updated {updated}. <a href="./">Back to portfolio</a></div>
<p>Once the eventual winner reached 90&cent; and never looked back, how long until it cost 99&cent;?
<b>Slow to catch up</b> = share of markets where that took 5+ minutes (room for a bot checking every few seconds).
<b>Left on table</b> = average profit per contract buying the winner during that window, after fees.
<b>False alarms</b> = markets where the eventual loser sat at 90&cent;+ for 10+ minutes (the risk of jumping early).
Green rows: 20%+ slow, 2&cent;+ left, under 3% false alarms. Those are worth a closer look.</p>
<h2>By market type (most promising first)</h2>
<div class="scroll"><table>{head}{"".join(body)}</table></div>
<h2>By category</h2>
<div class="scroll"><table>{chead}{"".join(cat_rows)}</table></div>
</main></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--max", type=int, default=5000)
    ap.add_argument("--data", default="lag.json")
    ap.add_argument("--out", default="lag.html")
    a = ap.parse_args()
    existing = json.load(open(a.data)) if os.path.exists(a.data) else []
    rows = collect(a.days, a.max, existing)
    with open(a.data, "w") as fh:
        json.dump(rows, fh)
    with open(a.out, "w") as fh:
        fh.write(render(rows))
    print(f"{len(rows)} markets in the lag study")


if __name__ == "__main__":
    main()
