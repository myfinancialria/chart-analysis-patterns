"""
Reversal & trend-structure patterns, complementing detect.py (two-rail patterns)
and breakouts.py (single lines):

  * Inverse head & shoulders (bullish)   /  Head & shoulders (bearish)
  * Double bottom "W"         (bullish)   /  Double top "M"   (bearish)
  * Cup & handle              (bullish)
  * Higher highs & higher lows (bullish structure) / Lower highs & lower lows (bearish)

Every detector works on swing pivots (detect.find_pivots) and returns plain dicts in
the same schema as breakouts.py, so rows merge into the scan table. Extra keys:
    pts      JSON list of [bar, price] key points (bar index inside the row's window)
    tl_slope / tl_intercept   neckline / rim line in window coordinates (for charts)

States:  Forming  – shape complete, price still inside, no trigger yet
         Breakout / Breakdown – neckline/rim crossed within BREAK_BARS bars

Pure module — no IO. Run `python reversal.py` for the synthetic self-test.
"""
from __future__ import annotations

import json
import numpy as np

from detect import find_pivots, _atr

BREAK_BARS = 6          # a trigger older than this is stale (not reported)
MAX_LOOKBACK = 160      # bars examined for the larger formations
PIVOT_K = 4             # swing strength for shape pivots


def _blank() -> dict:
    return {"res_level": np.nan, "sup_level": np.nan,
            "tl_slope": np.nan, "tl_intercept": np.nan,
            "vol_contraction": np.nan, "vol_surge": np.nan,
            "upper_now": np.nan, "lower_now": np.nan,
            "pct_to_upper": np.nan, "pct_to_lower": np.nan, "pts": None}


def _clip(x: float) -> float:
    return float(max(0.0, min(1.0, x)))


def _vmean(v, a: int, b: int) -> float:
    if v is None:
        return float("nan")
    seg = v[max(0, a):max(a + 1, b)]
    return float(seg.mean()) if len(seg) else float("nan")


def _first_cross(close: np.ndarray, line: np.ndarray, start: int, above: bool) -> int | None:
    """First bar >= start where close crosses the line (above=True: closes above)."""
    for j in range(max(start, 1), len(close)):
        if above and close[j] > line[j] and close[j - 1] <= line[j - 1]:
            return j
        if not above and close[j] < line[j] and close[j - 1] >= line[j - 1]:
            return j
    # already on the far side since start (gap through it)
    if start < len(close) and ((above and close[start] > line[start]) or
                               (not above and close[start] < line[start])):
        return start
    return None


def _trigger(close, vol, line, after: int, bullish: bool, base_a: int, base_b: int):
    """Decide Forming / Breakout(down) / stale for a pattern whose trigger line is
    `line` (array over the window) and whose shape completed at bar `after`.
    Returns (state, vol_surge) or None when the move is stale or invalidated."""
    n = len(close)
    last = close[-1]
    beyond = last > line[-1] if bullish else last < line[-1]
    if not beyond:
        return "Forming", float("nan")
    j = _first_cross(close, line, after + 1, above=bullish)
    if j is None or n - 1 - j > BREAK_BARS:
        return None                      # crossed long ago — no longer a fresh signal
    base = _vmean(vol, base_a, base_b)
    brk = _vmean(vol, j, n)
    surge = round(brk / base, 2) if base and base > 0 and not np.isnan(base) else float("nan")
    return ("Breakout" if bullish else "Breakdown"), surge


def _prior_trend(close: np.ndarray, at: int, down: bool, lookback: int = 30) -> float:
    """0..1 score for the move INTO the pattern (a reversal needs a trend to reverse)."""
    a = max(0, at - lookback)
    if at - a < 5:
        return 0.0
    chg = (close[at] - close[a]) / close[a]
    return _clip((-chg if down else chg) / 0.12)


