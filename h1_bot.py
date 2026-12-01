#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
H1-бот (Пробой дневного хая + Лимитный вход).

Своё состояние: h1_bot_state.json.
Свой конфиг: h1_bot_config.json.

Логика:
  - MACD(12,46,9) signal line по 4h < 0.
  - Триггер = high ПОСЛЕДНЕЙ закрытой дневной (1D) свечи (вчерашней).
  - Если 1H свеча закрывается > trigger_high -> «🚀 ПРОБОЙ (H1)» (переход в ожидание ретеста).
  - Buy Limit: Если 1H свеча low <= trigger_high -> сделка по цене trigger_high.
  - SL = entry * 0.99 (-1%).
  - Если 1H свеча закрывается < entry -> «✂️ Закрыто 50% (H1)».
  - Если low 1H <= SL -> «🔴 СТОП-ЛОСС (H1)».
  - Один вход в день. Лимит 3 активные сделки.
"""

import json, os, smtplib, ssl, subprocess, sys
from datetime import datetime, timezone
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "h1_bot_config.json"
STATE_PATH = BASE_DIR / "h1_bot_state.json"
MASTER_CONFIG_PATH = BASE_DIR / "bot_config.json"

BINANCE_KLINE_URL = "https://data-api.binance.vision/api/v3/klines"
SYMBOL = "BTCUSDT"
TF_4H = "4h"
TF_1D = "1d"
TF_1H = "1h"

MACD_FAST = 12
MACD_SLOW = 46
MACD_SIGNAL = 9
MAX_H1_ACTIVE = 3


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"[{stamp}] [H1] {msg}", flush=True)


def load_json(path: Path, default: dict) -> dict:
    if not path.exists(): return default
    try:
        with open(path, encoding="utf-8") as f: return json.load(f)
    except Exception: return default


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def commit_files_to_repo(files: list) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true": return
    try:
        subprocess.run(["git", "config", "user.name", "breakout-bot"], check=False, capture_output=True)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=False, capture_output=True)
        for f in files: subprocess.run(["git", "add", f], check=False, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode != 0:
            subprocess.run(["git", "commit", "-m", f"h1 bot state update [{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}] [skip ci]"], check=False, capture_output=True)
            subprocess.run(["git", "push"], check=False, capture_output=True)
    except Exception as e: log(f"Ошибка при коммите: {e}")


def send_telegram(message: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat_id): return log("Telegram не настроен")
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        requests.post(url, json={"chat_id": chat_id, "text": message}, timeout=10)
        log("Telegram отправлен")
    except Exception as e: log(f"Ошибка ТГ: {e}")


def send_email(subject: str, body: str) -> None:
    email_to = os.environ.get("EMAIL_TO", "").strip()
    email_user = os.environ.get("EMAIL_USER", "").strip()
    email_pass = os.environ.get("EMAIL_APP_PASSWORD", "").replace(" ", "")
    if not (email_to and email_user and email_pass): return log("Email не настроен")
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = Header(subject, "utf-8")
        msg["From"] = email_user
        msg["To"] = email_to
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx) as s:
            s.login(email_user, email_pass)
            s.send_message(msg)
        log("EMAIL отправлен")
    except Exception as e: log(f"Ошибка Email: {e}")


def notify(subject: str, body: str) -> None:
    send_telegram(body)
    send_email(subject, body)


def get_klines(symbol, interval, limit=100):
    r = requests.get(BINANCE_KLINE_URL, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=30)
    if r.status_code != 200: raise RuntimeError(f"Binance HTTP {r.status_code}")
    return r.json()


def _ema(values, period):
    alpha = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]: out.append(v * alpha + out[-1] * (1 - alpha))
    return out


def calculate_macd_signal(klines):
    closes = [float(k[4]) for k in klines]
    ema_fast = _ema(closes, MACD_FAST)
    ema_slow = _ema(closes, MACD_SLOW)
    macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
    signal = _ema(macd_line, MACD_SIGNAL)
    return signal[-1]


def _open_ms(k): return int(k[0])
def _close_ms(k): return int(k[6])
def _date_from_ms(ms): return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date()


def main():
    # 1. Проверка конфигов
    master = load_json(MASTER_CONFIG_PATH, {"enabled": False})
    if not master.get("enabled"): return log("Мастер-бот выключен (bot_config.json.enabled=false)")
    
    cfg = load_json(CONFIG_PATH, {"enabled": False})
    if not cfg.get("enabled"): return log("H1-бот выключен (h1_bot_config.json.enabled=false)")

    # 2. Инициализация состояния
    state = load_json(STATE_PATH, {})
    state.setdefault("h1_active_trades", [])
    state.setdefault("status", "WAITING_BREAKOUT")
    state.setdefault("trigger_high", None)
    state.setdefault("last_trigger_date", "")
    state.setdefault("h1_trade_opened_date", "")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    today_utc = datetime.now(timezone.utc).date()
    today_str = today_utc.isoformat()

    dirty = False

    # 3. MACD по 4h
    try:
        klines_4h = get_klines(SYMBOL, TF_4H, limit=200)
    except Exception as e:
        return log(f"Не удалось получить 4h для MACD: {e}")
    closed_4h = [k for k in klines_4h if _close_ms(k) < now_ms]
    if len(closed_4h) < MACD_SLOW + MACD_SIGNAL:
        return log("Мало закрытых 4h-свечей для MACD")
    macd_signal = calculate_macd_signal(closed_4h)
    macd_ok = macd_signal < 0
    log(f"MACD signal(4h)={macd_signal:.2f}, macd_ok={macd_ok}")

    # 4. Загрузка данных (1D и 1H)
    try:
        klines_1d = get_klines(SYMBOL, TF_1D, limit=10)
        klines_1h = get_klines(SYMBOL, TF_1H, limit=48)
    except Exception as e:
        return log(f"Не удалось получить свечи: {e}")

    closed_1d = [k for k in klines_1d if _close_ms(k) < now_ms]
    if not closed_1d: return log("Нет закрытых дневных свечей.")
    
    # Берем ПОСЛЕДНЮЮ закрытую дневную свечу (она же вчерашняя)
    prev_daily = closed_1d[-1]
    daily_high = float(prev_daily[2])
    prev_daily_date = _date_from_ms(_open_ms(prev_daily)).isoformat()

    closed_1h = [k for k in klines_1h if _close_ms(k) < now_ms]

    # 5. Установка триггера (обновляется раз в день)
    if state["last_trigger_date"] != prev_daily_date:
        state["last_trigger_date"] = prev_daily_date
        if macd_ok:
            state["status"] = "WAITING_BREAKOUT"
            state["trigger_high"] = daily_high
            log(f"Новый триггер установлен: {daily_high} (High от {prev_daily_date})")
        else:
            state["status"] = "WAITING_NEXT_TRIGGER"
            state["trigger_high"] = None
            log("Триггер не установлен (MACD >= 0)")
        dirty = True

    # 6. Поиск пробоя (сканируем ВСЕ H1 свечи текущего дня)
    if state["status"] == "WAITING_BREAKOUT" and state["trigger_high"]:
        trigger = state["trigger_high"]
        today_h1 = [k for k in closed_1h if _date_from_ms(_open_ms(k)) == today_utc]
        
        breakout_happened = False
        for k in today_h1:
            if float(k[4]) > trigger:
                breakout_happened = True
                break
                
        if breakout_happened:
            state["status"] = "WAITING_RETEST"
            msg = f"🚀 ПРОБОЙ (H1) {trigger} (ждем ретеста)"
            notify("ПРОБОЙ (H1)", msg)
            log(msg)
            dirty = True

    # 7. Ретест (срабатывание лимитного ордера)
    if state["status"] == "WAITING_RETEST" and state["trigger_high"]:
        trigger = state["trigger_high"]
        today_h1 = [k for k in closed_1h if _date_from_ms(_open_ms(k)) == today_utc]
        
        # Ищем откат к уровню (low коснулся триггера)
        triggered = False
        for k in today_h1:
            if float(k[3]) <= trigger:
                triggered = True
                break
        
        if triggered:
            if (state["h1_trade_opened_date"] != today_str and 
                len(state["h1_active_trades"]) < MAX_H1_ACTIVE):
                
                entry = trigger
                sl = round(entry * 0.99, 2) # -1%
                
                new_trade = {
                    "date": today_str,
                    "entry_price": entry,
                    "stop_loss": sl,
                    "closed_50": False,
                    "_entry_open": _open_ms(today_h1[-1]) # Защита от проверки текущей свечи
                }
                state["h1_active_trades"].append(new_trade)
                state["h1_trade_opened_date"] = today_str
                state["status"] = "WAITING_NEXT_TRIGGER"
                
                msg = f"🟢 Сделка открыта (Лимит H1) entry={entry}, SL={sl}"
                notify("Сделка открыта (H1)", msg)
                log(msg)
                dirty = True

    # 8. Ведение открытых H1-сделок
    if state["h1_active_trades"] and closed_1h:
        last_1h = closed_1h[-1] 
        k_low = float(last_1h[3])
        k_close = float(last_1h[4])
        k_open_time = _open_ms(last_1h)

        for t in list(state["h1_active_trades"]):
            if t.get("_entry_open") == k_open_time:
                continue
                
            # 1) Стоп-лосс
            if k_low <= t["stop_loss"]:
                msg = f"🔴 СТОП-ЛОСС (H1) {t['date']} на {t['stop_loss']}"
                notify("СТОП-ЛОСС (H1)", msg)
                state["h1_active_trades"].remove(t)
                dirty = True
                continue

            # 2) Закрытие 50%
            if k_close < t["entry_price"] and not t.get("closed_50", False):
                t["closed_50"] = True
                msg = f"✂️ Закрыто 50% сделки (H1) {t['date']} (close < entry)"
                notify("Закрыто 50% (H1)", msg)
                dirty = True

    # 9. Сохранение
    if dirty:
        save_json(STATE_PATH, state)
        commit_files_to_repo(["h1_bot_state.json"])
    else:
        log("Изменений нет — state не пересохраняем")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log(f"Непредвиденная ошибка: {e}")
        sys.exit(1)
