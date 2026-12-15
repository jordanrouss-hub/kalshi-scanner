"""
Model-based paper strategies:
  weather    Daily high-temperature brackets vs the National Weather Service forecast.
  crypto     BTC/ETH/SOL/XRP/DOGE price contracts vs fair odds from Coinbase spot price and volatility.
  arb_logic  "Team wins by X+" can never be likelier than "Team wins". YES win + NO spread pays >= $1.
"""
import json
import math
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import kalshi_paper as k

UA = {"User-Agent": "kalshi-paper-scanner (github.com/jordanrouss-hub/kalshi-scanner)",
      "Accept": "application/json"}


def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


FETCH = fetch_json  # swapped out in tests


def _has_edge(m, fair, min_edge):
    e_yes = fair - m["yask"] - 0.07 * m["yask"] * (1 - m["yask"]) if k.can_buy_yes(m) else -1
    e_no = (1 - fair) - m["nask"] - 0.07 * m["nask"] * (1 - m["nask"]) if k.can_buy_no(m) else -1
    return max(e_yes, e_no) >= min_edge


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def fresh_quote(m):
    """Re-read this market's price right now. The scan's snapshot can be minutes old by the time a model
    runs, and comparing a fresh outside price (crypto, sportsbook) to a stale Kalshi price fakes an edge."""
    try:
        fm = k.GET(f"/markets/{m['ticker']}").get("market") or {}
    except Exception:
        return None
    if not fm:
        return None
    f = k.norm(fm, {"event_ticker": m["event"], "title": m["title"]})
    out = dict(m)
    for x in ("ybid", "yask", "nbid", "nask", "ybid_sz", "yask_sz", "last", "status"):
        out[x] = f[x]
    return out if out["status"] in ("active", "") else None


def edge_trade(db, strat, m, fair, t, note, min_edge, fresh=True):
    """Buy whichever side the model says is underpriced by at least min_edge (after fees)."""
    if fresh:
        # quick check on the snapshot first, then confirm against a fresh price before trading
        if not _has_edge(m, fair, min_edge):
            return
        m = fresh_quote(m)
        if m is None:
            return
    if can_yes := k.can_buy_yes(m):
        e_yes = fair - m["yask"] - 0.07 * m["yask"] * (1 - m["yask"])
    if can_no := k.can_buy_no(m):
        e_no = (1 - fair) - m["nask"] - 0.07 * m["nask"] * (1 - m["nask"])
    side = None
    if can_yes and e_yes >= min_edge:
        side, price, size, edge = "yes", m["yask"], m["yask_sz"], e_yes
    elif can_no and e_no >= min_edge:
        side, price, size, edge = "no", m["nask"], m["ybid_sz"], e_no
    if not side:
        return
    qty = int(min(10 / price, size))
    if qty >= 1:
        k.open_position(db, strat, m["ticker"], [k.leg(m, side, price, qty)], t,
                        f"{note}; model {fair * 100:.0f}%, edge {edge * 100:+.0f}c")


def bracket_prob(m, mu, sd):
    """P(outcome lands in this contract's range) for a normal model, integer-reported values."""
    st, lo, hi = m["strike_type"], m["floor"], m["cap"]
    if st == "between" and lo is not None and hi is not None:
        return ncdf((hi + 0.5 - mu) / sd) - ncdf((lo - 0.5 - mu) / sd)
    if st in ("greater", "greater_or_equal") and lo is not None:
        cut = lo - 0.5 if st == "greater_or_equal" else lo + 0.5
        return 1 - ncdf((cut - mu) / sd)
    if st in ("less", "less_or_equal") and hi is not None:
        cut = hi + 0.5 if st == "less_or_equal" else hi - 0.5
        return ncdf((cut - mu) / sd)
    return None

# ------------------------------------------------------------------ weather

# approximate coordinates of the official stations Kalshi settles on (mostly airports)
CITIES = {
    "new york": (40.7789, -73.9692), "nyc": (40.7789, -73.9692), "chicago": (41.7868, -87.7522),
    "miami": (25.7932, -80.2906), "los angeles": (33.9382, -118.3866), "austin": (30.1831, -97.6799),
    "denver": (39.8466, -104.6562), "philadelphia": (39.8733, -75.2268), "boston": (42.3606, -71.0097),
    "houston": (29.6375, -95.2825), "dallas": (32.8998, -97.0403), "atlanta": (33.6301, -84.4418),
    "seattle": (47.4444, -122.3139), "san francisco": (37.6197, -122.3647), "phoenix": (33.4278, -112.0037),
    "las vegas": (36.0719, -115.1634), "washington": (38.8483, -77.0342), "dc": (38.8483, -77.0342),
    "minneapolis": (44.8831, -93.2289), "detroit": (42.2124, -83.3534), "oklahoma city": (35.3889, -97.6006),
    "new orleans": (29.9934, -90.2580), "san antonio": (29.5443, -98.4839), "nashville": (36.1245, -86.6782),
    "salt lake city": (40.7884, -111.9778), "portland": (45.5958, -122.6093), "st. louis": (38.7525, -90.3734),
    "kansas city": (39.2976, -94.7139), "charlotte": (35.2140, -80.9431), "tampa": (27.9619, -82.5404),
}
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP",
                                      "OCT", "NOV", "DEC"], 1)}
_forecasts = {}


def nws_highs(lat, lon):
    """{date: forecast high F} for the next few days at a point."""
    key = (lat, lon)
    if key not in _forecasts:
        try:
            pt = FETCH(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}")
            fc = FETCH(pt["properties"]["forecast"])
            highs = {}
            for p in fc["properties"]["periods"]:
                if p.get("isDaytime"):
                    highs[p["startTime"][:10]] = float(p["temperature"])
            _forecasts[key] = highs
        except Exception as e:
            print("NWS forecast failed:", e)
            _forecasts[key] = {}
    return _forecasts[key]


def scan_weather(db, markets, t):
    for m in markets:
        title = m["title"].lower()
        if "highest temperature" not in title and "high temp" not in title:
            continue
        city = next((c for c in sorted(CITIES, key=len, reverse=True) if c in title), None)
        dm = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", m["event"])
        if not city or not dm or dm.group(2) not in MONTHS:
            continue
        day = f"20{dm.group(1)}-{MONTHS[dm.group(2)]:02d}-{int(dm.group(3)):02d}"
        lat, lon = CITIES[city]
        local_now = t + timedelta(hours=lon / 15)          # rough local solar time
        lead = (datetime.fromisoformat(day).date() - local_now.date()).days
        # same day only before late morning: after that the market knows the observed temps
        if lead < 0 or lead > 2 or (lead == 0 and local_now.hour >= 11):
            continue
        high = nws_highs(lat, lon).get(day)
        if high is None:
            continue
        sd = {0: 2.0, 1: 2.6, 2: 3.3}[lead]
        fair = bracket_prob(m, high, sd)
        if fair is None:
            continue
        edge_trade(db, "weather", m, fair, t, f"NWS high {high:.0f}F", 0.10)

# ------------------------------------------------------------------ crypto

COINS = {"BTC": "BTC", "BITCOIN": "BTC", "ETH": "ETH", "ETHEREUM": "ETH", "SOL": "SOL", "SOLANA": "SOL",
         "XRP": "XRP", "DOGE": "DOGE", "DOGECOIN": "DOGE"}
_spot = {}


def coin_state(coin):
    """(spot price, volatility per sqrt(minute)) from Coinbase public data."""
    if coin not in _spot:
        try:
            spot = float(FETCH(f"https://api.coinbase.com/v2/prices/{coin}-USD/spot")["data"]["amount"])
            candles = FETCH(f"https://api.exchange.coinbase.com/products/{coin}-USD/candles?granularity=300")
            closes = [c[4] for c in sorted(candles, key=lambda c: c[0])][-288:]   # last 24h of 5-min bars
            rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            _spot[coin] = (spot, math.sqrt(var / 5))
        except Exception as e:
            print("Coinbase lookup failed for", coin, e)
            _spot[coin] = None
    return _spot[coin]


def scan_crypto(db, markets, t):
    for m in markets:
        title = m["title"].upper()
        if "PRICE" not in title and "15 MIN" not in title:
            continue
        if any(w in title for w in ("HOW HIGH", "HOW LOW", "MAX", "MIN ", "MONTH", "YEAR")):
            continue   # path-dependent contracts need a different model
        coin = next((c for w, c in COINS.items() if re.search(rf"\b{w}\b", title)), None)
        if not coin:
            continue
        mins = k.days_until(m["close"], t) * 1440
        if not 5 <= mins <= 24 * 60:
            continue
        state = coin_state(coin)
        if not state:
            continue
        spot, vol = state
        sd = vol * math.sqrt(mins)
        st, lo, hi = m["strike_type"], m["floor"], m["cap"]
        if st in ("greater", "greater_or_equal") and lo:
            fair = 1 - ncdf(math.log(lo / spot) / sd)
        elif st in ("less", "less_or_equal") and hi:
            fair = ncdf(math.log(hi / spot) / sd)
        elif st == "between" and lo and hi:
            fair = ncdf(math.log(hi / spot) / sd) - ncdf(math.log(lo / spot) / sd)
        else:
            continue
        if not 0.05 <= fair <= 0.95:
            continue   # simple model is unreliable far in the tails
        edge_trade(db, "crypto", m, fair, t, (f"{coin} spot {spot:,.4f}" if spot < 10 else f"{coin} spot {spot:,.0f}") + f", {mins:.0f} min left", 0.08)

