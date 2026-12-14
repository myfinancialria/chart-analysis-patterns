# NIFTY 500 chart-pattern scanner (daily EOD)

Detects **parallel channels, triangles, and wedges** across the NIFTY 500 on the
daily timeframe, ranks them by confidence, charts the strongest setups, and posts
an internal Slack digest.

## How it works

Every pattern in this family is just an **upper line through swing highs** + a
**lower line through swing lows**. The label depends on the two slopes and whether
the lines converge:

| Upper (highs) | Lower (lows) | Converging? | Pattern |
|---|---|---|---|
| flat | flat | no | Rectangle / Range |
| up | up | no | Ascending channel |
| down | down | no | Descending channel |
| flat | up | yes | Ascending triangle (bullish) |
| down | flat | yes | Descending triangle (bearish) |
| down | up | yes | Symmetrical triangle (neutral) |
| up | up | yes | Rising wedge (bearish) |
| down | down | yes | Falling wedge (bullish) |

Pipeline (`detect.py`): **swing pivots** (fractal, ±3 bars) → **least-squares line
fit** through highs and lows (quality measured by normalised RMSE, not R², so flat
lines aren't wrongly rejected) → **classify** by slope + convergence → **score**
(line fit 45% / touch count 30% / shape clarity 25%). Each stock is tried over
60/90/130-bar lookbacks and the best-scoring window wins.

### Single-line signals (`breakouts.py`)

Alongside the two-rail patterns, the scan also flags single-line signals and tags
each with a `state` (Breakout / Breakdown / Testing):

| Signal | What it is |
|---|---|
| **Support / Resistance box** | A flat level tested ≥3× that price is currently testing |
| **Range breakout / breakdown** | Price escaping a rectangle (flat support + resistance) |
| **Trendline breakout / breakdown** | A single sloping line (down-line through highs / up-line through lows) that price has just broken |

Breakouts are confirmed only if the cross happened within the last ~6 bars and price
cleared the level by >0.3 ATR; breakout volume vs. the prior average is reported as a
conviction flag. Fresh breakouts/breakdowns are ranked to the top of the output.

## Run

```bash
# from this directory
../.venv/bin/python scan.py                 # fetch + detect + charts
../.venv/bin/python scan.py --cache         # reuse today's cached candles
../.venv/bin/python scan.py --limit 40      # smoke test on 40 symbols
../.venv/bin/python scan.py --min-conf 0.6  # stricter
../.venv/bin/python scan.py --slack         # also post Slack digest
./run.sh                                     # daily wrapper (fetch + Slack)
```

Self-test the detector with no network/Fyers needed:

```bash
../.venv/bin/python detect.py   # 8/8 synthetic patterns should classify
```

## Inputs / outputs

- **Universe:** `../data/nifty500_list.csv` (Symbol + Industry)
- **Data source (default): NSE Bhavcopy MCP** via `nse_mcp.py` — NSE's public server
  `https://mcp.nseindia.in/bhavcopy/cm/mcp` is used by default (override with `NSE_MCP_URL`). No login, no daily
  request quota. Bhavcopy prices are unadjusted, so splits/bonuses are back-adjusted
  using NSE's ex-date `prevClose`. Check connectivity with `python nse_mcp.py RELIANCE`.
- **Fallback source: Fyers** — `--source fyers` (or `DATA_SOURCE=fyers`) with
  `../access_token.txt` + `FYERS_CLIENT_ID`. Note the Standard plan's 5,000 requests/day cap.
- **Candles cache:** `cache/ohlcv_YYYYMMDD.csv` (one pull per day; `--cache` reuses it)
- **Results:** `output/patterns_YYYYMMDD.csv` + `output/patterns_latest.csv`
- **Charts:** `output/patterns_montage.png`
- **Slack:** `SLACK_BOT_TOKEN` + `SLACK_CHANNEL` (uploads montage) or `SLACK_WEBHOOK_URL` (text)

## Reversal & trend-structure patterns (`reversal.py`)

Detected on zigzag swings (a swing counts only after a reversal of ≥ 3% or 2.5×ATR):

| Pattern | Bias | Trigger (Breakout / Breakdown) |
|---|---|---|
| Inverse head & shoulders / Head & shoulders | Bullish / Bearish | close through the neckline |
| Double bottom "W" / Double top "M" | Bullish / Bearish | close through the middle peak / trough |
| Cup & handle | Bullish | close above the rim |
| Higher highs & higher lows / Lower highs & lower lows | Bullish / Bearish | new swing high / low |

Reversals require a prior trend to reverse. Because these shapes also appear by
chance, they must clear a stricter conviction bar (confidence +0.05, forming volume
≤ 0.80× / 0.90×, breakout volume ≥ 1.5× / 1.25× for High / Medium) — calibrated so
random price paths pass ~6.5% of the time instead of ~21%. `python reversal.py`
runs the synthetic self-test.

## Sector & industry pulse (`sectors.py`, `--sectors`)

The same detectors run on sector charts:

* **Industries** — equal-weight composites of each NSE industry's NIFTY 500 members
  (drill-down members are exact).
* **Sub-industry & thematic indices** — ~45 official NSE indices (PSU Bank, Private
  Bank, Capital Markets, NBFC, Defence, Hospitals, Cement, Railways PSU, …) from the
  NSE MCP. Members come from NSE's constituent files (cached in
  `data/index_constituents/`), else industry peers (marked approximate).

