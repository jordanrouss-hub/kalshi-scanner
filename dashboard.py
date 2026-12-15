"""Builds index.html: the paper portfolio dashboard."""
import html
import json
from datetime import datetime

import kalshi_paper as k

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("America/Los_Angeles")
except Exception:  # no tz database: fall back to UTC
    TZ = None


def when(iso):
    ts = k.parse_ts(iso) if iso else None
    if not ts:
        return ""
    if TZ:
        ts = ts.astimezone(TZ)
    return ts.strftime("%b %-d, %-I:%M %p")


def money(x, sign=False):
    s = f"{abs(x):,.2f}"
    if sign:
        return ("+$" if x >= 0 else "-$") + s
    return ("-$" if x < 0 else "$") + s


def esc(x):
    return html.escape(str(x or ""))


def chart(points, start):
    if len(points) < 2:
        return '<p class="muted">The chart appears after a few scans.</p>'
    w, h, pad = 640, 200, 8
    vals = [v for _, v in points]
    lo, hi = min(vals + [start]), max(vals + [start])
    span = (hi - lo) or 1
    lo, hi = lo - span * 0.1, hi + span * 0.1

    def xy(i, v):
        x = pad + i * (w - 2 * pad) / (len(points) - 1)
        y = pad + (hi - v) * (h - 2 * pad) / (hi - lo)
        return f"{x:.1f},{y:.1f}"

    line = " ".join(xy(i, v) for i, (_, v) in enumerate(points))
    base_y = xy(0, start).split(",")[1]
    color = "#1a7f37" if vals[-1] >= start else "#cf222e"
    return (f'<svg viewBox="0 0 {w} {h}" class="chart" preserveAspectRatio="none">'
            f'<line x1="0" x2="{w}" y1="{base_y}" y2="{base_y}" class="base"/>'
            f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2.5"/></svg>'
            f'<div class="axis"><span>{esc(when(points[0][0]))}</span>'
            f'<span>dashed line = $1,000 start</span><span>{esc(when(points[-1][0]))}</span></div>')


def legs_text(legs):
    parts = []
    for l in legs:
        parts.append(f'<div><b class="{l["side"]}">{l["side"].upper()}</b> {l["qty"]} @ '
                     f'{l["price"] * 100:.0f}&cent; <span class="muted">{esc(l.get("name") or l["ticker"])}</span></div>')
    return "".join(parts)


def lip_html(db):
    """Liquidity rewards test: estimated rewards vs. losses on the orders that got filled."""
    try:
        earned, markets, since = db.execute("SELECT COALESCE(SUM(earned),0), COUNT(DISTINCT ticker), MIN(ts)"
                                            " FROM lip_rewards").fetchone()
        rate = db.execute("SELECT COALESCE(SUM(per_hour),0) FROM lip_rewards WHERE ts=(SELECT MAX(ts) FROM lip_rewards)"
                          ).fetchone()[0]
    except Exception:
        return ""
    fills_pnl, nfills, open_cost = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN payout-cost END),0), COUNT(*),"
        " COALESCE(SUM(CASE WHEN status='open' THEN cost END),0) FROM positions WHERE strategy IN ('lip','lip_safe')").fetchone()
    # slow-market subset (45+ days out, no forecasts or data releases): its own rewards and fills
    try:
        s_earned = db.execute("SELECT COALESCE(SUM(earned),0) FROM lip_rewards WHERE safe=1").fetchone()[0]
        s_fills, s_n, s_open = db.execute(
            "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN payout-cost END),0), COUNT(*),"
            " COALESCE(SUM(CASE WHEN status='open' THEN cost END),0) FROM positions WHERE strategy='lip_safe'").fetchone()
    except Exception:
        s_earned, s_fills, s_n, s_open = 0, 0, 0, 0
    safe_line = (f'<p class="muted">Slow markets only (tracked since Dec 14): rewards {money(s_earned)}, '
                 f'settled fills {money(s_fills, True)}, {s_n} filled, {money(s_open)} open, '
                 f'net {money(s_earned + s_fills, True)}</p>')
    net = earned + fills_pnl
    return (f'<h2>Liquidity rewards test (paper)</h2><div class="cards">'
            f'<div class="card"><div class="l">Est. rewards earned</div><div class="v pos">{money(earned)}</div>'
            f'<div class="muted">{markets} markets since {esc(when(since))}</div></div>'
            f'<div class="card"><div class="l">Current pace</div><div class="v">{money(rate)}/hr</div>'
            f'<div class="muted">100 contracts each side at best price</div></div>'
            f'<div class="card"><div class="l">Fills (settled)</div><div class="v {"pos" if fills_pnl >= 0 else "neg"}">'
            f'{money(fills_pnl, True)}</div><div class="muted">{nfills} filled, {money(open_cost)} still open</div></div>'
            f'<div class="card"><div class="l">Net so far</div><div class="v {"pos" if net >= 0 else "neg"}">'
            f'{money(net, True)}</div><div class="muted">rewards + settled fills</div></div></div>' + safe_line)


