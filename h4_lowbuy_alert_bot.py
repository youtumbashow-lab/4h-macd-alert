#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
H4 LowBuy Alert Bot (BTCUSDT).
- База: low последней ЗАКРЫТОЙ H4 свечи.
- Триггер: base_low * (1 - 0.005)  (на 0.5% ниже low).
- Проверка: все H1-свечи ПОСЛЕ закрытия базовой H4 (включая формирующуюся).
  Если min(low) этих H1 < target → сигнал.
- Один сигнал на каждую H4-базу.
- Без MACD.
"""

import json, os, smtplib, ssl, subprocess, sys
from datetime import datetime, timezone
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "h4_lowbuy_alert_config.json"
STATE_PATH = BASE_DIR / "h4_lowbuy_alert_state.json"
MASTER_CONFIG_PATH = BASE_DIR / "bot_config.json"

BINANCE_KLINE_URL = "https://data-api.binance.vision/api/v3/klines"
SYMBOL = "BTCUSDT"
TF_4H = "4h"
TF_1H = "1h"
DROP_PCT = 0.005  # 0.5%

def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"[{stamp}] [H4 LowBuy] {msg}", flush=True)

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
        subprocess.run(["git", "config", "user.name", "h4-lowbuy-bot"], check=False, capture_output=True)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=False, capture_output=True)
        for f in files: subprocess.run(["git", "add", f], check=False, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode != 0:
            subprocess.run(["git", "commit", "-m", f"h4 lowbuy state update [{datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}] [skip ci]"], check=False, capture_output=True)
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
    if r.status_code != 200: raise RuntimeError(f"Binance klines HTTP {r.status_code}")
    return r.json()

def _open_ms(k): return int(k[0])
def _close_ms(k): return int(k[6])

def fmt(p: float) -> str:
    return f"{p:.2f}" if p >= 1 else f"{p:.8f}".rstrip("0").rstrip(".")

def main():
    master = load_json(MASTER_CONFIG_PATH, {"enabled": False})
    if not master.get("enabled"): return log("Мастер-бот выключен")

    cfg = load_json(CONFIG_PATH, {"enabled": False})
    if not cfg.get("enabled"): return log("H4 LowBuy бот выключен")

    state = load_json(STATE_PATH, {})
    state.setdefault("base_key", "")
    state.setdefault("sent", False)

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    dirty = False

    # H4: база
    try:
        klines_4h = get_klines(SYMBOL, TF_4H, limit=10)
    except Exception as e:
        return log(f"Не удалось получить 4h: {e}")
    closed_4h = [k for k in klines_4h if _close_ms(k) < now_ms]
    if not closed_4h: return log("Нет закрытых H4 свечей")

    base = closed_4h[-1]
    base_key = str(_open_ms(base))
    base_close_ms = _close_ms(base)
    base_low = float(base[3])
    target = round(base_low * (1 - DROP_PCT), 2)

    if state["base_key"] != base_key:
        state["base_key"] = base_key
        state["sent"] = False
        log(f"Новая база H4: low={fmt(base_low)}, target={fmt(target)}")
        dirty = True

    if state["sent"]:
        log("Сигнал на эту H4-базу уже отправлен")
    else:
        # H1 после закрытия базовой H4 (включая формирующуюся)
        try:
            klines_1h = get_klines(SYMBOL, TF_1H, limit=48)
        except Exception as e:
            return log(f"Не удалось получить 1h: {e}")

        subsequent_h1 = [k for k in klines_1h if _open_ms(k) >= base_close_ms]
        if not subsequent_h1:
            log("Нет H1-свечей после закрытия базовой H4 (ждём)")
        else:
            min_low = min(float(k[3]) for k in subsequent_h1)
            log(f"Min low H1 после базы = {fmt(min_low)} vs target={fmt(target)}")

            if min_low < target:
                msg = (
                    f"🔻 H4 LowBuy Alert (BTCUSDT)\n"
                    f"Цена опустилась ниже low последней H4 на 0.5%\n"
                    f"Base low: {fmt(base_low)}\n"
                    f"Target: {fmt(target)}\n"
                    f"Min low H1 после базы: {fmt(min_low)}"
                )
                # Сначала фиксируем sent и сохраняем, потом отправляем
                state["sent"] = True
                save_json(STATE_PATH, state)
                commit_files_to_repo(["h4_lowbuy_alert_state.json"])
                notify("H4 LowBuy Alert", msg)
                log(msg)
                dirty = False  # уже сохранили
            else:
                log("Цена ещё не опустилась ниже target")

    if dirty:
        save_json(STATE_PATH, state)
        commit_files_to_repo(["h4_lowbuy_alert_state.json"])

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log(f"Непредвиденная ошибка: {e}")
        sys.exit(1)
