#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
H1 Сигнал-бот (проверка на ТЕКУЩЕЙ формирующейся свече).
  - База: последняя ЗАКРЫТАЯ H1 свеча (base_high, base_low).
  - Каждые 15 минут смотрим на ТЕКУЩУЮ (формирующуюся) H1 свечу.
  - Условие 1: low текущей < base_low → went_below_low = True (сохраняется в state).
  - Условие 2: ПОСЛЕ этого (на этой же текущей свече, при следующих проверках)
              high текущей >= base_high - 100 → сигнал.
  - При смене базовой свечи (закрылась текущая) — флаги сбрасываются.
  - MACD 4h signal < 0 обязателен.
  - Один сигнал на базовую свечу (флаг signal_sent).
"""

import json, os, smtplib, ssl, subprocess, sys
from datetime import datetime, timezone
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "h1_signal_config.json"
STATE_PATH = BASE_DIR / "h1_signal_state.json"
MASTER_CONFIG_PATH = BASE_DIR / "bot_config.json"

BINANCE_KLINE_URL = "https://data-api.binance.vision/api/v3/klines"
SYMBOL = "BTCUSDT"
TF_4H = "4h"
TF_1H = "1h"
OFFSET = 100.0

def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"[{stamp}] [H1 Signal] {msg}", flush=True)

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
        subprocess.run(["git", "config", "user.name", "h1-signal-bot"], check=False, capture_output=True)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=False, capture_output=True)
        for f in files: subprocess.run(["git", "add", f], check=False, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode != 0:
            subprocess.run(["git", "commit", "-m", f"h1 signal state update [{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}] [skip ci]"], check=False, capture_output=True)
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
    ema_fast = _ema(closes, 12)
    ema_slow = _ema(closes, 46)
    macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
    signal = _ema(macd_line, 9)
    return signal[-1]

def _open_ms(k): return int(k[0])
def _close_ms(k): return int(k[6])

def main():
    master = load_json(MASTER_CONFIG_PATH, {"enabled": False})
    if not master.get("enabled"): return log("Мастер-бот выключен")
    
    cfg = load_json(CONFIG_PATH, {"enabled": False})
    if not cfg.get("enabled"): return log("H1 Сигнал-бот выключен")

    state = load_json(STATE_PATH, {})
    state.setdefault("base_candle_key", "")
    state.setdefault("went_below_low", False)
    state.setdefault("signal_sent", False)

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    dirty = False

    # MACD по 4h
    try:
        klines_4h = get_klines(SYMBOL, TF_4H, limit=200)
    except Exception as e:
        return log(f"Не удалось получить 4h для MACD: {e}")
    closed_4h = [k for k in klines_4h if _close_ms(k) < now_ms]
    if len(closed_4h) < 55:
        return log("Мало закрытых 4h-свечей для MACD")
    macd_ok = calculate_macd_signal(closed_4h) < 0
    log(f"MACD signal(4h)={calculate_macd_signal(closed_4h):.2f}, macd_ok={macd_ok}")

    # H1 свечи
    try:
        klines_1h = get_klines(SYMBOL, TF_1H, limit=10)
    except Exception as e:
        return log(f"Не удалось получить 1h: {e}")

    closed_1h = [k for k in klines_1h if _close_ms(k) < now_ms]
    current_1h = [k for k in klines_1h if _close_ms(k) >= now_ms]
    if len(closed_1h) < 1: return log("Нет закрытых H1 свечей.")
    if len(current_1h) < 1:
        # Текущей свечи нет (прямо на границе закрытия/открытия) — пропускаем
        return log("Нет текущей формирующейся H1 свечи — пропускаем")

    # База = последняя ЗАКРЫТАЯ H1
    base_candle = closed_1h[-1]
    base_key = str(_open_ms(base_candle))
    base_high = float(base_candle[2])
    base_low = float(base_candle[3])
    target_level = base_high - OFFSET

    # Текущая формирующаяся H1
    current = current_1h[0]
    cur_low = float(current[3])
    cur_high = float(current[2])

    # Смена базовой свечи → сбрасываем флаги
    if state["base_candle_key"] != base_key:
        state["base_candle_key"] = base_key
        state["went_below_low"] = False
        state["signal_sent"] = False
        log(f"Новая база: high={base_high}, low={base_low}, цель={target_level}")
        dirty = True

    if state["signal_sent"]:
        log("Сигнал на эту базу уже отправлен")
    else:
        # Условие 1: low текущей свечи ниже low базы
        if not state["went_below_low"]:
            if cur_low < base_low:
                state["went_below_low"] = True
                log(f"Цена опустилась ниже low базы ({base_low}). Текущий low={cur_low}")
                dirty = True
            else:
                log(f"Ждём low < {base_low} (текущий low={cur_low})")

        # Условие 2: если went_below_low уже True → проверяем high текущей свечи
        if state["went_below_low"]:
            if cur_high >= target_level:
                if macd_ok:
                    msg = (
                        f"🔔 H1: цена у хая последней свечи −100$\n"
                        f"База: high={base_high}, low={base_low}\n"
                        f"Цель: {target_level}\n"
                        f"Текущая свеча: high={cur_high}, low={cur_low}"
                    )
                    notify("H1 Signal", msg)
                    log(msg)
                    state["signal_sent"] = True
                    dirty = True
                else:
                    log("Условия выполнены, но MACD не OK — сигнал пропущен")
            else:
                log(f"Ждём high >= {target_level} (текущий high={cur_high})")

    if dirty:
        save_json(STATE_PATH, state)
        commit_files_to_repo(["h1_signal_state.json"])

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log(f"Непредвиденная ошибка: {e}")
        sys.exit(1)