def zigzag(high: np.ndarray, low: np.ndarray, pct: float) -> list[tuple[int, float, int]]:
    """Alternating swing points (bar, price, +1 high / -1 low). A new swing is only
    confirmed once price reverses by `pct` (fraction) from the running extreme, so
    small wiggles are ignored — the swings a person would mark by eye."""
    n = len(high)
    if n < 3:
        return []
    piv: list[tuple[int, float, int]] = []
    trend = 0
    hi_i, lo_i = 0, 0
    for i in range(1, n):
        if high[i] > high[hi_i]:
            hi_i = i
        if low[i] < low[lo_i]:
            lo_i = i
        if trend >= 0 and low[i] < high[hi_i] * (1 - pct) and hi_i >= (piv[-1][0] if piv else 0):
            if trend == 1 or not piv:
                piv.append((hi_i, float(high[hi_i]), 1))
            trend, lo_i = -1, i
        elif trend <= 0 and high[i] > low[lo_i] * (1 + pct) and lo_i >= (piv[-1][0] if piv else 0):
            if trend == -1 or not piv:
                piv.append((lo_i, float(low[lo_i]), -1))
            trend, hi_i = 1, i
    # the still-running swing extreme counts as a provisional pivot
    if trend == 1:
        piv.append((hi_i, float(high[hi_i]), 1))
    elif trend == -1:
        piv.append((lo_i, float(low[lo_i]), -1))
    # enforce alternation (keep the more extreme of any same-type neighbours)
    clean: list[tuple[int, float, int]] = []
    for p in piv:
        if clean and clean[-1][2] == p[2]:
            if (p[2] == 1 and p[1] > clean[-1][1]) or (p[2] == -1 and p[1] < clean[-1][1]):
                clean[-1] = p
        else:
            clean.append(p)
    return clean


def _swing_pct(h, l, c) -> float:
    return float(max(0.03, 2.5 * _atr(h, l, c) / c[-1]))


def _pts(points, offset: int) -> str:
    return json.dumps([[int(i - offset), round(float(p), 2)] for i, p in points])


# ---------------- head & shoulders (inverse and regular) ----------------
def _confirmed(zz, k: int, c: np.ndarray, pct: float) -> bool:
    """The k-th zigzag point is a finished swing: either a later swing exists or price
    has already moved away from it by half the swing threshold."""
    if k < len(zz) - 1:
        return True
    i, price, typ = zz[k]
    return (c[-1] > price * (1 + pct / 2)) if typ == -1 else (c[-1] < price * (1 - pct / 2))


def scan_head_shoulders(high, low, close, volume=None) -> list[dict]:
    n = min(MAX_LOOKBACK, len(close))
    h, l, c = high[-n:], low[-n:], close[-n:]
    v = volume[-n:] if volume is not None else None
    atr = _atr(h, l, c)
    pct = _swing_pct(h, l, c)
    zz = zigzag(h, l, pct)
    x = np.arange(n)
    out = []
    for inverse in (True, False):
        want = (-1, 1, -1, 1, -1) if inverse else (1, -1, 1, -1, 1)
        best = None
        for k in range(len(zz) - 5, -1, -1):
            seq = zz[k:k + 5]
            if tuple(p[2] for p in seq) != want:
                continue
            (a, sa, _), (p1, y1, _), (b, sb, _), (p2, y2, _), (d, sd, _) = seq
            if not _confirmed(zz, k + 4, c, pct):
                continue
            if inverse and not (sb < sa and sb < sd):
                continue
            if not inverse and not (sb > sa and sb > sd):
                continue
            span = d - a
            if span < 15 or span > 140 or n - 1 - d > 50:
                continue
            ratio = (d - b) / max(1, b - a)
            if not 0.4 <= ratio <= 2.5:
                continue
            shoulder = (sa + sd) / 2
            depth = abs(shoulder - sb)
            if depth < max(1.5 * atr, 0.03 * shoulder):
                continue
            asym = abs(sa - sd) / depth
            if asym > 0.6:
                continue
            slope = (y2 - y1) / (p2 - p1)
            icpt = y1 - slope * p1
            steep = abs(slope) / c.mean() * 100
            if steep > 0.35:
                continue
            neck = slope * x + icpt
            last = c[-1]
            if (inverse and last < sd) or (not inverse and last > sd):
                continue                      # right shoulder taken out: pattern failed
            trig = _trigger(c, v, neck, d, bullish=inverse, base_a=a, base_b=d + 1)
            if trig is None:
                continue
            state, surge = trig
            if _prior_trend(c, a, down=inverse) < 0.3:
                continue                      # nothing to reverse
            right_vol, left_vol = _vmean(v, b, d + 1), _vmean(v, max(0, a - 5), b)
            ok_v = left_vol and not np.isnan(left_vol)
            vq = _clip(1.5 - right_vol / left_vol) if ok_v else 0.5
            conf = round(0.25 * (1 - asym / 0.6) + 0.20 * _clip(depth / (4 * atr))
                         + 0.15 * _clip(1 - abs(np.log(ratio)) / 0.9)
                         + 0.20 * _prior_trend(c, a, down=inverse)
                         + 0.10 * (1 - _clip(steep / 0.35)) + 0.10 * vq, 3)
            start = max(0, a - 10)
            row = {**_blank(), "category": "Reversal",
                   "name": "Inverse head & shoulders" if inverse else "Head & shoulders",
                   "bias": "Bullish" if inverse else "Bearish", "state": state,
                   "confidence": conf, "window": n - start, "close": round(float(last), 2),
                   "tl_slope": float(slope), "tl_intercept": float(icpt + slope * start),
                   "vol_surge": surge,
                   "vol_contraction": round(right_vol / left_vol, 2) if ok_v else np.nan,
                   "pts": _pts([(a, sa), (p1, y1), (b, sb), (p2, y2), (d, sd), (n - 1, last)], start),
                   "_span": (n - 1 - a, n - 1 - d), "_rank": 3}
            if inverse:
                row["upper_now"] = round(float(neck[-1]), 2)
                row["pct_to_upper"] = round((neck[-1] - last) / last * 100, 2)
            else:
                row["lower_now"] = round(float(neck[-1]), 2)
                row["pct_to_lower"] = round((last - neck[-1]) / last * 100, 2)
            if best is None or conf > best["confidence"]:
                best = row
        if best:
            out.append(best)
    return out


