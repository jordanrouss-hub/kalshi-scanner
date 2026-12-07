#!/usr/bin/env python3
"""
Tennis study: can a home-made Elo beat Kalshi's pregame tennis prices, especially in the less-watched
tiers (Challengers, WTA, early rounds)?

1. Finds Kalshi's tennis series and every settled match market.
2. Builds overall + surface Elo (FiveThirtyEight-style decaying K) from Jeff Sackmann's public match
   files (ATP, WTA, Challengers, qualifiers), then keeps it current with Kalshi's own settled results.
   Every prediction uses only matches finished before that one.
3. Kalshi's pregame price = the last hourly candle at least an hour before the match got busy
   (the busiest trading hour is almost always in-play).
4. Scores Kalshi vs Elo (Brier), asks whether Elo adds anything on top of Kalshi's price, and paper-bets
   when Elo beats the ask by 3/5/8 cents, split by tier.
  python3 tennis.py
"""
import csv
import html
import io
import json
import math
import os
import re
import time
import unicodedata
import urllib.request
from datetime import datetime, timezone

import kalshi_paper as k

OUT = "tennis.json"
MAX_CANDLES = 6000
YEARS = range(2016, datetime.now(timezone.utc).year + 1)
SACK = [("atp", "https://raw.githubusercontent.com/JeffSackmann/tennis_atp/master/atp_matches_{y}.csv"),
        ("chall", "https://raw.githubusercontent.com/JeffSackmann/tennis_atp/master/atp_matches_qual_chall_{y}.csv"),
        ("wta", "https://raw.githubusercontent.com/JeffSackmann/tennis_wta/master/wta_matches_{y}.csv"),
        ("wtaq", "https://raw.githubusercontent.com/JeffSackmann/tennis_wta/master/wta_matches_qual_itf_{y}.csv")]
DIAG = {}


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def key(name):
    """'Carlos Alcaraz' -> 'alcaraz c' (last name + first initial), robust to middle names and accents."""
    w = norm(name)
    return f"{w[-1]} {w[0][0]}" if len(w) >= 2 else (w[0] if w else "")


def fetch_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "research"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "ignore")


# ---------------------------------------------------------------- data

def sackmann():
    out = []
    for tag, tmpl in SACK:
        for y in YEARS:
            try:
                txt = fetch_text(tmpl.format(y=y))
            except Exception as e:  # noqa: BLE001  (missing years are normal)
                DIAG.setdefault("sackmann_errors", []).append(f"{tag} {y}: {str(e)[:60]}")
                DIAG["sackmann_errors"] = DIAG["sackmann_errors"][-6:]
                continue
            for r in csv.DictReader(io.StringIO(txt)):
                d = r.get("tourney_date") or ""
                if len(d) != 8 or not r.get("winner_name") or not r.get("loser_name"):
                    continue
                if "W/O" in (r.get("score") or "") or "RET" in (r.get("score") or "")[:4]:
                    continue
                out.append(dict(t=f"{d[:4]}-{d[4:6]}-{d[6:]}", n=int(r.get("match_num") or 0),
                                w=key(r["winner_name"]), l=key(r["loser_name"]),
                                surf=(r.get("surface") or "Hard"), tier=tag, src="sack"))
            time.sleep(0.05)
    DIAG["sackmann_matches"] = len(out)
    DIAG["sackmann_last"] = max((m["t"] for m in out), default=None)
    return out


MATCH_SERIES = {"KXATPMATCH": "ATP", "KXWTAMATCH": "WTA", "KXATPCHALLENGERMATCH": "ATP Challenger",
                "KXWTACHALLENGERMATCH": "WTA Challenger", "KXITFMATCH": "ITF men", "KXITFWMATCH": "ITF women",
                "KXDAVISCUPMATCH": "Davis Cup", "KXLIGAPROMATCH": "Table tennis", "KXTTELITEMATCH": "Table tennis",
                "KXTTSTARMATCH": "Table tennis"}


