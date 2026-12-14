"""
Daily EOD chart-pattern scanner for the NIFTY 500.

Fetches ~1 year of daily candles from the NSE Bhavcopy MCP (cached per day;
Fyers kept as a fallback via --source fyers), runs the
channel / triangle / wedge detector in detect.py over every stock, writes a
ranked CSV, draws annotated charts for the strongest setups, and (optionally)
posts an internal Slack digest.

Usage:
    python scan.py                       # full run, fetch + detect + charts
    python scan.py --cache               # reuse today's cached candles
    python scan.py --limit 40            # smoke-test on first 40 symbols
    python scan.py --min-conf 0.6        # stricter confidence floor
    python scan.py --no-charts           # skip chart montage
    python scan.py --slack               # also post to Slack (internal channel)

Compliance: output is descriptive ("X is forming a Y") and meant for the
internal Slack workspace only — no buy/sell calls, no public broadcast.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from dotenv import load_dotenv

from detect import scan_symbol
from breakouts import scan_extra
from reversal import scan_reversals

HERE = Path(__file__).parent
ROOT = HERE.parent
CACHE_DIR = HERE / "cache"
OUT_DIR = HERE / "output"

CACHE_DIR.mkdir(exist_ok=True)
OUT_DIR.mkdir(exist_ok=True)

# Load env from the repo first, then the parent fyers-bot dir (local dev).
for env in (HERE / ".env", ROOT / ".env"):
    if env.exists():
        load_dotenv(env)


def _first_existing(*paths: Path) -> Path:
    """Return the first path that exists, else the first candidate (for error msgs)."""
    for p in paths:
        if p.exists():
            return p
    return paths[0]


# Symbol list + token resolve to the bundled repo copy first, parent dir as fallback.
LIST_PATH = _first_existing(HERE / "data" / "nifty500_list.csv",
                            ROOT / "data" / "nifty500_list.csv")
TOKEN_PATH = _first_existing(HERE / "access_token.txt", ROOT / "access_token.txt")


# ---------------- data ----------------
NIFTY500_URLS = (
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
)


def refresh_universe() -> bool:
    """Best-effort download of the current NIFTY 500 constituents. Keeps the bundled
    copy if every source fails or returns something that doesn't look like the list."""
    import io
    import requests
    for url in NIFTY500_URLS:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                           "Accept": "text/csv,*/*"}, timeout=20)
            r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip() for c in df.columns]
            if {"Symbol", "Industry"} <= set(df.columns) and len(df) >= 450:
                LIST_PATH.parent.mkdir(parents=True, exist_ok=True)
                df.to_csv(LIST_PATH, index=False)
                print(f"NIFTY 500 list refreshed from {url} ({len(df)} symbols)")
                return True
        except Exception as exc:
            print(f"  NIFTY 500 list fetch failed ({url}): {type(exc).__name__}")
    print("  keeping the bundled NIFTY 500 list")
    return False


def load_universe(refresh: bool = False) -> pd.DataFrame:
    if refresh or not LIST_PATH.exists():
        ok = refresh_universe()
        if not ok and not LIST_PATH.exists():
            sys.exit("No NIFTY 500 list available (download failed and none bundled).")
    n500 = pd.read_csv(LIST_PATH)
    n500.columns = [c.strip() for c in n500.columns]
    return n500[["Symbol", "Industry"]].dropna().drop_duplicates("Symbol")


