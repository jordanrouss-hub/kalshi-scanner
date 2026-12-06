"""
Model-based paper strategies:
  weather    Daily high-temperature brackets vs the National Weather Service forecast.
  crypto     BTC/ETH/SOL/XRP/DOGE price contracts vs fair odds from Coinbase spot price and volatility.
  arb_logic  "Team wins by X+" can never be likelier than "Team wins". YES win + NO spread pays >= $1.
"""
import json
import math
import re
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


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def edge_trade(db, strat, m, fair, t, note, min_edge):
    """Buy whichever side the model says is underpriced by at least min_edge (after fees)."""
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


def run_all(db, markets, t, alerts):
    _forecasts.clear()
    _spot.clear()
    global _books
    _books = None
    _obs.clear()
    for fn in (scan_weather, scan_weather_now, scan_crypto, scan_fade_fav, scan_fade_fav_markets, scan_books, scan_families, scan_whales, scan_calib, scan_back_fav):
        try:
            fn(db, markets, t)
        except Exception as e:
            print(fn.__name__, "failed:", e)
    try:
        scan_logic(db, markets, t, alerts)
    except Exception as e:
        print("scan_logic failed:", e)