# ---------------- double bottom (W) / double top (M) ----------------
def scan_double(high, low, close, volume=None) -> list[dict]:
    n = min(MAX_LOOKBACK, len(close))
    h, l, c = high[-n:], low[-n:], close[-n:]
    v = volume[-n:] if volume is not None else None
    atr = _atr(h, l, c)
    pct = _swing_pct(h, l, c)
    zz = zigzag(h, l, pct)
    out = []
    for bottom in (True, False):
        want = (-1, 1, -1) if bottom else (1, -1, 1)
        best = None
        for k in range(len(zz) - 3, -1, -1):
            seq = zz[k:k + 3]
            if tuple(p[2] for p in seq) != want:
                continue
            (a, sa, _), (p, neck_lvl, _), (d, sd, _) = seq
            if not _confirmed(zz, k + 2, c, pct):
                continue
            # a real W starts from above its neckline (an M from below it); otherwise the
            # "W" is just the shoulders of a larger formation
            if k == 0:
                continue
            pre = zz[k - 1][1]
            if (bottom and pre <= neck_lvl) or (not bottom and pre >= neck_lvl):
                continue
            gap = d - a
            if gap < 10 or gap > 120 or n - 1 - d > 50:
                continue
            lvl = (sa + sd) / 2
            diff = abs(sa - sd) / lvl
            if diff > 0.035:
                continue
            height = abs(neck_lvl - lvl)
            if height < max(2 * atr, 0.05 * lvl):
                continue
            last = c[-1]
            if (bottom and last < min(sa, sd) - 0.3 * atr) or \
               (not bottom and last > max(sa, sd) + 0.3 * atr):
                continue
            neck = np.full(n, neck_lvl)
            trig = _trigger(c, v, neck, d, bullish=bottom, base_a=a, base_b=d + 1)
            if trig is None:
                continue
            state, surge = trig
            if _prior_trend(c, a, down=bottom) < 0.3:
                continue                      # nothing to reverse
            # second touch on lighter volume = selling (buying) exhausted
            v1, v2 = _vmean(v, a - 2, a + 3), _vmean(v, d - 2, d + 3)
            ok_v = v1 and not np.isnan(v1)
            vq = _clip(1.4 - v2 / v1) if ok_v else 0.5
            conf = round(0.30 * (1 - diff / 0.035) + 0.25 * _clip(height / (5 * atr))
                         + 0.20 * _prior_trend(c, a, down=bottom)
                         + 0.15 * vq + 0.10 * _clip(gap / 40), 3)
            start = max(0, a - 10)
            row = {**_blank(), "category": "Reversal",
                   "name": "Double bottom (W)" if bottom else "Double top (M)",
                   "bias": "Bullish" if bottom else "Bearish", "state": state,
                   "confidence": conf, "window": n - start,
                   "close": round(float(last), 2), "vol_surge": surge,
                   "vol_contraction": round(v2 / v1, 2) if ok_v else np.nan,
                   "pts": _pts([(a, sa), (p, neck_lvl), (d, sd), (n - 1, last)], start),
                   "_span": (n - 1 - a, n - 1 - d), "_rank": 1}
            if bottom:
                row.update(res_level=round(neck_lvl, 2), upper_now=round(neck_lvl, 2),
                           pct_to_upper=round((neck_lvl - last) / last * 100, 2))
            else:
                row.update(sup_level=round(neck_lvl, 2), lower_now=round(neck_lvl, 2),
                           pct_to_lower=round((last - neck_lvl) / last * 100, 2))
            if best is None or conf > best["confidence"]:
                best = row
        if best:
            out.append(best)
    return out


