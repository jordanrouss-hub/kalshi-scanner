#!/usr/bin/env python3
"""
Mentions speed study: when a word gets said live, how fast does Kalshi's price catch up?

For settled Mentions markets ("Will X say Y"), read the full trade history and find the climb: the last
trade at 40c or lower before the price first reached 90c. Measures:
  - climb time (seconds from last cheap trade to first 90c+ trade)
  - contracts that traded in between at 85c or less, and the profit a bot buying them would have made
    (all of them settled YES, so profit = 1 - price per contract, minus taker fee)
Also counts false alarms: markets that spiked to 70c+ and then settled NO (the risk side of the bet).
If climbs take a second or less, someone already owns this. If they take 30+ seconds, a live-captions bot
has a window.
  python3 mentions.py
"""
import html
import json
import os
import statistics
import time
from datetime import datetime, timedelta, timezone

import kalshi_paper as k

OUT = "mentions.json"
DAYS = 60
MAX_MARKETS = 1500
DIAG = {}


def ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def mention_series():
    out, cursor = [], ""
    for _ in range(20):
        p = {"category": "Mentions", "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/series", p)
        out += [s["ticker"] for s in d.get("series") or []]
        cursor = d.get("cursor") or ""
        if not cursor:
            break
    DIAG["series"] = len(out)
    return out


def settled(series, since):
    out, cursor = [], ""
    for _ in range(10):
        p = {"series_ticker": series, "status": "settled", "min_close_ts": int(since), "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets", p)
        out += d.get("markets") or []
        cursor = d.get("cursor") or ""
        if not cursor:
            break
    return out


def trades(m):
    out, cursor = [], ""
    for _ in range(40):
        p = {"ticker": m["ticker"], "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets/trades", p)
        for t in d.get("trades") or []:
            out.append((ts(t.get("created_time")), k.num(t.get("yes_price_dollars")), k.num(t.get("count_fp"))))
        cursor = d.get("cursor") or ""
        if not cursor:
            break
        time.sleep(0.03)
    return sorted(x for x in out if x[0])


def climb(trs):
    """(seconds, contracts traded at <=85c during the climb, profit buying all of them) or None."""
    i90 = next((i for i, t in enumerate(trs) if t[1] >= 0.90), None)
    if i90 is None:
        return None
    cheap = [i for i in range(i90) if trs[i][1] <= 0.40]
    if not cheap:
        return None
    i0 = cheap[-1]
    secs = trs[i90][0] - trs[i0][0]
    mid = [t for t in trs[i0 + 1:i90] if t[1] <= 0.85]
    qty = sum(t[2] for t in mid)
    profit = sum(t[2] * (1 - t[1]) - k.fee(0.07, t[1], t[2]) for t in mid)
    return dict(secs=round(secs, 2), qty=round(qty, 1), profit=round(profit, 2), start=trs[i0][1],
                when=trs[i0][0])


def collect(existing):
    done = {r["ticker"]: r for r in existing.get("rows", [])}
    since = time.time() - DAYS * 86400
    markets = []
    for s in mention_series():
        try:
            markets += settled(s, since)
        except Exception:  # noqa: BLE001
            DIAG["list_errors"] = DIAG.get("list_errors", 0) + 1
    DIAG["settled_markets"] = len(markets)
    todo = [m for m in markets if m["ticker"] not in done and m.get("result") in ("yes", "no")]
    todo.sort(key=lambda m: m.get("close_time") or "", reverse=True)
    started = time.time()
    for m in todo[:MAX_MARKETS]:
        if time.time() - started > 80 * 60:
            break
        try:
            trs = trades(m)
        except Exception:  # noqa: BLE001
            DIAG["trade_errors"] = DIAG.get("trade_errors", 0) + 1
            continue
        row = dict(ticker=m["ticker"], series=m["event_ticker"].split("-")[0], result=m["result"],
                   title=f"{m.get('title', '')} | {m.get('yes_sub_title', '')}"[:120], n=len(trs),
                   vol=round(sum(t[2] for t in trs), 1))
        if m["result"] == "yes":
            row["climb"] = climb(trs)
        else:
            row["spike"] = max((t[1] for t in trs), default=0)
        done[m["ticker"]] = row
    return list(done.values())


