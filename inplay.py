#!/usr/bin/env python3
"""
In-play study: how fast do Kalshi game prices react to big plays, and are bots trading mid-game?

For finished games (NBA, NFL, college basketball/football, NHL), take ESPN's play-by-play: each play's
real clock time and ESPN's win-probability swing. For every big swing (5+ points), read Kalshi's trades on
that game's winner market and measure:
  - seconds until Kalshi's price moved at least half of ESPN's swing, in the same direction
  - whether it had already moved BEFORE the play's clock time (someone with faster information)
Also fingerprints trading during games: bursts of trades within the same second, and repeated identical sizes.
  python3 inplay.py --days 3
"""
import argparse
import html
import json
import os
import statistics
import time
from datetime import datetime, timedelta, timezone

import kalshi_paper as k
import models

SPORTS = [("basketball", "nba", "KXNBAGAME"), ("football", "nfl", "KXNFLGAME"),
          ("basketball", "mens-college-basketball", "KXNCAAMBGAME"),
          ("football", "college-football", "KXNCAAFGAME"), ("hockey", "nhl", "KXNHLGAME")]
SWING = 0.05
DIAG = {}


def ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def espn_games(sport, league, day):
    extra = "&groups=50&limit=400" if "college" in league else ""
    d = models.FETCH(f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
                     f"?dates={day:%Y%m%d}{extra}")
    out = []
    for ev in d.get("events") or []:
        if ((ev.get("status") or {}).get("type") or {}).get("state") != "post":
            continue
        comp = (ev.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): c.get("team") or {} for c in comp.get("competitors") or []}
        out.append((ev["id"], teams))
    return out


