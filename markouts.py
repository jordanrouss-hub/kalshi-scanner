#!/usr/bin/env python3
"""
Markout study: which trades on Kalshi come from people who know something, and which don't?

For a sample of recently settled markets, read every trade in the final 48 hours and see where the price went
afterward: 5 minutes later, 1 hour later, and at settlement. If the price keeps moving the trader's way, that
trader was informed. If it moves against them, the trade was "uninformed" flow, which is exactly the flow
a market maker (someone posting both a bid and an ask) wants to trade against.

Grouped by category, trade size, time of day and price, so we can see where quoting would pay.
  python3 markouts.py --days 7 --max 1500
"""
import argparse
import bisect
import html
import json
import os
import time
import urllib.error
from datetime import datetime, timedelta, timezone

import kalshi_paper as k
import calibrate


def ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def market_trades(m):
    close = ts(m.get("close_time") or "") or time.time()
    start = close - 48 * 3600
    out, cursor = [], ""
    for _ in range(8):
        p = {"ticker": m["ticker"], "min_ts": int(start), "max_ts": int(close), "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets/trades", p)
        for t in d.get("trades") or []:
            side = t.get("taker_outcome_side") or t.get("taker_side")
            when = ts(t.get("created_time"))
            yp = k.num(t.get("yes_price_dollars"))
            if side in ("yes", "no") and when and 0 < yp < 1:
                out.append((when, yp, k.num(t.get("count_fp")), side))
        cursor = d.get("cursor") or ""
        if not cursor:
            break
        time.sleep(0.05)
    return sorted(out)


def markouts(trs, result):
    """Per trade: taker's gain per contract at +5m, +60m (from later trade prices) and at settlement."""
    times = [t for t, *_ in trs]
    final = 1.0 if result == "yes" else 0.0
    rows = []
    for t, yp, cnt, side in trs:
        sign = 1 if side == "yes" else -1

        def later(sec):
            i = bisect.bisect_left(times, t + sec)
            return trs[i][1] if i < len(trs) else None
        p5, p60 = later(300), later(3600)
        rows.append(dict(t=t, price=yp if side == "yes" else 1 - yp, dollars=cnt * (yp if side == "yes" else 1 - yp),
                         m5=None if p5 is None else sign * (p5 - yp),
                         m60=None if p60 is None else sign * (p60 - yp),
                         mset=sign * (final - yp)))
    return rows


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
            trs = market_trades(m)
        except urllib.error.HTTPError:
            continue
        except Exception as e:
            print("skip", m["ticker"], e)
            continue
        if len(trs) < 5:
            continue
        series = m["event_ticker"].split("-")[0]
        cat = k.refine_category(cats.get(series, "Other"), m.get("title") or "", m["ticker"])
        rows = markouts(trs, m["result"])
        # keep the file small: aggregate per market into buckets right away
        out.append(dict(ticker=m["ticker"], cat=cat, trades=[
            [round(r["t"]), round(r["price"], 3), round(r["dollars"], 2),
             None if r["m5"] is None else round(r["m5"], 4), None if r["m60"] is None else round(r["m60"], 4),
             round(r["mset"], 4)] for r in rows]))
        if i % 100 == 0:
            print(f"  {i}/{len(markets)}")
        time.sleep(0.05)
    return out


def summarize(trades):
    n = len(trades)
    if n < 200:
        return None
    avg = lambda idx: (lambda v: sum(v) / len(v) if v else None)([x[idx] for x in trades if x[idx] is not None])
    return dict(n=n, m5=avg(3), m60=avg(4), mset=avg(5))


