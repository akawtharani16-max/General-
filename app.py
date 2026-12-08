import os
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from flask import Flask, jsonify, request
from flask_cors import CORS


def get_beirut_tz():
    try:
        return ZoneInfo("Asia/Beirut")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=2))


BEIRUT_TZ = get_beirut_tz()


def now_beirut() -> datetime:
    return datetime.now(BEIRUT_TZ)


app = Flask(__name__)
CORS(app)

TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

ALLOWED_TIMEFRAMES = ["3m", "5m", "15m", "30m"]
WATCH_TIMEFRAMES = ["5m", "30m"]
INTERVAL_MAP = {
    "3m": "3min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
}

HEARTBEAT_INTERVAL = 3600
CACHE_TTL = 180
POLL_INTERVAL = 180

radar_cache = {}
cache_lock = threading.Lock()
last_signals = {tf: "WAIT" for tf in ALLOWED_TIMEFRAMES}
last_heartbeat_ts = 0.0
last_telegram_status = "not_attempted_yet"
rate_limit_until = 0.0
monitor_started = False
monitor_lock = threading.Lock()


def log_msg(msg: str) -> None:
    print(f"[{now_beirut().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def send_telegram_message(text: str) -> tuple[bool, str]:
    global last_telegram_status
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        msg = "Telegram credentials missing (check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)"
        last_telegram_status = msg
        log_msg(msg)
        return False, msg

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
            },
            timeout=15,
        )
        if resp.status_code == 200:
            last_telegram_status = "ok"
            return True, "ok"
        err = f"Telegram HTTP {resp.status_code}: {resp.text}"
        last_telegram_status = err
        log_msg(err)
        return False, err
    except Exception as exc:
        err = f"Telegram exception: {exc}"
        last_telegram_status = err
        log_msg(err)
        return False, err


def calc_ema(values: list[float], period: int) -> list[float]:
    if not values or len(values) < period:
        return []
    k = 2.0 / (period + 1.0)
    ema_vals = []
    sma = sum(values[:period]) / period
    ema_vals.append(sma)
    prev = sma
    for price in values[period:]:
        curr = (price - prev) * k + prev
        ema_vals.append(curr)
        prev = curr
    return ema_vals


def calc_atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float | None:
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
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = ((atr * (period - 1)) + tr) / period
    return atr


def fetch_candles(tf: str, outputsize: int = 80) -> list[dict]:
    global rate_limit_until
    now_ts = time.time()
    if now_ts < rate_limit_until:
        wait_left = int(rate_limit_until - now_ts)
        raise RuntimeError(f"Twelve Data rate limit cooldown active ({wait_left}s left)")

    interval = INTERVAL_MAP.get(tf, "30min")
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY is not configured")

    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": "XAU/USD",
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVE_DATA_API_KEY,
    }
    resp = requests.get(url, params=params, timeout=15)
    if resp.status_code == 429:
        rate_limit_until = time.time() + 120
        raise RuntimeError("429 Client Error: Too Many Requests from Twelve Data")

    resp.raise_for_status()
    data = resp.json()

    if data.get("status") == "error" or "values" not in data:
        msg = str(data.get("message", data))
        if "429" in msg or "run out of api credits" in msg.lower() or "too many requests" in msg.lower():
            rate_limit_until = time.time() + 120
        raise RuntimeError(f"Twelve Data error: {msg}")

    candles = list(reversed(data["values"]))
    parsed = []
    for item in candles:
        parsed.append({
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
            "datetime": item.get("datetime", ""),
        })
    return parsed


def analyze_timeframe(tf: str) -> dict:
    if tf not in ALLOWED_TIMEFRAMES:
        tf = "30m"

    now_str = now_beirut().strftime("%H:%M:%S")
    candles = fetch_candles(tf, outputsize=80)
    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]

    current_price = closes[-1] if closes else None
    ema9_list = calc_ema(closes, 9)
    ema21_list = calc_ema(closes, 21)
    atr_val = calc_atr(highs, lows, closes, 14)

    ema9_curr = ema9_list[-1] if ema9_list else None
    ema21_curr = ema21_list[-1] if ema21_list else None

    signal = "WAIT"
    if len(ema9_list) >= 2 and len(ema21_list) >= 2:
        prev_9, curr_9 = ema9_list[-2], ema9_list[-1]
        prev_21, curr_21 = ema21_list[-2], ema21_list[-1]
        if prev_9 <= prev_21 and curr_9 > curr_21:
            signal = "BUY"
        elif prev_9 >= prev_21 and curr_9 < curr_21:
            signal = "SELL"

    entry = None
    sl = None
    tp1 = None
    tp2 = None
    tp3 = None

    if current_price is not None and atr_val is not None and atr_val > 0:
        risk = atr_val * 1.5
        entry = round(current_price, 2)
        if signal == "SELL":
            sl = round(current_price + risk, 2)
            tp1 = round(current_price - risk * 1.0, 2)
            tp2 = round(current_price - risk * 2.0, 2)
            tp3 = round(current_price - risk * 3.0, 2)
        else:
            sl = round(current_price - risk, 2)
            tp1 = round(current_price + risk * 1.0, 2)
            tp2 = round(current_price + risk * 2.0, 2)
            tp3 = round(current_price + risk * 3.0, 2)

    return {
        "tf": tf,
        "price": round(current_price, 2) if current_price is not None else None,
        "ema9": round(ema9_curr, 2) if ema9_curr is not None else None,
        "ema21": round(ema21_curr, 2) if ema21_curr is not None else None,
        "atr": round(atr_val, 2) if atr_val is not None else None,
        "signal": signal,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "updated_at": now_str,
        "telegram_status": last_telegram_status,
    }


