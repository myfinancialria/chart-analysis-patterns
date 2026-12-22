"""
NSE Bhavcopy MCP data source for the chart-pattern scanner.

Talks to the "Nseindia MCP" server over MCP's Streamable-HTTP transport
(JSON-RPC 2.0 over POST, replies as JSON or SSE) using only `requests`, and
returns daily OHLCV in the same long format scan.py already uses:

    date, symbol, open, high, low, close, volume

Why: Fyers' Standard plan caps an app at 5,000 API requests/day; the scan was
hitting that cap (error -360) and failing every run from 2026-12-09. The MCP
serves NSE bhavcopy straight from an in-memory cache, so there is no token,
no login, and no daily request quota to manage.

Config (env / .env / GitHub secret):
    NSE_MCP_URL        MCP endpoint; defaults to NSE's public bhavcopy server
                       https://mcp.nseindia.in/bhavcopy/cm/mcp (no auth needed)
    NSE_MCP_TOKEN      optional bearer token, if the server ever needs one
    NSE_MCP_WORKERS    parallel symbol fetches (default 2)
    NSE_MCP_RATE       max requests per second across all workers (default 3)

Bhavcopy prices are UNADJUSTED for splits/bonuses. A split would look like a
50% crash and wreck trendline fits, so `adjust_for_corporate_actions` back-
adjusts each series using the exchange's own prevClose field (NSE adjusts
prevClose on the ex-date, so prevClose[t] / close[t-1] is the CA factor).
"""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

import pandas as pd
import requests

PROTOCOL_VERSION = "2025-06-18"
HISTORY_TOOL = "get_stock_history"
MAX_MONTHS_PER_CALL = 3          # server cap per get_stock_history call
DEFAULT_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"   # NSE's official public MCP
CA_THRESHOLD = 0.03              # >3% gap between prevClose and last close = corporate action


class McpError(RuntimeError):
    pass


class McpClient:
    """Minimal MCP Streamable-HTTP client (initialize + tools/call)."""

    def __init__(self, url: str, token: str | None = None, timeout: float = 60):
        self.url = url
        self.timeout = timeout
        self.session_id: str | None = None
        self._id = 0
        self.http = requests.Session()
        self.http.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "chart-analysis-patterns/1.0",
        })
        if token:
            self.http.headers["Authorization"] = f"Bearer {token}"
        self._initialize()

    # -- transport --------------------------------------------------------
    def _post(self, payload: dict, expect_reply: bool = True):
        headers = {}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        r = self.http.post(self.url, json=payload, headers=headers,
                           timeout=self.timeout, stream=True)
        sid = r.headers.get("Mcp-Session-Id")
        if sid:
            self.session_id = sid
        if r.status_code >= 400:
            raise McpError(f"HTTP {r.status_code} from MCP: {r.text[:300]}")
        if not expect_reply:
            r.close()
            return None

        ctype = r.headers.get("Content-Type", "")
        if "text/event-stream" in ctype:
            return self._read_sse(r, payload.get("id"))
        body = r.json()
        return self._unwrap(body)

    def _read_sse(self, r: requests.Response, want_id):
        data_lines: list[str] = []
        for raw in r.iter_lines(decode_unicode=True):
            if raw is None:
                continue
            line = raw.rstrip("\r")
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                msg = json.loads("\n".join(data_lines))
                data_lines = []
                if isinstance(msg, dict) and msg.get("id") == want_id:
                    r.close()
                    return self._unwrap(msg)
        if data_lines:
            msg = json.loads("\n".join(data_lines))
            if msg.get("id") == want_id:
                return self._unwrap(msg)
        raise McpError("MCP stream ended without a reply")

    @staticmethod
    def _unwrap(msg: dict):
        if "error" in msg:
            raise McpError(f"MCP error: {msg['error']}")
        return msg.get("result")

    def _rpc(self, method: str, params: dict | None = None):
        self._id += 1
        return self._post({"jsonrpc": "2.0", "id": self._id, "method": method,
                           "params": params or {}})

    def _initialize(self):
        self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "chart-analysis-patterns", "version": "1.0"},
        })
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"},
                   expect_reply=False)

    # -- tools --------------------------------------------------------------
    def call_tool(self, name: str, arguments: dict) -> dict:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments}) or {}
        if res.get("structuredContent"):
            payload = res["structuredContent"]
        else:
            texts = [c.get("text", "") for c in res.get("content", [])
                     if c.get("type") == "text"]
            text = "\n".join(texts).strip()
            try:
                payload = json.loads(text) if text else {}
            except json.JSONDecodeError:
                payload = {"_text": text}
        if res.get("isError"):
            raise McpError(f"{name} failed: {payload}")
        return payload