def render(data):
    def flat(pred):
        return [tr for m in data for tr in m["trades"] if pred(m, tr)]

    def size_band(d):
        return "under $10" if d < 10 else "$10-100" if d < 100 else "$100-1,000" if d < 1000 else "$1,000+"

    def hour_band(t):
        h = (datetime.fromtimestamp(t, timezone.utc) - timedelta(hours=5)).hour
        return "overnight" if h < 6 else "morning" if h < 12 else "afternoon" if h < 18 else "evening"

    def price_band(p):
        return "under 20c" if p < 0.2 else "20-50c" if p < 0.5 else "50-80c" if p < 0.8 else "80c+"

    def table(title, groups):
        rows = []
        for label, trs in groups:
            s = summarize(trs)
            if not s:
                continue

            def cell(v):
                if v is None:
                    return "<td class='muted'>-</td>"
                # shown from the market maker's side: positive = makers earned, takers were uninformed
                mk = -v
                return f"<td class=\"{'pos' if mk > 0.005 else 'neg' if mk < -0.005 else ''}\">{mk * 100:+.1f}&cent;</td>"
            rows.append(f"<tr><td>{html.escape(label)}</td><td>{s['n']:,}</td>{cell(s['m5'])}{cell(s['m60'])}"
                        f"{cell(s['mset'])}</tr>")
        if not rows:
            return ""
        return (f"<h2>{title}</h2><div class='scroll'><table><tr><th>Group</th><th>Trades</th><th>Maker after 5 min</th>"
                f"<th>after 1 hour</th><th>at settlement</th></tr>{''.join(rows)}</table></div>")

    cats = sorted({m["cat"] for m in data})
    sections = [
        table("By category", [(c, flat(lambda m, tr, c=c: m["cat"] == c)) for c in cats]),
        table("By trade size", [(b, flat(lambda m, tr, b=b: size_band(tr[2]) == b))
                                for b in ("under $10", "$10-100", "$100-1,000", "$1,000+")]),
        table("By time of day (Eastern)", [(b, flat(lambda m, tr, b=b: hour_band(tr[0]) == b))
                                           for b in ("overnight", "morning", "afternoon", "evening")]),
        table("By price the taker paid", [(b, flat(lambda m, tr, b=b: price_band(tr[1]) == b))
                                          for b in ("under 20c", "20-50c", "50-80c", "80c+")]),
    ]
    small_sports = [(f"{c}, under $100", flat(lambda m, tr, c=c: m["cat"] == c and tr[2] < 100)) for c in cats]
    sections.append(table("Small trades by category (likely casual bettors)", small_sports))
    n_tr = sum(len(m["trades"]) for m in data)
    updated = datetime.now(timezone.utc).strftime("%b %d, %Y %H:%M UTC")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Kalshi markout study</title>
<style>
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:#1f2328; background:#f6f8fa; }}
main {{ max-width:1000px; margin:0 auto; padding:20px 14px 60px; }} h1 {{ font-size:22px; margin:0 0 4px; }}
h2 {{ font-size:17px; margin:26px 0 8px; }} .muted {{ color:#656d76; font-size:12px; }} a {{ color:#0969da; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid #d8dee4; border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #d8dee4; white-space:nowrap; }}
th {{ font-size:12px; color:#656d76; background:#fafbfc; }} tr:last-child td {{ border-bottom:0; }}
.pos {{ color:#1a7f37; font-weight:600; }} .neg {{ color:#cf222e; }}
</style></head><body><main>
<h1>Markout study: who knows something?</h1>
<div class="muted">{len(data):,} settled markets, {n_tr:,} trades. Updated {updated}. <a href="./">Back to portfolio</a></div>
<p>Every number is from the <b>market maker's</b> side: the person whose resting order the trade hit. Green means
the price later moved against the trader who crossed the spread, so the maker earned that much per contract
(before any spread they also collected). Red means traders in that group knew something, and quoting against them loses.
A maker also earns the spread itself, typically 1&ndash;3&cent;, on top of these numbers.</p>
{"".join(sections)}
</main></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--max", type=int, default=1500)
    ap.add_argument("--data", default="markouts.json.gz")
    ap.add_argument("--out", default="markouts.html")
    a = ap.parse_args()
    import gzip
    if os.path.exists(a.data):
        existing = json.load(gzip.open(a.data, "rt"))
    elif os.path.exists("markouts.json"):            # older uncompressed save
        existing = json.load(open("markouts.json"))
    else:
        existing = []
    data = collect(a.days, a.max, existing)
    with gzip.open(a.data, "wt") as fh:              # compressed: the raw file outgrew GitHub's 100 MB limit
        json.dump(data, fh)
    with open(a.out, "w") as fh:
        fh.write(render(data))
    print(f"{len(data)} markets, {sum(len(m['trades']) for m in data)} trades")


if __name__ == "__main__":
    main()