def build(db, out="index.html"):
    start = k.CFG["bankroll"]
    cash = k.cash_available(db)
    open_val = k.open_value(db)
    equity = cash + open_val
    realized = db.execute("SELECT COALESCE(SUM(payout-cost),0) FROM positions"
                          " WHERE status='settled'").fetchone()[0]
    open_cost = db.execute("SELECT COALESCE(SUM(cost),0) FROM positions WHERE status='open'").fetchone()[0]
    runs = db.execute("SELECT ts, equity FROM runs WHERE equity IS NOT NULL ORDER BY ts").fetchall()
    if len(runs) > 600:  # keep the chart light
        step = len(runs) / 600
        runs = [runs[int(i * step)] for i in range(600)] + [runs[-1]]
    last_scan = db.execute("SELECT MAX(ts), COUNT(*) FROM runs").fetchone()
    change = equity - start

    # strategy table
    strat_rows = []
    for strat, label in k.LABELS.items():
        r = db.execute(
            "SELECT SUM(status<>'void'), SUM(status='settled'), SUM(status='settled' AND payout>cost),"
            " COALESCE(SUM(CASE WHEN status='settled' THEN payout-cost END),0),"
            " COALESCE(SUM(CASE WHEN status='settled' THEN cost END),0),"
            " COALESCE(SUM(CASE WHEN status='open' THEN cost END),0)"
            " FROM positions WHERE strategy=?", (strat,)).fetchone()
        n, settled, won, pnl, spent, opn = r[0], r[1] or 0, r[2] or 0, r[3], r[4], r[5]
        roi = f"{pnl / spent:+.1%}" if spent else "-"
        if strat in k.EXIT_STRATS:
            cpnl, cn = k.cashout_pnl(db, "strategy=? AND status<>'void'", (strat,))
            cash_td = (f'<td class="{"pos" if cpnl >= 0 else "neg"}">{money(cpnl, True)}'
                       f'<div class="muted">{cn or 0} closed</div></td>')
        else:
            cash_td = '<td class="muted">n/a</td>'
        opp, on = k.opposite_pnl(db, strat)
        opp_td = (f'<td class="{"pos" if opp >= 0 else "neg"}">{money(opp, True)}</td>' if on
                  else '<td class="muted">-</td>')
        strat_rows.append(f'<tr><td>{esc(label[3:])}</td>'
                          f'<td class="{"pos" if pnl >= 0 else "neg"}">{money(pnl, True)}</td>{cash_td}{opp_td}'
                          f'<td>{n or 0}</td><td>{settled}</td><td>{won}</td><td>{roi}</td>'
                          f'<td>{money(opn)}</td></tr>')

    cat_rows = []
    for cat, strat, n, settled, pnl, spent in db.execute(
            "SELECT COALESCE(category,'Other'), strategy, COUNT(*), SUM(status='settled'),"
            " COALESCE(SUM(CASE WHEN status='settled' THEN payout-cost END),0),"
            " COALESCE(SUM(CASE WHEN status='settled' THEN cost END),0)"
            " FROM positions GROUP BY 1,2 ORDER BY 1,2"):
        roi = f"{pnl / spent:+.1%}" if spent else "-"
        cat_rows.append(f'<tr><td>{esc(cat)}</td><td>{esc(k.LABELS.get(strat, strat)[3:])}</td>'
                        f'<td>{n}</td><td>{settled or 0}</td>'
                        f'<td class="{"pos" if pnl >= 0 else "neg"}">{money(pnl, True)}</td><td>{roi}</td></tr>')

    open_rows = []
    for strat, opened, legs, cost, locked, cat, exr, exv in db.execute(
            "SELECT strategy, opened, legs, cost, locked, category, exit_reason, exit_value FROM positions"
            " WHERE status='open' ORDER BY opened DESC LIMIT 200"):
        legs = json.loads(legs)
        closes = min((l["close"] for l in legs), default="")
        lock = f'<div class="pos">locked {money(locked - cost, True)}</div>' if locked else ""
        if exr:
            lock += (f'<div class="{"pos" if exv >= cost else "neg"}">cash-out: {esc(exr)}, '
                     f'{money(exv - cost, True)}</div>')
        open_rows.append(f'<tr><td>{esc(when(opened))}</td><td>{esc(k.LABELS.get(strat, strat)[3:])}'
                         f'<div class="muted">{esc(cat or "")}</div></td><td>{legs_text(legs)}</td>'
                         f'<td>{money(cost)}{lock}</td><td>{esc(when(closes))}</td></tr>')

    done_rows = []
    for strat, settled, legs, cost, payout, cat in db.execute(
            "SELECT strategy, settled, legs, cost, payout, category FROM positions"
            " WHERE status='settled' ORDER BY settled DESC LIMIT 100"):
        pnl = payout - cost
        done_rows.append(f'<tr><td>{esc(when(settled))}</td><td>{esc(k.LABELS.get(strat, strat)[3:])}'
                         f'<div class="muted">{esc(cat or "")}</div></td><td>{legs_text(json.loads(legs))}</td>'
                         f'<td>{money(cost)}</td><td class="{"pos" if pnl >= 0 else "neg"}">{money(pnl, True)}</td></tr>')

    gaps = []
    for strat, first, last, cycles, best, note in db.execute(
            "SELECT strategy, first_seen, last_seen, cycles, best_profit, note FROM detections"
            " ORDER BY first_seen DESC LIMIT 25"):
        gaps.append(f'<tr><td>{esc(when(first))}</td><td>{esc(note)}</td><td>{cycles}</td>'
                    f'<td class="pos">{money(best, True)}</td></tr>')

    def table(head, rows, empty):
        if not rows:
            return f'<p class="muted">{empty}</p>'
        th = "".join(f"<th>{h}</th>" for h in head)
        return f'<div class="scroll"><table><tr>{th}</tr>{"".join(rows)}</table></div>'

    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>Kalshi paper portfolio</title>