# ------------------------------------------------------------------ spread vs winner

def same_game(win_ticker, spread_ticker):
    """Winner and spread must come from the same league and game: KXNCAAWBGAME vs KXNCAAMBSPREAD
    (women's vs men's basketball, same schools) must not match."""
    ws, we = win_ticker.split("-")[0], win_ticker.split("-")[1] if "-" in win_ticker else ""
    ss, se = spread_ticker.split("-")[0], spread_ticker.split("-")[1] if "-" in spread_ticker else ""

    def league(series):
        return re.sub(r"(GAME|WINNER|SPREAD)", "", series)
    return we == se and league(ws) == league(ss)


def scan_logic(db, markets, t, alerts):
    # cancel any open spread-vs-win trade that pairs two different games
    for pid, legs in db.execute("SELECT id, legs FROM positions WHERE strategy='arb_logic'"
                                " AND status='open'").fetchall():
        legs = json.loads(legs)
        if len(legs) == 2 and not same_game(legs[0]["ticker"], legs[1]["ticker"]):
            db.execute("UPDATE positions SET status='void' WHERE id=?", (pid,))
    winners = {}
    for m in markets:
        winners[(m["title"].strip().lower(), m["yes_sub"].strip().lower())] = m
    for s in markets:
        title = s["title"].strip()
        if not title.lower().endswith("spread") or ":" not in title:
            continue
        base, tail = title.split(":", 1)
        prefix = tail.strip()[:-len("spread")].strip()            # "" or "1st Quarter" etc.
        win_title = (base.strip() + (f": {prefix} Winner" if prefix else "")).lower()
        mt = re.match(r"(.+?) wins by", s["yes_sub"].strip(), re.I)
        if not mt:
            continue
        w = winners.get((win_title, mt.group(1).strip().lower()))
        if not w or not same_game(w["ticker"], s["ticker"]) or not (k.can_buy_yes(w) and k.can_buy_no(s)):
            continue
        a, b = w["yask"], s["nask"]
        if a + b >= 1:
            continue
        qty = int(min(w["yask_sz"], s["ybid_sz"], k.CFG["arb_max_cost"] / (a + b)))
        if qty < 1:
            continue
        cost = a * qty + b * qty + k.fee(k.CFG["taker_fee"], a, qty) + k.fee(k.CFG["taker_fee"], b, qty)
        profit = qty - cost
        if not k.arb_ok(profit, cost):
            continue
        key = f"logic:{w['ticker']}+{s['ticker']}"
        note = (f"{base.strip()}: YES {mt.group(1)} wins @{a:.2f} + NO {s['yes_sub']} @{b:.2f}"
                f" x{qty}, locked +${profit:.2f}")
        if k.detect(db, "arb_logic", key, profit, t, note):
            alerts.append(note)
        k.open_position(db, "arb_logic", key, [k.leg(w, "yes", a, qty), k.leg(s, "no", b, qty)],
                        t, note, locked=qty)


# ------------------------------------------------------------------ fade sports favorites

def scan_fade_fav(db, markets, t):
    """Calibration study: sports contracts priced 70-90c won a few points less often than priced.
    Buy NO on them 2-12 hours before the game is expected to finish. One per game, to limit overlap."""
    seen = set()
    for m in markets:
        if not m["category"].startswith("Sports") or not m["expires"]:
            continue
        hours = k.days_until(m["expires"], t) * 24
        mid = (m["ybid"] + m["yask"]) / 2 if m["ybid"] > 0 and m["yask"] > 0 else 0
        if not (2 <= hours <= 12 and 0.70 <= mid <= 0.90 and m["yask"] - m["ybid"] <= 0.03):
            continue
        g = k.game_key(m["event"])
        if g in seen or not k.can_buy_no(m):
            continue
        if db.execute("SELECT 1 FROM positions WHERE strategy='fade_fav' AND status<>'void' AND legs LIKE ?",
                      ('%-' + g + '-%',)).fetchone():
            continue
        seen.add(g)
        qty = int(min(10 / m["nask"], m["ybid_sz"]))
        if qty >= 1:
            k.open_position(db, "fade_fav", f'{m["event"]}:{m["ticker"]}', [k.leg(m, "no", m["nask"], qty)], t,
                            f"favorite at {mid * 100:.0f}c, {hours:.0f}h before finish")


# ------------------------------------------------------------------ Kalshi vs sportsbooks

LEAGUES = [("basketball", "nba"), ("basketball", "mens-college-basketball"), ("basketball", "womens-college-basketball"),
           ("football", "nfl"), ("football", "college-football"), ("hockey", "nhl"), ("baseball", "mlb"),
           ("soccer", "eng.1"), ("soccer", "esp.1"), ("soccer", "ita.1"), ("soccer", "ger.1"), ("soccer", "fra.1"),
           ("soccer", "usa.1"), ("soccer", "uefa.champions")]
_books = None


def american_to_prob(x):
    try:
        x = float(str(x).replace("+", "").strip())
    except ValueError:
        return None
    if x == 0:
        return None
    return 100 / (x + 100) if x > 0 else -x / (-x + 100)


def norm_team(s):
    s = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower().replace("st.", "state").replace("&", " and "))
    return re.sub(r"\s+", " ", s).strip()


def team_ml(odds, side):
    """Moneyline for 'home' or 'away' from ESPN's odds object (it uses a couple of layouts)."""
    team = odds.get(f"{side}TeamOdds") or {}
    if team.get("moneyLine") not in (None, ""):
        return team["moneyLine"]
    ml = (odds.get("moneyline") or {}).get(side) or {}
    for k2 in ("close", "current", "open"):
        v = (ml.get(k2) or {}).get("odds")
        if v not in (None, ""):
            return v
    return None