def fetch_history_fyers(symbols: list[str], days: int) -> pd.DataFrame:
    """Pull daily OHLCV for each symbol from Fyers. Long-format DataFrame.
    Fallback source only: the Standard plan caps an app at 5,000 requests/day."""
    from fyers_apiv3 import fyersModel

    client_id = os.getenv("FYERS_CLIENT_ID")
    token = os.getenv("FYERS_ACCESS_TOKEN") or (
        TOKEN_PATH.read_text().strip() if TOKEN_PATH.exists() else "")
    if not token:
        sys.exit("No Fyers token — set FYERS_ACCESS_TOKEN, provide access_token.txt, "
                 "or run auto_login.py first.")
    fyers = fyersModel.FyersModel(client_id=client_id, token=token, log_path="")

    prof = fyers.get_profile()
    if prof.get("s") != "ok":
        sys.exit(f"Fyers token invalid: {prof.get('message')}. Re-run login.py.")

    days = min(days, 365)  # Fyers caps daily-resolution history at ~366 days/request
    end_dt = date.today()
    start_dt = end_dt - timedelta(days=days)
    # Fyers started returning -360 after ~50 requests at the previous pace in CI.
    # Keep well below that observed limit; 2.1s between calls is about 29/min.
    THROTTLE = 2.1

    def fetch_one(sym: str):
        payload = {
            "symbol": f"NSE:{sym}-EQ", "resolution": "D", "date_format": "1",
            "range_from": start_dt.strftime("%Y-%m-%d"),
            "range_to": end_dt.strftime("%Y-%m-%d"), "cont_flag": "1",
        }
        try:
            resp = fyers.history(data=payload)
        except Exception as exc:
            return None, f"exception {type(exc).__name__}: {exc}", None
        if resp.get("s") != "ok" or not resp.get("candles"):
            return None, (
                f"status={resp.get('s')!r} code={resp.get('code')!r} "
                f"message={resp.get('message')!r}"
            ), resp.get("code")
        df = pd.DataFrame(resp["candles"],
                          columns=["ts", "open", "high", "low", "close", "volume"])
        df["symbol"] = sym
        df["date"] = (pd.to_datetime(df["ts"], unit="s", utc=True)
                      .dt.tz_convert("Asia/Kolkata").dt.strftime("%Y-%m-%d"))
        return df[["date", "symbol", "open", "high", "low", "close", "volume"]], None, None

    def fetch_pass(syms: list[str], label: str):
        rows, failed, reasons = [], [], []
        for i, sym in enumerate(syms, 1):
            try:
                df, reason, code = fetch_one(sym)
                if code == -360:
                    print(f"  Fyers rate-limit response: {reason}")
                    print("  Waiting 65 seconds, then retrying once.")
                    time.sleep(65)
                    df, reason, code = fetch_one(sym)
                    if code == -360:
                        raise SystemExit(
                            "Fyers API request limit persists after one 65-second "
                            f"backoff (error -360): {reason}"
                        )
                if df is not None:
                    rows.append(df)
                else:
                    failed.append(sym)
                    if len(reasons) < 5:
                        reasons.append(f"{sym}: {reason}")
            except Exception as exc:
                failed.append(sym)
                if len(reasons) < 5:
                    reasons.append(f"{sym}: exception {type(exc).__name__}: {exc}")
            if i % 50 == 0:
                print(f"  {label}: {i}/{len(syms)}")
            time.sleep(THROTTLE)
        if reasons:
            print(f"  {label} sample failures: {' | '.join(reasons)}")
        return rows, failed

    # skip placeholder/non-tradable tickers
    symbols = [s for s in symbols if "DUMMY" not in s.upper()]
    rows, failed = fetch_pass(symbols, "fetch")
    if failed:
        print(f"  retrying {len(failed)} stragglers after a pause…")
        time.sleep(5)
        more, failed = fetch_pass(failed, "retry")
        rows += more
    if failed:
        print(f"  {len(failed)} still failed: {', '.join(failed[:10])}"
              f"{' …' if len(failed) > 10 else ''}")

    if not rows:
        sys.exit("No history fetched — check token / connectivity.")
    return pd.concat(rows, ignore_index=True)


def fetch_history(symbols: list[str], days: int, source: str = "nse_mcp") -> pd.DataFrame:
    if source == "fyers":
        return fetch_history_fyers(symbols, days)
    import nse_mcp
    return nse_mcp.fetch_history(symbols, days)


def get_candles(symbols: list[str], days: int, use_cache: bool,
                source: str = "nse_mcp") -> pd.DataFrame:
    cache_file = CACHE_DIR / f"ohlcv_{date.today():%Y%m%d}.csv"
    if use_cache and cache_file.exists():
        print(f"Using cached candles: {cache_file.name}")
        df = pd.read_csv(cache_file)
        return df[df["symbol"].isin(symbols)]
    label = "NSE MCP" if source == "nse_mcp" else "Fyers"
    print(f"Fetching {days}d daily candles for {len(symbols)} symbols from {label}…")
    df = fetch_history(symbols, days, source)
    df.to_csv(cache_file, index=False)
    print(f"Cached -> {cache_file}")
    return df


