#!/usr/bin/env python3
"""
Kalshi paper-trading scanner. Paper mode only: it never places real orders
and never needs your API key. It reads Kalshi's public market data, records
the trades each strategy WOULD make, then checks how they settle.

Strategies
  1. arb_allno   Mutually exclusive events: buy NO on every outcome.
                 At most one can win, so N legs pay at least N-1. Guaranteed.
  1. arb_ladder  Strike ladders priced out of order ("above 110" costs more
                 than "above 100"). Two legs, pays at least $1. Guaranteed.
  2. review      Near-certain markets closing within 3 days, saved with their
                 rules text for you to read. Tracks how often favorites lose.
                 Paper-trade your own reads with:  pick TICKER yes|no
  3. longshot    Buy NO on contracts priced 5 cents or less, closing soon.
  4. thin        Wide-spread, low-volume markets: rest a bid 1 cent above the
                 best bid on each side; counts as filled if a later trade hits it.
  5. news_follow / news_fade   After a 15+ cent move between scans, buy in the
                 direction of the move (follow) and against it (fade).

Usage
  python3 kalshi_paper.py loop             # scan every 5 minutes until Ctrl-C
  python3 kalshi_paper.py run              # one scan
  python3 kalshi_paper.py report           # results so far
  python3 kalshi_paper.py review           # markets for you to read
  python3 kalshi_paper.py pick TICKER no   # paper-trade your own read
Optional phone alerts on new arbs: add  --ntfy your-secret-topic-name
"""
import argparse
import json
import math
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.elections.kalshi.com/trade-api/v2"
DB_PATH = "kalshi_paper.db"

CFG = dict(
    bankroll=1000.0,       # imaginary starting cash
    # no per-strategy budgets: every signal is paper-traded so each strategy gets a full sample
    taker_fee=0.07,        # Kalshi taker fee rate (fee = rate * qty * p * (1-p), rounded up)
    maker_fee=0.0175,      # used for resting bids (conservative)
    arb_max_cost=50.0,     # max dollars per arb
    arb_min_profit=0.10,   # min locked profit in dollars after fees
    arb_min_roi=0.003,     # min locked profit as share of cost
    arb_max_roi=0.25,      # bigger "guaranteed" gaps are almost always a data mismatch: skip
    bet_size=20.0,         # dollars per non-arb paper trade
    longshot_max_yes=0.05, longshot_days=2, longshot_min_vol24=50,
    review_days=3, review_min_vol24=100, review_extreme=0.10,
    thin_min_spread=0.08, thin_max_vol24=50, thin_days=30,
    thin_mid_lo=0.15, thin_mid_hi=0.85, thin_bid_hours=24,
    news_move=0.15, news_min_vol24=200, news_max_spread=0.04,
    exit_take=0.99,        # cash-out version: sell once the contract can be sold for 99 cents
    exit_stop=0.20,        # ...or once it has dropped 20 cents below what we paid
)
EXIT_STRATS = ("pick", "longshot", "thin", "news_follow", "news_fade", "weather", "crypto", "fade_fav", "vs_books",
               "weather_now", "whale", "families", "fade_fav_mkts", "calib_edge", "back_fav", "thin_follow",
               "virtual_elo", "game_model", "weather_ens", "book_imb", "late_fav")
TIMED_EXIT = {"book_imb": 30}   # minutes: judged on where the price is 30 minutes later

# ---------------------------------------------------------------- helpers

def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def fee(rate, p, qty):
    if qty <= 0:
        return 0.0
    return math.ceil(rate * qty * p * (1 - p) * 100 - 1e-9) / 100


def utcnow():
    return datetime.now(timezone.utc)


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def days_until(s, t):
    ts = parse_ts(s)
    return (ts - t).total_seconds() / 86400 if ts else 9999.0


