# Kalshi paper scanner

Paper mode only. It never places orders and doesn't use your Kalshi login or API key.

## Setup (Mac, about 5 minutes)

1. Put `kalshi_paper.py` in a folder, for example `Documents/kalshi`.
2. Open Terminal and run:

```
cd ~/Documents/kalshi
caffeinate -i python3 kalshi_paper.py loop
```

`caffeinate -i` keeps the Mac awake while it runs. Leave the Terminal window open. It scans every 5 minutes and prints one line per scan. Press Ctrl-C to stop.

On Windows, use `python kalshi_paper.py loop` and set the PC to never sleep while plugged in.

## Check results (open a second Terminal window)

```
cd ~/Documents/kalshi
python3 kalshi_paper.py report     # P&L by strategy
python3 kalshi_paper.py review     # near-certain markets plus their rules text
python3 kalshi_paper.py pick KXTICKER-123 no   # paper-trade your own read ($20 default)
```

## Optional phone alerts for new guaranteed arbs

Install the free ntfy app, subscribe to a hard-to-guess topic name, then run:

```
caffeinate -i python3 kalshi_paper.py loop --ntfy jordan-kalshi-7f3k
```

## What to look for after a week

- **Guaranteed rows:** how many gaps showed up, and how long they stayed open. If most last only one scan, they need live auto-trading to be worth anything.
- **Longshot, thin and news rows:** is ROI positive after enough settled trades (aim for 30+)?
- **Review:** how often near-certain favorites lost. If you find gaps in the rules, `pick` lets you test your reads.

All data is saved in `kalshi_paper.db` in the same folder.

## Running on GitHub (no computer needed)

The workflow in `.github/workflows/scan.yml` runs a scan every 10 minutes on GitHub's servers. Results are saved to the `data` branch:

- `REPORT.md` on the `data` branch shows the latest results, readable in the GitHub app.
- To scan right away, go to **Actions**, then **Kalshi paper scan**, then **Run workflow**.
- To stop it, go to **Actions**, then **Kalshi paper scan**, then the "..." menu, then **Disable workflow**.

## Dashboard

Turn it on once: **Settings**, then **Pages**, then under Branch pick `data` and `/ (root)`, then **Save**. The page lives at `https://jordanrouss-hub.github.io/kalshi-scanner/` and updates after every scan.
