#!/usr/bin/env python3
"""
Calibration study: when Kalshi priced a contract at X cents, how often did it actually win?

Pulls recently settled markets, looks up each one's bid/ask 1, 6 and 24 hours before it was
expected to resolve (from Kalshi's public price history), and compares that to the result.
Results accumulate in calibration.json, so every run adds to the dataset.

  python3 calibrate.py --days 14 --max 6000
"""
import argparse
import html
import json
import math
import os
import random
import time
import urllib.error
from datetime import datetime, timezone

import kalshi_paper as k

HORIZONS = (1, 6, 24)                      # hours before expected resolution
FINE = [(i / 20, (i + 1) / 20) for i in range(20)]          # 5-cent buckets
COARSE = [(0, .1), (.1, .3), (.3, .5), (.5, .7), (.7, .9), (.9, 1.0001)]


def settled_markets(days, limit):
    since = int(time.time()) - days * 86400
    out, cursor, params = [], "", {"status": "settled", "min_close_ts": since, "limit": 1000,
                                   "mve_filter": "exclude"}
    while True:
        p = dict(params, **({"cursor": cursor} if cursor else {}))
        try:
            d = k.GET("/markets", p)
        except urllib.error.HTTPError as e:
            if e.code == 400 and "mve_filter" in params:   # older API: drop the optional filter
                params.pop("mve_filter")
                continue
            raise
        batch = d.get("markets") or []
        for m in batch:
            if (m.get("market_type", "binary") == "binary" and m.get("result") in ("yes", "no")
                    and k.num(m.get("volume_fp")) >= 50):
                out.append(m)
        cursor = d.get("cursor") or ""
        if not cursor or not batch or len(out) > limit * 4:
            break
        time.sleep(0.1)
    random.Random(7).shuffle(out)
    return out[:limit]


def snapshots(m):
    """Bid/ask at each horizon before the market's expected resolution time."""
    series = m["event_ticker"].split("-")[0]
    close = k.parse_ts(m.get("close_time") or "")
    ref = k.parse_ts(m.get("expected_expiration_time") or "") or close
    if not ref:
        return {}
    if close and ref > close:
        ref = close
    end = int(ref.timestamp())
    d = k.GET(f"/series/{series}/markets/{m['ticker']}/candlesticks",
              {"start_ts": end - 26 * 3600, "end_ts": end, "period_interval": 60})
    candles = sorted(d.get("candlesticks") or [], key=lambda c: c.get("end_period_ts", 0))
    out = {}
    for h in HORIZONS:
        target, best = end - h * 3600, None
        for c in candles:
            if c.get("end_period_ts", 0) <= target:
                best = c
        if not best:
            continue
        yb = k.num((best.get("yes_bid") or {}).get("close_dollars"))
        ya = k.num((best.get("yes_ask") or {}).get("close_dollars"))
        if yb > 0 and 0 < ya < 1 and ya - yb <= 0.10:   # skip empty or very wide books
            out[h] = (round(yb, 4), round(ya, 4))
    return out


def collect(days, limit, existing):
    cats = {}
    try:
        cats = {s["ticker"]: s.get("category") or "Other" for s in k.GET("/series").get("series") or []}
    except Exception as e:
        print("category lookup failed:", e)
    have = {r["ticker"] for r in existing}
    markets = [m for m in settled_markets(days, limit) if m["ticker"] not in have]
    print(f"{len(markets)} new settled markets to look up")
    new = []
    for i, m in enumerate(markets):
        try:
            snaps = snapshots(m)
        except urllib.error.HTTPError:
            continue
        except Exception as e:
            print("skip", m["ticker"], e)
            continue
        series = m["event_ticker"].split("-")[0]
        for h, (yb, ya) in snaps.items():
            new.append(dict(ticker=m["ticker"], cat=cats.get(series, "Other"), h=h, ybid=yb, yask=ya,
                            yes=1 if m["result"] == "yes" else 0, close=m.get("close_time", "")))
        if i % 200 == 0:
            print(f"  {i}/{len(markets)}")
        time.sleep(0.08)
    return existing + new


def stats(rows):
    n = len(rows)
    if not n:
        return None
    mid = sum((r["ybid"] + r["yask"]) / 2 for r in rows) / n
    rate = sum(r["yes"] for r in rows) / n
    # profit per contract buying at the ask, after Kalshi's taker fee (in dollars)
    ev_yes = sum(r["yes"] - r["yask"] - 0.07 * r["yask"] * (1 - r["yask"]) for r in rows) / n
    ev_no = sum((1 - r["yes"]) - (1 - r["ybid"]) - 0.07 * r["ybid"] * (1 - r["ybid"]) for r in rows) / n
    margin = 1.96 * math.sqrt(max(rate * (1 - rate), 0.0025) / n)
    return dict(n=n, mid=mid, rate=rate, ev_yes=ev_yes, ev_no=ev_no, margin=margin)


