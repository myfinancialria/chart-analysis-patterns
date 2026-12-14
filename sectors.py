"""
Sector & industry pattern layer.

Two kinds of "sector charts" are analysed with the same detectors as stocks:

  * Industry composites — equal-weight OHLC built from the NIFTY 500 members of each
    of NSE's industries (Capital Goods, Healthcare, Chemicals, …). Members are exact.
  * Sector / sub-industry indices — NSE's official indices (PSU Bank, Private Bank,
    Capital Markets, Defence, Hospitals, Cement, Railways PSU, …) fetched from the
    NSE MCP. Members come from NSE's constituent files when they can be downloaded,
    otherwise from the parent industry (marked approximate).

For every sector we report the best chart pattern, relative strength vs the
NIFTY 500 (1M / 3M), a rotation quadrant (Leading / Improving / Weakening /
Lagging), trend vs 50/200-DMA, and a drill-down of member stocks: their own
patterns (with conviction tier) and their strength vs the sector.

Descriptive research output only — not investment advice.
"""
from __future__ import annotations

import io
import json
import re
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from detect import scan_symbol
from breakouts import scan_extra
from reversal import scan_reversals

HERE = Path(__file__).parent
CONST_DIR = HERE / "data" / "index_constituents"
BENCHMARK = "Nifty 500"
MIN_BARS = 120
MIN_MEMBERS = 4

# (official NSE index name, group, parent NIFTY 500 industries for fallback members)
INDEX_UNIVERSE: list[tuple[str, str, list[str]]] = [
    ("Nifty Bank", "Sector", ["Financial Services"]),
    ("Nifty PSU Bank", "Sub-industry", ["Financial Services"]),
    ("Nifty Private Bank", "Sub-industry", ["Financial Services"]),
    ("Nifty Financial Services", "Sector", ["Financial Services"]),
    ("Nifty Financial Services Ex-Bank", "Sub-industry", ["Financial Services"]),
    ("Nifty Capital Markets", "Sub-industry", ["Financial Services"]),
    ("Nifty NBFC", "Sub-industry", ["Financial Services"]),
    ("Nifty Housing Finance", "Sub-industry", ["Financial Services"]),
    ("Nifty Insurance", "Sub-industry", ["Financial Services"]),
    ("Nifty Small Finance Banks & Microfinance Institutions", "Sub-industry", ["Financial Services"]),
    ("Nifty IT", "Sector", ["Information Technology"]),
    ("Nifty MidSmall IT & Telecom", "Sub-industry", ["Information Technology", "Telecommunication"]),
    ("Nifty Telecommunications", "Sector", ["Telecommunication"]),
    ("Nifty Auto", "Sector", ["Automobile and Auto Components"]),
    ("Nifty EV & New Age Automotive", "Theme", ["Automobile and Auto Components"]),
    ("Nifty Pharma", "Sub-industry", ["Healthcare"]),
    ("Nifty Healthcare Index", "Sector", ["Healthcare"]),
    ("Nifty Hospitals", "Sub-industry", ["Healthcare"]),
    ("Nifty FMCG", "Sector", ["Fast Moving Consumer Goods"]),
    ("Nifty Consumer Durables", "Sector", ["Consumer Durables"]),
    ("Nifty Retail", "Sub-industry", ["Consumer Services"]),
    ("Nifty India Tourism", "Theme", ["Consumer Services"]),
    ("Nifty Metal", "Sector", ["Metals & Mining"]),
    ("Nifty Oil & Gas", "Sector", ["Oil Gas & Consumable Fuels"]),
    ("Nifty Energy", "Sector", ["Oil Gas & Consumable Fuels", "Power"]),
    ("Nifty Power", "Sub-industry", ["Power"]),
    ("Nifty Chemicals", "Sector", ["Chemicals"]),
    ("Nifty Realty", "Sector", ["Realty"]),
    ("Nifty Cement", "Sub-industry", ["Construction Materials"]),
    ("Nifty Construction", "Sub-industry", ["Construction"]),
    ("Nifty Capital Goods", "Sector", ["Capital Goods"]),
    ("Nifty India Defence", "Theme", ["Capital Goods"]),
    ("Nifty India Railways PSU", "Theme", ["Capital Goods", "Services"]),
    ("Nifty Infrastructure", "Theme", ["Construction", "Capital Goods", "Power"]),
    ("Nifty PSE", "Theme", []),
    ("Nifty CPSE", "Theme", []),
    ("Nifty Media", "Sector", ["Media Entertainment & Publication"]),
    ("Nifty Transportation & Logistics", "Theme", ["Services", "Automobile and Auto Components"]),
    ("Nifty Commodities", "Theme", ["Metals & Mining", "Chemicals", "Construction Materials"]),
    ("Nifty India Consumption", "Theme", ["Fast Moving Consumer Goods", "Consumer Durables"]),
    ("Nifty India Digital", "Theme", ["Information Technology", "Consumer Services"]),
    ("Nifty India Manufacturing", "Theme", ["Capital Goods", "Automobile and Auto Components"]),
    ("Nifty Housing", "Theme", ["Realty", "Construction Materials", "Financial Services"]),
    ("Nifty MNC", "Theme", []),
    ("Nifty Sugar & Ethanol", "Sub-industry", ["Fast Moving Consumer Goods"]),
]