def summarize(rows):
    yes = [r for r in rows if r["result"] == "yes"]
    cl = [r["climb"] for r in yes if r.get("climb")]
    no = [r for r in rows if r["result"] == "no"]
    res = dict(markets=len(rows), settled_yes=len(yes), with_climb=len(cl), settled_no=len(no))
    if cl:
        secs = sorted(c["secs"] for c in cl)
        res["median_secs"] = secs[len(secs) // 2]
        res["buckets"] = {lab: sum(1 for x in secs if lo <= x < hi) for lab, lo, hi in
                          (("under 1s", 0, 1), ("1-10s", 1, 10), ("10-60s", 10, 60), ("1-10 min", 60, 600),
                           ("10+ min", 600, 1e12))}
        res["contracts_in_climbs"] = round(sum(c["qty"] for c in cl), 0)
        res["profit_if_bought_all"] = round(sum(c["profit"] for c in cl), 2)
        slow = [c for c in cl if c["secs"] >= 10]
        res["profit_in_climbs_10s_plus"] = round(sum(c["profit"] for c in slow), 2)
    if no:
        res["false_alarms_70c"] = sum(1 for r in no if r.get("spike", 0) >= 0.70)
    by = {}
    for r in yes:
        if r.get("climb"):
            by.setdefault(r["series"], []).append(r["climb"])
    res["by_series"] = sorted(((s, len(v), statistics.median(c["secs"] for c in v), round(sum(c["profit"] for c in v), 2))
                               for s, v in by.items()), key=lambda x: -x[1])[:25]
    return res


def render(res, rows):
    def tr(*cells):
        return "<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in cells) + "</tr>"
    b = res.get("buckets", {})
    slow = sorted((r for r in rows if r.get("climb") and r["climb"]["secs"] >= 10),
                  key=lambda r: -r["climb"]["profit"])[:20]
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Mentions speed study</title>
<style>body{{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:#1f2328;background:#f6f8fa}}
main{{max-width:900px;margin:0 auto;padding:20px 14px 60px}} table{{border-collapse:collapse;width:100%;background:#fff;margin:8px 0 18px}}
td,th{{border-bottom:1px solid #d0d7de;padding:6px 8px;text-align:left;font-size:13px}} .muted{{color:#656d76;font-size:12px}}</style></head>
<body><main><h1>Mentions: how fast does the price catch up?</h1>
<p class="muted">Updated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. Settled Mentions markets from the last {DAYS} days.
Climb = last trade at 40c or less before the first trade at 90c+. <a href="index.html">Back to scanner</a></p>
<table>{tr("Markets read", res.get("markets"))}{tr("Settled YES with a climb", res.get("with_climb"))}
{tr("Median climb time (seconds)", res.get("median_secs"))}
{"".join(tr("Climb " + lab, v) for lab, v in b.items())}
{tr("Contracts traded at 85c or less during climbs", res.get("contracts_in_climbs"))}
{tr("Profit buying all of them (after fees)", res.get("profit_if_bought_all"))}
{tr("...only climbs of 10s or longer", res.get("profit_in_climbs_10s_plus"))}
{tr("False alarms: spiked to 70c+ then settled NO", f"{res.get('false_alarms_70c')} of {res.get('settled_no')}")}</table>
<h2>By series</h2><table><tr><th>Series</th><th>Climbs</th><th>Median secs</th><th>Profit available</th></tr>
{"".join(tr(*x) for x in res.get("by_series", []))}</table>
<h2>Slowest profitable climbs</h2><table><tr><th>Market</th><th>Secs</th><th>Contracts</th><th>Profit</th></tr>
{"".join(tr(r["title"], r["climb"]["secs"], r["climb"]["qty"], r["climb"]["profit"]) for r in slow)}</table>
<p class="muted">Diagnostics: {html.escape(json.dumps(DIAG))}</p></main></body></html>"""


def main():
    existing = {}
    if os.path.exists(OUT):
        try:
            existing = json.load(open(OUT))
        except ValueError:
            pass
    rows = collect(existing)
    res = summarize(rows)
    json.dump(dict(rows=rows, result=res, diag=DIAG), open(OUT, "w"))
    open("mentions.html", "w").write(render(res, rows))
    print(json.dumps(res, indent=1)[:2500])
    print(json.dumps(DIAG))


if __name__ == "__main__":
    main()