<style>
:root {{ --ink:#1f2328; --muted:#656d76; --line:#d8dee4; --bg:#f6f8fa; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; color:var(--ink); background:var(--bg); }}
main {{ max-width:980px; margin:0 auto; padding:20px 14px 60px; }}
h1 {{ font-size:22px; margin:0 0 2px; }} h2 {{ font-size:17px; margin:28px 0 10px; }}
.muted {{ color:var(--muted); font-size:13px; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:16px 0; }}
.card {{ background:#fff; border:1px solid var(--line); border-radius:10px; padding:12px 14px; }}
.card .v {{ font-size:22px; font-weight:600; }} .card .l {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.04em; }}
.panel {{ background:#fff; border:1px solid var(--line); border-radius:10px; padding:12px; }}
.chart {{ width:100%; height:200px; display:block; }} .base {{ stroke:#8c959f; stroke-dasharray:5 5; }}
.axis {{ display:flex; justify-content:space-between; color:var(--muted); font-size:12px; }}
.scroll {{ overflow-x:auto; background:#fff; border:1px solid var(--line); border-radius:10px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }}
th {{ font-size:12px; color:var(--muted); font-weight:600; background:#fafbfc; white-space:nowrap; }}
tr:last-child td {{ border-bottom:0; }}
.pos {{ color:#1a7f37; }} .neg {{ color:#cf222e; }}
b.yes {{ color:#0969da; }} b.no {{ color:#8250df; }}
</style></head><body><main>
<h1>Kalshi paper portfolio</h1>
<div class="muted"><a href="fastbot.html"><b>Fast crypto bot</b></a> &middot; <a href="gridbot.html"><b>Grid bot</b></a> &middot; <a href="calibration.html">Calibration study</a> &middot; <a href="lag.html">Lag study</a> &middot; <a href="inplay.html">In-play study</a> &middot; <a href="markouts.html">Markout study</a> &middot; <a href="nbamodel.html"><b>NBA model</b></a> &middot; <a href="tennis.html"><b>Tennis model</b></a> &middot; <a href="mentions.html"><b>Mentions speed</b></a> &middot; Imaginary {money(start)} &middot; last scan {esc(when(last_scan[0]))} &middot; {last_scan[1]} scans &middot; refreshes every 5 min</div>
<div class="cards">
  <div class="card"><div class="l">Total value</div><div class="v">{money(equity)}</div><div class="{"pos" if change >= 0 else "neg"}">{money(change, True)} ({change / start:+.1%})</div></div>
  <div class="card"><div class="l">Total P&amp;L</div><div class="v {"pos" if change >= 0 else "neg"}">{money(change, True)}</div><div class="muted">settled + open, all strategies</div></div>
  <div class="card"><div class="l">In open trades</div><div class="v">{money(open_val)}</div><div class="muted">cost {money(open_cost)}</div></div>
  <div class="card"><div class="l">Realized P&amp;L</div><div class="v {"pos" if realized >= 0 else "neg"}">{money(realized, True)}</div><div class="muted">from settled trades</div></div>
</div>
{lip_html(db)}
<div class="panel">{chart(runs, start)}</div>
<h2>By strategy</h2>
{table(["Strategy", "Hold P&amp;L", "Cash-out P&amp;L", "Opposite side", "Trades", "Settled", "Won", "Hold ROI", "Open"], strat_rows, "")}
<p class="muted">Hold = keep every bet until it settles. Cash-out = the same bets, but sold early once they could
be sold for 99&cent; or had dropped 20&cent; below cost. Opposite side = the same bets flipped; if that column is
positive while Hold is negative, the strategy has the right signal pointed the wrong way.</p>
<h2>By category</h2>
{table(["Category", "Strategy", "Trades", "Settled", "P&amp;L", "ROI"], cat_rows, "No trades yet.")}
<h2>Open contracts</h2>
{table(["Bought", "Strategy", "Contracts", "Cost", "Closes"], open_rows, "No open trades yet.")}
<h2>Settled trades</h2>
{table(["Settled", "Strategy", "Contracts", "Cost", "Result"], done_rows, "Nothing has settled yet.")}
<h2>Guaranteed gaps spotted</h2>
{table(["First seen", "What", "Scans open", "Best profit"], gaps, "None spotted yet.")}
<p class="muted">Paper trading only: no real money. Fills assume the posted price was available instantly,
so real results would be somewhat worse. Open contracts are valued at what they could be sold for now.</p>
</main></body></html>"""
    with open(out, "w") as fh:
        fh.write(page)
