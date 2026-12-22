"""Corporate-action adjustment tests. No network: python test_nse_mcp.py"""
import pandas as pd

from nse_mcp import adjust_for_corporate_actions as adjust


def bars(*closes):
    return pd.DataFrame({"date": [f"2026-01-{i:02d}" for i in range(1, len(closes) + 1)],
                         "open": closes, "high": closes, "low": closes,
                         "close": closes, "volume": [100] * len(closes)}).astype(
                             {k: float for k in ("open", "high", "low", "close")})


def action(day, kind, factor=1.0, purpose=""):
    return {"exDate": f"2026-01-{day:02d}", "actionType": kind,
            "adjustmentFactor": factor, "purpose": purpose}


# 5-for-1 split: earlier prices scaled down, volume scaled up
out = adjust(bars(1000, 1000, 200, 210), [action(3, "SPLIT", 0.2)])
assert out["close"].tolist() == [200, 200, 200, 210] and out["volume"].iloc[0] == 500

# split and bonus on the same day multiply
out = adjust(bars(1000, 100, 100), [action(2, "SPLIT", 0.2), action(2, "BONUS", 0.5)])
assert out["close"].tolist() == [100, 100, 100]

# demerger has no official factor: use the opening gap
out = adjust(bars(100, 40, 41), [action(2, "OTHER", purpose="Demerger")])
assert out["close"].tolist() == [40, 40, 41]

# a real crash, a dividend, and a factor that contradicts the price: left alone
for acts in ([], [action(2, "DIVIDEND", purpose="Dividend - Rs 5")], [action(2, "SPLIT", 0.1)]):
    assert adjust(bars(100, 70, 70), acts)["close"].tolist() == [100, 70, 70]

print("nse_mcp self-test: all passed")