# constituent files whose names don't follow the usual pattern
KNOWN_FILES = {
    "Nifty Financial Services": "ind_niftyfinancelist.csv",
    "Nifty Private Bank": "ind_nifty_privatebanklist.csv",
    "Nifty Healthcare Index": "ind_niftyhealthcarelist.csv",
    "Nifty Infrastructure": "ind_niftyinfralist.csv",
    "Nifty India Consumption": "ind_niftyconsumptionlist.csv",
    "Nifty Services Sector": "ind_niftyservicelist.csv",
}
CONST_HOSTS = ("https://nsearchives.nseindia.com/content/indices/",
               "https://www.niftyindices.com/IndexConstituent/")


# ---------------- constituents ----------------
def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower().replace("&", "and"))


def _candidates(name: str) -> list[str]:
    if name in KNOWN_FILES:
        return [KNOWN_FILES[name]]
    base = re.sub(r"^nifty\s*", "", name.lower())
    t1 = re.sub(r"[^a-z0-9]+", "", base)
    t2 = re.sub(r"[^a-z0-9]+", "", base.replace("&", "and"))
    out = []
    for t in dict.fromkeys([t1, t2]):
        out += [f"ind_nifty{t}list.csv", f"ind_nifty{t}_list.csv", f"ind_nifty_{t}list.csv"]
    return out


def load_constituents(names: list[str], refresh: bool, max_age_days: int = 7,
                      budget_s: float = 90.0) -> dict[str, list[str]]:
    """Best-effort NSE constituent lists, cached under data/index_constituents/.
    Lists that can't be found are remembered for `max_age_days` so later runs skip
    them, and the whole download step is capped at `budget_s` seconds."""
    import time
    t0 = time.monotonic()
    CONST_DIR.mkdir(parents=True, exist_ok=True)
    man_path = CONST_DIR / "manifest.json"
    manifest = json.loads(man_path.read_text()) if man_path.exists() else {}
    today = date.today()
    out: dict[str, list[str]] = {}
    session = None
    fetched = failed = 0
    for name in names:
        slug = _slug(name)
        path = CONST_DIR / f"{slug}.csv"
        stamp = manifest.get(slug) or manifest.get("_missing", {}).get(slug)
        fresh = stamp and (today - date.fromisoformat(stamp)).days <= max_age_days
        if refresh and not fresh and time.monotonic() - t0 < budget_s:
            import requests
            session = session or requests.Session()
            got = False
            for host in CONST_HOSTS:
                for fname in _candidates(name):
                    try:
                        r = session.get(host + fname, timeout=5,
                                        headers={"User-Agent": "Mozilla/5.0"})
                        if r.status_code != 200 or "Symbol" not in r.text[:400]:
                            continue
                        df = pd.read_csv(io.StringIO(r.text))
                        df.columns = [c.strip() for c in df.columns]
                        if "Symbol" in df and len(df) >= 5:
                            df.to_csv(path, index=False)
                            manifest[slug] = today.isoformat()
                            got = True
                            break
                    except Exception:
                        continue
                if got:
                    break
            fetched += got
            failed += not got
            if not got:
                manifest.setdefault("_missing", {})[slug] = today.isoformat()
            else:
                manifest.get("_missing", {}).pop(slug, None)
        if path.exists():
            try:
                out[name] = pd.read_csv(path)["Symbol"].dropna().astype(str).str.strip().tolist()
            except Exception:
                pass
    if refresh:
        man_path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
        print(f"  index constituents: {fetched} refreshed, {failed} unavailable, "
              f"{len(out)}/{len(names)} on file")
    return out