# ---------------- scan ----------------
STALE_DAYS = 10  # a symbol whose last bar lags the market by more than this is skipped


def run_scan(df: pd.DataFrame, sectors: dict, args) -> pd.DataFrame:
    results = []
    # Drop delisted / suspended names (e.g. merged companies still in an old index
    # list): their last bar is weeks older than everyone else's.
    latest = pd.to_datetime(df["date"]).max()
    last_bar = pd.to_datetime(df.groupby("symbol")["date"].max())
    stale = last_bar[last_bar < latest - pd.Timedelta(days=STALE_DAYS)].index
    if len(stale):
        print(f"Skipping {len(stale)} symbols with no recent trades: "
              f"{', '.join(map(str, stale[:10]))}{' …' if len(stale) > 10 else ''}")
        df = df[~df["symbol"].isin(stale)]
    for sym, g in df.groupby("symbol", sort=False):
        g = g.sort_values("date")
        if len(g) < 60:
            continue
        hi, lo, cl, vol = (g["high"].values, g["low"].values,
                           g["close"].values, g["volume"].values)
        last_date = g["date"].iloc[-1]
        meta = {"symbol": sym, "sector": sectors.get(sym, "Unknown"),
                "last_date": last_date}

        # two-rail patterns (channels / triangles / wedges / rectangles)
        p = scan_symbol(hi, lo, cl, vol, min_conf=args.min_conf)
        if p is not None:
            results.append({**meta, "category": "Pattern", "state": "Forming",
                            **p.as_row()})

        # single-line signals (S/R boxes, range breakouts, trendline breaks)
        for sig in scan_extra(hi, lo, cl, vol, min_conf=args.min_conf):
            results.append({**meta, **sig})

        # reversal & structure patterns (H&S, W/M, cup & handle, HH-HL / LH-LL)
        for sig in scan_reversals(hi, lo, cl, vol, min_conf=args.min_conf):
            results.append({**meta, **sig})

    if not results:
        return pd.DataFrame()
    out = pd.DataFrame(results)
    # breakouts first (most actionable), then patterns, then levels being tested
    state_rank = {"Breakout": 0, "Breakdown": 0, "Forming": 1, "Testing": 2}
    out["_rank"] = out["state"].map(lambda s: state_rank.get(s, 3))
    out = out.sort_values(["_rank", "confidence"], ascending=[True, False]).drop(columns="_rank")
    return out.reset_index(drop=True)


# ---------------- conviction filter ----------------
# Two tiers of strong, directional, volume-confirmed setups. Anything weaker is dropped.
#   High:   conf >= 0.60, breakout vol >= 1.3x base, forming vol <= 0.85x
#   Medium: conf >= 0.55, breakout vol >= 1.1x base, forming vol <= 1.00x
TIERS = {
    "High":   {"conf": 0.60, "vol_surge": 1.3, "vol_contract": 0.85},
    "Medium": {"conf": 0.55, "vol_surge": 1.1, "vol_contract": 1.00},
}


# Reversal / structure shapes (H&S, W/M, cup, HH-HL) also appear by chance in random
# price paths, so they must clear a higher bar: +0.05 confidence and clearly drying
# volume while forming (calibrated on 400 random walks: ~21% -> ~6.5% false hits).
STRICT_CATS = {"Reversal", "Structure"}
STRICT_CONF_ADD = 0.05
STRICT_VC = {"High": 0.80, "Medium": 0.90}
STRICT_VS = {"High": 1.50, "Medium": 1.25}


def _passes(r, conf_min: float, vs_min: float, vc_max: float) -> bool:
    if r.get("category") in STRICT_CATS:
        conf_min += STRICT_CONF_ADD
        tier = "High" if vc_max <= TIERS["High"]["vol_contract"] else "Medium"
        vc_max = min(vc_max, STRICT_VC[tier])
        vs_min = max(vs_min, STRICT_VS[tier])
    conf = pd.to_numeric(r.get("confidence"), errors="coerce")
    if pd.isna(conf) or conf < conf_min:
        return False
    state = r.get("state")
    if state in ("Breakout", "Breakdown"):
        vs = r.get("vol_surge")
        return pd.notna(vs) and float(vs) >= vs_min
    if state == "Forming":
        vc = r.get("vol_contraction")
        return pd.notna(vc) and float(vc) <= vc_max
    return False  # Testing / anything unconfirmed