def get_cached_radar(tf: str, allow_stale_on_error: bool = True) -> dict:
    if tf not in ALLOWED_TIMEFRAMES:
        tf = "30m"
    now_ts = time.time()
    with cache_lock:
        entry = radar_cache.get(tf)
        if entry and (now_ts - entry["ts"]) < CACHE_TTL:
            return entry["data"]

    try:
        fresh = analyze_timeframe(tf)
        with cache_lock:
            radar_cache[tf] = {"ts": now_ts, "data": fresh}
        return fresh
    except Exception as exc:
        if allow_stale_on_error:
            with cache_lock:
                fallback = radar_cache.get(tf)
            if fallback and fallback.get("data"):
                stale_copy = dict(fallback["data"])
                stale_copy["telegram_status"] = last_telegram_status
                stale_copy["stale"] = True
                log_msg(f"Using cached data for {tf} due to error: {exc}")
                return stale_copy
        raise


def build_hourly_status_message() -> str:
    ts_beirut = now_beirut().strftime("%Y-%m-%d %H:%M")
    try:
        sample = get_cached_radar("30m", allow_stale_on_error=True)
        price_str = str(sample.get("price"))
    except Exception:
        price_str = "غير متاح مؤقتاً"

    return (
        f"<b>رادار الذهب XAU/USD — التقرير الساعي</b>\n"
        f"الحالة: المنصة شغالة وجاهزة\n"
        f"السعر الحالي (30m): <code>{price_str}</code>\n"
        f"الوقت (بيروت): <code>{ts_beirut}</code>"
    )


def background_monitor():
    global last_heartbeat_ts
    log_msg("Background monitor thread started.")
    time.sleep(8)

    while True:
        loop_start = time.monotonic()
        try:
            for tf in WATCH_TIMEFRAMES:
                try:
                    data = get_cached_radar(tf, allow_stale_on_error=True)
                    sig = data.get("signal", "WAIT")
                    prev_sig = last_signals.get(tf, "WAIT")
                    log_msg(f"TF={tf} signal={sig} prev={prev_sig} price={data.get('price')}")

                    if sig in ("BUY", "SELL") and sig != prev_sig:
                        ts_beirut = now_beirut().strftime("%Y-%m-%d %H:%M")
                        msg = (
                            f"<b>رادار الذهب XAU/USD — إشارة {sig}</b>\n"
                            f"الفريم: <code>{tf}</code>\n"
                            f"السعر الحالي: <code>{data.get('price')}</code>\n"
                            f"الدخول (Entry): <code>{data.get('entry')}</code>\n"
                            f"وقف الخسارة (SL): <code>{data.get('sl')}</code>\n"
                            f"TP1: <code>{data.get('tp1')}</code> | TP2: <code>{data.get('tp2')}</code> | TP3: <code>{data.get('tp3')}</code>\n"
                            f"الوقت (بيروت): <code>{ts_beirut}</code>"
                        )
                        ok, detail = send_telegram_message(msg)
                        log_msg(f"Trade alert sent ({tf} {sig}): ok={ok} detail={detail}")

                    last_signals[tf] = sig
                except Exception as tf_exc:
                    log_msg(f"TF {tf} check error: {tf_exc}")

                time.sleep(20)

            now_ts = time.time()
            if (now_ts - last_heartbeat_ts) >= HEARTBEAT_INTERVAL:
                hb_msg = build_hourly_status_message()
                ok, detail = send_telegram_message(hb_msg)
                log_msg(f"Hourly report sent: ok={ok} detail={detail}")
                if ok:
                    last_heartbeat_ts = now_ts

        except Exception as exc:
            log_msg(f"Background monitor error: {exc}")

        elapsed = time.monotonic() - loop_start
        sleep_time = max(30.0, POLL_INTERVAL - elapsed)
        time.sleep(sleep_time)


def ensure_background_monitor():
    global monitor_started
    with monitor_lock:
        if not monitor_started:
            t = threading.Thread(target=background_monitor, name="xau-radar-monitor", daemon=True)
            t.start()
            monitor_started = True


ensure_background_monitor()


@app.route("/", methods=["GET"])
def home():
    ensure_background_monitor()
    return jsonify({
        "status": "ok",
        "service": "XAUUSD Radar Backend",
        "time_beirut": now_beirut().strftime("%Y-%m-%d %H:%M:%S"),
        "telegram_status": last_telegram_status,
    })


@app.route("/api/radar", methods=["GET"])
def api_radar():
    ensure_background_monitor()
    tf = request.args.get("tf", "30m").strip()
    try:
        payload = get_cached_radar(tf, allow_stale_on_error=True)
        return jsonify(payload), 200
    except Exception as exc:
        return jsonify({
            "error": str(exc),
            "signal": "WAIT",
            "updated_at": now_beirut().strftime("%H:%M:%S"),
            "telegram_status": last_telegram_status,
        }), 500


@app.route("/api/test-telegram", methods=["GET"])
def api_test_telegram():
    ensure_background_monitor()
    ts_beirut = now_beirut().strftime("%Y-%m-%d %H:%M:%S")
    ok, detail = send_telegram_message(
        f"<b>اختبار بوت رادار الذهب XAU/USD</b>\nالوقت (بيروت): <code>{ts_beirut}</code>\nالحالة: الإرسال يعمل."
    )
    return jsonify({"ok": ok, "detail": detail, "time_beirut": ts_beirut}), (200 if ok else 500)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
