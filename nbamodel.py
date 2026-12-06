#!/usr/bin/env python3
"""
NBA "be a sharp" study: build our own team ratings and see if they beat Kalshi's pregame prices.

Walks every NBA game since the 2025-26 season opener in order, so each prediction only uses games
already played (no peeking). Two home-made models:
  elo     538-style Elo with margin of victory, home court, 1/4 regression between seasons
  margin  ridge rating of point margins (recent games weighted more), home court, rest (back-to-back) adjustment
Each game is compared with Kalshi's home-team price about an hour before tip and at tip, and with the
sportsbook moneyline ESPN shows (devigged) when it has one.
Scores: Brier (lower is better), and a paper bet whenever the model beats Kalshi's ask by 3c/5c/8c.
Also asks the key question directly: once you know Kalshi's price, does the model add anything?
  python3 nbamodel.py
"""
import html
import json
import math
import os
import time
from datetime import date, datetime, timedelta, timezone

import kalshi_paper as k
import models

SEASON_STARTS = [date(2025, 10, 21), date(2026, 10, 20)]
OUT = "nbamodel.json"
SD = 12.5          # NBA margin -> win prob spread
DIAG = {}


def ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


# ---------------------------------------------------------------- data

def espn_day(day):
    d = models.FETCH(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={day:%Y%m%d}")
    out = []
    for ev in d.get("events") or []:
        st = ((ev.get("status") or {}).get("type") or {})
        comp = (ev.get("competitions") or [{}])[0]
        if (comp.get("type") or {}).get("abbreviation") == "ALLSTAR":
            continue
        teams = {c.get("homeAway"): c for c in comp.get("competitors") or []}
        if "home" not in teams or "away" not in teams:
            continue
        h, a = teams["home"], teams["away"]
        g = dict(id=ev["id"], tip=ev.get("date"), day=str(day), done=st.get("state") == "post",
                 home=(h.get("team") or {}), away=(a.get("team") or {}),
                 hs=k.num(h.get("score")), as_=k.num(a.get("score")), book=None)
        g["home"] = {x: g["home"].get(x) for x in ("displayName", "shortDisplayName", "location", "name", "abbreviation")}
        g["away"] = {x: g["away"].get(x) for x in ("displayName", "shortDisplayName", "location", "name", "abbreviation")}
        odds = (comp.get("odds") or [{}])
        if odds and odds[0]:
            try:
                mh, ma = float(models.team_ml(odds[0], "home")), float(models.team_ml(odds[0], "away"))
                ph = 100 / (mh + 100) if mh > 0 else -mh / (-mh + 100)
                pa = 100 / (ma + 100) if ma > 0 else -ma / (-ma + 100)
                g["book"] = round(ph / (ph + pa), 4)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        out.append(g)
    return out


def kalshi_markets():
    """All settled KXNBAGAME markets, grouped by event."""
    events, cursor = {}, ""
    for _ in range(100):
        p = {"series_ticker": "KXNBAGAME", "status": "settled", "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets", p)
        for m in d.get("markets") or []:
            events.setdefault(m["event_ticker"], []).append(m)
        cursor = d.get("cursor") or ""
        if not cursor:
            break
    DIAG["kalshi_events"] = len(events)
    return events


def names(team):
    return {models.norm_team(v) for v in team.values() if v} - {""}


def hit(sub, ns):
    sub = models.norm_team(sub)
    return bool(sub) and any(sub == n or n.startswith(sub + " ") or sub.startswith(n + " ") for n in ns)


def match(g, events):
    tip = ts(g["tip"])
    hn, an = names(g["home"]), names(g["away"])
    for ev, ms in events.items():
        exp = ts(ms[0].get("expected_expiration_time") or ms[0].get("close_time") or "")
        if not exp or not (tip - 3600 < exp < tip + 2 * 86400):
            continue
        h = [m for m in ms if hit(m.get("yes_sub_title"), hn)]
        a = [m for m in ms if hit(m.get("yes_sub_title"), an)]
        if h and a:
            return h[0]
    return None


def pregame_prices(m, tip):
    """Home-team YES bid/ask about 60 minutes before tip and at the last minute before tip."""
    d = k.GET(f"/series/KXNBAGAME/markets/{m['ticker']}/candlesticks",
              {"start_ts": int(tip) - 4 * 3600, "end_ts": int(tip), "period_interval": 1})
    cs = sorted(d.get("candlesticks") or [], key=lambda c: c.get("end_period_ts", 0))
    out = {}
    for key, target in (("h1", tip - 3600), ("tip", tip - 60)):
        best = None
        for c in cs:
            if c.get("end_period_ts", 0) <= target:
                best = c
        if best:
            yb = k.num((best.get("yes_bid") or {}).get("close_dollars"))
            ya = k.num((best.get("yes_ask") or {}).get("close_dollars"))
            if 0 < yb < ya < 1 and ya - yb <= 0.06:
                out[key] = (round(yb, 4), round(ya, 4))
    return out


def collect(existing):
    games = {g["id"]: g for g in existing.get("games", [])}
    today = datetime.now(timezone.utc).date()
    day = SEASON_STARTS[0]
    while day < today:
        dk = str(day)
        have = [g for g in games.values() if g["day"] == dk]
        if not have or not all(g["done"] for g in have):
            try:
                for g in espn_day(day):
                    old = games.get(g["id"], {})
                    g["kalshi"] = old.get("kalshi")
                    games[g["id"]] = g
            except Exception as e:  # noqa: BLE001
                DIAG.setdefault("espn_errors", []).append(f"{dk}: {e}")
            time.sleep(0.1)
        day += timedelta(days=1)
    events = kalshi_markets()
    for g in games.values():
        if not g["done"] or g.get("kalshi") is not None:
            continue
        m = match(g, events)
        if not m:
            g["kalshi"] = {}
            continue
        try:
            g["kalshi"] = dict(ticker=m["ticker"], **pregame_prices(m, ts(g["tip"])))
        except Exception as e:  # noqa: BLE001
            DIAG["candle_errors"] = DIAG.get("candle_errors", 0) + 1
        time.sleep(0.05)
    return sorted(games.values(), key=lambda g: g["tip"] or "")


# ---------------------------------------------------------------- models

def season_of(g):
    return 1 if g["day"] >= str(SEASON_STARTS[1]) else 0


def predict(games):
    """Adds elo/margin home-win probabilities to each finished game, using only earlier games."""
    elo, played = {}, []
    last_day, cur_season = {}, 0
    for g in games:
        if not g["done"]:
            continue
        h, a = g["home"]["abbreviation"], g["away"]["abbreviation"]
        s = season_of(g)
        if s != cur_season:
            elo = {t: 1500 + 0.75 * (r - 1500) for t, r in elo.items()}
            cur_season = s
        # elo
        rh, ra = elo.get(h, 1500), elo.get(a, 1500)
        diff = rh + 70 - ra
        g["elo"] = round(1 / (1 + 10 ** (-diff / 400)), 4)
        # margin ratings from earlier games
        d = date.fromisoformat(g["day"])
        g["b2b_h"] = last_day.get(h) == d - timedelta(days=1)
        g["b2b_a"] = last_day.get(a) == d - timedelta(days=1)
        g["margin"] = round(margin_prob(played, h, a, g), 4) if len(played) >= 60 else None
        # update
        mov = g["hs"] - g["as_"]
        won = 1.0 if mov > 0 else 0.0
        mult = math.log(abs(mov) + 1) * 2.2 / ((diff if won else -diff) * 0.001 + 2.2)
        delta = 20 * mult * (won - g["elo"])
        elo[h], elo[a] = rh + delta, ra - delta
        last_day[h] = last_day[a] = d
        played.append(g)


def margin_prob(played, h, a, g):
    """Ridge least squares: margin = r_home - r_away + HCA + rest. Recent games weighted (half-life 40 days)."""
    d0 = date.fromisoformat(g["day"])
    teams = sorted({x["home"]["abbreviation"] for x in played} | {x["away"]["abbreviation"] for x in played})
    idx = {t: i for i, t in enumerate(teams)}
    n = len(teams) + 2                 # teams, home court, rest edge
    A = [[0.0] * n for _ in range(n)]
    b = [0.0] * n
    for x in played[-1400:]:
        age = (d0 - date.fromisoformat(x["day"])).days
        w = 0.5 ** (age / 40) * (0.5 if season_of(x) != season_of(g) else 1.0)
        row = [0.0] * n
        row[idx[x["home"]["abbreviation"]]] = 1
        row[idx[x["away"]["abbreviation"]]] = -1
        row[-2] = 1
        row[-1] = (1 if x.get("b2b_a") else 0) - (1 if x.get("b2b_h") else 0)
        y = max(min(x["hs"] - x["as_"], 25), -25)   # cap blowouts
        for i in range(n):
            if row[i]:
                b[i] += w * row[i] * y
                for j in range(n):
                    if row[j]:
                        A[i][j] += w * row[i] * row[j]
    for i in range(len(teams)):
        A[i][i] += 2.0                 # ridge toward average
    sol = solve(A, b)
    if h not in idx or a not in idx:
        return 0.5
    rest = (1 if g.get("b2b_a") else 0) - (1 if g.get("b2b_h") else 0)
    m = sol[idx[h]] - sol[idx[a]] + sol[-2] + rest * sol[-1]
    return phi(m / SD)


def solve(A, b):
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-9:
            continue
        M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c and M[r][c]:
                f = M[r][c] / M[c][c]
                for j in range(c, n + 1):
                    M[r][j] -= f * M[c][j]
    return [M[i][n] / M[i][i] if abs(M[i][i]) > 1e-9 else 0.0 for i in range(n)]


# ---------------------------------------------------------------- evaluation

def logit(p):
    p = min(max(p, 0.01), 0.99)
    return math.log(p / (1 - p))


def evaluate(games):
    rows = []
    for g in games:
        kq = g.get("kalshi") or {}
        if not g["done"] or "h1" not in kq or g.get("margin") is None:
            continue
        yb, ya = kq["h1"]
        rows.append(dict(g=g, y=1.0 if g["hs"] > g["as_"] else 0.0, mid=(yb + ya) / 2, yb=yb, ya=ya,
                         tip=kq.get("tip"), elo=g["elo"], margin=g["margin"], book=g.get("book")))
    out = dict(n=len(rows))
    if not rows:
        return out
    def brier(key, rs):
        rs = [r for r in rs if r.get(key) is not None]
        return (round(sum((r[key] - r["y"]) ** 2 for r in rs) / len(rs), 4), len(rs)) if rs else (None, 0)
    out["brier"] = {key: brier(key, rows) for key in ("mid", "elo", "margin", "book")}
    tips = [dict(r, tipmid=(r["tip"][0] + r["tip"][1]) / 2) for r in rows if r["tip"]]
    out["brier"]["kalshi_at_tip"] = brier("tipmid", tips)
    # does the model add information once you know Kalshi's price? fit y ~ a*logit(mid) + b*logit(model) + c
    # on the first 60% of games (in time order), score the rest
    for key in ("elo", "margin"):
        cut = int(len(rows) * 0.6)
        a, bb, c = fit(rows[:cut], key)
        test = rows[cut:]
        blend = [1 / (1 + math.exp(-(a * logit(r["mid"]) + bb * logit(r[key]) + c))) for r in test]
        out[f"blend_{key}"] = dict(weight_market=round(a, 3), weight_model=round(bb, 3),
                                   test_n=len(test),
                                   brier_market=round(sum((r["mid"] - r["y"]) ** 2 for r in test) / len(test), 4),
                                   brier_blend=round(sum((p - r["y"]) ** 2 for p, r in zip(blend, test)) / len(test), 4))
    # paper bets: buy whichever side the model likes when it beats the ask by the threshold (taker fee)
    bets = {}
    for key in ("elo", "margin"):
        for th in (0.03, 0.05, 0.08):
            n, cost, pay, wins = 0, 0.0, 0.0, 0
            for r in rows:
                p = r[key]
                if p - r["ya"] >= th:
                    price, won = r["ya"], r["y"] == 1
                elif (1 - p) - (1 - r["yb"]) >= th:
                    price, won = 1 - r["yb"], r["y"] == 0
                else:
                    continue
                n += 1
                cost += price + k.fee(0.07, price, 100) / 100
                pay += 1.0 if won else 0.0
                wins += won
            bets[f"{key} {int(th*100)}c"] = dict(n=n, wins=wins, roi=round((pay - cost) / cost, 4) if cost else None,
                                               pnl_per_100=round((pay - cost) * 100, 2))
    out["bets"] = bets
    # how close does Kalshi sit to the sportsbook line?
    gaps = [abs(r["mid"] - r["book"]) for r in rows if r["book"] is not None]
    if gaps:
        gaps.sort()
        out["kalshi_vs_book_median_gap"] = round(gaps[len(gaps) // 2], 4)
    return out


def fit(rows, key, steps=3000, lr=0.05):
    a, b, c = 1.0, 0.0, 0.0
    X = [(logit(r["mid"]), logit(r[key]), r["y"]) for r in rows]
    for _ in range(steps):
        ga = gb = gc = 0.0
        for x1, x2, y in X:
            p = 1 / (1 + math.exp(-(a * x1 + b * x2 + c)))
            e = p - y
            ga += e * x1; gb += e * x2; gc += e
        n = len(X)
        a -= lr * ga / n; b -= lr * gb / n; c -= lr * gc / n
    return a, b, c


# ---------------------------------------------------------------- page

def fmt_roi(x):
    return "" if x is None else f"{x * 100:+.1f}%"


def render(res, games):
    def row(label, v):
        return f"<tr><td>{html.escape(label)}</td><td>{v}</td></tr>"
    b = res.get("brier", {})
    lab = {"mid": "Kalshi, 1 hour before tip", "kalshi_at_tip": "Kalshi, at tip", "book": "Sportsbook line (ESPN)",
           "elo": "Our Elo model", "margin": "Our margin model"}
    brier_rows = "".join(row(f"{lab[key]} ({v[1]} games)", v[0]) for key, v in b.items() if v[0] is not None)
    blend_rows = ""
    for key in ("elo", "margin"):
        x = res.get(f"blend_{key}")
        if x:
            blend_rows += row(f"{key}: weight on Kalshi / on model", f"{x['weight_market']} / {x['weight_model']}")
            blend_rows += row(f"{key}: test Brier, Kalshi alone vs blended ({x['test_n']} games)",
                              f"{x['brier_market']} vs {x['brier_blend']}")
    bet_rows = "".join(f"<tr><td>{html.escape(n)}</td><td>{v['n']}</td><td>{v['wins']}</td>"
                       f"<td>{fmt_roi(v['roi'])}</td>"
                       f"<td>{v['pnl_per_100']:+.2f}</td></tr>" for n, v in res.get("bets", {}).items())
    gap = res.get("kalshi_vs_book_median_gap")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>NBA model vs Kalshi</title>
<style>body{{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:#1f2328;background:#f6f8fa}}
main{{max-width:860px;margin:0 auto;padding:20px 14px 60px}} table{{border-collapse:collapse;width:100%;background:#fff;margin:8px 0 18px}}
td,th{{border-bottom:1px solid #d0d7de;padding:6px 8px;text-align:left;font-size:14px}} .muted{{color:#656d76;font-size:12px}}</style></head>
<body><main><h1>NBA: our ratings vs Kalshi</h1>
<p class="muted">Updated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. {res.get('n', 0)} games with a Kalshi price an hour before tip, out of {sum(1 for g in games if g['done'])} played.
Every prediction uses only games already played. <a href="index.html">Back to scanner</a></p>
<h2>Accuracy (Brier score, lower is better)</h2><table>{brier_rows}</table>
<h2>Does our model add anything once you know Kalshi's price?</h2>
<p class="muted">Fitted on the first 60% of games, tested on the rest. If the model has an edge, its weight is clearly above 0 and the blended Brier beats Kalshi alone.</p>
<table>{blend_rows}</table>
<h2>Paper bets when the model beats Kalshi's ask</h2>
<p class="muted">Bought at the ask an hour before tip, Kalshi taker fee included. P&amp;L per 100 contracts per bet.</p>
<table><tr><th>Rule</th><th>Bets</th><th>Won</th><th>ROI</th><th>P&amp;L</th></tr>{bet_rows}</table>
<p class="muted">Median gap between Kalshi and the sportsbook line: {'' if gap is None else f'{gap*100:.1f}c'}. Diagnostics: {html.escape(json.dumps(DIAG)[:400])}</p>
</main></body></html>"""


def main():
    existing = {}
    if os.path.exists(OUT):
        try:
            existing = json.load(open(OUT))
        except ValueError:
            pass
    games = collect(existing)
    predict(games)
    res = evaluate(games)
    json.dump(dict(games=games, result=res, diag=DIAG), open(OUT, "w"))
    open("nbamodel.html", "w").write(render(res, games))
    print(json.dumps(res, indent=1))
    print(json.dumps(DIAG)[:500])


if __name__ == "__main__":
    main()