def filter_by_conviction(out: pd.DataFrame, tiers: dict = TIERS) -> pd.DataFrame:
    """Keep only clearly Bullish/Bearish setups that meet the Medium tier or better,
    tagged with a `conviction` column (High / Medium), High first.
    Neutral / channel-trend rows and levels merely being tested are dropped."""
    if out.empty:
        return out.assign(conviction=pd.Series(dtype=str))
    d = out[out["bias"].isin(["Bullish", "Bearish"])].copy()
    if d.empty:
        return d.assign(conviction=pd.Series(dtype=str)).reset_index(drop=True)
    hi, med = tiers["High"], tiers["Medium"]

    def tier(r):
        if _passes(r, hi["conf"], hi["vol_surge"], hi["vol_contract"]):
            return "High"
        if _passes(r, med["conf"], med["vol_surge"], med["vol_contract"]):
            return "Medium"
        return None

    d["conviction"] = d.apply(tier, axis=1)
    _report_drops(d, med)
    d = d[d["conviction"].notna()].copy()
    if d.empty:
        return d.reset_index(drop=True)
    state_rank = {"Breakout": 0, "Breakdown": 0, "Forming": 1}
    d["_t"] = d["conviction"].map({"High": 0, "Medium": 1})
    d["_s"] = d["state"].map(lambda x: state_rank.get(x, 2))
    d = d.sort_values(["_t", "_s", "confidence"], ascending=[True, True, False])
    return d.drop(columns=["_t", "_s"]).reset_index(drop=True)


def _report_drops(d: pd.DataFrame, med: dict) -> None:
    """Log why directional signals missed the Medium tier, for threshold tuning."""
    miss = d[d["conviction"].isna()]
    if miss.empty:
        return
    conf = pd.to_numeric(miss["confidence"], errors="coerce")
    reasons = {"testing a level (no confirmation)": int((miss["state"] == "Testing").sum()),
               f"confidence < {med['conf']}": 0, f"breakout volume < {med['vol_surge']}x": 0,
               f"forming volume > {med['vol_contract']}x": 0}
    for (_, r), c in zip(miss.iterrows(), conf):
        if r["state"] == "Testing":
            continue
        if pd.isna(c) or c < med["conf"]:
            reasons[f"confidence < {med['conf']}"] += 1
        elif r["state"] in ("Breakout", "Breakdown"):
            reasons[f"breakout volume < {med['vol_surge']}x"] += 1
        else:
            reasons[f"forming volume > {med['vol_contract']}x"] += 1
    print(f"  {len(miss)} bull/bear signals below Medium: "
          + ", ".join(f"{k}: {v}" for k, v in reasons.items() if v))


def filter_high_conviction(out: pd.DataFrame, min_conf: float = 0.60,
                           vol_surge_min: float = 1.3,
                           vol_contract_max: float = 0.85) -> pd.DataFrame:
    """High tier only (kept for backtests / older callers)."""
    tiers = {"High": {"conf": min_conf, "vol_surge": vol_surge_min,
                      "vol_contract": vol_contract_max},
             "Medium": {"conf": 9, "vol_surge": 9e9, "vol_contract": -1}}
    return filter_by_conviction(out, tiers)