def tennis_series():
    found, cursor = [], ""
    for _ in range(20):
        p = {"category": "Sports", "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/series", p)
        for s in d.get("series") or []:
            text = f"{s.get('ticker')} {s.get('title')} {' '.join(s.get('tags') or [])}".lower()
            if any(w in text for w in ("tennis", "atp", "wta", "challenger", "wimbledon", "us open", "roland")):
                found.append((s["ticker"], s.get("title")))
        cursor = d.get("cursor") or ""
        if not cursor:
            break
    DIAG["series_found"] = len(found)
    # only whole-match winner markets: set winners, doubles and totals on the same match would leak results
    return [(t, ti) for t, ti in found if t in MATCH_SERIES] + \
           [(t, t) for t in MATCH_SERIES if t not in {x for x, _ in found}]


def tier_of(series, title):
    t = f"{series} {title}".lower()
    if "challenger" in t or "chall" in t:
        return "Challenger"
    if "wta" in t or "women" in t:
        return "WTA"
    if "itf" in t:
        return "ITF"
    return "ATP"


def kalshi_matches(series_list, existing):
    """Settled two-player events: [{ev, series, tier, close, p1, p2, winner, ticker1, title}]."""
    have = {m["ev"]: m for m in existing.get("matches", []) if m["series"] in MATCH_SERIES}
    for m in have.values():
        m["tier"] = MATCH_SERIES[m["series"]]
    out = dict(have)
    for series, title in series_list:
        cursor, events = "", {}
        for _ in range(60):
            p = {"series_ticker": series, "status": "settled", "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            d = k.GET("/markets", p)
            for m in d.get("markets") or []:
                events.setdefault(m["event_ticker"], []).append(m)
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        for ev, ms in events.items():
            if ev in out or len(ms) != 2:
                continue
            a, b = ms
            if not a.get("yes_sub_title") or not b.get("yes_sub_title"):
                continue
            res = {m.get("result") for m in ms}
            if res != {"yes", "no"}:
                continue
            win = a if a.get("result") == "yes" else b
            out[ev] = dict(ev=ev, series=series, tier=MATCH_SERIES.get(series, tier_of(series, title)), title=a.get("title"),
                           close=a.get("close_time"), p1=a["yes_sub_title"], p2=b["yes_sub_title"],
                           t1=a["ticker"], winner=win["yes_sub_title"], price=None)
    DIAG["kalshi_matches"] = len(out)
    return out


def pregame(m):
    """Player-1 YES bid/ask at the last hourly candle ending at least an hour before the busiest hour."""
    close = k.parse_ts(m["close"] or "")
    if not close:
        return {}
    end = int(close.timestamp())
    d = k.GET(f"/series/{m['series']}/markets/{m['t1']}/candlesticks",
              {"start_ts": end - 5 * 86400, "end_ts": end, "period_interval": 60})
    cs = sorted(d.get("candlesticks") or [], key=lambda c: c.get("end_period_ts", 0))
    if not cs:
        return {}
    vol = lambda c: k.num(c.get("volume_fp") or c.get("volume"))
    busiest = max(cs, key=vol)
    cutoff = busiest.get("end_period_ts", 0) - 2 * 3600        # end of the hour before the busy hour started
    best = None
    for c in cs:
        if c.get("end_period_ts", 0) <= cutoff:
            yb = k.num((c.get("yes_bid") or {}).get("close_dollars"))
            ya = k.num((c.get("yes_ask") or {}).get("close_dollars"))
            if 0 < yb < ya < 1 and ya - yb <= 0.08:
                best = (round(yb, 4), round(ya, 4), c.get("end_period_ts"))
    return {"pre": best} if best else {}


# ---------------------------------------------------------------- elo

class Elo:
    def __init__(self):
        self.r, self.n, self.rs, self.last_surf = {}, {}, {}, {}

    def prob(self, a, b, surf=None):
        def rating(p):
            base = self.r.get(p, 1500)
            if surf and (p, surf) in self.rs:
                return 0.5 * base + 0.5 * self.rs[(p, surf)]
            return base
        return 1 / (1 + 10 ** ((rating(b) - rating(a)) / 400))

    def update(self, w, l, surf=None):
        for table, kw, kl in ((self.r, w, l), (self.rs, (w, surf), (l, surf))):
            if table is self.rs and not surf:
                continue
            rw, rl = table.get(kw, 1500), table.get(kl, 1500)
            e = 1 / (1 + 10 ** ((rl - rw) / 400))
            kfw = 250 / (self.n.get(w, 0) + 5) ** 0.4
            kfl = 250 / (self.n.get(l, 0) + 5) ** 0.4
            table[kw], table[kl] = rw + kfw * (1 - e), rl - kfl * (1 - e)
        self.n[w] = self.n.get(w, 0) + 1
        self.n[l] = self.n.get(l, 0) + 1
        if surf:
            self.last_surf[w] = self.last_surf[l] = surf


def run_elo(sack, matches):
    """Sackmann results (day resolution), then Kalshi results. Each Kalshi match is predicted at the time of
    its pregame price and only learned from at its close, so nothing from the match itself leaks in."""
    last_sack = max((m["t"] for m in sack), default="0000")
    stream = [(f"{m['t']}T00:00:00", 0, m["n"], m) for m in sack]
    for m in matches.values():
        close = m["close"] or ""
        pre = (m.get("price") or {}).get("pre")
        when = datetime.fromtimestamp(pre[2], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") if pre and pre[2] else close[:19]
        stream.append((when, 1, 0, m))             # predict
        stream.append((close[:19], 2, 0, m))       # learn
    stream.sort(key=lambda x: (x[0], x[1], x[2]))
    elo = Elo()
    for t, kind, _, m in stream:
        if kind == 0:
            elo.update(m["w"], m["l"], m["surf"])
            continue
        a, b = key(m["p1"]), key(m["p2"])
        surf = elo.last_surf.get(a) or elo.last_surf.get(b)
        if kind == 1:
            m["elo"] = round(elo.prob(a, b, surf), 4)
            m["known"] = min(elo.n.get(a, 0), elo.n.get(b, 0))
        elif t[:10] > last_sack:                   # not in Sackmann: learn from Kalshi's result
            w = key(m["winner"])
            elo.update(w, b if w == a else a, surf)


# ---------------------------------------------------------------- evaluation

def logit(p):
    p = min(max(p, 0.01), 0.99)
    return math.log(p / (1 - p))


def fit(rows, steps=3000, lr=0.05):
    a, b, c = 1.0, 0.0, 0.0
    X = [(logit(r["mid"]), logit(r["elo"]), r["y"]) for r in rows]
    for _ in range(steps):
        ga = gb = gc = 0.0
        for x1, x2, y in X:
            e = 1 / (1 + math.exp(-(a * x1 + b * x2 + c))) - y
            ga += e * x1; gb += e * x2; gc += e
        n = len(X)
        a -= lr * ga / n; b -= lr * gb / n; c -= lr * gc / n
    return a, b, c


def evaluate(matches):
    rows = []
    for m in sorted(matches.values(), key=lambda m: m["close"] or ""):
        pre = (m.get("price") or {}).get("pre")
        if not pre or m.get("elo") is None or m.get("known", 0) < 10:
            continue
        rows.append(dict(m=m, tier=m["tier"], yb=pre[0], ya=pre[1], mid=(pre[0] + pre[1]) / 2,
                         elo=m["elo"], y=1.0 if m["winner"] == m["p1"] else 0.0))
    res = dict(n=len(rows), tiers={})
    # leak check: pregame prices should rarely be near 0 or 100; lots of extremes would mean we caught in-play prices
    res["extreme_share"] = round(sum(1 for r in rows if r["mid"] < 0.05 or r["mid"] > 0.95) / len(rows), 3) if rows else None
    for tier in ["All"] + sorted({r["tier"] for r in rows}):
        rs = rows if tier == "All" else [r for r in rows if r["tier"] == tier]
        if len(rs) < 20:
            continue
        t = dict(n=len(rs),
                 brier_kalshi=round(sum((r["mid"] - r["y"]) ** 2 for r in rs) / len(rs), 4),
                 brier_elo=round(sum((r["elo"] - r["y"]) ** 2 for r in rs) / len(rs), 4))
        cut = int(len(rs) * 0.6)
        if cut >= 30:
            a, b, c = fit(rs[:cut])
            test = rs[cut:]
            blend = [1 / (1 + math.exp(-(a * logit(r["mid"]) + b * logit(r["elo"]) + c))) for r in test]
            t.update(weight_kalshi=round(a, 3), weight_elo=round(b, 3), test_n=len(test),
                     test_brier_kalshi=round(sum((r["mid"] - r["y"]) ** 2 for r in test) / len(test), 4),
                     test_brier_blend=round(sum((p - r["y"]) ** 2 for p, r in zip(blend, test)) / len(test), 4))
        bets = {}
        for th in (0.03, 0.05, 0.08):
            n, cost, pay = 0, 0.0, 0.0
            for r in rs:
                if r["elo"] - r["ya"] >= th:
                    price, won = r["ya"], r["y"] == 1
                elif (1 - r["elo"]) - (1 - r["yb"]) >= th:
                    price, won = 1 - r["yb"], r["y"] == 0
                else:
                    continue
                n += 1
                cost += price + k.fee(0.07, price, 100) / 100
                pay += won
            bets[f"{int(th*100)}c"] = dict(n=n, roi=round((pay - cost) / cost, 4) if cost else None)
        t["bets"] = bets
        res["tiers"][tier] = t
    return res


def render(res):
    rows = ""
    for tier, t in res.get("tiers", {}).items():
        b = t["bets"]
        f = lambda x: "" if x is None else f"{x*100:+.1f}%"
        blend = (f"{t.get('weight_kalshi')} / {t.get('weight_elo')}; {t.get('test_brier_kalshi')} vs {t.get('test_brier_blend')}"
                 if "weight_elo" in t else "")
        rows += (f"<tr><td>{html.escape(tier)}</td><td>{t['n']}</td><td>{t['brier_kalshi']}</td><td>{t['brier_elo']}</td>"
                 f"<td>{blend}</td>" + "".join(f"<td>{b[x]['n']} / {f(b[x]['roi'])}</td>" for x in ("3c", "5c", "8c")) + "</tr>")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Tennis Elo vs Kalshi</title>
<style>body{{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:#1f2328;background:#f6f8fa}}
main{{max-width:1000px;margin:0 auto;padding:20px 14px 60px}} table{{border-collapse:collapse;width:100%;background:#fff}}
td,th{{border-bottom:1px solid #d0d7de;padding:6px 8px;text-align:left;font-size:13px}} .muted{{color:#656d76;font-size:12px}}</style></head>
<body><main><h1>Tennis: our Elo vs Kalshi</h1>
<p class="muted">Updated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. {res.get('n', 0)} settled matches (share of prices under 5c or over 95c: {res.get('extreme_share')}) with a pregame Kalshi price and both players rated (10+ matches).
Brier: lower is better. Blend: weight on Kalshi / weight on Elo when combined (fit on first 60%), then test Brier Kalshi alone vs blended.
Bets: count / ROI after taker fee when Elo beats the ask by 3, 5, 8 cents. <a href="index.html">Back to scanner</a></p>
<table><tr><th>Tier</th><th>Matches</th><th>Brier Kalshi</th><th>Brier Elo</th><th>Blend</th><th>3c</th><th>5c</th><th>8c</th></tr>{rows}</table>
<p class="muted">Diagnostics: {html.escape(json.dumps(DIAG)[:1500])}</p></main></body></html>"""


def main():
    existing = {}
    if os.path.exists(OUT):
        try:
            existing = json.load(open(OUT))
        except ValueError:
            pass
    series = tennis_series()
    matches = kalshi_matches(series, existing)
    todo = sorted((m for m in matches.values() if m.get("price") is None), key=lambda m: m["close"] or "", reverse=True)
    DIAG["unpriced_before"] = len(todo)
    started = time.time()
    for i, m in enumerate(todo):
        if i >= MAX_CANDLES or time.time() - started > 75 * 60:   # finish in chunks; later runs resume
            break
        if True:
            try:
                m["price"] = pregame(m)
            except Exception:  # noqa: BLE001
                DIAG["candle_errors"] = DIAG.get("candle_errors", 0) + 1
            time.sleep(0.05)
    sack = sackmann()
    run_elo(sack, matches)
    res = evaluate(matches)
    DIAG["unpriced_after"] = sum(1 for m in matches.values() if m.get("price") is None)
    DIAG["priced"] = sum(1 for m in matches.values() if (m.get("price") or {}).get("pre"))
    json.dump(dict(matches=list(matches.values()), result=res, diag=DIAG), open(OUT, "w"))
    open("tennis.html", "w").write(render(res))
    print(json.dumps(res, indent=1)[:3000])
    print(json.dumps(DIAG)[:1500])


if __name__ == "__main__":
    main()