# ---------------- cup & handle ----------------
def scan_cup_handle(high, low, close, volume=None) -> list[dict]:
    n = min(MAX_LOOKBACK + 40, len(close))
    h, l, c = high[-n:], low[-n:], close[-n:]
    v = volume[-n:] if volume is not None else None
    best = None
    for i in find_pivots(h, PIVOT_K, hi=True):
        if not 30 <= n - 1 - i <= 180:
            continue
        rim_l = h[i]
        seg_after = l[i:]
        b = i + int(np.argmin(seg_after[: max(2, len(seg_after) - 3)]))
        depth = (rim_l - l[b]) / rim_l
        if not 0.10 <= depth <= 0.40:
            continue
        if b - i < 8:
            continue
        r = b + int(np.argmax(h[b:]))
        if n - 1 - r < 3:
            # the high is today's breakout bar — the right rim is the high before it
            r = b + int(np.argmax(h[b:n - BREAK_BARS])) if n - BREAK_BARS > b + 1 else r
        if r <= b + 8:
            continue
        rim_r = h[r]
        if not rim_l * 0.92 <= rim_r <= rim_l * 1.05:
            continue
        cup_len = r - i
        if not 25 <= cup_len <= 150:
            continue
        centre = (b - i) / cup_len
        if not 0.25 <= centre <= 0.75:
            continue
        # U not V: enough time spent near the bottom of the cup
        lo_band = l[b] + 0.35 * (min(rim_l, rim_r) - l[b])
        round_q = float(np.mean(c[i:r + 1] <= lo_band))
        if round_q < 0.15:
            continue
        hb = n - 1 - r                      # handle length so far
        if hb < 3 or hb > 35:
            continue
        handle_low = float(l[r + 1:].min())
        rim = max(rim_l, rim_r)
        cup_h = rim - l[b]
        h_depth = (rim_r - handle_low) / cup_h
        if h_depth > 0.5 or handle_low < l[b] + 0.5 * cup_h:
            continue                         # handle too deep: not a handle
        rim_line = np.full(n, rim)
        trig = _trigger(c, v, rim_line, r, bullish=True, base_a=i, base_b=r + 1)
        if trig is None:
            continue
        state, surge = trig
        cup_vol, handle_vol = _vmean(v, i, r + 1), _vmean(v, r + 1, n)
        vc = round(handle_vol / cup_vol, 2) if cup_vol and not np.isnan(cup_vol) else np.nan
        vq = _clip(1.3 - vc) if not np.isnan(vc) else 0.5
        conf = round(0.25 * _clip(round_q / 0.35) + 0.20 * (1 - abs(centre - 0.5) / 0.25)
                     + 0.20 * (1 - abs(rim_r - rim_l) / (0.08 * rim_l))
                     + 0.15 * (1 - h_depth / 0.5) + 0.20 * vq, 3)
        last = c[-1]
        start = max(0, i - 10)
        row = {**_blank(), "category": "Reversal", "name": "Cup & handle",
               "bias": "Bullish", "state": state, "confidence": conf,
               "window": n - start, "close": round(float(last), 2),
               "res_level": round(float(rim), 2), "upper_now": round(float(rim), 2),
               "pct_to_upper": round((rim - last) / last * 100, 2),
               "vol_surge": surge, "vol_contraction": vc,
               "pts": _pts([(i, rim_l), (b, l[b]), (r, rim_r),
                            (r + 1 + int(np.argmin(l[r + 1:])), handle_low), (n - 1, last)], start),
               "_span": (n - 1 - i, n - 1 - r), "_rank": 2}
        if best is None or conf > best["confidence"]:
            best = row
    return [best] if best else []