# ---------------- charts ----------------
def draw_montage(df: pd.DataFrame, candles: pd.DataFrame, top_n: int) -> Path | None:
    # the montage draws two-rail patterns; breakouts/levels live on the dashboard
    df = df[df["category"] == "Pattern"]
    if df.empty:
        return None
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from detect import find_pivots

    picks = df.head(top_n)
    cols = 3
    rows = int(np.ceil(len(picks) / cols))
    fig, axes = plt.subplots(rows, cols, figsize=(cols * 5.2, rows * 3.3))
    axes = np.atleast_1d(axes).ravel()

    for ax, (_, r) in zip(axes, picks.iterrows()):
        g = candles[candles["symbol"] == r["symbol"]].sort_values("date")
        lb = int(r["window"])
        g = g.tail(lb)
        h, l, c = g["high"].values, g["low"].values, g["close"].values
        x = np.arange(len(c))

        # candlesticks
        o = g["open"].values
        for j in range(len(c)):
            up = c[j] >= o[j]
            ax.vlines(j, l[j], h[j], color="#888", linewidth=0.5, zorder=1)
            ax.vlines(j, o[j], c[j], color="#1a9850" if up else "#d73027",
                      linewidth=2.2, zorder=2)

        # re-fit the two boundary lines for drawing
        hi_idx = find_pivots(h, 3, hi=True)
        lo_idx = find_pivots(l, 3, hi=False)
        if len(hi_idx) >= 2 and len(lo_idx) >= 2:
            su, iu = np.polyfit(hi_idx, h[hi_idx], 1)
            sl, il = np.polyfit(lo_idx, l[lo_idx], 1)
            ax.plot(x, su * x + iu, "--", color="#d73027", lw=1.3)
            ax.plot(x, sl * x + il, "--", color="#1a9850", lw=1.3)
            ax.scatter(hi_idx, h[hi_idx], s=14, color="#d73027", zorder=3)
            ax.scatter(lo_idx, l[lo_idx], s=14, color="#1a9850", zorder=3)

        ax.set_title(f"{r['symbol']} · {r['name']}\n"
                     f"{r['bias']} · conf {r['confidence']:.2f} · "
                     f"to-up {r['pct_to_upper']:+.1f}% / to-low {r['pct_to_lower']:+.1f}%",
                     fontsize=8.5)
        ax.set_xticks([])
        ax.tick_params(axis="y", labelsize=7)

    for ax in axes[len(picks):]:
        ax.axis("off")

    fig.suptitle(f"NIFTY 500 — chart patterns (daily EOD) · {date.today():%d %b %Y}",
                 fontsize=13, y=0.997)
    fig.tight_layout(rect=(0, 0, 1, 0.985))
    path = OUT_DIR / "patterns_montage.png"
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


