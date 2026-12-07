import os
import time
import threading
import requests
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

BOT_TOKEN = "9245887531:AAGd40JMVy_hhsZBAorRySl9CaifqL4wuZI"
CHAT_ID = "6853065746"
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "demo")
INTERVAL = "15min"
CHECK_SECONDS = 30

app = FastAPI(title="Gold Radar Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

latest_state = {
    "symbol": "XAU/USD",
    "interval": INTERVAL,
    "price": None,
    "ema9": None,
    "ema21": None,
    "atr14": None,
    "signal": "WAIT",
    "entry": None,
    "sl": None,
    "tp": None,
    "signal_timestamp": None,
    "updated_at": None,
}
last_notified_signal_key = None


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print("Telegram error:", e)


def calc_ema(values, period):
    k = 2 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1 - k)
    return ema


def calc_atr(candles, period=14):
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        prev_c = candles[i - 1]["close"]
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    if len(trs) < period:
        return None
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def fetch_candles():
    url = (
        f"https://api.twelvedata.com/time_series"
        f"?symbol=XAU/USD&interval={INTERVAL}&outputsize=100&apikey={TWELVE_DATA_API_KEY}"
    )
    r = requests.get(url, timeout=15).json()
    if "values" not in r:
        raise RuntimeError(f"API response: {r}")
    raw = list(reversed(r["values"]))
    return [
        {
            "datetime": c["datetime"],
            "open": float(c["open"]),
            "high": float(c["high"]),
            "low": float(c["low"]),
            "close": float(c["close"]),
        }
        for c in raw
    ]


def evaluate_market():
    global latest_state, last_notified_signal_key

    candles = fetch_candles()
    closes = [c["close"] for c in candles]
    if len(closes) < 25:
        return

    ema9_series = [calc_ema(closes[:i], 9) for i in range(9, len(closes) + 1)]
    ema21_series = [calc_ema(closes[:i], 21) for i in range(21, len(closes) + 1)]

    prev_ema9, curr_ema9 = ema9_series[-2], ema9_series[-1]
    prev_ema21, curr_ema21 = ema21_series[-2], ema21_series[-1]
    atr14 = calc_atr(candles, 14)
    price = closes[-1]
    last_candle_time = candles[-1]["datetime"]

    bullish_cross = prev_ema9 <= prev_ema21 and curr_ema9 > curr_ema21
    bearish_cross = prev_ema9 >= prev_ema21 and curr_ema9 < curr_ema21

    signal = latest_state["signal"]
    entry = latest_state["entry"]
    sl = latest_state["sl"]
    tp = latest_state["tp"]
    sig_ts = latest_state["signal_timestamp"]

    if atr14 is not None:
        offset = atr14 * 1.5
        if bullish_cross:
            signal = "BUY"
            entry = round(price, 2)
            sl = round(price - offset, 2)
            tp = round(price + offset, 2)
            sig_ts = int(time.time())
        elif bearish_cross:
            signal = "SELL"
            entry = round(price, 2)
            sl = round(price + offset, 2)
            tp = round(price - offset, 2)
            sig_ts = int(time.time())

    latest_state = {
        "symbol": "XAU/USD",
        "interval": INTERVAL,
        "price": round(price, 2),
        "ema9": round(curr_ema9, 2),
        "ema21": round(curr_ema21, 2),
        "atr14": round(atr14, 2) if atr14 is not None else None,
        "signal": signal,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "signal_timestamp": sig_ts,
        "updated_at": int(time.time()),
    }

    signal_key = f"{signal}_{last_candle_time}"
    if signal in ("BUY", "SELL") and (bullish_cross or bearish_cross) and signal_key != last_notified_signal_key:
        last_notified_signal_key = signal_key
        emoji = "🟢 BUY" if signal == "BUY" else "🔴 SELL"
        msg = (
            f"<b>Gold Radar — {emoji} XAU/USD</b>\n"
            f"الفريم: <code>{INTERVAL}</code> | الشمعة: <code>{last_candle_time}</code>\n"
            f"السعر الحالي: <b>{price:.2f}</b>\n"
            f"EMA 9: <code>{curr_ema9:.2f}</code> | EMA 21: <code>{curr_ema21:.2f}</code>\n"
            f"ATR (14): <code>{atr14:.2f}</code> (مضاعف 1.5x)\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🎯 الدخول: <b>{entry:.2f}</b>\n"
            f"🛑 وقف الخسارة (SL): <b>{sl:.2f}</b>\n"
            f"✅ الهدف (TP): <b>{tp:.2f}</b>"
        )
        send_telegram(msg)


def worker_loop():
    send_telegram("✅ <b>Gold Radar</b> بدأ العمل ويراقب <b>XAU/USD</b>.")
    while True:
        try:
            evaluate_market()
        except Exception as e:
            print("Worker error:", e)
        time.sleep(CHECK_SECONDS)


@app.on_event("startup")
def on_startup():
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()


@app.get("/")
def root():
    return {"status": "Gold Radar running"}


@app.get("/api/radar")
def get_radar():
    return latest_state