# ---------------- series builders ----------------
def industry_composites(candles: pd.DataFrame, sector_of: dict[str, str]) -> dict[str, pd.DataFrame]:
    """Equal-weight daily OHLC per industry from member stock bars (return-chained,
    so missing days / new listings don't distort it). Volume = traded value, ₹ Cr."""
    df = candles.copy()
    df["industry"] = df["symbol"].map(sector_of)
    df = df.dropna(subset=["industry"]).sort_values(["symbol", "date"])
    df["pc"] = df.groupby("symbol")["close"].shift(1)
    df = df.dropna(subset=["pc"])
    for k in ("open", "high", "low", "close"):
        df["r_" + k] = df[k] / df["pc"] - 1
    df["value"] = df["close"] * df["volume"] / 1e7
    out = {}
    for ind, g in df.groupby("industry"):
        if g["symbol"].nunique() < MIN_MEMBERS:
            continue
        agg = g.groupby("date").agg(r_open=("r_open", "mean"), r_high=("r_high", "mean"),
                                    r_low=("r_low", "mean"), r_close=("r_close", "mean"),
                                    volume=("value", "sum"), n=("symbol", "count"))
        agg = agg[agg["n"] >= max(2, 0.5 * agg["n"].median())].sort_index()
        level = 1000 * np.cumprod(1 + agg["r_close"].values)
        prev = np.r_[1000, level[:-1]]
        s = pd.DataFrame({"date": agg.index, "open": prev * (1 + agg["r_open"].values),
                          "high": prev * (1 + agg["r_high"].values),
                          "low": prev * (1 + agg["r_low"].values),
                          "close": level, "volume": agg["volume"].values})
        s["high"] = s[["open", "high", "close"]].max(axis=1)
        s["low"] = s[["open", "low", "close"]].min(axis=1)
        out[ind] = s.reset_index(drop=True)
    return out