def book_lines():
    """Pre-game de-vigged win probabilities from ESPN's sportsbook odds: list of games."""
    global _books
    if _books is not None:
        return _books
    games = []
    for sport, league in LEAGUES:
        extra = "&groups=50&limit=400" if "college" in league else ""
        try:
            d = FETCH(f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard?limit=400{extra}")
        except Exception as e:
            print("ESPN failed for", league, e)
            continue
        for ev in d.get("events") or []:
            if ((ev.get("status") or {}).get("type") or {}).get("state") != "pre":
                continue
            comp = (ev.get("competitions") or [{}])[0]
            odds = (comp.get("odds") or [None])[0]
            if not odds:
                continue
            teams = {c.get("homeAway"): c.get("team") or {} for c in comp.get("competitors") or []}
            probs = {side: american_to_prob(team_ml(odds, side)) for side in ("home", "away")}
            draw = american_to_prob((odds.get("drawOdds") or {}).get("moneyLine"))
            if not probs["home"] or not probs["away"]:
                continue
            total = probs["home"] + probs["away"] + (draw or 0)     # remove the bookmaker's margin
            g = {"date": ev.get("date", ""), "league": league, "book": (odds.get("provider") or {}).get("name", "book"),
                 "teams": []}
            for side in ("home", "away"):
                tm = teams.get(side, {})
                names = {norm_team(tm.get(x)) for x in ("displayName", "shortDisplayName", "location", "name",
                                                       "abbreviation")} - {""}
                g["teams"].append((names, probs[side] / total))
            games.append(g)
    _books = games
    return games


def match_game(title, sub, kalshi_day, league=None):
    """Find the sportsbook game for a Kalshi winner market 'A vs B' with YES on team `sub`."""
    sides = [norm_team(x) for x in re.split(r"\s+(?:vs\.?|at|@)\s+", title.split(":")[0], flags=re.I)]
    me = norm_team(sub)
    if len(sides) != 2 or me not in sides:
        return None
    other = sides[1] if sides[0] == me else sides[0]

    def exact(names, want):
        return want in names

    def loose(names, want):
        return any(n.startswith(want + " ") or want.startswith(n + " ") for n in names)

    games = []
    for g in book_lines():
        if league and g["league"] != league:
            continue
        if kalshi_day and g["date"]:
            gd = datetime.fromisoformat(g["date"].replace("Z", "+00:00")).date()
            if abs((gd - kalshi_day).days) > 1:
                continue
        games.append(g)
    for hit in (exact, lambda n, w: exact(n, w) or loose(n, w)):   # exact names first, then partial
        found = []
        for g in games:
            a, b = g["teams"]
            if hit(a[0], me) and hit(b[0], other):
                found.append((a[1], g["book"], g["date"]))
            elif hit(b[0], me) and hit(a[0], other):
                found.append((b[1], g["book"], g["date"]))
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None   # ambiguous: skip rather than guess
    return None


SERIES_LEAGUE = [("KXNBA", "nba"), ("KXNCAAMB", "mens-college-basketball"),
                 ("KXNCAAWB", "womens-college-basketball"), ("KXNFL", "nfl"), ("KXNCAAF", "college-football"),
                 ("KXNHL", "nhl"), ("KXMLB", "mlb"), ("KXEPL", "eng.1"), ("KXLALIGA", "esp.1"),
                 ("KXSERIEA", "ita.1"), ("KXBUNDESLIGA", "ger.1"), ("KXLIGUE1", "fra.1"), ("KXMLS", "usa.1"),
                 ("KXUCL", "uefa.champions")]


def kalshi_league(event_ticker):
    for prefix, league in SERIES_LEAGUE:
        if event_ticker.startswith(prefix):
            return league
    return None


def scan_books(db, markets, t):
    done, gaps = set(), []
    for m in markets:
        if m["category"] != "Sports" or ":" in m["title"] or not m["yes_sub"]:   # real games only
            continue   # winner markets only (props and spreads have a ":" in the title)
        if " vs" not in m["title"].lower() and " at " not in m["title"].lower():
            continue
        dm = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", m["event"])
        day = (datetime(2000 + int(dm.group(1)), MONTHS[dm.group(2)], int(dm.group(3))).date()
               if dm and dm.group(2) in MONTHS else None)
        league = kalshi_league(m["event"])
        if not league or m["event"] in done:
            continue   # unknown league (could match the wrong sport), or this game already bet
        if db.execute("SELECT 1 FROM positions WHERE strategy='vs_books' AND key LIKE ?",
                      (m["event"] + "-%",)).fetchone():
            continue
        found = match_game(m["title"], m["yes_sub"], day, league)
        if not found:
            continue
        fair, book, start = found
        try:
            starts_in = (datetime.fromisoformat(start.replace("Z", "+00:00")) - t).total_seconds() / 60
        except ValueError:
            continue
        if starts_in < 15:
            continue   # game starting or under way: Kalshi prices the live score, the book line is stale
        if not (m["ybid"] > 0 and 0 < m["yask"] < 1):
            continue
        mid = (m["ybid"] + m["yask"]) / 2
        gaps.append(abs(fair - mid))
        if abs(fair - mid) > 0.25:
            continue   # a gap this big means a bad match
        done.add(m["event"])
        edge_trade(db, "vs_books", m, fair, t, f"{book} says {fair * 100:.0f}%, starts in {starts_in:.0f} min", 0.04)
    if gaps:
        gaps.sort()
        db.execute("INSERT OR REPLACE INTO meta VALUES('books_diag', ?)",
                   (json.dumps({"ts": t.isoformat(), "matched": len(gaps), "books_games": len(book_lines()),
                                "median_gap": gaps[len(gaps) // 2], "over_4c": sum(g >= 0.04 for g in gaps)}),))


# ------------------------------------------------------------------ weather nowcast (live observations)

# settlement station and standard-time UTC offset for each city
STATIONS = {
    "new york": ("KNYC", -5), "nyc": ("KNYC", -5), "chicago": ("KMDW", -6), "miami": ("KMIA", -5),
    "los angeles": ("KLAX", -8), "austin": ("KAUS", -6), "denver": ("KDEN", -7), "philadelphia": ("KPHL", -5),
    "boston": ("KBOS", -5), "houston": ("KHOU", -6), "dallas": ("KDFW", -6), "atlanta": ("KATL", -5),
    "seattle": ("KSEA", -8), "san francisco": ("KSFO", -8), "phoenix": ("KPHX", -7), "las vegas": ("KLAS", -8),
    "washington": ("KDCA", -5), "dc": ("KDCA", -5), "minneapolis": ("KMSP", -6), "detroit": ("KDTW", -5),
    "oklahoma city": ("KOKC", -6), "new orleans": ("KMSY", -6), "san antonio": ("KSAT", -6),
    "nashville": ("KBNA", -6), "salt lake city": ("KSLC", -7), "portland": ("KPDX", -8),
    "st. louis": ("KSTL", -6), "kansas city": ("KMCI", -6), "charlotte": ("KCLT", -5), "tampa": ("KTPA", -5),
}
_obs = {}


def observed_today(station, offset, t):
    """(max temp F since local midnight, latest temp F) from the station's live observations."""
    key = (station, t.date())
    if key not in _obs:
        local = t + timedelta(hours=offset)
        midnight_utc = datetime(local.year, local.month, local.day, tzinfo=timezone.utc) - timedelta(hours=offset)
        try:
            d = FETCH(f"https://api.weather.gov/stations/{station}/observations?start="
                      + midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))
            temps = []
            for f in d.get("features") or []:
                pr = f.get("properties") or {}
                c = (pr.get("temperature") or {}).get("value")
                if c is not None:
                    temps.append((pr.get("timestamp", ""), c * 9 / 5 + 32))
            temps.sort()
            _obs[key] = (max(x for _, x in temps), temps[-1][1]) if temps else None
        except Exception as e:
            print("observations failed for", station, e)
            _obs[key] = None
    return _obs[key]


def interval_prob(m, mu, sd, floor_at=None):
    """Like bracket_prob, but the outcome can't end below floor_at (the high already observed)."""
    st, lo, hi = m["strike_type"], m["floor"], m["cap"]
    if st == "between" and lo is not None and hi is not None:
        a, b = lo - 0.5, hi + 0.5
    elif st in ("greater", "greater_or_equal") and lo is not None:
        a, b = (lo - 0.5 if st == "greater_or_equal" else lo + 0.5), float("inf")
    elif st in ("less", "less_or_equal") and hi is not None:
        a, b = float("-inf"), (hi + 0.5 if st == "less_or_equal" else hi - 0.5)
    else:
        return None
    cdf = lambda x: 0.0 if x == float("-inf") else 1.0 if x == float("inf") else ncdf((x - mu) / sd)
    if floor_at is None:
        return cdf(b) - cdf(a)
    lo_cut = floor_at
    if b <= lo_cut:
        return 0.0
    denom = 1 - cdf(lo_cut)
    return (cdf(b) - cdf(max(a, lo_cut))) / denom if denom > 1e-9 else None


def scan_weather_now(db, markets, t):
    for m in markets:
        title = m["title"].lower()
        if "highest temperature" not in title:
            continue
        city = next((c for c in sorted(STATIONS, key=len, reverse=True) if c in title), None)
        dm = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", m["event"])
        if not city or not dm or dm.group(2) not in MONTHS:
            continue
        station, offset = STATIONS[city]
        local = t + timedelta(hours=offset)
        day = datetime(2000 + int(dm.group(1)), MONTHS[dm.group(2)], int(dm.group(3))).date()
        if day != local.date() or local.hour < 15:
            continue   # same day, from 3pm local, when the high has usually happened
        obs = observed_today(station, offset, t)
        if not obs:
            continue
        hi_so_far, latest = obs
        if local.hour < 17 and latest > hi_so_far - 2:
            continue   # still near the peak before 5pm: it could climb more
        mid = (m["ybid"] + m["yask"]) / 2
        if not 0.10 <= mid <= 0.90:
            continue   # market already near-certain: it has information we don't (e.g. the final report)
        # the official high can run a degree or two above hourly readings; it can't be lower
        fair = interval_prob(m, hi_so_far + 0.6, 0.9, floor_at=hi_so_far - 0.5)
        if fair is None:
            continue
        edge_trade(db, "weather_now", m, fair, t, f"{station} high so far {hi_so_far:.0f}F, now {latest:.0f}F", 0.12)

# ------------------------------------------------------------------ follow the big money

def scan_whales(db, markets, t):
    if "whale" in k.DISABLED:
        return
    by_ticker = {m["ticker"]: m for m in markets}
    row = db.execute("SELECT v FROM meta WHERE k='trades_ts'").fetchone()
    since = int(float(row[0])) if row else int(t.timestamp()) - 600
    now_ts = int(t.timestamp())
    cursor, pages, seen = "", 0, set()
    while pages < 10:
        p = {"min_ts": since, "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets/trades", p)
        for tr in d.get("trades") or []:
            m = by_ticker.get(tr.get("ticker"))
            if not m or tr["ticker"] in seen:
                continue
            side = tr.get("taker_outcome_side") or tr.get("taker_side")
            count = k.num(tr.get("count_fp") or tr.get("count"))
            price = k.num(tr.get("yes_price_dollars") if side == "yes" else tr.get("no_price_dollars"))
            if side not in ("yes", "no") or not 0 < price < 1:
                continue
            notional = count * price
            day_dollars = m["vol24"] * 0.5            # rough dollar volume over the last day
            if notional < 300 or day_dollars > 20000 or notional < 0.10 * day_dollars:
                continue   # want one big bet, in a quiet market, that is large for that market
            try:   # fresh price right now: the scan's snapshot may be from before the big trade
                fresh = k.GET(f"/markets/{tr['ticker']}").get("market") or {}
                m = dict(m, **{x: k.norm(fresh, {"event_ticker": m["event"], "title": m["title"]})[x]
                               for x in ("ybid", "yask", "nask", "ybid_sz", "yask_sz")})
            except Exception:
                continue
            ask, size = (m["yask"], m["yask_sz"]) if side == "yes" else (m["nask"], m["ybid_sz"])
            if not 0 < ask < 1 or ask > price + 0.03 or ask > 0.95:
                continue   # price already ran away, or nothing left to win
            seen.add(tr["ticker"])
            qty = int(min(10 / ask, size))
            if qty >= 1:
                k.open_position(db, "whale", tr["ticker"], [k.leg(m, side, ask, qty)], t,
                                f"followed ${notional:,.0f} {side.upper()} trade @{price * 100:.0f}c")
        cursor = d.get("cursor") or ""
        pages += 1
        if not cursor:
            break
    db.execute("INSERT OR REPLACE INTO meta VALUES('trades_ts', ?)", (str(now_ts),))

# ------------------------------------------------------------------ families that disagree

def scan_families(db, markets, t):
    """Kalshi lists some things two ways at the same expiry: an 'above X' ladder and 'between X and Y' ranges.
    Build a probability curve from the ladder and price each range from it."""
    groups = {}
    for m in markets:
        token = (m["title"].split() or [""])[0].upper()
        if m["close"] and token:
            groups.setdefault((m["close"], token), []).append(m)
    for (close, token), ms in groups.items():
        ladder = [m for m in ms if m["strike_type"] in ("greater", "greater_or_equal") and m["floor"] is not None
                  and m["ybid"] > 0 and 0 < m["yask"] < 1 and m["yask"] - m["ybid"] <= 0.06]
        ranges = [m for m in ms if m["strike_type"] == "between" and m["floor"] is not None and m["cap"] is not None]
        if len(ladder) < 4 or not ranges or len({m["event"] for m in ladder}) != 1:
            continue
        if {m["event"] for m in ranges} & {m["event"] for m in ladder}:
            continue   # want two different listings of the same thing
        pts = sorted(((float(m["floor"]), (m["ybid"] + m["yask"]) / 2) for m in ladder))
        if any(b[1] > a[1] + 0.02 for a, b in zip(pts, pts[1:])):
            continue   # ladder itself out of order: leave it to the ladder check

        def above(x):
            if x <= pts[0][0] or x >= pts[-1][0]:
                return None
            for (x0, p0), (x1, p1) in zip(pts, pts[1:]):
                if x0 <= x <= x1:
                    return p0 + (p1 - p0) * (x - x0) / (x1 - x0)
        for r in ranges:
            a, b = above(float(r["floor"])), above(float(r["cap"]))
            if a is None or b is None:
                continue
            fair = max(0.0, a - b)
            edge_trade(db, "families", r, fair, t, f"{token} ladder implies {fair * 100:.0f}%", 0.08)


def scan_fade_fav_markets(db, markets, t):
    """Calibration (7,500 markets): outside regular sports, 70-90c favorites won well below their price
    (crypto, financials, economics, commodities). Buy NO on them within a day of closing, one per event."""
    seen = set()
    for m in markets:
        if m["category"] not in ("Crypto", "Financials", "Economics", "Commodities"):
            continue
        hours = k.days_until(m["close"], t) * 24
        mid = (m["ybid"] + m["yask"]) / 2 if m["ybid"] > 0 and m["yask"] > 0 else 0
        if not (0.25 <= hours <= 24 and 0.70 <= mid <= 0.90 and m["yask"] - m["ybid"] <= 0.04):
            continue
        if m["event"] in seen or not k.can_buy_no(m):
            continue
        if db.execute("SELECT 1 FROM positions WHERE strategy='fade_fav_mkts' AND key LIKE ?",
                      (m["event"] + ":%",)).fetchone():
            continue
        seen.add(m["event"])
        qty = int(min(10 / m["nask"], m["ybid_sz"]))
        if qty >= 1:
            k.open_position(db, "fade_fav_mkts", f'{m["event"]}:{m["ticker"]}', [k.leg(m, "no", m["nask"], qty)],
                            t, f"favorite at {mid * 100:.0f}c, {hours:.0f}h before close")


# ------------------------------------------------------------------ back favorites near the finish

def scan_back_fav(db, markets, t):
    """Opposite-side results: outside sports, favorites priced 80-95c in the last few hours won more often
    than priced (crypto fair value, fade-favorites and live weather all lost by betting against them).
    Buy the favorite 15 minutes to 3 hours before close, one per event."""
    seen = set()
    for m in markets:
        if m["category"].startswith("Sports"):
            continue
        hours = k.days_until(m["close"], t) * 24
        if not 0.25 <= hours <= 3 or m["event"] in seen:
            continue
        if not (m["ybid"] > 0 and 0 < m["yask"] < 1 and m["yask"] - m["ybid"] <= 0.03):
            continue
        mid = (m["ybid"] + m["yask"]) / 2
        if 0.80 <= mid <= 0.95 and k.can_buy_yes(m):
            side, price, size = "yes", m["yask"], m["yask_sz"]
        elif 0.05 <= mid <= 0.20 and k.can_buy_no(m):
            side, price, size = "no", m["nask"], m["ybid_sz"]
        else:
            continue
        if db.execute("SELECT 1 FROM positions WHERE strategy='back_fav' AND key LIKE ?",
                      (m["event"] + ":%",)).fetchone():
            continue
        seen.add(m["event"])
        qty = int(min(10 / price, size))
        if qty >= 1:
            k.open_position(db, "back_fav", f'{m["event"]}:{m["ticker"]}', [k.leg(m, side, price, qty)], t,
                            f"favorite {side.upper()} @{price * 100:.0f}c, {hours * 60:.0f} min before close")


# ------------------------------------------------------------------ late favorites (from the lag study)

LATE_SERIES = ("KXBTCD", "KXETHD", "KXSOLD", "KXXRPD", "KXNCAAWBGAME", "KXNCAAFSPREAD", "KXNCAAF1HSPREAD",
               "KXEBASKETBALLGAME", "KXHIGH")


def scan_late_fav(db, markets, t):
    """Lag study: in these market types, once one side's price is 90c+ in the final stretch it rarely loses,
    yet it can take minutes to reach 99c. Buy that side at 90-97c within 20 minutes of the expected finish."""
    for m in markets:
        if not m["event"].startswith(LATE_SERIES):
            continue
        ref = m["expires"] or m["close"]
        mins = k.days_until(ref, t) * 1440 if ref else -1
        if not 0 < mins <= 20:
            continue
        def pick(m):
            if m["ybid"] >= 0.90 and 0 < m["yask"] <= 0.97 and m["yask_sz"] >= 1:
                return "yes", m["yask"], m["yask_sz"]
            if 0 < m["yask"] <= 0.10 and m["ybid"] > 0 and m["nask"] <= 0.97 and m["ybid_sz"] >= 1:
                return "no", m["nask"], m["ybid_sz"]
            return None
        if not pick(m):
            continue
        m = fresh_quote(m)
        if m is None or not pick(m):
            continue
        side, price, size = pick(m)
        qty = int(min(10 / price, size))
        if qty >= 1:
            k.open_position(db, "late_fav", m["ticker"], [k.leg(m, side, price, qty)], t,
                            f"{side.upper()} at {price * 100:.0f}c, {mins:.0f} min before finish")


# ------------------------------------------------------------------ calibration-driven edges

_calib = {"mtime": None, "cells": {}}
CALIB_FILE = "calibration_v2.json"


def calib_cells():
    """From the calibration study: (category, price band, hours-before) cells where buying one side
    historically made money after fees, by more than random noise, on 150+ samples."""
    import os
    import calibrate
    try:
        mt = os.path.getmtime(CALIB_FILE)
    except OSError:
        return {}
    if _calib["mtime"] == mt:
        return _calib["cells"]
    with open(CALIB_FILE) as fh:
        recs = json.load(fh)
    groups = {}
    for r in recs:
        mid = (r["ybid"] + r["yask"]) / 2
        band = next(((lo, hi) for lo, hi in calibrate.COARSE if lo <= mid < hi), None)
        if band:
            groups.setdefault((r["cat"], band, r["h"]), []).append(r)
    cells = {}
    for key, rs in groups.items():
        st = calibrate.stats(rs)
        if not st or st["n"] < 150 or abs(st["rate"] - st["mid"]) <= st["margin"]:
            continue
        side = "yes" if st["ev_yes"] >= 0.02 else "no" if st["ev_no"] >= 0.02 else None
        if side:
            cells[key] = (side, st)
    _calib.update(mtime=mt, cells=cells)
    print(f"calibration edges: {len(cells)} cells", [f"{c[0]} {c[1]} {c[2]}h {v[0]}" for c, v in cells.items()])
    return cells


def scan_calib(db, markets, t):
    import calibrate
    cells = calib_cells()
    if not cells:
        return
    seen = set()
    for m in markets:
        g = k.game_key(m["event"])
        if g in seen:
            continue   # one bet per game: props on the same game move together
        ref = m["expires"] or m["close"]
        hours = k.days_until(ref, t) * 24 if ref else -1
        h = min((1, 6, 24), key=lambda x: abs(x - hours))
        if not 0.5 <= hours <= 30 or abs(h - hours) > max(1.5, h * 0.35):
            continue
        if not (m["ybid"] > 0 and 0 < m["yask"] < 1 and m["yask"] - m["ybid"] <= 0.04):
            continue
        mid = (m["ybid"] + m["yask"]) / 2
        band = next(((lo, hi) for lo, hi in calibrate.COARSE if lo <= mid < hi), None)
        cell = cells.get((m["category"], band, h))
        if not cell:
            continue
        side, st = cell
        price, size = (m["yask"], m["yask_sz"]) if side == "yes" else (m["nask"], m["ybid_sz"])
        if not (0 < price < 1) or size < 1:
            continue
        if db.execute("SELECT 1 FROM positions WHERE strategy='calib_edge' AND status<>'void' AND legs LIKE ?",
                      ('%-' + g + '-%',)).fetchone():
            seen.add(g)
            continue
        seen.add(g)
        qty = int(min(10 / price, size))
        if qty >= 1:
            k.open_position(db, "calib_edge", m["ticker"], [k.leg(m, side, price, qty)], t,
                            f"{m['category']} {band[0] * 100:.0f}-{band[1] * 100:.0f}c {h}h: history won "
                            f"{st['rate'] * 100:.0f}% vs priced {st['mid'] * 100:.0f}% (n={st['n']})")


# ------------------------------------------------------------------ virtual sports player ratings

VIRTUAL_SERIES = ("KXESOCCERGAME", "KXEBASKETBALLGAME", "KXEFOOTBALLGAME", "KXEHOCKEYGAME")
HANDLE = re.compile(r"\(([^()]+)\)\s*$")


def handle(text):
    m = HANDLE.search((text or "").strip())
    return m.group(1).strip().lower() if m else None


def update_virtual_history(db, t):
    """Store results of settled virtual-sports games (who played whom, who won), hourly."""
    db.execute("CREATE TABLE IF NOT EXISTS virt_results(event TEXT PRIMARY KEY, series TEXT, p1 TEXT, p2 TEXT,"
               " result TEXT, close TEXT)")
    row = db.execute("SELECT v FROM meta WHERE k='virt_ts'").fetchone()
    if row and t.timestamp() - float(row[0]) < 3600:
        return
    last = db.execute("SELECT MAX(close) FROM virt_results").fetchone()[0]
    since = int(k.parse_ts(last).timestamp()) - 3600 if last else int(t.timestamp()) - 14 * 86400
    for series in VIRTUAL_SERIES:
        events, cursor = {}, ""
        for _ in range(25):
            p = {"series_ticker": series, "status": "settled", "min_close_ts": since, "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            d = k.GET("/markets", p)
            for m in d.get("markets") or []:
                events.setdefault(m["event_ticker"], []).append(m)
            cursor = d.get("cursor") or ""
            if not cursor:
                break
            time.sleep(0.1)
        for ev, ms in events.items():
            players = [h for h in (handle(m.get("yes_sub_title")) for m in ms) if h]
            if len(set(players)) != 2:
                continue
            p1, p2 = sorted(set(players))
            result = None
            for m in ms:
                if m.get("result") == "yes":
                    h = handle(m.get("yes_sub_title"))
                    result = "tie" if (m.get("yes_sub_title") or "").strip().lower() == "tie" else \
                        ("p1" if h == p1 else "p2" if h == p2 else None)
            if result:
                db.execute("INSERT OR IGNORE INTO virt_results VALUES(?,?,?,?,?,?)",
                           (ev, series, p1, p2, result, ms[0].get("close_time", "")))
    db.execute("INSERT OR REPLACE INTO meta VALUES('virt_ts', ?)", (str(t.timestamp()),))
    db.commit()


def virtual_ratings(db):
    """Elo rating per player per game type, plus how often games end in a tie."""
    ratings, games, ties, total = {}, {}, {}, {}
    try:
        rows = db.execute("SELECT series, p1, p2, result FROM virt_results ORDER BY close").fetchall()
    except Exception:
        rows = []   # no history downloaded yet
    for series, p1, p2, result in rows:
        r1, r2 = ratings.get((series, p1), 1500.0), ratings.get((series, p2), 1500.0)
        e1 = 1 / (1 + 10 ** ((r2 - r1) / 400))
        s1 = 1.0 if result == "p1" else 0.0 if result == "p2" else 0.5
        ratings[(series, p1)] = r1 + 24 * (s1 - e1)
        ratings[(series, p2)] = r2 - 24 * (s1 - e1)
        for pl in (p1, p2):
            games[(series, pl)] = games.get((series, pl), 0) + 1
        ties[series] = ties.get(series, 0) + (result == "tie")
        total[series] = total.get(series, 0) + 1
    tie_rate = {s: ties.get(s, 0) / n for s, n in total.items() if n}
    return ratings, games, tie_rate


def scan_virtual(db, markets, t):
    try:
        update_virtual_history(db, t)
    except Exception as e:
        print("virtual history update failed:", e)
    ratings, games, tie_rate = virtual_ratings(db)
    if not ratings:
        return
    seen = set()
    for m in markets:
        series = m["event"].split("-")[0]
        if series not in VIRTUAL_SERIES or m["event"] in seen:
            continue
        names = re.findall(r"\(([^()]+)\)", m["title"])
        if len(names) != 2:
            continue
        # ticker carries the scheduled start (Eastern time): KXESOCCERGAME-26DEC050328... = Dec 5, 3:28am
        st = re.search(r"-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})", m["event"])
        if not st or st.group(2) not in MONTHS:
            continue
        start = datetime(2000 + int(st.group(1)), MONTHS[st.group(2)], int(st.group(3)), int(st.group(4)),
                         int(st.group(5)), tzinfo=timezone.utc) + timedelta(hours=5)
        if start < t + timedelta(minutes=2):
            continue   # game started (or about to): the market knows the live score, the ratings don't
        mid = (m["ybid"] + m["yask"]) / 2
        a, b = names[0].strip().lower(), names[1].strip().lower()
        if games.get((series, a), 0) < 15 or games.get((series, b), 0) < 15:
            continue
        ra, rb = ratings[(series, a)], ratings[(series, b)]
        e = 1 / (1 + 10 ** ((rb - ra) / 400))
        d = tie_rate.get(series, 0.0)
        sub = m["yes_sub"].strip().lower()
        if sub == "tie":
            fair = d
        elif handle(m["yes_sub"]) == a:
            fair = e * (1 - d)
        elif handle(m["yes_sub"]) == b:
            fair = (1 - e) * (1 - d)
        else:
            continue
        if abs(fair - mid) > 0.30:
            continue
        before = db.execute("SELECT COUNT(*) FROM positions WHERE strategy='virtual_elo'").fetchone()[0]
        edge_trade(db, "virtual_elo", m, fair, t,
                   f"ratings {a} {ra:.0f} vs {b} {rb:.0f} ({games[(series, a)]}/{games[(series, b)]} games)", 0.08)
        if db.execute("SELECT COUNT(*) FROM positions WHERE strategy='virtual_elo'").fetchone()[0] > before:
            seen.add(m["event"])

# ------------------------------------------------------------------ does a game's family of markets agree?

GAME_SD = {"KXNBA": (12.0, 18.0), "KXNFL": (13.5, 13.5), "KXNCAAMB": (11.0, 15.0), "KXNCAAF": (15.0, 16.0)}
NUM = re.compile(r"(\d+(?:\.\d+)?)")


def solve_mu(p_above, x, sd):
    """Mean of a normal such that P(value > x) = p_above."""
    p = min(max(p_above, 0.02), 0.98)
    lo, hi = x - 6 * sd, x + 6 * sd
    for _ in range(50):
        mid = (lo + hi) / 2
        if 1 - ncdf((x - mid) / sd) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def scan_game_model(db, markets, t):
    games = {}
    for m in markets:
        pre = next((p for p in GAME_SD if m["event"].startswith(p)), None)
        if not pre or not (m["ybid"] > 0 and 0 < m["yask"] < 1 and m["yask"] - m["ybid"] <= 0.05):
            continue
        games.setdefault((pre, k.game_key(m["event"])), []).append(m)
    for (pre, g), ms in games.items():
        sd_m, sd_t = GAME_SD[pre]
        winners = [m for m in ms if ":" not in m["title"]]
        if not winners:
            continue
        teams = [x.strip() for x in re.split(r"\s+(?:vs\.?|at|@)\s+", winners[0]["title"], flags=re.I)]
        if len(teams) != 2:
            continue
        A = teams[0].lower()
        mid = lambda m: (m["ybid"] + m["yask"]) / 2
        # margin for team A, from every spread rung: P(team wins by over x)
        margin_pts, total_pts, priced = [], [], []
        for m in ms:
            title, sub = m["title"].lower(), m["yes_sub"].lower()
            nums = NUM.findall(sub)
            if title.endswith(": spread") and " wins by " in sub and nums:
                x = float(nums[-1])
                if sub.startswith(A):
                    margin_pts.append(solve_mu(mid(m), x, sd_m))
                    priced.append((m, "margin", x, 1))
                else:
                    margin_pts.append(-solve_mu(mid(m), x, sd_m))
                    priced.append((m, "margin", x, -1))
            elif title.endswith(": total points") and sub.startswith("over") and nums:
                x = float(nums[0])
                total_pts.append(solve_mu(mid(m), x, sd_t))
                priced.append((m, "total", x, 1))
            elif title.endswith(": team total") and " over " in sub and nums:
                priced.append((m, "team", float(nums[-1]), 1 if sub.startswith(A) else -1))
        if len(margin_pts) < 2 or len(total_pts) < 2:
            continue
        mu_m = sorted(margin_pts)[len(margin_pts) // 2]
        mu_t = sorted(total_pts)[len(total_pts) // 2]
        sd_team = math.sqrt(sd_m ** 2 + sd_t ** 2) / 2
        def placed():
            return db.execute("SELECT COUNT(*) FROM positions WHERE strategy='game_model' AND legs LIKE ?",
                              ('%-' + g + '-%',)).fetchone()[0]
        if placed():
            continue   # one bet per game: its markets all move together
        for m, kind, x, sign in priced:
            if placed():
                break
            if kind == "margin":
                fair = 1 - ncdf((x - sign * mu_m) / sd_m)
            elif kind == "total":
                fair = 1 - ncdf((x - mu_t) / sd_t)
            else:
                team_mu = (mu_t + sign * mu_m) / 2
                fair = 1 - ncdf((x - team_mu) / sd_team)
            if abs(fair - mid(m)) > 0.30:
                continue   # a gap this big almost always means the market was misread
            edge_trade(db, "game_model", m, fair, t,
                       f"game model: margin {mu_m:+.1f}, total {mu_t:.1f} ({kind} {x})", 0.07)
        for w in winners:   # the winner market priced from the spread ladder
            if placed():
                break
            fair = 1 - ncdf((0 - mu_m) / sd_m) if w["yes_sub"].lower().startswith(A) else ncdf((0 - mu_m) / sd_m)
            if abs(fair - mid(w)) > 0.30:
                continue
            edge_trade(db, "game_model", w, fair, t, f"game model: margin {mu_m:+.1f} (winner)", 0.07)

# ------------------------------------------------------------------ weather from ensemble forecasts

ENS_MODELS = ("ecmwf_ifs025", "gfs025", "gfs_seamless", "icon_seamless", "dwd_icon_seamless_eps", "gem_global")
_ens = {}


def ensemble_highs(lat, lon):
    """{date: [member daily highs F]} from free ensemble forecasts (several weather models' runs)."""
    key = (lat, lon)
    if key in _ens:
        return _ens[key]
    out = {}
    for model in ENS_MODELS:
        try:
            d = FETCH(f"https://ensemble-api.open-meteo.com/v1/ensemble?latitude={lat:.4f}&longitude={lon:.4f}"
                      f"&daily=temperature_2m_max&models={model}&temperature_unit=fahrenheit&timezone=auto&forecast_days=3")
        except Exception:
            continue
        daily = (d or {}).get("daily") or {}
        days = daily.get("time") or []
        for name, vals in daily.items():
            if not name.startswith("temperature_2m_max") or "mean" in name or "spread" in name:
                continue
            for day, v in zip(days, vals or []):
                if v is not None:
                    out.setdefault(day, []).append(float(v))
    _ens[key] = out
    return out


def scan_weather_ens(db, markets, t):
    for m in markets:
        title = m["title"].lower()
        if "highest temperature" not in title:
            continue
        city = next((c for c in sorted(CITIES, key=len, reverse=True) if c in title), None)
        dm = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", m["event"])
        if not city or not dm or dm.group(2) not in MONTHS:
            continue
        day = f"20{dm.group(1)}-{MONTHS[dm.group(2)]:02d}-{int(dm.group(3)):02d}"
        lat, lon = CITIES[city]
        local_now = t + timedelta(hours=lon / 15)
        lead = (datetime.fromisoformat(day).date() - local_now.date()).days
        if lead < 0 or lead > 2 or (lead == 0 and local_now.hour >= 11):
            continue
        members = ensemble_highs(lat, lon).get(day) or []
        if len(members) < 20:
            continue
        # each member blurred by 1.5F: models run a little over-confident and stations differ from grid points
        probs = [bracket_prob(m, v, 1.5) for v in members]
        if any(p is None for p in probs):
            continue
        fair = sum(probs) / len(probs)
        edge_trade(db, "weather_ens", m, fair, t,
                   f"{len(members)} ensemble runs, median high {sorted(members)[len(members) // 2]:.0f}F", 0.10)

# ------------------------------------------------------------------ order book imbalance

def scan_book(db, markets, t):
    """Busy, tight markets: if resting buyers on one side far outweigh the other near the price,
    bet the price drifts that way. Judged on a 30-minute exit, not settlement."""
    cands = [m for m in markets if m["vol24"] >= 1000 and m["ybid"] > 0 and 0 < m["yask"] < 1
             and m["yask"] - m["ybid"] <= 0.03 and 0.10 <= (m["ybid"] + m["yask"]) / 2 <= 0.90]
    cands.sort(key=lambda m: -m["vol24"])
    for m in cands[:120]:
        try:
            ob = (k.GET(f"/markets/{m['ticker']}/orderbook", {"depth": 10}).get("orderbook_fp") or {})
        except Exception as e:
            print("orderbook unavailable:", e)
            return   # likely needs a login: skip the strategy this scan
        yes = [(k.num(p), k.num(q)) for p, q in ob.get("yes_dollars") or []]
        no = [(k.num(p), k.num(q)) for p, q in ob.get("no_dollars") or []]
        if not yes or not no:
            continue
        ybest, nbest = max(p for p, _ in yes), max(p for p, _ in no)
        ydepth = sum(q for p, q in yes if p >= ybest - 0.03)
        ndepth = sum(q for p, q in no if p >= nbest - 0.03)
        if ydepth + ndepth < 200:
            continue
        imb = (ydepth - ndepth) / (ydepth + ndepth)
        if abs(imb) < 0.6:
            continue
        side = "yes" if imb > 0 else "no"
        price, size = (m["yask"], m["yask_sz"]) if side == "yes" else (m["nask"], m["ybid_sz"])
        qty = int(min(10 / price, size))
        if qty >= 1:
            k.open_position(db, "book_imb", m["ticker"], [k.leg(m, side, price, qty)], t,
                            f"book {ydepth:.0f} YES vs {ndepth:.0f} NO resting near the price ({imb:+.2f})")
        time.sleep(0.05)


# ------------------------------------------------------------------ paper market maker

MM = dict(max_markets=80, min_vol24=2000, min_spread=0.02, max_spread=0.06, qty=10, max_net=30,
          big_trade=1000, cooloff_min=30, through_qty=100)


def recent_trades(since_ts, pages=25):
    """All Kalshi trades since a time: {ticker: [(ts, yes_price, count, taker_side)]}."""
    out, cursor = {}, ""
    for _ in range(pages):
        p = {"min_ts": int(since_ts), "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        d = k.GET("/markets/trades", p)
        for tr in d.get("trades") or []:
            side = tr.get("taker_outcome_side") or tr.get("taker_side")
            when = k.parse_ts(tr.get("created_time") or "")
            yp = k.num(tr.get("yes_price_dollars"))
            if side in ("yes", "no") and when and 0 < yp < 1:
                out.setdefault(tr["ticker"], []).append((when.timestamp(), yp, k.num(tr.get("count_fp")), side))
        cursor = d.get("cursor") or ""
        if not cursor:
            break
        time.sleep(0.05)
    return out


def scan_mm(db, markets, t):
    """Pretend to be a market maker on busy sports markets before the game starts.
    Each scan: join the best bid and best ask with 10 contracts each. A quote only counts as filled if real
    trades show someone selling into our bid (or buying our ask) after we posted: either the price traded
    through our level, or 100+ contracts traded at it (we joined the back of the line).
    Markets get skipped for 30 minutes after any $1,000+ trade (informed money), and inventory is capped."""
    if "mm" in k.DISABLED:
        return
    db.execute("CREATE TABLE IF NOT EXISTS mm_quotes(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, price REAL,"
               " qty INTEGER, placed REAL, status TEXT, name TEXT, close TEXT, category TEXT)")
    open_q = db.execute("SELECT id, ticker, side, price, qty, placed, name, close, category FROM mm_quotes"
                        " WHERE status='resting'").fetchall()
    since = min([q[5] for q in open_q] + [t.timestamp() - 600])
    try:
        trs = trades_since(since, t)
    except Exception as e:
        print("market maker: trade feed failed:", e)
        return
    fills = 0
    # 1) settle last round's quotes against what actually traded
    for qid, tk, side, price, qty, placed, name, close, cat in open_q:
        after = [x for x in trs.get(tk, []) if x[0] >= placed]
        if side == "bid":   # we bid for YES at price: needs YES sellers (taker bought NO) at or below it
            hits = [x for x in after if x[3] == "no" and x[1] <= price + 1e-9]
            through = any(x[1] < price - 1e-9 for x in hits)
        else:               # we offered YES at price: needs YES buyers at or above it
            hits = [x for x in after if x[3] == "yes" and x[1] >= price - 1e-9]
            through = any(x[1] > price + 1e-9 for x in hits)
        filled = through or sum(x[2] for x in hits) >= MM["through_qty"]
        if filled:
            leg = (dict(ticker=tk, side="yes", price=price, qty=qty, close=close, name=name, category=cat)
                   if side == "bid" else
                   dict(ticker=tk, side="no", price=round(1 - price, 4), qty=qty, close=close, name=name, category=cat))
            k.open_position(db, "mm", f"{tk}:q{qid}", [leg], t, f"maker {'bid' if side == 'bid' else 'ask'} filled at "
                            f"{price * 100:.0f}c (YES)", rate=k.CFG["maker_fee"])
            fills += 1
        db.execute("UPDATE mm_quotes SET status=? WHERE id=?", ("filled" if filled else "expired", qid))
    # 2) post new quotes on busy sports markets, well before the game
    now = t.timestamp()
    big_recent = {tk for tk, xs in trs.items()
                  if any(x[2] * (x[1] if x[3] == "yes" else 1 - x[1]) >= MM["big_trade"]
                         and x[0] >= now - MM["cooloff_min"] * 60 for x in xs)}
    cands = []
    for m in markets:
        if not m["category"].startswith("Sports") or m["vol24"] < MM["min_vol24"]:
            continue
        spread = m["yask"] - m["ybid"]
        if not (m["ybid"] > 0 and 0 < m["yask"] < 1 and MM["min_spread"] - 1e-9 <= spread <= MM["max_spread"]):
            continue
        ref = m["expires"] or m["close"]
        if not ref or k.days_until(ref, t) * 24 < 3:
            continue   # in-game or close to it: that's where the fast bots are
        if not 0.10 <= (m["ybid"] + m["yask"]) / 2 <= 0.90 or m["ticker"] in big_recent:
            continue
        cands.append(m)
    cands.sort(key=lambda m: -m["vol24"])
    posted = 0
    for m in cands[:MM["max_markets"]]:
        net = 0
        for (legs,) in db.execute("SELECT legs FROM positions WHERE strategy='mm' AND status='open' AND key LIKE ?",
                                  (m["ticker"] + ":%",)):
            l = json.loads(legs)[0]
            net += l["qty"] if l["side"] == "yes" else -l["qty"]
        for side, price in (("bid", m["ybid"]), ("ask", m["yask"])):
            if (side == "bid" and net >= MM["max_net"]) or (side == "ask" and net <= -MM["max_net"]):
                continue   # inventory cap: don't keep loading up on one side
            db.execute("INSERT INTO mm_quotes(ticker, side, price, qty, placed, status, name, close, category)"
                       " VALUES(?,?,?,?,?,'resting',?,?,?)",
                       (m["ticker"], side, price, MM["qty"], now, m["name"], m["close"], m["category"]))
            posted += 1
    db.execute("DELETE FROM mm_quotes WHERE status<>'resting' AND placed < ?", (now - 3 * 86400,))
    db.execute("INSERT OR REPLACE INTO meta VALUES('mm_diag', ?)",
               (json.dumps({"ts": t.isoformat(), "fills": fills, "posted": posted, "candidates": len(cands),
                            "paused_big_trades": len(big_recent)}),))


# ------------------------------------------------------------------ liquidity rewards (Kalshi pays resting orders)

LIP = dict(qty=100, max_markets=60, unit=10000.0)   # period_reward is in centi-cents (Kalshi API docs), total for start..end
_programs = {"ts": 0, "list": []}
_trade_cache = {"key": None, "trs": {}}


def trades_since(since, t):
    """Trade feed shared by the market maker and the rewards test, fetched once per scan."""
    key = (int(since) // 60, t.isoformat())
    if _trade_cache["key"] != key:
        _trade_cache.update(key=key, trs=recent_trades(since))
    return _trade_cache["trs"]


def liquidity_programs(db, t):
    if time.time() - _programs["ts"] < 1800 and _programs["list"]:
        return _programs["list"]
    out, cursor = [], ""
    params = {"status": "active", "type": "liquidity", "limit": 1000}
    for _ in range(10):
        p = dict(params, **({"cursor": cursor} if cursor else {}))
        try:
            d = k.GET("/incentive_programs", p)
        except Exception:
            if "status" in params:            # filters not supported: fetch everything, filter ourselves
                params = {"limit": 1000}
                continue
            raise
        out += d.get("incentive_programs") or []
        cursor = d.get("next_cursor") or d.get("cursor") or ""
        if not cursor:
            break
    now = t.timestamp()
    live = []
    for pr in out:
        st, en = k.parse_ts(pr.get("start_date") or ""), k.parse_ts(pr.get("end_date") or "")
        kind = (pr.get("incentive_type") or "").lower()
        if st and en and st.timestamp() <= now < en.timestamp() and "volume" not in kind:
            live.append(pr)
    db.execute("INSERT OR REPLACE INTO meta VALUES('lip_sample', ?)", (json.dumps(out[:5]),))
    tot, days = 0.0, []
    for pr in live:
        st, en = k.parse_ts(pr.get("start_date")), k.parse_ts(pr.get("end_date"))
        d = max((en - st).total_seconds(), 1) / 86400
        tot += k.num(pr.get("period_reward")) / LIP["unit"] / d
        days.append(d)
    db.execute("INSERT OR REPLACE INTO meta VALUES('lip_totals', ?)", (json.dumps(dict(
        programs=len(live), dollars_per_day=round(tot, 2), median_days=sorted(days)[len(days)//2] if days else None)),))
    _programs.update(ts=time.time(), list=live)
    return live


def side_score(levels, mine_price, mine_qty, target, disc):
    """One side, per Kalshi's published rules: walk down from the best bid until Target Size is reached.
    Reference Price = first level where cumulative size reaches target/5. At or better than it scores 1.0x,
    below it Discount^(ticks below reference). Our order joins the back of the line at its price.
    A thin book just scores whatever rests. Returns our share of this side (0-1)."""
    book = sorted([(p, q, False) for p, q in levels] + [(mine_price, mine_qty, True)], key=lambda x: (-x[0], x[2]))
    cum, ref = 0.0, book[0][0]
    for p, q, _ in book:
        cum += q
        if cum >= target / 5:
            ref = p
            break
    remaining, total, ours = target, 0.0, 0.0
    for p, q, mine in book:
        if remaining <= 0:
            break
        take = min(q, remaining)
        w = take * (1.0 if p >= ref - 1e-9 else disc ** round((ref - p) * 100))
        total += w
        if mine:
            ours += w
        remaining -= take
    return ours / total if total > 0 else 0.0


LIP_RISKY_WORDS = ("SNOW", "RAIN", "TEMP", "HIGH", "LOW", "WEEKLY", "CPI", "RATE", "FED", "JOBS", "GDP", "PAYROLL",
                   "UNEMP", "TRUTH", "TRUMP", "MENTION")
_LIP_MONTHS = {m: i for i, m in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV",
                                          "DEC"), 1)}


def lip_safe(ticker, close, t):
    """'Slow' reward markets: resolve 45+ days out, measured period not over, and not driven by forecasts or
    scheduled data releases (the kinds where our real fills lost: rate decisions, snow, weekly counts)."""
    import calendar
    if any(w in ticker.upper() for w in LIP_RISKY_WORDS):
        return False
    if k.days_until(close, t) < 45:
        return False
    for part in ticker.split("-")[1:]:
        mm = re.fullmatch(r"(\d{2})([A-Z]{3})", part)
        if mm and mm.group(2) in _LIP_MONTHS:
            y, mo = 2000 + int(mm.group(1)), _LIP_MONTHS[mm.group(2)]
            if datetime(y, mo, calendar.monthrange(y, mo)[1], tzinfo=timezone.utc) < t:
                return False
        m = re.match(r"(\d{2})([A-Z]{3})(\d{2})", part)
        if m and m.group(2) in _LIP_MONTHS:
            try:
                if datetime(2000 + int(m.group(1)), _LIP_MONTHS[m.group(2)], int(m.group(3)), tzinfo=timezone.utc) <= t:
                    return False
            except ValueError:
                pass
    return True


def scan_lip(db, markets, t):
    db.execute("CREATE TABLE IF NOT EXISTS lip_quotes(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, price REAL,"
               " qty INTEGER, placed REAL, status TEXT, name TEXT, close TEXT, category TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS lip_rewards(ts TEXT, ticker TEXT, share REAL, per_hour REAL, earned REAL)")
    if "safe" not in [r[1] for r in db.execute("PRAGMA table_info(lip_rewards)")]:
        db.execute("ALTER TABLE lip_rewards ADD COLUMN safe INTEGER")
    if not db.execute("SELECT 1 FROM meta WHERE k='lip_unit_fix'").fetchone():   # early runs assumed cents, API is centi-cents
        db.execute("UPDATE lip_rewards SET per_hour=per_hour/100, earned=earned/100")
        db.execute("INSERT OR REPLACE INTO meta VALUES('lip_unit_fix', '1')")
    try:
        progs = liquidity_programs(db, t)
    except Exception as e:
        print("incentive programs unavailable:", e)
        return
    by_ticker = {m["ticker"]: m for m in markets}
    now = t.timestamp()
    # 1) fills on last round's virtual orders (same strict rules as the market maker)
    open_q = db.execute("SELECT id, ticker, side, price, qty, placed, name, close, category FROM lip_quotes"
                        " WHERE status='resting'").fetchall()
    if open_q:
        trs = trades_since(min(q[5] for q in open_q), t)
        for qid, tk, side, price, qty, placed, name, close, cat in open_q:
            after = [x for x in trs.get(tk, []) if x[0] >= placed]
            if side == "bid":
                hits = [x for x in after if x[3] == "no" and x[1] <= price + 1e-9]
                through = any(x[1] < price - 1e-9 for x in hits)
            else:
                hits = [x for x in after if x[3] == "yes" and x[1] >= price - 1e-9]
                through = any(x[1] > price + 1e-9 for x in hits)
            filled_qty = qty if through else min(qty, sum(x[2] for x in hits))
            if filled_qty >= 1:
                leg = (dict(ticker=tk, side="yes", price=price, qty=int(filled_qty), close=close, name=name, category=cat)
                       if side == "bid" else
                       dict(ticker=tk, side="no", price=round(1 - price, 4), qty=int(filled_qty), close=close,
                            name=name, category=cat))
                k.open_position(db, "lip_safe" if lip_safe(tk, close, t) else "lip", f"{tk}:lq{qid}", [leg], t,
                                f"rewards order {'bid' if side == 'bid' else 'ask'} filled at {price * 100:.0f}c",
                                rate=k.CFG["maker_fee"])
            db.execute("UPDATE lip_quotes SET status=? WHERE id=?", ("filled" if filled_qty >= 1 else "expired", qid))
    # 2) rewards we'd earn over the next 5 minutes, then post this round's virtual orders
    last = db.execute("SELECT MAX(ts) FROM lip_rewards").fetchone()[0]
    mins = min(10.0, (now - k.parse_ts(last).timestamp()) / 60) if last else 5.0
    done = 0
    for pr in progs:
        if done >= LIP["max_markets"]:
            break
        m = by_ticker.get(pr.get("market_ticker"))
        if not m or not (m["ybid"] > 0 and 0 < m["yask"] < 1):
            continue
        try:
            ob = k.GET(f"/markets/{m['ticker']}/orderbook", {"depth": 30}).get("orderbook_fp") or {}
        except Exception:
            continue
        yes = [(k.num(p), k.num(q)) for p, q in ob.get("yes_dollars") or []]
        no = [(k.num(p), k.num(q)) for p, q in ob.get("no_dollars") or []]
        if not yes or not no:
            continue
        target = k.num(pr.get("target_size")) or 100
        disc = (k.num(pr.get("discount_factor_bps")) or 5000) / 10000
        ybest, nbest = max(p for p, _ in yes), max(p for p, _ in no)
        sy = side_score(yes, ybest, LIP["qty"], target, disc)
        sn = side_score(no, nbest, LIP["qty"], target, disc)
        st, en = k.parse_ts(pr["start_date"]), k.parse_ts(pr["end_date"])
        per_sec = k.num(pr.get("period_reward")) / LIP["unit"] / max((en - st).total_seconds(), 1)
        # YES and NO scored separately, snapshot worth 2.0 total, so our cut is the average side share
        share = (sy + sn) / 2
        per_hour = per_sec * 3600 * share
        db.execute("INSERT INTO lip_rewards(ts, ticker, share, per_hour, earned, safe) VALUES(?,?,?,?,?,?)",
                   (t.isoformat(), m["ticker"], share, per_hour, per_hour * mins / 60,
                    int(lip_safe(m["ticker"], m["close"], t))))
        for side, price in (("bid", ybest), ("ask", round(1 - nbest, 4))):
            db.execute("INSERT INTO lip_quotes(ticker, side, price, qty, placed, status, name, close, category)"
                       " VALUES(?,?,?,?,?,'resting',?,?,?)",
                       (m["ticker"], side, price, LIP["qty"], now, m["name"], m["close"], m["category"]))
        done += 1
        time.sleep(0.05)
    db.execute("DELETE FROM lip_quotes WHERE status<>'resting' AND placed < ?", (now - 3 * 86400,))
    db.execute("INSERT OR REPLACE INTO meta VALUES('lip_diag', ?)",
               (json.dumps({"ts": t.isoformat(), "programs": len(progs), "measured": done}),))


FADE = dict(max_price=0.15, min_price=0.02, improve=0.01, qty=100, min_days=30, max_markets=60)


def scan_fade_maker(db, markets, t):
    """Take the other side of long shots with resting orders. Calibration over ~33k settled markets showed YES
    prices under 15c run a few cents rich; buyers pay that plus the taker fee, a maker pays a quarter of the fee.
    Each round: post a virtual NO bid 1c better than the best NO bid on long shots that resolve 30+ days out
    (slow markets only), count fills with the same strict rules as the rewards test, hold fills to settlement."""
    db.execute("CREATE TABLE IF NOT EXISTS fade_quotes(id INTEGER PRIMARY KEY, ticker TEXT, price REAL, qty INTEGER,"
               " placed REAL, status TEXT, name TEXT, close TEXT, category TEXT)")
    now = t.timestamp()
    open_q = db.execute("SELECT id, ticker, price, qty, placed, name, close, category FROM fade_quotes"
                        " WHERE status='resting'").fetchall()
    if open_q:
        trs = trades_since(min(q[4] for q in open_q), t)
        for qid, tk, yes_ask, qty, placed, name, close, cat in open_q:
            # our NO bid at (1 - yes_ask) is a YES offer at yes_ask: filled when YES buyers trade at or above it
            hits = [x for x in trs.get(tk, []) if x[0] >= placed and x[3] == "yes" and x[1] >= yes_ask - 1e-9]
            through = any(x[1] > yes_ask + 1e-9 for x in hits)
            filled = qty if through else min(qty, sum(x[2] for x in hits))
            if filled >= 1:
                k.open_position(db, "fade_maker", f"{tk}:fq{qid}",
                                [dict(ticker=tk, side="no", price=round(1 - yes_ask, 4), qty=int(filled), close=close,
                                      name=name, category=cat)], t,
                                f"long-shot fade: NO bid filled at {(1 - yes_ask) * 100:.0f}c", rate=k.CFG["maker_fee"])
            db.execute("UPDATE fade_quotes SET status=? WHERE id=?", ("filled" if filled >= 1 else "expired", qid))
    held = {r[0].split(":")[0] for r in db.execute("SELECT key FROM positions WHERE strategy='fade_maker'"
                                                   " AND status='open'")} if _has_key_col(db) else set()
    done = 0
    for m in markets:
        if done >= FADE["max_markets"]:
            break
        if m["category"].startswith("Sports") or m["ticker"] in held:
            continue
        if not (FADE["min_price"] <= m["yask"] <= FADE["max_price"]) or m["ybid"] <= 0:
            continue
        if not lip_safe(m["ticker"], m["close"], t) or k.days_until(m["close"], t) < FADE["min_days"]:
            continue
        offer = round(m["yask"] - FADE["improve"], 2)      # 1c inside the current YES ask
        if offer <= m["ybid"] + 1e-9:
            continue
        db.execute("INSERT INTO fade_quotes(ticker, price, qty, placed, status, name, close, category)"
                   " VALUES(?,?,?,?,'resting',?,?,?)", (m["ticker"], offer, FADE["qty"], now, m["name"], m["close"],
                                                        m["category"]))
        done += 1
    db.execute("DELETE FROM fade_quotes WHERE status<>'resting' AND placed < ?", (now - 3 * 86400,))
    db.execute("INSERT OR REPLACE INTO meta VALUES('fade_diag', ?)", (json.dumps({"ts": t.isoformat(), "posted": done}),))


def _has_key_col(db):
    return "key" in [r[1] for r in db.execute("PRAGMA table_info(positions)")]


def run_all(db, markets, t, alerts):
    _forecasts.clear()
    _spot.clear()
    global _books
    _books = None
    _obs.clear()
    _ens.clear()
    for fn in (scan_virtual, scan_game_model, scan_weather_ens, scan_book, scan_weather, scan_weather_now, scan_crypto, scan_fade_fav, scan_fade_fav_markets, scan_books, scan_families, scan_whales, scan_calib, scan_back_fav, scan_late_fav, scan_mm, scan_lip, scan_fade_maker):
        try:
            fn(db, markets, t)
        except Exception as e:
            print(fn.__name__, "failed:", e)
    try:
        scan_logic(db, markets, t, alerts)
    except Exception as e:
        print("scan_logic failed:", e)
