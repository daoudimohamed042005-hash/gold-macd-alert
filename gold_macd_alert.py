#!/usr/bin/env python3
"""Gold (15m) MACD cross alert -> Telegram + email + missed call.

Same maths as the CM_MacD_Ult_MTF Pine script:
  macd   = EMA(close, 12) - EMA(close, 26)
  signal = SMA(macd, 9)          (simple moving average, as in the script)
Buy  = MACD crosses above signal   (Pine: crossover)
Sell = MACD crosses below signal   (Pine: crossunder)
Free: Yahoo Finance chart data + Telegram Bot API, standard library only.
"""
import base64
import json
import os
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from zoneinfo import ZoneInfo

SYMBOL = os.environ.get("SYMBOL", "XAUUSD=X")      # spot gold (CFD); GC=F is futures
INTERVAL_SEC = 15 * 60
FAST, SLOW, SIGNAL = 12, 26, 9
LOOKBACK_CANDLES = 3                                # recheck last N closed candles
MAX_AGE_SEC = 20 * 60                               # alert only if the cross is newer than this
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
LOCAL_TZ = ZoneInfo("Africa/Algiers")


def fetch_candles(symbol):
    last_err = None
    for host in ("query1", "query2", "query1"):
        url = (
            f"https://{host}.finance.yahoo.com/v8/finance/chart/"
            + urllib.parse.quote(symbol)
            + "?interval=15m&range=10d"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
            res = data["chart"]["result"][0]
            stamps = res["timestamp"]
            closes = res["indicators"]["quote"][0]["close"]
            candles = [(t, c) for t, c in zip(stamps, closes) if c is not None]
            now = time.time()
            candles = [(t, c) for t, c in candles if t + INTERVAL_SEC <= now]
            if len(candles) < SLOW + SIGNAL + 5:
                raise RuntimeError(f"Not enough candles for {symbol}: {len(candles)}")
            return candles
        except Exception as e:  # try next host
            last_err = e
            print(f"fetch failed ({host}, {symbol}): {e!r}")
            time.sleep(2)
    raise last_err


def fetch_twelvedata(api_key):
    """Spot gold XAU/USD 15-minute candles from Twelve Data (free API key)."""
    url = (
        "https://api.twelvedata.com/time_series?symbol=XAU/USD&interval=15min"
        "&outputsize=300&order=ASC&timezone=UTC&apikey=" + urllib.parse.quote(api_key)
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    if data.get("status") == "error" or "values" not in data:
        raise RuntimeError(f"TwelveData: {data.get('message', data)}")
    candles = []
    for v in data["values"]:
        dt = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        candles.append((int(dt.timestamp()), float(v["close"])))
    candles.sort()
    now = time.time()
    candles = [(t, c) for t, c in candles if t + INTERVAL_SEC <= now]
    if len(candles) < SLOW + SIGNAL + 5:
        raise RuntimeError(f"TwelveData: not enough candles ({len(candles)})")
    return candles


def get_candles():
    """Spot gold (XAU/USD). Futures (GC=F) only if ALLOW_FUTURES=true."""
    errors = []
    api_key = os.environ.get("TWELVEDATA_API_KEY", "").strip()
    if api_key:
        try:
            return "XAU/USD (TwelveData)", fetch_twelvedata(api_key)
        except Exception as e:
            errors.append(str(e))
    symbols = [SYMBOL]
    if os.environ.get("ALLOW_FUTURES") == "true":
        symbols.append("GC=F")
    for sym in dict.fromkeys(symbols):
        try:
            return sym, fetch_candles(sym)
        except Exception as e:
            errors.append(f"{sym}: {e}")
    raise RuntimeError(" | ".join(errors))


def ema(values, n):
    k = 2.0 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def compute(closes):
    fast, slow = ema(closes, FAST), ema(closes, SLOW)
    macd = [a - b for a, b in zip(fast, slow)]
    signal = [None] * (SIGNAL - 1)
    for i in range(SIGNAL - 1, len(macd)):
        signal.append(sum(macd[i - SIGNAL + 1 : i + 1]) / SIGNAL)
    return macd, signal


def find_signals(candles, since_ts):
    """Return [(ts, 'buy'|'sell', close)] for crosses on the last closed candles."""
    closes = [c for _, c in candles]
    if len(closes)