# ---------------------------------------------------------------------------
_local = threading.local()


class _Throttle:
    """Shared pacing for all workers. NSE's CDN (Akamai) answers 403/429 when a
    client bursts; on a block every worker pauses, then the rate is halved."""

    def __init__(self, rate: float):
        self.interval = 1.0 / max(rate, 0.1)
        self.next_at = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_at)
            self.next_at = start + self.interval
        if start > now:
            time.sleep(start - now)

    def blocked(self, cooldown: float):
        with self.lock:
            self.interval = min(self.interval * 2, 5.0)
            self.next_at = max(self.next_at, time.monotonic() + cooldown)
        print(f"  NSE CDN blocked a request — pausing {cooldown:.0f}s, "
              f"slowing to {1 / self.interval:.1f} req/s")


_throttle = _Throttle(float(os.getenv("NSE_MCP_RATE", "3")))


def _is_block(exc: Exception) -> bool:
    return isinstance(exc, McpError) and ("HTTP 403" in str(exc) or "HTTP 429" in str(exc))


def _client() -> McpClient:
    c = getattr(_local, "client", None)
    if c is None:
        url = os.getenv("NSE_MCP_URL", "").strip() or DEFAULT_URL
        c = McpClient(url, os.getenv("NSE_MCP_TOKEN") or None)
        _local.client = c
    return c


def _call(name: str, args: dict, retries: int = 5) -> dict:
    for attempt in range(1, retries + 1):
        _throttle.wait()
        try:
            return _client().call_tool(name, args)
        except (requests.RequestException, McpError) as exc:
            if attempt == retries:
                raise
            if _is_block(exc):
                _throttle.blocked(30 * attempt)
            elif isinstance(exc, McpError) and "failed:" in str(exc):
                raise  # the tool itself said no (e.g. unknown symbol) — don't retry
            else:
                time.sleep(2 * attempt)
            # session may have expired or been dropped — rebuild the client
            _local.client = None
    return {}


def fetch_symbol(sym: str, start: date, end: date) -> pd.DataFrame | None:
    """All daily bars for one symbol between start and end (inclusive)."""
    months_needed = max(1, math.ceil((end - start).days / 30.4))
    end_arg = "today" if end >= date.today() else end.isoformat()
    rows: list[dict] = []
    fetched = 0
    while fetched < months_needed:
        chunk = min(MAX_MONTHS_PER_CALL, months_needed - fetched)
        resp = _call(HISTORY_TOOL, {"symbol": sym, "months": chunk, "endDate": end_arg})
        data = resp.get("data") or []
        if not data:
            break
        rows.extend(d for d in data if d.get("series", "EQ") in ("EQ", "BE", "BZ", "RR", "IV"))
        fetched += chunk
        nxt = resp.get("next_end_date")
        if not nxt or nxt < start.isoformat():
            break
        end_arg = nxt
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df = df[["date", "open", "high", "low", "close", "volume", "prevClose"]]
    df = (df.drop_duplicates("date").sort_values("date").reset_index(drop=True))
    df = df[df["date"] >= start.isoformat()].reset_index(drop=True)
    df = adjust_for_corporate_actions(df)
    df.insert(1, "symbol", sym)
    return df[["date", "symbol", "open", "high", "low", "close", "volume"]]


def adjust_for_corporate_actions(df: pd.DataFrame) -> pd.DataFrame:
    """Back-adjust splits/bonuses using NSE's ex-date-adjusted prevClose."""
    if df.empty or "prevClose" not in df:
        return df
    df = df.copy()
    prev_close = df["close"].shift(1)
    ratio = (df["prevClose"] / prev_close).where(prev_close > 0)
    is_ca = (ratio - 1).abs() > CA_THRESHOLD
    if not is_ca.any():
        return df
    # cumulative factor applied to every bar BEFORE each ex-date
    factor = pd.Series(1.0, index=df.index)
    for i in df.index[is_ca.fillna(False)]:
        factor.loc[:i - 1] *= ratio.loc[i]
    for col in ("open", "high", "low", "close"):
        df[col] = df[col] * factor
    df["volume"] = (df["volume"] / factor).round().astype("int64")
    return df