# ---------------- main ----------------
def get_sectors(candles: pd.DataFrame, sector_of: dict, all_signals: pd.DataFrame,
                args) -> list[dict]:
    """Industry composites + NSE sector/sub-industry indices, analysed like stocks."""
    import sectors as sec
    cache_file = CACHE_DIR / f"indices_{date.today():%Y%m%d}.csv"
    if args.cache and cache_file.exists():
        raw = pd.read_csv(cache_file)
    else:
        names = [sec.BENCHMARK] + [n for n, _, _ in sec.INDEX_UNIVERSE]
        print(f"Fetching {len(names)} NSE index histories…")
        import nse_mcp
        try:
            raw = nse_mcp.fetch_index_history(names)
        except SystemExit as exc:
            print(f"  index history unavailable ({exc}); using industry composites only")
            raw = pd.DataFrame()
        if len(raw):
            CACHE_DIR.mkdir(exist_ok=True)
            raw.to_csv(cache_file, index=False)
    constituents = sec.load_constituents([n for n, _, _ in sec.INDEX_UNIVERSE],
                                         refresh=args.refresh_universe)
    view = sec.analyse(candles, sector_of, raw, all_signals, constituents,
                       min_conf=args.min_conf)
    lead = [s["name"] for s in view if s["quadrant"] == "Leading"][:6]
    pats = sum(1 for s in view if s["signal"])
    print(f"Sectors: {len(view)} charts analysed, {pats} with a pattern; "
          f"leading: {', '.join(lead) or '—'}")
    return view


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365, help="calendar days of history")
    ap.add_argument("--source", choices=["nse_mcp", "fyers"],
                    default=os.getenv("DATA_SOURCE", "nse_mcp"),
                    help="candle source (default: NSE MCP; env DATA_SOURCE overrides)")
    ap.add_argument("--limit", type=int, default=0, help="cap symbols (smoke test)")
    ap.add_argument("--min-conf", type=float, default=0.50, help="detection confidence floor")
    ap.add_argument("--cache", action="store_true", help="reuse today's cached candles")
    ap.add_argument("--refresh-universe", action="store_true",
                    help="re-download the NIFTY 500 constituents before scanning")
    ap.add_argument("--no-charts", action="store_true")
    ap.add_argument("--charts", type=int, default=12, help="how many setups to chart")
    ap.add_argument("--slack", action="store_true", help="post digest to Slack")
    ap.add_argument("--site", action="store_true", help="build the docs/ dashboard")
    # high-conviction filter: surface only strong, volume-confirmed bull/bear setups
    ap.add_argument("--all-signals", action="store_true",
                    help="keep every detected signal (skip the conviction/volume filter)")
    ap.add_argument("--high-conf", type=float, default=0.60, help="High tier: confidence floor")
    ap.add_argument("--vol-surge", type=float, default=1.3, help="High tier: min breakout volume vs base")
    ap.add_argument("--vol-contract", type=float, default=0.85, help="High tier: max forming volume ratio")
    ap.add_argument("--med-conf", type=float, default=0.55, help="Medium tier: confidence floor")
    ap.add_argument("--med-vol-surge", type=float, default=1.1, help="Medium tier: min breakout volume")
    ap.add_argument("--med-vol-contract", type=float, default=1.0, help="Medium tier: max forming volume ratio")
    ap.add_argument("--writeups", action="store_true", help="generate LLM write-ups for surfaced setups")
    ap.add_argument("--sectors", action="store_true",
                    help="analyse industry composites + NSE sector indices and drill into members")
    args = ap.parse_args()

    uni = load_universe(refresh=args.refresh_universe)
    sectors = dict(zip(uni["Symbol"], uni["Industry"]))
    symbols = uni["Symbol"].tolist()
    if args.limit:
        symbols = symbols[:args.limit]

    candles = get_candles(symbols, args.days, args.cache, args.source)
    print(f"Loaded {len(candles):,} candle rows for {candles['symbol'].nunique()} symbols")

    out = run_scan(candles, sectors, args)
    all_signals = out.copy()
    sector_view = get_sectors(candles, sectors, all_signals, args) if args.sectors else []
    if out.empty and not sector_view:
        print("No patterns found at this confidence floor.")
        return 0

    if not args.all_signals and not out.empty:
        n_all = len(out)
        tiers = {"High": {"conf": args.high_conf, "vol_surge": args.vol_surge,
                          "vol_contract": args.vol_contract},
                 "Medium": {"conf": args.med_conf, "vol_surge": args.med_vol_surge,
                            "vol_contract": args.med_vol_contract}}
        out = filter_by_conviction(out, tiers)
        n_hi = int((out.get("conviction") == "High").sum()) if not out.empty else 0
        print(f"Conviction filter: kept {len(out)}/{n_all} strong bull/bear setups "
              f"({n_hi} High, {len(out) - n_hi} Medium); weaker signals dropped.")
        if out.empty:
            print("No medium/high-conviction setups today — building an empty dashboard.")

    csv_path = OUT_DIR / f"patterns_{date.today():%Y%m%d}.csv"
    out.to_csv(csv_path, index=False)
    latest = OUT_DIR / "patterns_latest.csv"
    out.to_csv(latest, index=False)

    if not out.empty:
        print(f"\nFound {len(out)} signals "
              f"({(out['state'].isin(['Breakout', 'Breakdown'])).sum()} fresh breakouts):")
        for name, cnt in out["name"].value_counts().items():
            print(f"  {name:<26} {cnt}")
        print(f"\nTop signals:")
        cols = ["symbol", "category", "name", "bias", "state", "confidence", "conviction",
                "pct_to_upper", "pct_to_lower"]
        cols = [c for c in cols if c in out.columns]
        print(out[cols].head(15).to_string(index=False))
    print(f"\nCSV -> {csv_path}")

    montage = None
    if not args.no_charts:
        montage = draw_montage(out, candles, args.charts)
        if montage:
            print(f"Charts -> {montage}")

    writeups = {}
    if args.writeups and not out.empty:
        try:
            import generate_writeups
            writeups = generate_writeups.generate(out)
        except Exception as exc:  # never let write-up trouble break the scan
            print(f"write-up generation skipped: {exc}")

    if args.site:
        import build_site
        idx = build_site.build(out, candles, writeups, sectors=sector_view)
        print(f"Site -> {idx}")

    if args.slack:
        import slack_post
        slack_post.post(out, montage)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