def index_frames(raw: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """MCP index history (long format) -> per-index OHLCV frames. Close-only indices
    get open/high/low = close so the detectors still run on them."""
    out = {}
    for name, g in raw.groupby("index"):
        g = g.sort_values("date").drop_duplicates("date")
        for k in ("open", "high", "low"):
            if k not in g or g[k].isna().all():
                g[k] = g["close"]
            g[k] = g[k].fillna(g["close"])
        g["volume"] = g.get("volume", pd.Series(0, index=g.index)).fillna(0)
        out[name] = g[["date", "open", "high", "low", "close", "volume"]].reset_index(drop=True)
    return out


# ---------------- analysis ----------------
def _ret(c: np.ndarray, bars: int) -> float | None:
    return round(float((c[-1] / c[-1 - bars] - 1) * 100), 2) if len(c) > bars else None


def _signals(g: pd.DataFrame, min_conf: float) -> list[dict]:
    h, l, c, v = (g[k].values.astype(float) for k in ("high", "low", "close", "volume"))
    v = v if np.nansum(v) > 0 else None
    sigs = []
    p = scan_symbol(h, l, c, v, min_conf=min_conf)
    if p is not None:
        sigs.append({"category": "Pattern", "state": "Forming", **p.as_row()})
    sigs += scan_extra(h, l, c, v if v is not None else np.ones(len(c)), min_conf=min_conf)
    sigs += scan_reversals(h, l, c, v, min_conf=min_conf)
    return sigs


def _best(sigs: list[dict]) -> dict | None:
    """Directional, triggered, confident signal first."""
    if not sigs:
        return None
    srank = {"Breakout": 0, "Breakdown": 0, "Forming": 1, "Testing": 2}
    return sorted(sigs, key=lambda s: (s["bias"] not in ("Bullish", "Bearish"),
                                       srank.get(s["state"], 3), -s["confidence"]))[0]


def _quadrant(rs3: float | None, rs1: float | None) -> str:
    if rs3 is None or rs1 is None:
        return "n/a"
    if rs3 >= 0:
        return "Leading" if rs1 >= 0 else "Weakening"
    return "Improving" if rs1 >= 0 else "Lagging"


def _read(q: str, above50: bool, above200: bool, sig: dict | None) -> str:
    """Plain-English, descriptive one-liner for a sector."""
    pos = {"Leading": "outperforming the NIFTY 500 over both 1 and 3 months",
           "Weakening": "ahead of the NIFTY 500 over 3 months but losing ground this month",
           "Improving": "behind over 3 months but gaining on the NIFTY 500 this month",
           "Lagging": "underperforming the NIFTY 500 over both 1 and 3 months"}.get(q, "")
    trend = ("above both its 50- and 200-day averages" if above50 and above200 else
             "above its 50-day but below its 200-day average" if above50 else
             "below its 50-day but above its 200-day average" if above200 else
             "below both its 50- and 200-day averages")
    txt = f"{pos[0].upper() + pos[1:] if pos else 'Relative strength n/a'}; trading {trend}."
    if sig:
        txt += f" Chart: {sig['name'].lower()} ({sig['state'].lower()}, {sig['bias'].lower()})."
    return txt


def analyse(candles: pd.DataFrame, sector_of: dict[str, str], index_raw: pd.DataFrame | None,
            stock_signals: pd.DataFrame, constituents: dict[str, list[str]],
            min_conf: float = 0.50) -> list[dict]:
    """Return one record per sector chart, strongest first."""
    from scan import filter_by_conviction  # local import: scan imports this module

    series: list[tuple[str, str, pd.DataFrame, list[str], bool]] = []
    comps = industry_composites(candles, sector_of)
    members_of_ind: dict[str, list[str]] = {}
    for sym, ind in sector_of.items():
        members_of_ind.setdefault(ind, []).append(sym)
    for ind, g in comps.items():
        series.append((ind, "Industry", g, members_of_ind.get(ind, []), True))

    bench = None
    idx = index_frames(index_raw) if index_raw is not None and len(index_raw) else {}
    lower = {k.lower(): k for k in idx}
    if BENCHMARK.lower() in lower:
        bench = idx[lower[BENCHMARK.lower()]]
    for name, group, parents in INDEX_UNIVERSE:
        key = lower.get(name.lower())
        if not key:
            continue
        have = set(candles["symbol"].unique())
        mem = [m for m in constituents.get(name, []) if m in have]
        exact = len(mem) >= 3
        if not exact:   # no usable NSE list: fall back to industry peers
            mem = [s for s, i in sector_of.items() if i in parents]
        series.append((name, group, idx[key], mem, exact))

    # benchmark: official NIFTY 500 if fetched, else an all-stock equal-weight composite
    if bench is None:
        allc = industry_composites(candles, {s: "ALL" for s in sector_of})
        bench = allc.get("ALL")
    bclose = bench.set_index("date")["close"] if bench is not None else None

    # stock-level context for drill-downs
    tiered = filter_by_conviction(stock_signals) if len(stock_signals) else stock_signals
    tier_of = {}
    if len(tiered):
        for _, r in tiered.iterrows():
            tier_of[(r["symbol"], r["name"])] = r["conviction"]
    best_sig = {}
    if len(stock_signals):
        ss = stock_signals.copy()
        ss["_tier"] = [tier_of.get((s, n)) for s, n in zip(ss["symbol"], ss["name"])]
        ss["_t"] = ss["_tier"].map({"High": 0, "Medium": 1}).fillna(2)
        ss["_d"] = ~ss["bias"].isin(["Bullish", "Bearish"])
        ss = ss.sort_values(["_t", "_d", "confidence"], ascending=[True, True, False])
        for sym, g in ss.groupby("symbol", sort=False):
            r = g.iloc[0]
            best_sig[sym] = {"name": r["name"], "state": r["state"], "bias": r["bias"],
                             "confidence": round(float(r["confidence"]), 2),
                             "conviction": r["_tier"] if isinstance(r["_tier"], str) else None}
    stock_close = {s: g.sort_values("date")["close"].values for s, g in candles.groupby("symbol")}

    out = []
    for name, group, g, members, exact in series:
        g = g.dropna(subset=["close"])
        if len(g) < MIN_BARS:
            continue
        c = g["close"].values.astype(float)
        r1, r3, r6 = _ret(c, 21), _ret(c, 63), _ret(c, 126)
        rs1 = rs3 = None
        if bclose is not None:
            bc = bclose.reindex(g["date"]).ffill().values
            if len(bc) > 63 and not np.isnan(bc[-64]) and not np.isnan(bc[-22]):
                rs1 = round(r1 - (bc[-1] / bc[-22] - 1) * 100, 2)
                rs3 = round(r3 - (bc[-1] / bc[-64] - 1) * 100, 2)
        dma50 = float(np.mean(c[-50:]))
        dma200 = float(np.mean(c[-200:])) if len(c) >= 200 else float(np.mean(c))
        above50, above200 = bool(c[-1] > dma50), bool(c[-1] > dma200)
        q = _quadrant(rs3, rs1)
        sigs = _signals(g, min_conf)
        best = _best(sigs)

        mem_rows = []
        for sym in members:
            cl = stock_close.get(sym)
            if cl is None or len(cl) < 64:
                continue
            m3 = (cl[-1] / cl[-64] - 1) * 100
            m1 = (cl[-1] / cl[-22] - 1) * 100
            mem_rows.append({"symbol": sym, "ret_1m": round(m1, 1), "ret_3m": round(m3, 1),
                             "rs_3m": round(m3 - r3, 1) if r3 is not None else None,
                             "above_50dma": bool(cl[-1] > np.mean(cl[-50:])),
                             "signal": best_sig.get(sym)})
        # stocks to look into: conviction-tier signals first, then other directional
        # signals, then the strongest members by 3-month RS vs the sector
        def mkey(m):
            s = m["signal"] or {}
            t = {"High": 0, "Medium": 1}.get(s.get("conviction"), 2)
            d = 0 if s.get("bias") in ("Bullish", "Bearish") else 1
            return (t, d if s else 2, -(m["rs_3m"] or -999))
        mem_rows.sort(key=mkey)

        score = (rs3 or 0) + 2 * (rs1 or 0)
        if best and best["state"] == "Breakout" and best["bias"] == "Bullish":
            score += 5
        if best and best["state"] == "Breakdown":
            score -= 5
        out.append({
            "name": name, "group": group, "slug": _slug(name),
            "close": round(float(c[-1]), 2), "ret_1m": r1, "ret_3m": r3, "ret_6m": r6,
            "rs_1m": rs1, "rs_3m": rs3, "quadrant": q,
            "above_50dma": above50, "above_200dma": above200,
            "signal": ({k: best.get(k) for k in ("name", "bias", "state", "category")}
                       | {"confidence": round(float(best["confidence"]), 2)}) if best else None,
            "_row": best, "_frame": g,
            "members_exact": exact, "n_members": len(mem_rows),
            "members": mem_rows[:12],
            "read": _read(q, above50, above200, best),
            "score": round(score, 2),
        })
    qrank = {"Leading": 0, "Improving": 1, "Weakening": 2, "Lagging": 3, "n/a": 4}
    out.sort(key=lambda s: (qrank[s["quadrant"]], -s["score"]))
    return out