# ---------------- higher highs / higher lows (and the bearish mirror) ----------------
def scan_structure(high, low, close, volume=None) -> list[dict]:
    n = min(130, len(close))
    h, l, c = high[-n:], low[-n:], close[-n:]
    v = volume[-n:] if volume is not None else None
    hi_p = find_pivots(h, 5, hi=True)
    lo_p = find_pivots(l, 5, hi=False)
    if len(hi_p) < 3 or len(lo_p) < 3:
        return []
    H, L = hi_p[-3:], lo_p[-3:]
    hv, lv = h[H], l[L]
    last = c[-1]
    out = []
    step = 0.01
    up = all(hv[k + 1] > hv[k] * (1 + step) for k in range(2)) and \
        all(lv[k + 1] > lv[k] * (1 + step) for k in range(2))
    dn = all(hv[k + 1] < hv[k] * (1 - step) for k in range(2)) and \
        all(lv[k + 1] < lv[k] * (1 - step) for k in range(2))
    recent = n - 1 - max(H[-1], L[-1]) <= 25
    if not recent or not (up or dn):
        return []
    # accumulation proxy: volume on down days vs up days (< 1 = buyers in control)
    vc = np.nan
    if v is not None:
        chg = np.diff(c)
        vv = v[1:]
        upv, dnv = vv[chg > 0], vv[chg < 0]
        if len(upv) and len(dnv) and upv.mean() > 0:
            vc = round(float(dnv.mean() / upv.mean()), 2)
            if dn:
                vc = round(float(upv.mean() / dnv.mean()), 2) if dnv.mean() > 0 else np.nan
    # support/resistance line through the last swing lows (uptrend) / highs (downtrend)
    xs, ys = (np.array(L, float), lv) if up else (np.array(H, float), hv)
    slope, icpt = np.polyfit(xs, ys, 1)
    line_now = slope * (n - 1) + icpt
    # structure breaks if price closes through the latest swing low/high
    if up and last < lv[-1]:
        return []
    if dn and last > hv[-1]:
        return []
    # new higher high / lower low just printed = continuation trigger
    state, surge = "Forming", np.nan
    ref = hv[-1] if up else lv[-1]
    ref_i = H[-1] if up else L[-1]
    line = np.full(n, ref)
    if (up and last > ref) or (dn and last < ref):
        trig = _trigger(c, v, line, ref_i, bullish=up, base_a=ref_i - 20, base_b=ref_i + 1)
        if trig is None:
            return []
        state, surge = trig
    steps_h = np.diff(hv) / hv[:-1]
    steps_l = np.diff(lv) / lv[:-1]
    regular = 1 - _clip(np.std(np.r_[steps_h, steps_l]) / (np.mean(np.abs(np.r_[steps_h, steps_l])) + 1e-9))
    vq = _clip(1.3 - vc) if not np.isnan(vc) else 0.5
    strength = _clip(np.mean(np.abs(np.r_[steps_h, steps_l])) / 0.06)
    conf = round(0.35 * strength + 0.25 * regular + 0.25 * vq + 0.15, 3)
    pivots = sorted([(i, h[i]) for i in H] + [(i, l[i]) for i in L])
    start = max(0, min(H[0], L[0]) - 8)
    row = {**_blank(), "category": "Structure",
           "name": "Higher highs & higher lows" if up else "Lower highs & lower lows",
           "bias": "Bullish" if up else "Bearish", "state": state, "confidence": conf,
           "window": n - start, "close": round(float(last), 2),
           "tl_slope": float(slope), "tl_intercept": float(icpt + slope * start),
           "vol_surge": surge, "vol_contraction": vc,
           "pts": _pts(pivots + [(n - 1, last)], start)}
    if up:
        row.update(lower_now=round(float(line_now), 2),
                   pct_to_lower=round((last - line_now) / last * 100, 2),
                   upper_now=round(float(ref), 2),
                   pct_to_upper=round((ref - last) / last * 100, 2))
    else:
        row.update(upper_now=round(float(line_now), 2),
                   pct_to_upper=round((line_now - last) / last * 100, 2),
                   lower_now=round(float(ref), 2),
                   pct_to_lower=round((last - ref) / last * 100, 2))
    out.append(row)
    return out