def http_get(path, params=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "kalshi-paper/1.0"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(2 ** attempt)
                continue
            raise
        except urllib.error.URLError:
            time.sleep(2 ** attempt)
    raise RuntimeError("Kalshi API unreachable: " + url)


GET = http_get  # swapped out in tests


def fetch_events():
    events, cursor = [], ""
    while True:
        p = {"status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        d = GET("/events", p)
        batch = d.get("events") or []
        events += batch
        cursor = d.get("cursor") or ""
        if not cursor or not batch:
            return events
        time.sleep(0.15)


VIRTUAL = re.compile(r"\b(esoccer|ebasketball|efootball|ehockey|ecricket|virtual)\b", re.I)
ESPORTS = re.compile(r"(\bmap \d|\bCS2\b|counter-strike|valorant|league of legends|\bLOL\b|dota|rainbow six|"
                     r"\bR6\b|rocket league|overwatch|call of duty)", re.I)
ESPORTS_SERIES = re.compile(r"^KX(CS2|LOL|VAL|DOTA|R6|RL|OW|COD)", re.I)


def refine_category(cat, title, ticker=""):
    """Kalshi files eSoccer and esports under Sports; split them out so they can be judged separately."""
    if cat != "Sports":
        return cat
    if VIRTUAL.search(title or ""):
        return "Sports: virtual"
    if ESPORTS.search(title or "") or ESPORTS_SERIES.search(ticker or ""):
        return "Sports: esports"
    return cat


def game_key(ticker_or_event):
    """KXNBAPTS-26DEC05MEMPOR-DAVDIA20 -> 26DEC05MEMPOR: the same game across all its prop series."""
    parts = (ticker_or_event or "").split("-")
    return parts[1] if len(parts) >= 2 else ticker_or_event


def norm(m, ev, cats=None):
    return dict(
        category=refine_category((cats or {}).get(ev.get("series_ticker", ""), "Other"),
                                 ev.get("title", ""), m.get("ticker", "")),
        ticker=m.get("ticker", ""), event=ev.get("event_ticker", ""),
        name=(ev.get("title", "") + " | " + (m.get("yes_sub_title") or "")).strip(" |"),
        sub=(m.get("yes_sub_title") or "") + " " + (m.get("subtitle") or ""),
        title=ev.get("title", ""), yes_sub=m.get("yes_sub_title") or "",
        expires=m.get("expected_expiration_time") or "", ybid_raw=m.get("yes_bid_dollars"),
        ybid=num(m.get("yes_bid_dollars")), yask=num(m.get("yes_ask_dollars")),
        nbid=num(m.get("no_bid_dollars")), nask=num(m.get("no_ask_dollars")),
        ybid_sz=num(m.get("yes_bid_size_fp")), yask_sz=num(m.get("yes_ask_size_fp")),
        last=num(m.get("last_price_dollars")), vol=num(m.get("volume_fp")),
        vol24=num(m.get("volume_24h_fp")), close=m.get("close_time", ""),
        status=m.get("status", ""), mtype=m.get("market_type", "binary"),
        strike_type=m.get("strike_type"), floor=m.get("floor_strike"),
        cap=m.get("cap_strike"), rules=(m.get("rules_primary") or "")[:800],
    )


def can_buy_yes(m):
    return 0 < m["yask"] < 1 and m["yask_sz"] >= 1


def can_buy_no(m):  # NO ask is the other side of the YES bid
    return 0 < m["nask"] < 1 and m["ybid_sz"] >= 1


def leg(m, side, price, qty):
    return dict(ticker=m["ticker"], side=side, price=round(price, 4), qty=int(qty),
                close=m["close"], name=m["name"], category=m["category"])

# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY, strategy TEXT, key TEXT,
  opened TEXT, legs TEXT, cost REAL, locked REAL, status TEXT, payout REAL,
  settled TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS bids(id INTEGER PRIMARY KEY, key TEXT, ticker TEXT, side TEXT,
  price REAL, qty INTEGER, placed TEXT, vol0 REAL, close TEXT, name TEXT, status TEXT,
  category TEXT, last0 REAL);
CREATE TABLE IF NOT EXISTS detections(key TEXT PRIMARY KEY, strategy TEXT, first_seen TEXT,
  last_seen TEXT, cycles INTEGER, best_profit REAL, note TEXT);
CREATE TABLE IF NOT EXISTS latest(ticker TEXT PRIMARY KEY, ybid REAL, yask REAL, last REAL,
  vol REAL, ts TEXT);
CREATE TABLE IF NOT EXISTS review(ticker TEXT PRIMARY KEY, added TEXT, close TEXT,
  fav_side TEXT, fav_price REAL, name TEXT, rules TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS runs(ts TEXT, events INTEGER, markets INTEGER, secs REAL);
CREATE TABLE IF NOT EXISTS series(ticker TEXT PRIMARY KEY, category TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def open_db(path=DB_PATH):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    for table, col in (("positions", "category TEXT"), ("review", "category TEXT"),
                       ("runs", "equity REAL"), ("runs", "cash REAL"),
                       ("positions", "exit_ts TEXT"), ("positions", "exit_value REAL"),
                       ("positions", "exit_reason TEXT"), ("bids", "last0 REAL")):
        try:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass  # already there
    # one-time cleanups after the Dec 5 fixes (safe to run every time)
    cutoff = "2026-12-05T20:30"
    db.execute("UPDATE positions SET status='void' WHERE strategy='vs_books' AND status='open' AND opened < ?",
               (cutoff,))   # wrong-sport / men's-vs-women's matches
    db.execute("UPDATE positions SET strategy='whale_prefix' WHERE strategy='whale' AND opened < ?",
               (cutoff,))   # could buy at a price from before the big trade
    # model strategies before Dec 6 15:30 UTC could compare a fresh outside price to a stale Kalshi snapshot
    for strat in ("crypto", "families", "late_fav"):   # fast-moving prices only
        db.execute("UPDATE positions SET strategy=? WHERE strategy=? AND opened < '2026-12-06T15:30'",
                   (strat + "_prefix", strat))
    # first unlimited run (Dec 5, 22:15-22:45 UTC): loose thin fills, restart burst of news moves
    db.execute("UPDATE positions SET status='void' WHERE strategy IN ('thin','news_follow','news_fade')"
               " AND opened >= '2026-12-05T22:15' AND opened < '2026-12-05T22:55'")
    # calibration edges and sports favorites: keep only the first bet per game
    for strat in ("calib_edge", "fade_fav"):
        rows = db.execute("SELECT id, legs FROM positions WHERE strategy=? AND status<>'void'"
                          " ORDER BY opened, id", (strat,)).fetchall()
        kept = set()
        for pid, legs in rows:
            g = game_key(json.loads(legs)[0]["ticker"])
            if g in kept:
                db.execute("UPDATE positions SET status='void' WHERE id=?", (pid,))
            kept.add(g)
    db.commit()
    return db


def load_categories(db, t):
    """Map series ticker -> category (Sports, Politics, ...). Refreshed daily."""
    row = db.execute("SELECT v FROM meta WHERE k='series_ts'").fetchone()
    if not row or (t - parse_ts(row[0])).total_seconds() > 86400:
        try:
            series = GET("/series").get("series") or []
            db.executemany("INSERT OR REPLACE INTO series VALUES(?,?)",
                           [(x["ticker"], x.get("category") or "Other") for x in series if x.get("ticker")])
            db.execute("INSERT OR REPLACE INTO meta VALUES('series_ts', ?)", (t.isoformat(),))
            db.commit()
        except Exception as e:
            print("category lookup failed, continuing:", e)
    return dict(db.execute("SELECT ticker, category FROM series"))


def has_open(db, strategy, key):
    return db.execute("SELECT 1 FROM positions WHERE strategy=? AND key=? AND status='open'",
                      (strategy, key)).fetchone() is not None


# Tested on large samples and clearly losing (Dec 4-6): no longer placing new paper trades.
# Their results stay on the dashboard.
DISABLED = {"news_follow","news_fade","thin","thin_follow","whale","fade_fav","fade_fav_mkts","longshot","back_fav",
            # Dec 8 cull: lost money on enough trades to call it
            "book_imb","mm","weather_ens","weather","weather_now","calib_edge","game_model","families",
            "virtual_elo","late_fav","vs_books",
            # Dec 20: the Bitcoin model went negative over ~1,800 trades
            "crypto"}


def open_position(db, strategy, key, legs, t, note="", locked=None, rate=None):
    if strategy in DISABLED or has_open(db, strategy, key):
        return None
    rate = CFG["taker_fee"] if rate is None else rate
    cost = sum(l["price"] * l["qty"] + fee(rate, l["price"], l["qty"]) for l in legs)
    # no shared cash limit: each strategy is tested on its own budget so they don't crowd each other out
    # no budgets: every signal is recorded, so each strategy gets a full sample to judge
    db.execute("INSERT INTO positions(strategy,key,opened,legs,cost,locked,status,note,category)"
               " VALUES(?,?,?,?,?,?,'open',?,?)",
               (strategy, key, t.isoformat(), json.dumps(legs), round(cost, 4), locked, note,
                legs[0].get("category", "Other")))
    return cost


def cash_available(db):
    realized, open_cost = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN payout-cost END),0),"
        " COALESCE(SUM(CASE WHEN status='open' THEN cost END),0) FROM positions").fetchone()
    return CFG["bankroll"] + realized - open_cost


def open_value(db):
    """Open positions marked at what you could sell them for now (best bid)."""
    marks = {r[0]: (r[1], r[2]) for r in db.execute("SELECT ticker, ybid, yask FROM latest")}
    value = 0.0
    for (legs,) in db.execute("SELECT legs FROM positions WHERE status='open'"):
        for l in json.loads(legs):
            b = marks.get(l["ticker"])
            if b and l["side"] == "yes" and b[0] > 0:
                value += b[0] * l["qty"]
            elif b and l["side"] == "no" and 0 < b[1] < 1:
                value += (1 - b[1]) * l["qty"]
            else:
                value += l["price"] * l["qty"]
    return value


def detect(db, strategy, key, profit, t, note):
    row = db.execute("SELECT cycles, best_profit FROM detections WHERE key=?", (key,)).fetchone()
    if row:
        db.execute("UPDATE detections SET last_seen=?, cycles=?, best_profit=? WHERE key=?",
                   (t.isoformat(), row[0] + 1, max(row[1], profit), key))
        return False
    db.execute("INSERT INTO detections VALUES(?,?,?,?,1,?,?)",
               (key, strategy, t.isoformat(), t.isoformat(), profit, note))
    return True

# ---------------------------------------------------------------- strategy 1: guaranteed combos

def arb_ok(profit, cost):
    return (profit >= CFG["arb_min_profit"] and cost > 0
            and CFG["arb_min_roi"] <= profit / cost <= CFG["arb_max_roi"])


def same_question(m):
    """Rules text with numbers blanked: rungs of one ladder match, different players/teams don't."""
    return re.sub(r"\d+(?:[.,]\d+)?", "#", m["rules"]).strip()


def scan_allno(db, ev, act, t, alerts):
    if not ev.get("mutually_exclusive"):
        return
    legs_m = [m for m in act if can_buy_no(m)]
    if len(legs_m) < 2:
        return
    per_set = sum(m["nask"] for m in legs_m)
    if per_set >= len(legs_m) - 1:  # no edge even before fees
        return
    qty = int(min(min(m["ybid_sz"] for m in legs_m), CFG["arb_max_cost"] / per_set))
    if qty < 1:
        return
    cost = sum(m["nask"] * qty + fee(CFG["taker_fee"], m["nask"], qty) for m in legs_m)
    locked = (len(legs_m) - 1) * qty
    profit = locked - cost
    if not arb_ok(profit, cost):
        return
    key = "allno:" + ev.get("event_ticker", "")
    note = f'{ev.get("title", "")}: NO on {len(legs_m)} outcomes x{qty}, locked +${profit:.2f}'
    if detect(db, "arb_allno", key, profit, t, note):
        alerts.append(note)
    open_position(db, "arb_allno", key, [leg(m, "no", m["nask"], qty) for m in legs_m],
                  t, note, locked=locked)


ABOVE_WORDS = re.compile(r"\b(above|greater than|more than|at least|or more|or higher|exceed\w*|over)\b", re.I)
BELOW_WORDS = re.compile(r"\b(below|less than|fewer than|under|at most|or less|or fewer|or lower)\b", re.I)


def ladder_direction_ok(kind, m):
    """Only trust a ladder when the rules say which way it runs, and the strike isn't a year
    ("by 2025" vs "by 2030" runs the opposite way from "above 100" vs "above 110")."""
    strike = num(m["floor"] if kind == "above" else m["cap"])
    if 1900 <= strike <= 2100 and float(strike).is_integer():
        return False
    # deadline ladders ("By 2025", "before March") run the opposite way: never treat them as ladders
    text = m.get("sub", "") + " " + m.get("name", "")
    if re.search(r"\b(by|before|until|through)\b", text, re.I) or re.search(r"\b(19|20)\d\d\b", m.get("sub", "")):
        return False
    words = ABOVE_WORDS if kind == "above" else BELOW_WORDS
    other = BELOW_WORDS if kind == "above" else ABOVE_WORDS
    return bool(words.search(m["rules"])) and not other.search(m["rules"])


def scan_ladder(db, ev, act, t, alerts):
    for kind, types, attr in (("above", ("greater", "greater_or_equal"), "floor"),
                              ("below", ("less", "less_or_equal"), "cap")):
        groups = {}
        for m in act:
            if (m["strike_type"] in types and m[attr] is not None and m["rules"]
                    and ladder_direction_ok(kind, m)):
                groups.setdefault(same_question(m), []).append(m)
        for rungs in groups.values():
            rungs.sort(key=lambda m: m[attr])
            scan_rungs(db, ev, rungs, kind, attr, t, alerts)


def void_bad_ladders(db, by_ticker):
    """Cancel open ladder trades that no longer pass the ladder checks (refund, excluded from results)."""
    for pid, key, legs in db.execute("SELECT id, key, legs FROM positions WHERE strategy='arb_ladder'"
                                     " AND status='open'").fetchall():
        for l in json.loads(legs):
            m = by_ticker.get(l["ticker"])
            if m is None:
                continue
            kind = "above" if m["strike_type"] in ("greater", "greater_or_equal") else "below"
            if not ladder_direction_ok(kind, m):
                db.execute("UPDATE positions SET status='void' WHERE id=?", (pid,))
                db.execute("DELETE FROM detections WHERE key=?", (key,))
                break


def check_exits(db, by_ticker, t):
    """Cash-out version: record when each single-contract trade WOULD have been sold early.
    The trade itself still rides to settlement, so both versions can be compared on the same bets."""
    for pid, strat, legs in db.execute(
            "SELECT id, strategy, legs FROM positions WHERE status='open' AND exit_ts IS NULL").fetchall():
        if strat not in EXIT_STRATS:
            continue
        legs = json.loads(legs)
        if len(legs) != 1:
            continue
        l, m = legs[0], by_ticker.get(legs[0]["ticker"])
        if not m:
            continue
        bid = m["ybid"] if l["side"] == "yes" else (1 - m["yask"] if 0 < m["yask"] < 1 else 0)
        if bid <= 0:
            continue
        reason = ("take profit" if bid >= CFG["exit_take"] else
                  "stop loss" if bid <= l["price"] - CFG["exit_stop"] else None)
        if strat in TIMED_EXIT:   # short-term signal: sell after a fixed time instead
            opened = db.execute("SELECT opened FROM positions WHERE id=?", (pid,)).fetchone()[0]
            age = (t - parse_ts(opened)).total_seconds() / 60
            reason = f"{TIMED_EXIT[strat]}-minute exit" if age >= TIMED_EXIT[strat] else None
        if reason:
            value = bid * l["qty"] - fee(CFG["taker_fee"], bid, l["qty"])
            db.execute("UPDATE positions SET exit_ts=?, exit_value=?, exit_reason=? WHERE id=?",
                       (t.isoformat(), round(value, 4), f"{reason} @{bid * 100:.0f}c", pid))


def opposite_pnl(db, strategy):
    """P&L if every settled single-contract bet had taken the other side instead (bought at roughly
    1 - our price + 1c spread, plus fees). Shows whether a strategy is backwards."""
    pnl, n = 0.0, 0
    for legs, cost, payout in db.execute("SELECT legs, cost, payout FROM positions WHERE strategy=?"
                                         " AND status='settled'", (strategy,)):
        legs = json.loads(legs)
        if len(legs) != 1:
            continue
        l = legs[0]
        won = payout >= l["qty"] - 1e-6
        lost = payout <= 1e-6
        if not (won or lost):
            continue   # voided / refunded
        p = min(0.99, 1 - l["price"] + 0.01)
        pnl += (0 if won else l["qty"]) - (p * l["qty"] + fee(CFG["taker_fee"], p, l["qty"]))
        n += 1
    return pnl, n


def cashout_pnl(db, where, args=()):
    """P&L if trades were sold at their exit signal (when one fired), else held to settlement."""
    return db.execute(
        "SELECT COALESCE(SUM(CASE WHEN exit_ts IS NOT NULL THEN exit_value-cost"
        " WHEN status='settled' THEN payout-cost END),0),"
        " SUM(exit_ts IS NOT NULL OR status='settled') FROM positions WHERE " + where, args).fetchone()


def scan_rungs(db, ev, rungs, kind, attr, t, alerts):
    for i in range(len(rungs)):
        for j in range(i + 1, len(rungs)):
            lo, hi = rungs[i], rungs[j]
            if lo[attr] >= hi[attr]:
                continue
            # "above": YES on lower strike + NO on higher strike always pays >= $1
            # "below": YES on higher strike + NO on lower strike always pays >= $1
            y, n = (lo, hi) if kind == "above" else (hi, lo)
            if not (can_buy_yes(y) and can_buy_no(n)):
                continue
            a, b = y["yask"], n["nask"]
            if a + b >= 1:
                continue
            qty = int(min(y["yask_sz"], n["ybid_sz"], CFG["arb_max_cost"] / (a + b)))
            if qty < 1:
                continue
            cost = a * qty + b * qty + fee(CFG["taker_fee"], a, qty) + fee(CFG["taker_fee"], b, qty)
            profit = qty - cost
            if not arb_ok(profit, cost):
                continue
            key = f'ladder:{y["ticker"]}+{n["ticker"]}'
            note = (f'{ev.get("title", "")}: YES {y["ticker"]} @{a:.2f} + NO {n["ticker"]}'
                    f' @{b:.2f} x{qty}, locked +${profit:.2f}')
            if detect(db, "arb_ladder", key, profit, t, note):
                alerts.append(note)
            open_position(db, "arb_ladder", key,
                          [leg(y, "yes", a, qty), leg(n, "no", b, qty)], t, note, locked=qty)

# ---------------------------------------------------------------- strategies 2-5

def scan_review(db, m, t):
    d = days_until(m["close"], t)
    if not (0 < d <= CFG["review_days"]) or m["vol24"] < CFG["review_min_vol24"]:
        return
    x = CFG["review_extreme"]
    if 0 < m["yask"] <= x:
        fav, price = "no", m["nask"]
    elif m["ybid"] >= 1 - x:
        fav, price = "yes", m["yask"] if m["yask"] > 0 else m["ybid"]
    else:
        return
    db.execute("INSERT OR IGNORE INTO review(ticker,added,close,fav_side,fav_price,name,rules,category)"
               " VALUES(?,?,?,?,?,?,?,?)",
               (m["ticker"], t.isoformat(), m["close"], fav, price, m["name"], m["rules"], m["category"]))


def scan_longshot(db, m, t):
    d = days_until(m["close"], t)
    if not (0 < m["yask"] <= CFG["longshot_max_yes"] and m["ybid"] >= 0.01):
        return
    if not (0 < d <= CFG["longshot_days"]) or m["vol24"] < CFG["longshot_min_vol24"]:
        return
    if not can_buy_no(m):
        return
    qty = int(min(CFG["bet_size"] / m["nask"], m["ybid_sz"]))
    if qty >= 1:
        open_position(db, "longshot", m["ticker"], [leg(m, "no", m["nask"], qty)], t,
                      f'NO @{m["nask"]:.2f} (YES ask {m["yask"]:.2f})')


def scan_thin(db, m, t):
    if "thin" in DISABLED:
        return
    if not (m["ybid"] > 0 and 0 < m["yask"] < 1):
        return
    spread = m["yask"] - m["ybid"]
    mid = (m["yask"] + m["ybid"]) / 2
    d = days_until(m["close"], t)
    if spread < CFG["thin_min_spread"] or m["vol24"] > CFG["thin_max_vol24"]:
        return
    if not (0 < d <= CFG["thin_days"] and CFG["thin_mid_lo"] <= mid <= CFG["thin_mid_hi"]):
        return
    for side, best_bid in (("yes", m["ybid"]), ("no", 1 - m["yask"])):
        price = round(best_bid + 0.01, 2)
        key = f'{m["ticker"]}:{side}'
        if has_open(db, "thin", key):
            continue
        if db.execute("SELECT 1 FROM bids WHERE key=? AND status='resting'", (key,)).fetchone():
            continue
        qty = int(CFG["bet_size"] / price)
        db.execute("INSERT INTO bids(key,ticker,side,price,qty,placed,vol0,close,name,status,category,last0)"
                   " VALUES(?,?,?,?,?,?,?,?,?,'resting',?,?)",
                   (key, m["ticker"], side, price, qty, t.isoformat(), m["vol"], m["close"], m["name"],
                    m["category"], m["last"]))


def fill_bids(db, by_ticker, t):
    rows = db.execute("SELECT id,key,ticker,side,price,qty,placed,vol0,close,name,category,last0 FROM bids"
                      " WHERE status='resting'").fetchall()
    for bid_id, key, tk, side, price, qty, placed, vol0, close, name, cat, last0 in rows:
        m = by_ticker.get(tk)
        age_h = (t - parse_ts(placed)).total_seconds() / 3600
        if m is None or m["status"] != "active" or age_h > CFG["thin_bid_hours"]:
            db.execute("UPDATE bids SET status='expired' WHERE id=?", (bid_id,))
            continue
        traded = m["vol"] > vol0
        if last0 is None:
            db.execute("UPDATE bids SET status='expired' WHERE id=?", (bid_id,))
            continue   # placed under the old, too-loose fill rule
        # a fill needs a new trade AND the price moving to our bid since we placed it
        if side == "yes":
            hit = m["last"] <= price < last0
        else:
            hit = (1 - m["last"]) <= price < (1 - last0)
        if traded and hit:
            # thin_follow: someone just traded through our level in a quiet market; take THEIR side at
            # today's actual price (fresh after the trade), not our bid
            other = "no" if side == "yes" else "yes"
            ask, size = (m["nask"], m["ybid_sz"]) if other == "no" else (m["yask"], m["yask_sz"])
            if 0 < ask <= min(0.97, (1 - price) + 0.03) and size >= 1:
                fq = int(min(10 / ask, size))
                if fq >= 1:
                    open_position(db, "thin_follow", tk, [dict(ticker=tk, side=other, price=ask, qty=fq,
                                  close=close, name=name, category=cat or "Other")], t,
                                  f"quiet market: YES traded {'down to' if side == 'yes' else 'up to'} "
                                  f"{price if side == 'yes' else 1 - price:.2f}; followed {other.upper()} at {ask:.2f}")
            open_position(db, "thin", key,
                          [dict(ticker=tk, side=side, price=price, qty=qty, close=close, name=name,
                                category=cat or "Other")],
                          t, f"resting {side.upper()} bid @{price:.2f} filled", rate=CFG["maker_fee"])
            db.execute("UPDATE bids SET status='filled' WHERE id=?", (bid_id,))


def scan_news(db, m, prev, t):
    p = prev.get(m["ticker"])
    if not p or not (m["ybid"] > 0 and 0 < m["yask"] < 1 and p[0] > 0 and 0 < p[1] < 1):
        return
    move = (m["ybid"] + m["yask"]) / 2 - (p[0] + p[1]) / 2
    if abs(move) < CFG["news_move"] or m["vol24"] < CFG["news_min_vol24"]:
        return
    if m["yask"] - m["ybid"] > CFG["news_max_spread"]:
        return
    up = move > 0
    note = f"moved {move:+.2f} since last scan"
    for strat, side in (("news_follow", "yes" if up else "no"), ("news_fade", "no" if up else "yes")):
        price, size = (m["yask"], m["yask_sz"]) if side == "yes" else (m["nask"], m["ybid_sz"])
        qty = int(min(CFG["bet_size"] / price, size))
        if qty >= 1:
            open_position(db, strat, m["ticker"], [leg(m, side, price, qty)], t, note)

# ---------------------------------------------------------------- settlement

def settle(db, t):
    pos = db.execute("SELECT id, legs, cost FROM positions WHERE status='open'").fetchall()
    rev = db.execute("SELECT ticker, close FROM review WHERE result IS NULL").fetchall()
    # check every open contract each scan: Kalshi often settles games well before the official close time
    due = set()
    for _, legs, _ in pos:
        for l in json.loads(legs):
            due.add(l["ticker"])
    due |= {tk for tk, close in rev if days_until(close, t) <= 0}
    if not due:
        return 0
    results, due = {}, sorted(due)
    for i in range(0, len(due), 50):
        d = GET("/markets", {"tickers": ",".join(due[i:i + 50]), "limit": 100})
        for m in d.get("markets") or []:
            results[m["ticker"]] = (m.get("status", ""), m.get("result") or "")
        time.sleep(0.15)
    n = 0
    for pid, legs, cost in pos:
        legs = json.loads(legs)
        payout, done = 0.0, True
        for l in legs:
            status, result = results.get(l["ticker"], ("", ""))
            if result in ("yes", "no"):
                payout += l["qty"] if result == l["side"] else 0
            elif status in ("finalized", "settled") and not result:
                payout += l["price"] * l["qty"]  # voided market: treat as refund
            else:
                done = False
        if done:
            db.execute("UPDATE positions SET status='settled', payout=?, settled=? WHERE id=?",
                       (payout, t.isoformat(), pid))
            n += 1
    for tk, _ in rev:
        _, result = results.get(tk, ("", ""))
        if result in ("yes", "no"):
            db.execute("UPDATE review SET result=? WHERE ticker=?", (result, tk))
    return n

# ---------------------------------------------------------------- cycle

def cycle(db, events, t, ntfy=None):
    # only compare against recent prices, so a sleeping laptop doesn't look like breaking news
    cutoff = (t - timedelta(minutes=12)).isoformat()
    cats = load_categories(db, t)
    prev = {r[0]: (r[1], r[2]) for r in
            db.execute("SELECT ticker, ybid, yask FROM latest WHERE ts >= ?", (cutoff,))}
    alerts, everything, active = [], [], []
    for ev in events:
        mk = [norm(m, ev, cats) for m in ev.get("markets") or []]
        act = [m for m in mk if m["status"] == "active" and m["mtype"] == "binary"]
        scan_allno(db, ev, act, t, alerts)
        scan_ladder(db, ev, act, t, alerts)
        for m in act:
            scan_review(db, m, t)
            scan_longshot(db, m, t)
            scan_thin(db, m, t)
            scan_news(db, m, prev, t)
        everything += mk
        active += act
    import models
    models.run_all(db, active, t, alerts)
    by_ticker = {m["ticker"]: m for m in everything}
    fill_bids(db, by_ticker, t)
    void_bad_ladders(db, by_ticker)
    check_exits(db, by_ticker, t)
    # keep prices only where a strategy needs them: busy markets (news moves) and anything we hold or bid on
    needed = {tk for (legs,) in db.execute("SELECT legs FROM positions WHERE status='open'")
              for tk in (l["ticker"] for l in json.loads(legs))}
    needed |= {r[0] for r in db.execute("SELECT ticker FROM bids WHERE status='resting'")}
    db.execute("DELETE FROM latest")
    db.executemany("INSERT OR REPLACE INTO latest VALUES(?,?,?,?,?,?)",
                   [(m["ticker"], m["ybid"], m["yask"], m["last"], m["vol"], t.isoformat())
                    for m in everything
                    if m["vol24"] >= CFG["news_min_vol24"] or m["ticker"] in needed])
    db.commit()
    settled = settle(db, t)
    db.commit()
    if ntfy and alerts:
        try:
            body = "\n".join(alerts[:5]).encode()
            urllib.request.urlopen(urllib.request.Request(
                "https://ntfy.sh/" + ntfy, data=body, headers={"Title": "Kalshi arb (paper)"}), timeout=10)
        except Exception as e:  # alerts are best-effort
            print("ntfy failed:", e)
    return len(everything), len(alerts), settled


def run_once(db, ntfy=None):
    start = time.time()
    t = utcnow()
    events = fetch_events()
    n, a, s = cycle(db, events, t, ntfy)
    secs = time.time() - start
    cash = cash_available(db)
    db.execute("INSERT INTO runs(ts,events,markets,secs,equity,cash) VALUES(?,?,?,?,?,?)",
               (t.isoformat(), len(events), n, secs, round(cash + open_value(db), 2), round(cash, 2)))
    db.commit()
    stamp = t.astimezone().strftime("%a %I:%M %p")
    db.execute("VACUUM")
    print(f"[{stamp}] {len(events)} events, {n} markets, {a} new arbs, {s} settled ({secs:.0f}s)")

# ---------------------------------------------------------------- reports

LABELS = {
    "arb_allno": "1a Guaranteed: all-NO", "arb_ladder": "1b Guaranteed: ladder",
    "arb_logic": "1c Guaranteed: spread vs win",
    "pick": "2  Your rule-reading picks", "longshot": "3  Bet against longshots",
    "thin": "4  Thin-market bids", "news_follow": "5a News: follow move",
    "news_fade": "5b News: fade move",
    "weather": "6  Weather vs forecast", "crypto": "7  Crypto fair value",
    "fade_fav": "8  Fade sports favorites", "vs_books": "9  Kalshi vs sportsbooks",
    "weather_now": "10 Weather: live readings", "whale": "11 Follow big trades", "whale_prefix": "11x Big trades (pre-fix)",
    "crypto_prefix": "7x Crypto value (pre-fix)", "families_prefix": "12x Ladder vs ranges (pre-fix)",
    "late_fav_prefix": "21x Late favorites (pre-fix)", "families": "12 Ladder vs ranges",
    "fade_fav_mkts": "13 Fade favorites: markets",
    "calib_edge": "14 Calibration edges", "back_fav": "15 Back favorites near close",
    "thin_follow": "16 Follow trades in quiet mkts", "virtual_elo": "17 eSports player ratings",
    "game_model": "18 Game markets disagree", "weather_ens": "19 Weather: ensemble forecast",
    "book_imb": "20 Order book imbalance", "late_fav": "21 Late favorites (lag study)",
    "mm": "22 Market maker (sports)", "lip": "23 Liquidity rewards: fills", "lip_safe": "23b Liquidity rewards: fills (slow markets)",
    "fade_maker": "24 Long-shot fade with resting orders",
}


def _row(label, rows, cash=None):
    settled = [r for r in rows if r[0] == "settled"]
    pnl = sum(r[2] - r[1] for r in settled)
    spent = sum(r[1] for r in settled)
    won = sum(1 for r in settled if r[2] > r[1])
    open_cost = sum(r[1] for r in rows if r[0] == "open")
    roi = f"{pnl / spent:+.1%}" if spent else "-"
    line = f"{label:28}{len(rows):>7}{len(settled):>8}{won:>6}{pnl:>+10.2f}{roi:>8}{open_cost:>9.2f}"
    line += f"{cash:>+11.2f}" if cash is not None else " " * 11
    return line, pnl


def report(db, out=None):
    lines = []
    p = lines.append
    first = db.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM runs").fetchone()
    p(f"Kalshi paper results: {first[2]} scans, {first[0] or 'n/a'} to {first[1] or 'n/a'} (UTC)")
    p("")
    head = f'{"Strategy":28}{"Trades":>7}{"Settled":>8}{"Won":>6}{"P&L":>10}{"ROI":>8}{"Open $":>9}'
    p(head + f'{"Cash-out":>11}{"Opposite":>11}')
    total = 0.0
    for strat, label in LABELS.items():
        rows = db.execute("SELECT status, cost, payout FROM positions WHERE strategy=? AND status<>'void'",
                          (strat,)).fetchall()
        line, pnl = _row(label, rows, cashout_pnl(db, "strategy=? AND status<>'void'", (strat,))[0]
                         if strat in EXIT_STRATS else None)
        opp, on = opposite_pnl(db, strat)
        line += f"{opp:>+11.2f}" if on else ""
        total += pnl
        p(line)
    locked = db.execute("SELECT COALESCE(SUM(locked-cost),0) FROM positions WHERE status='open'"
                        " AND locked IS NOT NULL").fetchone()[0]
    p("")
    p(f"Realized P&L: ${total:+.2f}   Locked-in from open arbs: ${locked:+.2f}")
    det = db.execute("SELECT COUNT(*), AVG(cycles), MAX(cycles) FROM detections").fetchone()
    if det[0]:
        p(f"Arb gaps seen: {det[0]} (avg {det[1]:.1f} scans open, max {det[2]})."
          " 1 scan means it closed before the next scan.")
    try:
        lr = db.execute("SELECT COUNT(DISTINCT ticker), COALESCE(SUM(earned),0), MIN(ts) FROM lip_rewards").fetchone()
        fills = db.execute("SELECT COALESCE(SUM(CASE WHEN status='settled' THEN payout-cost END),0),"
                           " COUNT(*) FROM positions WHERE strategy='lip'").fetchone()
        p(f"Liquidity rewards (paper): est. rewards ${lr[1]:,.2f} across {lr[0]} markets since {(lr[2] or '')[:16]};"
          f" fills: {fills[1]} positions, settled P&L ${fills[0]:+,.2f}. Net = rewards + fill P&L.")
    except sqlite3.OperationalError:
        pass
    mmd = db.execute("SELECT v FROM meta WHERE k='mm_diag'").fetchone()
    if mmd:
        d = json.loads(mmd[0])
        p(f"Market maker (last scan): {d['posted']} quotes posted on {d['candidates']} eligible markets,"
          f" {d['fills']} filled, {d['paused_big_trades']} markets paused after big trades.")
    bd = db.execute("SELECT v FROM meta WHERE k='books_diag'").fetchone()
    if bd:
        d = json.loads(bd[0])
        p(f"Sportsbook check (last scan with games): {d['matched']} Kalshi markets matched to {d['books_games']}"
          f" pre-game book lines; median price gap {d['median_gap'] * 100:.1f}c, {d['over_4c']} gaps of 4c+.")
    rv = db.execute("SELECT COUNT(*), SUM(result IS NOT NULL),"
                    " SUM(result IS NOT NULL AND result<>fav_side) FROM review").fetchone()
    if rv[0]:
        p(f"Review queue: {rv[0]} near-certain markets tracked, {rv[1] or 0} settled,"
          f" {rv[2] or 0} favorites lost.")
    p("")
    p("By category")
    p(head)
    for strat, label in LABELS.items():
        cats = db.execute("SELECT COALESCE(category,'Other'), COUNT(*) FROM positions"
                          " WHERE strategy=? GROUP BY 1 ORDER BY 2 DESC", (strat,)).fetchall()
        for cat, _ in cats:
            rows = db.execute("SELECT status, cost, payout FROM positions WHERE strategy=?"
                              " AND COALESCE(category,'Other')=?", (strat, cat)).fetchall()
            p(_row(f"{label[:14]} / {cat}"[:27], rows)[0])
    p("")
    p("Cash-out = same bets, but sold early at 99c or after a 20c drop instead of held to settlement.")
    p("Opposite = what the same bets would have made on the other side. If it's positive, the strategy is backwards.")
    p("Paper fills assume you get the posted price instantly. Real results will be worse.")
    text = "\n".join(lines)
    print(text)
    if out:
        with open(out, "w") as fh:
            fh.write("```\n" + text + "\n```\n")


def review(db, limit=15):
    rows = db.execute("SELECT ticker, close, fav_side, fav_price, name, rules FROM review"
                      " WHERE result IS NULL ORDER BY close LIMIT ?", (limit,)).fetchall()
    if not rows:
        print("Nothing in the review queue yet.")
    for tk, close, fav, price, name, rules in rows:
        print(f"{tk}  closes {close}\n  {name}\n  Market favors {fav.upper()} @{price:.2f}"
              f"\n  Rules: {rules}\n")
    print("If the rules point the other way:  python3 kalshi_paper.py pick TICKER yes|no")


def pick(db, ticker, side, dollars):
    m = GET(f"/markets/{ticker}").get("market") or {}
    mm = norm(m, {"event_ticker": m.get("event_ticker", ""), "title": ""})
    price = mm["yask"] if side == "yes" else mm["nask"]
    if not 0 < price < 1:
        sys.exit("No price available on that side right now.")
    qty = int(dollars / price)
    cost = open_position(db, "pick", f"{ticker}:{side}", [leg(mm, side, price, qty)], utcnow(),
                         "your pick")
    db.commit()
    print(f"Paper bought {qty} {side.upper()} {ticker} @{price:.2f}" if cost else "Already holding that pick.")


def main():
    ap = argparse.ArgumentParser(description="Kalshi paper-trading scanner")
    ap.add_argument("cmd", choices=["run", "loop", "report", "review", "pick", "dashboard"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--minutes", type=float, default=5)
    ap.add_argument("--ntfy", help="ntfy.sh topic for phone alerts on new arbs")
    ap.add_argument("--dollars", type=float, default=20)
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--out", help="also save the report to this file")
    a = ap.parse_args()
    db = open_db(a.db)
    if a.cmd == "run":
        run_once(db, a.ntfy)
    elif a.cmd == "loop":
        print(f"Scanning every {a.minutes:g} minutes. Ctrl-C to stop.")
        while True:
            try:
                run_once(db, a.ntfy)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print("scan failed, retrying next round:", e)
            time.sleep(a.minutes * 60)
    elif a.cmd == "report":
        report(db, a.out)
    elif a.cmd == "review":
        review(db)
    elif a.cmd == "dashboard":
        import dashboard
        dashboard.build(db, a.out or "index.html")
        print("Dashboard written to", a.out or "index.html")
    elif a.cmd == "pick":
        if len(a.args) != 2 or a.args[1] not in ("yes", "no"):
            sys.exit("Usage: pick TICKER yes|no [--dollars 20]")
        pick(db, a.args[0].upper(), a.args[1], a.dollars)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
