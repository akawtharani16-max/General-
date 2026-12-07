import os
import time
import threading
import requests
from datetime import datetime
from flask import Flask, jsonify, request
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

TWELVE_DATA_API_KEY = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

SYMBOL = "XAU/USD"
TIMEFRAMES = {
    "3m": "3min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
}

last_sent_signal = {tf: None for tf in TIMEFRAMES}
radar_cache = {}
cache_lock = threading.Lock()


def calc_ema(values, period):
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    ema_vals = [sum(values[:period]) / period]
    for price in values[period:]:
        ema_vals.append((price - ema_vals[-1]) * k + ema_vals[-1])
    return ema_vals


def calc_atr(highs, lows, closes, period=14):
    if len(closes) < period + 1:
        return None
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / period


def fetch_series(interval_str, outputsize=60):
    if not TWELVE_DATA_API_KEY:
        return None
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": SYMBOL,
        "interval": interval_str,
        "outputsize": outputsize,
        "apikey": TWELVE_DATA_API_KEY,
    }
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if "values" not in data or not data["values"]:
        return None
    return list(reversed(data["values"]))


def send_telegram_alert(tf_label, signal, entry, sl, tp1, tp2, tp3):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    arrow = "🟢 شراء BUY" if signal == "BUY" else "🔴 بيع SELL"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    text = (
        f"⚡ *صفقة جاهزة على الذهب (XAU/USD)*\n"
        f"━━━━━━━━━━━━━━━\n"
        f"📌 *النوع:* {arrow}\n"
        f"⏱️ *الفريم الزمني:* `{tf_label}`\n"
        f"🎯 *سعر الدخول (Entry):* `{entry:.2f}`\n"
        f"🛑 *وقف الخسارة (SL):* `{sl:.2f}`\n"
        f"✅ *الهدف 1 (TP1):* `{tp1:.2f}`\n"
        f"✅ *الهدف 2 (TP2):* `{tp2:.2f}`\n"
        f"✅ *الهدف 3 (TP3):* `{tp3:.2f}`\n"
        f"🕒 *الوقت:* `{now_str}`"
    )
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print("Telegram send error:", e)


def analyze_timeframe(tf_label):
    td_interval = TIMEFRAMES.get(tf_label, "30min")
    candles = fetch_series(td_interval, outputsize=60)
    if not candles or len(candles) < 25:
        return {
            "symbol": "XAUUSD",
            "timeframe": tf_label,
            "price": None,
            "signal": "WAIT",
            "ema9": None,
            "ema21": None,
            "atr": None,
            "entry": None,
            "sl": None,
            "tp1": None,
            "tp2": None,
            "tp3": None,
            "updated_at": datetime.now().strftime("%H:%M:%S"),
        }

    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]

    current_price = closes[-1]
    ema9_list = calc_ema(closes, 9)
    ema21_list = calc_ema(closes, 21)
    atr_val = calc_atr(highs, lows, closes, 14)

    ema9_curr = ema9_list[-1] if ema9_list else None
    ema9_prev = ema9_list[-2] if len(ema9_list) >= 2 else None
    ema21_curr = ema21_list[-1] if ema21_list else None
    ema21_prev = ema21_list[-2] if len(ema21_list) >= 2 else None

    signal = "WAIT"
    if (
        ema9_prev is not None
        and ema21_prev is not None
        and ema9_curr is not None
        and ema21_curr is not None
    ):
        if ema9_prev <= ema21_prev and ema9_curr > ema21_curr:
            signal = "BUY"
        elif ema9_prev >= ema21_prev and ema9_curr < ema21_curr:
            signal = "SELL"

    sl_dist = (atr_val * 1.5) if atr_val else 5.0
    entry = current_price

    if signal == "SELL":
        sl = entry + sl_dist
        tp1 = entry - sl_dist
        tp2 = entry - (sl_dist * 2)
        tp3 = entry - (sl_dist * 3)
    else:
        sl = entry - sl_dist
        tp1 = entry + sl_dist
        tp2 = entry + (sl_dist * 2)
        tp3 = entry + (sl_dist * 3)

    if signal in ("BUY", "SELL"):
        signal_signature = f"{signal}_{round(entry, 1)}"
        if last_sent_signal.get(tf_label) != signal_signature:
            last_sent_signal[tf_label] = signal_signature
            send_telegram_alert(tf_label, signal, entry, sl, tp1, tp2, tp3)

    return {
        "symbol": "XAUUSD",
        "timeframe": tf_label,
        "price": round(current_price, 2),
        "signal": signal,
        "ema9": round(ema9_curr, 2) if ema9_curr else None,
        "ema21": round(ema21_curr, 2) if ema21_curr else None,
        "atr": round(atr_val, 2) if atr_val else None,
        "entry": round(entry, 2),
        "sl": round(sl, 2),
        "tp1": round(tp1, 2),
        "tp2": round(tp2, 2),
        "tp3": round(tp3, 2),
        "updated_at": datetime.now().strftime("%H:%M:%S"),
    }


def background_monitor():
    priority_tfs = ["30m", "15m", "5m", "3m"]
    while True:
        for tf in priority_tfs:
            try:
                res = analyze_timeframe(tf)
                with cache_lock:
                    radar_cache[tf] = res
            except Exception as e:
                print(f"Background check error ({tf}):", e)
            time.sleep(15)
        time.sleep(60)


monitor_thread = threading.Thread(target=background_monitor, daemon=True)
monitor_thread.start()


@app.route("/api/radar")
def api_radar():
    raw_tf = request.args.get("tf", "30m").strip()
    tf_map_input = {
        "1m": "3m",
        "3m": "3m",
        "3min": "3m",
        "5m": "5m",
        "5min": "5m",
        "15m": "15m",
        "15min": "15m",
        "30m": "30m",
        "30min": "30m",
    }
    tf_label = tf_map_input.get(raw_tf, "30m")

    with cache_lock:
        cached = radar_cache.get(tf_label)

    if cached and cached.get("price") is not None:
        return jsonify(cached)

    fresh = analyze_timeframe(tf_label)
    with cache_lock:
        radar_cache[tf_label] = fresh
    return jsonify(fresh)


@app.route("/")
def health():
    return jsonify({"status": "ok", "service": "gold-radar-backend"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