def scan_reversals(high, low, close, volume=None, min_conf: float = 0.45) -> list[dict]:
    """All reversal / structure signals for one symbol, confidence-filtered."""
    high, low, close = (np.asarray(a, float) for a in (high, low, close))
    volume = np.asarray(volume, float) if volume is not None else None
    if len(close) < 60:
        return []
    sigs = []
    for fn in (scan_head_shoulders, scan_double, scan_cup_handle, scan_structure):
        try:
            sigs += fn(high, low, close, volume)
        except (ValueError, IndexError, FloatingPointError):
            continue
    sigs = _dedupe(sigs)
    return [s for s in sigs if s["confidence"] >= min_conf]


def _dedupe(sigs: list[dict]) -> list[dict]:
    """Drop a simpler reversal (W/M) that overlaps a richer one (H&S, cup) in time —
    the same swings read two ways. Bars are counted back from the last bar."""
    keep = []
    for s in sigs:
        span = s.get("_span")
        clash = False
        if span:
            for o in sigs:
                os_ = o.get("_span")
                if o is s or not os_ or o.get("_rank", 0) <= s.get("_rank", 0):
                    continue
                lo, hi = max(min(span), min(os_)), min(max(span), max(os_))
                if hi - lo > 0.5 * (max(span) - min(span)):
                    clash = True
                    break
        if not clash:
            keep.append(s)
    for s in keep:
        s.pop("_span", None)
        s.pop("_rank", None)
    return keep


# ---------------- self-test ----------------
def _path(points, n, noise=0.004, seed=1):
    """Piecewise-linear price through (bar, price) points + mild noise -> h, l, c, v."""
    rng = np.random.default_rng(seed)
    xs, ys = zip(*points)
    c = np.interp(np.arange(n), xs, ys)
    c = c * (1 + rng.normal(0, noise, n))
    h = c * (1 + 0.006 + np.abs(rng.normal(0, 0.003, n)))
    l = c * (1 - 0.006 - np.abs(rng.normal(0, 0.003, n)))
    v = np.full(n, 1e6) * (1 + rng.uniform(-0.2, 0.2, n))
    return h, l, c, v


def _synth():
    n = 165
    cases = {
        "Inverse head & shoulders": [(0, 130), (60, 100), (80, 112), (100, 88), (120, 112),
                                     (140, 101), (n - 1, 109)],
        "Head & shoulders": [(0, 80), (60, 110), (80, 98), (100, 122), (120, 98),
                             (140, 109), (n - 1, 101)],
        "Double bottom (W)": [(0, 140), (80, 100), (110, 116), (140, 100.5), (n - 1, 110)],
        "Double top (M)": [(0, 70), (80, 110), (110, 94), (140, 109.5), (n - 1, 100)],
        "Cup & handle": [(0, 90), (40, 120), (70, 95), (85, 92), (105, 100), (140, 119),
                         (152, 112), (n - 1, 114)],
        "Higher highs & higher lows": [(0, 100), (30, 112), (50, 105), (80, 120), (100, 112),
                                       (125, 130), (140, 121), (158, 140), (n - 1, 135)],
        "Lower highs & lower lows": [(0, 140), (30, 126), (50, 133), (80, 118), (100, 126),
                                     (125, 108), (140, 117), (158, 99), (n - 1, 104)],
    }
    ok = 0
    print(f"{'expected':<28} {'detected (state, conf)':<50}")
    print("-" * 80)
    for expect, pts in cases.items():
        h, l, c, v = _path(pts, n)
        sigs = scan_reversals(h, l, c, v, min_conf=0.0)
        names = [f"{s['name']} ({s['state']}, {s['confidence']})" for s in sigs]
        good = any(s["name"] == expect for s in sigs)
        ok += good
        print(f"{expect:<28} {'; '.join(names) or '—'}  {'Y' if good else 'n'}")
    print("-" * 80)
    print(f"{ok}/{len(cases)} detected")
    return ok, len(cases)


if __name__ == "__main__":
    _synth()
