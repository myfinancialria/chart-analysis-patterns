"""
Support / resistance zones and premium / discount position for every stock.

  * ZONES - swing highs and lows from the past year are grouped into price bands.
    A band is "strong" when price turned there on >= MIN_TOUCHES separate visits and
    moved away by >= MIN_REACTION ATR on average. Highs and lows count together, so
    an old ceiling that became a floor scores for both roles.
  * PREMIUM / DISCOUNT - where the close sits inside the RANGE_BARS (~6 month)
    high-low range: 0% = range low, 100% = range high. Below 45% is discount,
    above 55% is premium, in between is equilibrium.

A stock is "in support" when it has come down into (or is resting just on top of) a
strong band, and "at resistance" when it has come up into one from below.

Pure functions - no network. Run `python zones.py` for the synthetic self-test.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from detect import _atr, find_pivots

# ---------------- tunables ----------------
PIVOT_K = 3            # swing point = extreme over +/- this many bars
MIN_BARS = 60          # skip recent listings with less history
MIN_TOUCHES = 4        # separate visits needed for a strong zone
TOUCH_GAP = 5          # bars between two touches for them to be separate visits
MIN_REACTION = 2.5     # average move away from the zone, in ATR
REACTION_BARS = 10     # bars over which that move is measured
HALF_WIDTH_ATR = 0.5   # max half-height of a zone, in ATR
MIN_HALF_ATR = 0.25    # min half-height, so identical lows don't make a hairline zone
NEAR_ATR = 0.25        # "in" a zone = inside it or within this many ATR of its edge
RANGE_BARS = 126       # dealing range for premium / discount (~6 months)
DISCOUNT_MAX = 45.0
PREMIUM_MIN = 55.0
CHART_BARS = 120       # candles kept for the dashboard's mini chart
STALE_DAYS = 10        # same delisted / suspended cut-off as scan.py


def find_zones(high, low, close) -> list[dict]:
    """Strong horizontal zones, lowest price first."""
    high, low, close = (np.asarray(a, float) for a in (high, low, close))
    n, atr = len(close), _atr(high, low, close)
    if n < MIN_BARS or not atr > 0:
        return []

    # (price, bar, reaction in ATR) for every swing point
    pivots = []
    for i in find_pivots(high, PIVOT_K, hi=True):
        pivots.append((high[i], i, (high[i] - low[i:i + REACTION_BARS + 1].min()) / atr))
    for i in find_pivots(low, PIVOT_K, hi=False):
        pivots.append((low[i], i, (high[i:i + REACTION_BARS + 1].max() - low[i]) / atr))

    half = HALF_WIDTH_ATR * atr
    candidates = []
    for centre, _, _ in pivots:
        members = [p for p in pivots if abs(p[0] - centre) <= half]
        # nearby bars are one visit: keep the strongest reaction from each
        visits: list[tuple] = []
        for p in sorted(members, key=lambda m: m[1]):
            if visits and p[1] - visits[-1][1] < TOUCH_GAP:
                if p[2] > visits[-1][2]:
                    visits[-1] = p
            else:
                visits.append(p)
        reaction = float(np.mean([v[2] for v in visits]))
        if len(visits) < MIN_TOUCHES or reaction < MIN_REACTION:
            continue
        last_bar = max(v[1] for v in visits)
        prices = [m[0] for m in members]
        # touches 50, reaction 30, recency 20
        strength = (50 * min(1.0, len(visits) / 6) + 30 * min(1.0, reaction / 4)
                    + 20 * (last_bar / (n - 1)))
        mid, pad = (min(prices) + max(prices)) / 2, MIN_HALF_ATR * atr
        candidates.append({"lo": float(min(min(prices), mid - pad)),
                           "hi": float(max(max(prices), mid + pad)),
                           "touches": len(visits), "reaction": round(reaction, 1),
                           "strength": int(round(strength))})

    # strongest first; drop anything overlapping a zone already kept
    kept: list[dict] = []
    for z in sorted(candidates, key=lambda z: (-z["strength"], z["lo"])):
        if all(z["lo"] > k["hi"] or z["hi"] < k["lo"] for k in kept):
            kept.append(z)
    return sorted(kept, key=lambda z: z["lo"])


def _came_from_above(close: np.ndarray, zone: dict, near: float) -> bool | None:
    """Side price was on before it reached the zone (last close clear of the band)."""
    for c in close[::-1]:
        if c > zone["hi"] + near:
            return True
        if c < zone["lo"] - near:
            return False
    return None


def analyze(high, low, close) -> dict | None:
    """Nearest strong support / resistance and range position for one stock."""
    high, low, close = (np.asarray(a, float) for a in (high, low, close))
    if len(close) < MIN_BARS:
        return None
    last, atr = float(close[-1]), _atr(high, low, close)
    near = NEAR_ATR * atr

    support = resistance = None
    in_support = in_resistance = False
    for z in find_zones(high, low, close):            # lowest first
        touching = z["lo"] - near <= last <= z["hi"] + near
        above = _came_from_above(close, z, near) if touching else None
        if z["hi"] < last or (z["lo"] <= last and above is not False):
            # below price (or price dropped into it): the highest such zone wins
            support, in_support = z, touching and above is True
        elif resistance is None:
            # above price (or price rose into it): the lowest such zone wins.
            # A floor that has just given way is overhead supply, but not a test
            # of resistance until price returns to it from below.
            resistance, in_resistance = z, touching and above is False

    rng_hi, rng_lo = float(high[-RANGE_BARS:].max()), float(low[-RANGE_BARS:].min())
    pos = 50.0 if rng_hi <= rng_lo else (last - rng_lo) / (rng_hi - rng_lo) * 100
    area = ("Discount" if pos < DISCOUNT_MAX else
            "Premium" if pos > PREMIUM_MIN else "Equilibrium")
    return {"support": support, "resistance": resistance,
            "in_support": in_support, "in_resistance": in_resistance,
            "range_hi": rng_hi, "range_lo": rng_lo, "pos": round(pos, 1), "area": area}


def _round_zone(z: dict | None) -> dict | None:
    return z and {**z, "lo": round(z["lo"], 2), "hi": round(z["hi"], 2)}


def scan_zones(candles: pd.DataFrame, sectors: dict, previous: dict | None = None) -> dict:
    """Zone table for the whole universe, ready to be written as docs/zones.json.

    `previous` is the last published payload; it supplies the date each stock entered
    support / discount. With no earlier scan the entry date is unknown (null), so the
    first run doesn't mark everything as new.
    """
    prior = {r["symbol"]: r for r in (previous or {}).get("rows", [])}
    as_of = str(candles["date"].max())
    cutoff = pd.Timestamp(as_of) - pd.Timedelta(days=STALE_DAYS)
    rows = []
    for sym, g in candles.groupby("symbol", sort=True):
        g = g.sort_values("date")
        if pd.Timestamp(g["date"].iloc[-1]) < cutoff:
            continue
        a = analyze(g["high"], g["low"], g["close"])
        if a is None:
            continue
        for key in ("support", "resistance"):
            a[key] = _round_zone(a[key])
        a["range_hi"], a["range_lo"] = round(a["range_hi"], 2), round(a["range_lo"], 2)

        old = prior.get(sym)

        def since(active: bool, was_active, field: str):
            if not active or not prior:
                return None
            return old.get(field) if old and was_active(old) else as_of

        close = g["close"].to_numpy(float)
        row = {"symbol": sym, "sector": sectors.get(sym, "Unknown"),
               "close": round(float(close[-1]), 2),
               "chg": round((close[-1] / close[-2] - 1) * 100, 2), **a,
               "support_since": since(a["in_support"], lambda o: o["in_support"],
                                      "support_since"),
               "discount_since": since(a["area"] == "Discount",
                                       lambda o: o["area"] == "Discount",
                                       "discount_since")}
        # only stocks at a zone get a mini chart, which keeps the daily file small
        if a["in_support"] or a["in_resistance"]:
            t = g.tail(CHART_BARS)
            row["bars"] = t[["open", "high", "low", "close"]].round(1).to_numpy().tolist()
            row["from"], row["to"] = str(t["date"].iloc[0]), str(t["date"].iloc[-1])
        rows.append(row)
    return {"as_of": as_of, "rows": rows}


# ---------------- self-test ----------------
def _path(*points, step: int = 10):
    """Zig-zag price path through the given turning points."""
    c = np.concatenate([np.linspace(a, b, step, endpoint=False)
                        for a, b in zip(points, points[1:])] + [[points[-1]]])
    return c + 0.5, c - 0.5, c


def _self_test() -> None:
    # floor at 100 tested repeatedly, ceiling at 120; price back on the floor
    a = analyze(*_path(110, 120, 100, 120, 100, 120, 100, 120, 100, 120, 100.3))
    assert a["in_support"] and not a["in_resistance"] and a["area"] == "Discount", a
    assert a["support"]["touches"] >= MIN_TOUCHES and a["support"]["lo"] < 100 < a["support"]["hi"], a

    # same range, price pushed up into the ceiling
    a = analyze(*_path(110, 100, 120, 100, 120, 100, 120, 100, 120, 100, 120, 100, 119.7))
    assert a["in_resistance"] and not a["in_support"] and a["area"] == "Premium", a

    # mid-range: at neither, equilibrium, both zones still reported
    a = analyze(*_path(110, 120, 100, 120, 100, 120, 100, 120, 100, 110))
    assert not a["in_support"] and not a["in_resistance"], a
    assert a["area"] == "Equilibrium" and a["support"] and a["resistance"], a

    # floor broken: 100 must no longer be called support
    a = analyze(*_path(110, 120, 100, 120, 100, 120, 100, 120, 100, 120, 90))
    assert not a["in_support"] and a["resistance"]["lo"] > 95, a

    # floor only just broken: neither at support nor a test of resistance
    a = analyze(*_path(110, 120, 100, 120, 100, 120, 100, 120, 100, 120, 98.5))
    assert not a["in_support"] and not a["in_resistance"], a

    # a straight trend has no repeated turning points, so no zones
    assert find_zones(*_path(100, 200, step=100)) == []
    # too little history
    assert analyze(*_path(100, 110, 100)) is None

    # entry dates: unknown on the first scan, then new, then carried forward
    def frame(points, end):
        h, l, c = _path(*points)
        d = pd.bdate_range(end=end, periods=len(c)).strftime("%Y-%m-%d")
        return pd.DataFrame({"date": d, "symbol": "X", "open": c, "high": h,
                             "low": l, "close": c, "volume": 1})
    floor = (110, 120, 100, 120, 100, 120, 100, 120, 100, 120, 100.3)
    middle = (110, 120, 100, 120, 100, 120, 100, 120, 100, 110)
    first = scan_zones(frame(floor, "2026-01-05"), {})
    assert first["rows"][0]["support_since"] is None
    mid = scan_zones(frame(middle, "2026-01-05"), {})
    new = scan_zones(frame(floor, "2026-01-06"), {}, mid)
    assert new["rows"][0]["support_since"] == "2026-01-06"
    again = scan_zones(frame(floor, "2026-01-07"), {}, new)
    assert again["rows"][0]["support_since"] == "2026-01-06"
    print("zones self-test: all passed")


if __name__ == "__main__":
    _self_test()