def fetch_history(symbols: list[str], days: int) -> pd.DataFrame:
    """Same contract as scan.fetch_history (Fyers): long-format OHLCV."""
    end_dt = date.today()
    start_dt = end_dt - timedelta(days=days)
    workers = int(os.getenv("NSE_MCP_WORKERS", "2"))
    symbols = [s for s in symbols if "DUMMY" not in s.upper()]

    # fail fast with a clear message if the endpoint is wrong
    try:
        _client()
    except Exception as exc:
        sys.exit(f"Could not connect to NSE MCP at "
                 f"{os.getenv('NSE_MCP_URL') or DEFAULT_URL!r}: {exc}")

    def run_pass(syms: list[str], label: str, n_workers: int):
        got, bad, why = [], [], []
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = {pool.submit(fetch_symbol, s, start_dt, end_dt): s for s in syms}
            for i, fut in enumerate(as_completed(futs), 1):
                sym = futs[fut]
                try:
                    df = fut.result()
                    if df is None or df.empty:
                        bad.append(sym)
                        if len(why) < 5:
                            why.append(f"{sym}: no data")
                    else:
                        got.append(df)
                except Exception as exc:
                    bad.append(sym)
                    if len(why) < 5:
                        why.append(f"{sym}: {type(exc).__name__}: {str(exc)[:120]}")
                if i % 50 == 0:
                    print(f"  {label}: {i}/{len(syms)}")
        return got, bad, why

    frames, failed, reasons = run_pass(symbols, "NSE MCP", workers)
    if failed:
        print(f"  retrying {len(failed)} symbols one at a time after a 60s pause…")
        time.sleep(60)
        more, failed, reasons = run_pass(failed, "retry", 1)
        frames += more

    if reasons:
        print(f"  sample failures: {' | '.join(reasons)}")
    if failed:
        print(f"  {len(failed)} symbols had no data: {', '.join(failed[:10])}"
              f"{' …' if len(failed) > 10 else ''}")
    if not frames:
        sys.exit("No history fetched from NSE MCP — check NSE_MCP_URL / server status.")
    return pd.concat(frames, ignore_index=True)


INDEX_TOOL = "get_index_history"


def fetch_index(name: str, months: int = 12) -> pd.DataFrame | None:
    """Daily OHLCV for one NSE index (official name, case-insensitive)."""
    resp = _call(INDEX_TOOL, {"indexName": name, "months": months, "endDate": "today"})
    if resp.get("error") and resp.get("similar_indices"):
        resp = _call(INDEX_TOOL, {"indexName": resp["similar_indices"][0],
                                  "months": months, "endDate": "today"})
    data = resp.get("data") or []
    if not data:
        return None
    df = pd.DataFrame(data)
    keep = [k for k in ("date", "open", "high", "low", "close", "volume") if k in df]
    df = df[keep].copy()
    df.insert(0, "index", name)
    return df


def fetch_index_history(names: list[str], months: int = 12) -> pd.DataFrame:
    """Long-format history for many indices; missing ones are skipped with a note."""
    frames, missing = [], []
    workers = int(os.getenv("NSE_MCP_WORKERS", "2"))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(fetch_index, n, months): n for n in names}
        for fut in as_completed(futs):
            try:
                df = fut.result()
            except Exception:
                df = None
            if df is None or df.empty:
                missing.append(futs[fut])
            else:
                frames.append(df)
    if missing:
        print(f"  {len(missing)} indices unavailable: {', '.join(sorted(missing)[:8])}")
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


if __name__ == "__main__":  # quick connectivity check: python nse_mcp.py RELIANCE
    from dotenv import load_dotenv
    load_dotenv()
    sym = sys.argv[1] if len(sys.argv) > 1 else "RELIANCE"
    out = fetch_history([sym], 365)
    print(out.tail(5).to_string(index=False))
    print(f"{len(out)} bars, {out['date'].min()} → {out['date'].max()}")
