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
import hashlib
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
CALL_START_HOUR, CALL_END_HOUR = 0, 7                # phone call only from 00:00 to 07:00 (Algiers time)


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
            candles = [(t, c) for t, c in candles if now >= t + INTERVAL_SEC]
            if SLOW + SIGNAL + 5 > len(candles):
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
    candles = [(t, c) for t, c in candles if now >= t + INTERVAL_SEC]
    if SLOW + SIGNAL + 5 > len(candles):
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
    if SLOW + SIGNAL + 5 > len(closes):
        raise RuntimeError("Not enough candles")
    macd, signal = compute(closes)
    found = []
    for i in range(len(candles) - LOOKBACK_CANDLES, len(candles)):
        if 1 > i or signal[i - 1] is None:
            continue
        ts, close = candles[i]
        if since_ts >= ts:
            continue
        if time.time() - (ts + INTERVAL_SEC) > MAX_AGE_SEC:
            continue  # cross is too old
        if macd[i] > signal[i] and signal[i - 1] >= macd[i - 1]:
            found.append((ts, "buy", close))
        elif signal[i] > macd[i] and macd[i - 1] >= signal[i - 1]:
            found.append((ts, "sell", close))
    return found


def send_telegram(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status != 200:
            raise RuntimeError(f"Telegram error {r.status}")


def send_email(subject, text):
    """Optional email via SMTP (default Gmail). Needs EMAIL_USER + EMAIL_PASSWORD secrets."""
    user = os.environ.get("EMAIL_USER", "").strip()
    password = os.environ.get("EMAIL_PASSWORD", "").strip()
    if not user or not password:
        return False
    to = os.environ.get("EMAIL_TO", "").strip() or user
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.set_content(text)
    with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    return True


def get_ntfy_topic():
    """Private ntfy topic: NTFY_TOPIC if set, else derived from a hash of the Telegram bot token."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        return topic
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return ""
    return "gold-" + hashlib.sha256(token.encode()).hexdigest()[:24]


def send_ntfy(text):
    """Urgent push notification via ntfy (free app)."""
    topic = get_ntfy_topic()
    if not topic:
        return False
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/")
    req = urllib.request.Request(
        f"{server}/{urllib.parse.quote(topic)}",
        data=text.encode("utf-8"),
        headers={"Title": "Gold MACD signal", "Priority": "urgent", "Tags": "rotating_light"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status == 200


def send_call(with_timeout=True):
    """Optional missed call to your phone via Twilio (ring only, you do not answer)."""
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    from_number = os.environ.get("TWILIO_FROM", "").strip()
    to_number = os.environ.get("CALL_TO", "").strip()
    if not (sid and token and from_number and to_number):
        missing = [n for n, v in [("TWILIO_ACCOUNT_SID", sid), ("TWILIO_AUTH_TOKEN", token),
                                  ("TWILIO_FROM", from_number), ("CALL_TO", to_number)] if not v]
        print("Call skipped, missing:", ", ".join(missing))
        return False
    fields = {
        "To": to_number,
        "From": from_number,
        "Url": "https://demo.twilio.com/docs/voice.xml",  # Twilio demo script
    }
    if with_timeout:
        fields["Timeout"] = "20"  # ring about 20 seconds
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", data=body
    )
    auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
    req.add_header("Authorization", f"Basic {auth}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status in (200, 201)


def call_allowed(now=None):
    """True only between 00:00 and 07:00 Algiers time."""
    now = now or datetime.now(LOCAL_TZ)
    return CALL_END_HOUR > now.hour >= CALL_START_HOUR


def try_call(force=False):
    """A failing call never blocks the other notifications. Calls only at night unless forced."""
    if not force and not call_allowed():
        print("Call skipped: outside 00:00-07:00 (Algiers time)")
        return
    for with_timeout in (True, False):
        try:
            if send_call(with_timeout):
                print("Call requested" + ("" if with_timeout else " (without timeout)"))
            return
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:400]
            print(f"call failed: HTTP {e.code}: {detail}")
            if not (with_timeout and e.code == 400):
                return
        except Exception as e:
            print(f"call failed: {e}")
            return


def notify(subject, text):
    """Send to Telegram, email and ntfy; one failing does not block the others."""
    errors, sent = [], 0
    try:
        send_telegram(text)
        sent += 1
    except Exception as e:
        errors.append(f"Telegram: {e}")
    try:
        if send_email(subject, text):
            sent += 1
    except Exception as e:
        errors.append(f"Email: {e}")
    try:
        if send_ntfy(text):
            sent += 1
    except Exception as e:
        errors.append(f"ntfy: {e}")
    if errors:
        print("notify errors:", " | ".join(errors))
    if sent == 0:
        raise RuntimeError(" | ".join(errors) or "nothing sent")


def fmt_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f).get("last_ts")
    except (FileNotFoundError, ValueError):
        return None


def save_state(ts):
    with open(STATE_FILE, "w") as f:
        json.dump({"last_ts": ts}, f)


def run():
    if os.environ.get("SEND_TEST") == "true":
        topic = get_ntfy_topic()
        if topic:
            send_telegram("🔔 اسم موضوع ntfy الخاص بك (اشترك به في تطبيق ntfy):\n" + topic)
        notify("اختبار تنبيه الذهب", "✅ اختبار: تنبيه MACD للذهب (15 دقيقة) يعمل.")
        try_call(force=True)  # test always calls, so you can check the call
        print("Test message sent")
        return 0

    symbol, candles = get_candles()

    last_ts = load_state()
    if last_ts is None:
        save_state(candles[-1][0])
        print("Initialised state; no alert on first run")
        return 0

    signals = find_signals(candles, last_ts)
    for ts, kind, close in signals:
        icon, label = ("🟢", "تقاطع شراء") if kind == "buy" else ("🔴", "تقاطع بيع")
        notify(
            f"{icon} {label} - الذهب 15 دقيقة",
            f"{icon} {label} (MACD) — الذهب 15 دقيقة\n"
            f"السعر: {close:.2f}\n"
            f"إغلاق الشمعة: {fmt_time(ts)} (توقيت الجزائر)\n"
            f"المصدر: {symbol}"
        )
        print(f"Sent {kind} at {ts}")
    if signals:
        save_state(max(s[0] for s in signals))
        try_call()  # one missed call per run, even if several signals (night hours only)
    print(f"Done. symbol={symbol}, signals={len(signals)}")
    return 0


def main():
    try:
        return run()
    except Exception:
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