Each sector gets its best chart pattern, 1M/3M/6M returns, relative strength vs the
NIFTY 500, a rotation quadrant (Leading / Improving / Weakening / Lagging), trend vs
50/200-DMA, and a "stocks to look into" list: members with their own patterns and
conviction tier, then the strongest members vs the sector.

## Conviction tiers

The dashboard only shows strong, directional (Bullish/Bearish) setups, each tagged
**High** or **Medium** conviction. Weaker signals, neutral ranges/channels, and levels
that are merely being tested are dropped.

| Tier | Confidence | Breakout/breakdown volume | Forming-pattern volume |
|---|---|---|---|
| High | ≥ 0.60 | ≥ 1.3× base | ≤ 0.85× (drying up) |
| Medium | ≥ 0.55 | ≥ 1.1× base | ≤ 1.00× |

Tune with `--high-conf / --vol-surge / --vol-contract` and
`--med-conf / --med-vol-surge / --med-vol-contract`; `--all-signals` skips the filter.

## Tuning

Knobs live at the top of `detect.py`: `FLAT_SLOPE`, `CONVERGE`, `NRMSE_MAX`,
`MIN_TOUCH`, `MIN_WINDOW`, `MIN_CONF`. Loosen `NRMSE_MAX` / lower `MIN_TOUCH` for
more (noisier) hits; raise `--min-conf` for fewer, cleaner ones.

## Daily website

`build_site.py` turns a completed scan into a self-contained dashboard under
`docs/` — one annotated candlestick chart per detected pattern plus a filterable,
sortable `index.html` (data embedded inline, so it works opened straight from disk).

```bash
../.venv/bin/python scan.py --site          # scan + build docs/
../.venv/bin/python build_site.py           # rebuild docs/ from the latest scan only
open docs/index.html                         # view locally
```

### Cloud refresh (GitHub Actions)

`.github/workflows/daily-scan.yml` runs every weekday at **19:00 IST**: it pulls
candles from the NSE MCP, runs the scan, rebuilds `docs/`, commits it back, and
uploads the dashboard as a private build artifact.

No secrets are needed for the NSE MCP (optional override: `NSE_MCP_URL`). To fall back to Fyers, set repo **variable**
`DATA_SOURCE=fyers`; the workflow then needs `FYERS_CLIENT_ID`, `FYERS_SECRET`,
`FYERS_REDIRECT`, `FYERS_FY_ID`, `FYERS_PIN`, `FYERS_TOTP_KEY` and mints a token
via `auto_login.py`.

**Live site.** The repo is public and GitHub Pages serves `docs/` at
https://myfinancialria.github.io/chart-analysis-patterns/ — every successful run's
commit republishes it. The per-run **artifact** in the Actions tab is a copy.

The NIFTY 500 list (`data/nifty500_list.csv`) is re-downloaded from NSE on each CI run
(`--refresh-universe`, bundled copy kept if the download fails), and any symbol whose
last trade is more than 10 days old (delisted / merged) is skipped.

## Compliance

Output is **descriptive** ("X is forming an ascending triangle, N% below
resistance") for the **internal Slack workspace only**. No buy/sell/target calls,
no public broadcast — consistent with not being a SEBI-registered RA/RIA.