def bucket_rows(rows, buckets):
    out = []
    for lo, hi in buckets:
        rs = [r for r in rows if lo <= (r["ybid"] + r["yask"]) / 2 < hi]
        out.append(((lo, hi), stats(rs)))
    return out


def fmt_c(x):
    return f"{x * 100:+.1f}&cent;"


def render(records):
    n_mk = len({r["ticker"] for r in records})
    closes = sorted(r["close"] for r in records if r["close"])
    span = f"{closes[0][:10]} to {closes[-1][:10]}" if closes else "n/a"

    def table(rows, label_fn, show_ev=True):
        head = ("<tr><th>Price</th><th>Samples</th><th>Priced at</th><th>Actually won</th>"
                "<th>Buy YES (per contract)</th><th>Buy NO (per contract)</th></tr>")
        body = []
        for key, s in rows:
            if not s or s["n"] < 15:
                continue
            gap = s["rate"] - s["mid"]
            flag = abs(gap) > s["margin"]

            def ev(x):
                good = x > 0 and abs(gap) > s["margin"]
                return f'<td class="{"pos" if good else "neg" if x < 0 else ""}">{fmt_c(x)}{" *" if good else ""}</td>'
            body.append(f"<tr><td>{label_fn(key)}</td><td>{s['n']}</td><td>{s['mid'] * 100:.1f}%</td>"
                        f"<td class=\"{'hl' if flag else ''}\">{s['rate'] * 100:.1f}% "
                        f"<span class=\"muted\">&plusmn;{s['margin'] * 100:.1f}</span></td>"
                        f"{ev(s['ev_yes'])}{ev(s['ev_no'])}</tr>")
        if not body:
            return '<p class="muted">Not enough data yet.</p>'
        return f'<div class="scroll"><table>{head}{"".join(body)}</table></div>'

    def lab(b):
        return f"{b[0] * 100:.0f}&ndash;{min(b[1], 1) * 100:.0f}&cent;"

    sections = [f"<h2>All markets, all horizons</h2>{table(bucket_rows(records, FINE), lab)}"]
    for h in HORIZONS:
        rs = [r for r in records if r["h"] == h]
        sections.append(f"<h2>{h} hour{'s' if h > 1 else ''} before resolution</h2>"
                        f"{table(bucket_rows(rs, COARSE), lab)}")
    counts = {}
    for r in records:
        counts[r["cat"]] = counts.get(r["cat"], 0) + 1
    for cat, _ in sorted(counts.items(), key=lambda x: -x[1])[:8]:
        rs = [r for r in records if r["cat"] == cat]
        sections.append(f"<h2>{html.escape(cat)}</h2>{table(bucket_rows(rs, COARSE), lab)}")

    updated = datetime.now(timezone.utc).strftime("%b %d, %Y %H:%M UTC")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Kalshi calibration</title>
<style>
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:#1f2328; background:#f6f8fa; }}
main {{ max-width:980px; margin:0 auto; padding:20px 14px 60px; }} h1 {{ font-size:22px; margin:0 0 4px; }}
h2 {{ font-size:17px; margin:26px 0 8px; }} .muted {{ color:#656d76; font-size:12px; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid #d8dee4; border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #d8dee4; white-space:nowrap; }}
th {{ font-size:12px; color:#656d76; background:#fafbfc; }} tr:last-child td {{ border-bottom:0; }}
.pos {{ color:#1a7f37; font-weight:600; }} .neg {{ color:#cf222e; }} .hl {{ background:#fff8c5; }}
a {{ color:#0969da; }}
</style></head><body><main>
<h1>Kalshi calibration</h1>
<div class="muted">{n_mk:,} settled markets, {len(records):,} price snapshots, closing {span}. Updated {updated}.
<a href="./">Back to portfolio</a></div>
<p>Each row asks: when Kalshi priced contracts in this range, how often did they actually win?
<b>Buy YES / Buy NO</b> is the average profit per $1 contract if you had bought at the ask, after fees.
Green with * means the gap is bigger than random noise (the &plusmn; range). Highlighted rows win more or less often
than their price says. Markets in the same game or event move together, so treat small edges with caution.</p>
{"".join(sections)}
</main></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--max", type=int, default=6000)
    ap.add_argument("--data", default="calibration.json")
    ap.add_argument("--out", default="calibration.html")
    a = ap.parse_args()
    existing = []
    if os.path.exists(a.data):
        with open(a.data) as fh:
            existing = json.load(fh)
    records = collect(a.days, a.max, existing)
    with open(a.data, "w") as fh:
        json.dump(records, fh)
    with open(a.out, "w") as fh:
        fh.write(render(records))
    print(f"{len(records)} snapshots from {len({r['ticker'] for r in records})} markets")


if __name__ == "__main__":
    main()
