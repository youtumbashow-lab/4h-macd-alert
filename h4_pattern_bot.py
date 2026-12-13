#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
H4 Паттерн-бот (Сигнальщик).
Ищет паттерн: 
  - Последняя закрытая свеча (B) должна быть КРАСНОЙ (close < open).
  - Ищем ПРЕДЫДУЩУЮ красную свечу (A) (между ними могут быть любые свечи).
  - High(B) должен быть < High(A).

Своё состояние: h4_pattern_state.json.
Свой конфиг: h4_pattern_config.json.
"""

import json, os, smtplib, ssl, subprocess, sys
from datetime import datetime, timezone
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "h4_pattern_config.json"
STATE_PATH = BASE_DIR / "h4_pattern_state.json"
MASTER_CONFIG_PATH = BASE_DIR / "bot_config.json"

BINANCE_KLINE_URL = "https://data-api.binance.vision/api/v3/klines"
SYMBOL = "BTCUSDT"
TF_4H = "4h"

def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"[{stamp}] [H4 Pattern] {msg}", flush=True)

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
        subprocess.run(["git", "config", "user.name", "h4-pattern-bot"], check=False, capture_output=True)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=False, capture_output=True)
        for f in files: subprocess.run(["git", "add", f], check=False, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode != 0:
            subprocess.run(["git", "commit", "-m", f"h4 pattern state update [{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}] [skip ci]"], check=False, capture_output=True)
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

def get_klines(symbol, interval, limit=30): # Берем 30 свечей с запасом, чтобы точно найти предыдущую красную
    r = requests.get(BINANCE_KLINE_URL, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=30)
    if r.status_code != 200: raise RuntimeError(f"Binance HTTP {r.status_code}")
    return r.json()

def _open_ms(k): return int(k[0])
def _close_ms(k): return int(k[6])

def main():
    # 1. Проверка конфигов (мастер-флаг + под-флаг)
    master = load_json(MASTER_CONFIG_PATH, {"enabled": False})
    if not master.get("enabled"): return log("Мастер-бот выключен (bot_config.json.enabled=false)")
    
    cfg = load_json(CONFIG_PATH, {"enabled": False})
    if not cfg.get("enabled"): return log("H4 Паттерн-бот выключен")

    # 2. Состояние (последняя обработанная свеча)
    state = load_json(STATE_PATH, {})
    state.setdefault("last_alert_candle", "")

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    dirty = False

    # 3. Загружаем свечи
    try:
        klines_4h = get_klines(SYMBOL, TF_4H, limit=30)
    except Exception as e:
        return log(f"Не удалось получить 4h: {e}")
    
    closed_4h = [k for k in klines_4h if _close_ms(k) < now_ms]
    if len(closed_4h) < 2: return log("Мало закрытых 4h свечей.")

    # Берем последнюю закрытую свечу
    candle_b = closed_4h[-1] 
    candle_key = str(_open_ms(candle_b))
    
    # 4. Логика паттерна
    if state["last_alert_candle"] != candle_key:
        # Проверяем, красная ли последняя свеча
        open_b, close_b, high_b = float(candle_b[1]), float(candle_b[4]), float(candle_b[2])
        is_b_red = close_b < open_b

        if is_b_red:
            # Ищем предыдущую красную свечу (с конца)
            prev_red_candle = None
            for k in reversed(closed_4h[:-1]):
                o, c = float(k[1]), float(k[4])
                if c < o:  # Нашли предыдущую красную
                    prev_red_candle = k
                    break
            
            if prev_red_candle:
                high_a = float(prev_red_candle[2])
                is_high_lower = high_b < high_a

                if is_high_lower:
                    msg = f"🟥 Паттерн H4: красная с High ниже\nHigh A (пред. красная): {high_a}\nHigh B (текущая): {high_b}\nЦена: {close_b}"
                    notify("Паттерн H4", msg)
                    log(msg)
                    state["last_alert_candle"] = candle_key
                    dirty = True
                else:
                    log(f"Паттерн есть, но High(B) {high_b} >= High(A) {high_a}")
            else:
                log("Не найдена предыдущая красная свеча.")
        else:
            log(f"Последняя свеча зеленая. High: {high_b}")

    # 5. Сохранение
    if dirty:
        save_json(STATE_PATH, state)
        commit_files_to_repo(["h4_pattern_state.json"])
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