def swings(sport, league, event_id):
    """[(clock_ts, change_in_home_win_prob)] for plays that moved ESPN's win probability 5+ points."""
    d = models.FETCH(f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={event_id}")
    clock = {}
    for p in d.get("plays") or []:
        if p.get("wallclock") and p.get("id"):
            clock[str(p["id"])] = ts(p["wallclock"])
    for drive in ((d.get("drives") or {}).get("previous") or []):           # football nests plays in drives
        for p in drive.get("plays") or []:
            if p.get("wallclock") and p.get("id"):
                clock[str(p["id"])] = ts(p["wallclock"])
    wp = d.get("winprobability") or []
    out, prev = [], None
    for w in wp:
        hp = w.get("homeWinPercentage")
        pid = str(w.get("playId", ""))
        if hp is None:
            continue
        if prev is not None and abs(hp - prev) >= SWING and clock.get(pid):
            out.append((clock[pid], hp - prev))
        prev = hp
    return out


_settled_cache = {}


def team_names(team):
    return {models.norm_team(team.get(x)) for x in ("displayName", "shortDisplayName", "location", "name",
                                                     "abbreviation")} - {""}


def name_hit(sub, names):
    sub = models.norm_team(sub)
    return bool(sub) and any(sub == n or n.startswith(sub + " ") or sub.startswith(n + " ") for n in names)


def kalshi_winner_market(series, teams, day):
    """The Kalshi winner market for the home team: group settled markets by game, need both teams present."""
    key = (series, day)
    if key not in _settled_cache:
        since = int((datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(days=1)).timestamp())
        events, cursor = {}, ""
        for _ in range(10):
            p = {"series_ticker": series, "status": "settled", "min_close_ts": since, "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            d = k.GET("/markets", p)
            for m in d.get("markets") or []:
                events.setdefault(m["event_ticker"], []).append(m)
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        _settled_cache[key] = events
        DIAG["kalshi_events"] = DIAG.get("kalshi_events", 0) + len(events)
    home, away = team_names(teams.get("home", {})), team_names(teams.get("away", {}))
    for ev, ms in _settled_cache[key].items():
        h = [m for m in ms if name_hit(m.get("yes_sub_title"), home)]
        a = [m for m in ms if name_hit(m.get("yes_sub_title"), away)]
        if h and a:
            return h[0]
    return None


def trades(ticker, start, end):
    out, cursor = [], ""
    for _ in range(30):
        p = {"ticker": ticker, "min_ts": int(start), "max_ts": int(end), "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets/trades", p)
        for t in d.get("trades") or []:
            out.append((ts(t.get("created_time")), k.num(t.get("yes_price_dollars")), k.num(t.get("count_fp"))))
        cursor = d.get("cursor") or ""
        if not cursor:
            break
        time.sleep(0.05)
    return sorted(x for x in out if x[0])


def reaction(trs, play_ts, change):
    """Seconds after the play until Kalshi moved half of ESPN's swing; negative = moved before the play."""
    before = [p for t, p, c in trs if play_ts - 120 <= t < play_ts - 15]
    if not before:
        return None
    base = statistics.median(before[-5:])
    target = base + change / 2
    for t, p, c in trs:
        if t < play_ts - 60:
            continue
        if (change > 0 and p >= target) or (change < 0 and p <= target):
            return t - play_ts
        if t > play_ts + 600:
            break
    return None


def fingerprints(trs):
    if not trs:
        return {}
    secs = {}
    for t, p, c in trs:
        secs[int(t)] = secs.get(int(t), 0) + 1
    burst = sum(n for n in secs.values() if n >= 3)
    sizes = {}
    for t, p, c in trs:
        sizes[c] = sizes.get(c, 0) + 1
    top_size, top_n = max(sizes.items(), key=lambda x: x[1])
    return {"trades": len(trs), "burst_share": burst / len(trs), "top_size": top_size, "top_size_share": top_n / len(trs)}


def run(days, existing):
    done = {r["game"] for r in existing.get("games", [])}
    games, reacts = list(existing.get("games", [])), list(existing.get("reacts", []))
    today = datetime.now(timezone.utc).date()
    for back in range(1, days + 1):
        day = today - timedelta(days=back)
        for sport, league, series in SPORTS:
            try:
                evs = espn_games(sport, league, day)
            except Exception as e:
                print("ESPN scoreboard failed", league, day, e)
                continue
            DIAG[f"espn_games_{league}"] = DIAG.get(f"espn_games_{league}", 0) + len(evs)
            for event_id, teams in evs[:40]:
                key = f"{league}:{event_id}"
                if key in done:
                    continue
                try:
                    sw = swings(sport, league, event_id)
                    if not sw:
                        DIAG["no_swings"] = DIAG.get("no_swings", 0) + 1
                        continue
                    m = kalshi_winner_market(series, teams, day)
                    if not m:
                        DIAG["no_kalshi_match"] = DIAG.get("no_kalshi_match", 0) + 1
                        continue
                    start, end = min(t for t, _ in sw) - 1800, max(t for t, _ in sw) + 1800
                    trs = trades(m["ticker"], start, end)
                except Exception as e:
                    print("skip", key, e)
                    DIAG["errors"] = DIAG.get("errors", 0) + 1
                    DIAG["last_error"] = f"{type(e).__name__}: {e}"[:200]
                    continue
                fp = fingerprints(trs)
                games.append(dict(game=key, league=league, ticker=m["ticker"], swings=len(sw), **fp))
                for play_ts, change in sw:
                    r = reaction(trs, play_ts, change)
                    reacts.append(dict(game=key, league=league, change=change, secs=r))
                done.add(key)
                print(key, m["ticker"], len(sw), "swings", fp.get("trades"), "trades")
                time.sleep(0.2)
    return {"games": games, "reacts": reacts, "diag": DIAG}


def render(data):
    rows = []
    for league in sorted({g["league"] for g in data["games"]}):
        gs = [g for g in data["games"] if g["league"] == league]
        rs = [r["secs"] for r in data["reacts"] if r["league"] == league and r["secs"] is not None]
        missed = sum(1 for r in data["reacts"] if r["league"] == league and r["secs"] is None)
        if not rs:
            continue
        rs.sort()
        med = rs[len(rs) // 2]
        early = sum(1 for x in rs if x < 0) / len(rs)
        slow = sum(1 for x in rs if x >= 30) / len(rs)
        burst = statistics.mean(g["burst_share"] for g in gs if "burst_share" in g)
        rows.append(f"<tr><td>{html.escape(league)}</td><td>{len(gs)}</td><td>{len(rs)}</td>"
                    f"<td><b>{med:.0f}s</b></td><td>{early * 100:.0f}%</td><td>{slow * 100:.0f}%</td>"
                    f"<td>{burst * 100:.0f}%</td><td>{missed}</td></tr>")
    updated = datetime.now(timezone.utc).strftime("%b %d, %Y %H:%M UTC")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Kalshi in-play study</title>
<style>
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:#1f2328; background:#f6f8fa; }}
main {{ max-width:1000px; margin:0 auto; padding:20px 14px 60px; }} h1 {{ font-size:22px; margin:0 0 4px; }}
.muted {{ color:#656d76; font-size:12px; }} a {{ color:#0969da; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid #d8dee4; border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:7px 10px; border-bottom:1px solid #d8dee4; white-space:nowrap; }}
th {{ font-size:12px; color:#656d76; background:#fafbfc; }} tr:last-child td {{ border-bottom:0; }}
</style></head><body><main>
<h1>In-play study: how fast do game prices react?</h1>
<div class="muted">{len(data["games"])} finished games, {len(data["reacts"])} big plays. Updated {updated}.
<a href="./">Back to portfolio</a></div>
<p>For every play that swung ESPN's win probability 5+ points, how long until Kalshi's winner market moved
half as much in the same direction? <b>Moved first</b> = the price had already moved before the play's clock time
(someone saw it faster than the stadium clock record). <b>30s+</b> = slow enough that a bot reading a free live
feed might get there first. <b>Burst trading</b> = share of trades that came 3+ in the same second, a sign of bots.</p>
<div class="scroll"><table><tr><th>League</th><th>Games</th><th>Plays measured</th><th>Median reaction</th>
<th>Moved first</th><th>30s+</th><th>Burst trading</th><th>No clear move</th></tr>{"".join(rows)}</table></div>
</main></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--data", default="inplay.json")
    ap.add_argument("--out", default="inplay.html")
    a = ap.parse_args()
    existing = json.load(open(a.data)) if os.path.exists(a.data) else {}
    data = run(a.days, existing)
    with open(a.data, "w") as fh:
        json.dump(data, fh)
    with open(a.out, "w") as fh:
        fh.write(render(data))
    rs = [r["secs"] for r in data["reacts"] if r["secs"] is not None]
    print(f"{len(data['games'])} games, {len(rs)} plays with a measured reaction")


if __name__ == "__main__":
    main()
