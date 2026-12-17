#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
H1 Сигнал-бот (мульти-символьный: BTCUSDT, STRKUSDT, DOTUSDT).

Логика для каждого символа:
  - База: последняя ЗАКРЫТАЯ H1 свеча (base_high, base_low).
  - OFFSET = base_high * 0.0022 (0.22%).
  - Условие 1: low текущей формирующейся H1 < base_low → went_below = True (в state).
  - Условие 2: после этого high текущей >= base_high - OFFSET → сигнал.
  - MACD(12/46/9) signal по 4h < 0 для этого символа — обязателен.
  - Один сигнал на базу (sent = True).
  - При смене базы — сброс флагов только для этого символа.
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
SYMBOLS = ["BTCUSDT", "STRKUSDT", "DOTUSDT"]
TF_4H = "4h"
TF_1H = "1h"
OFFSET_PCT = 0.0022  # 0.22% от base_high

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
    if r.status_code != 200: raise RuntimeError(f"Binance HTTP {r.status_code} for {symbol}")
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

def fmt_price(p: float) -> str:
    if p >= 1000: return f"{p:.2f}"
    if p >= 1: return f"{p:.4f}"
    return f"{p:.6f}".rstrip("0").rstrip(".")

def process_symbol(symbol: str, state: dict, now_ms: int) -> bool:
    """Обрабатывает один символ. Возвращает True, если state изменился."""
    sym_state = state.get(symbol, {})
    sym_state.setdefault("base_key", "")
    sym_state.setdefault("went_below", False)
    sym_state.setdefault("sent", False)
    state[symbol] = sym_state

    dirty = False

    # MACD 4h
    try:
        klines_4h = get_klines(symbol, TF_4H, limit=200)
    except Exception as e:
        log(f"[{symbol}] Не удалось получить 4h: {e}")
        return False
    closed_4h = [k for k in klines_4h if _close_ms(k) < now_ms]
    if len(closed_4h) < 55:
        log(f"[{symbol}] Мало закрытых 4h для MACD")
        return False
    macd_sig = calculate_macd_signal(closed_4h)
    macd_ok = macd_sig < 0
    log(f"[{symbol}] MACD signal(4h)={macd_sig:.4f}, macd_ok={macd_ok}")

    # H1
    try:
        klines_1h = get_klines(symbol, TF_1H, limit=10)
    except Exception as e:
        log(f"[{symbol}] Не удалось получить 1h: {e}")
        return False
    closed_1h = [k for k in klines_1h if _close_ms(k) < now_ms]
    current_1h = [k for k in klines_1h if _close_ms(k) >= now_ms]
    if not closed_1h:
        log(f"[{symbol}] Нет закрытых H1")
        return False
    if not current_1h:
        log(f"[{symbol}] Нет текущей H1 — пропуск")
        return False

    base = closed_1h[-1]
    base_key = str(_open_ms(base))
    base_high = float(base[2])
    base_low = float(base[3])
    offset = base_high * OFFSET_PCT
    target = base_high - offset

    cur = current_1h[0]
    cur_low = float(cur[3])
    cur_high = float(cur[2])

    # Смена базы → сброс только для этого символа
    if sym_state["base_key"] != base_key:
        sym_state["base_key"] = base_key
        sym_state["went_below"] = False
        sym_state["sent"] = False
        log(f"[{symbol}] Новая база: high={fmt_price(base_high)}, low={fmt_price(base_low)}, target={fmt_price(target)} (offset={fmt_price(offset)})")
        dirty = True

    if sym_state["sent"]:
        log(f"[{symbol}] Сигнал уже отправлен на эту базу")
        return dirty

    # Условие 1
    if not sym_state["went_below"]:
        if cur_low < base_low:
            sym_state["went_below"] = True
            log(f"[{symbol}] Цена опустилась ниже low базы ({fmt_price(base_low)}). Текущий low={fmt_price(cur_low)}")
            dirty = True
        else:
            log(f"[{symbol}] Ждём low < {fmt_price(base_low)} (текущий low={fmt_price(cur_low)})")

    # Условие 2
    if sym_state["went_below"]:
        if cur_high >= target:
            if macd_ok:
                msg = (
                    f"🔔 {symbol} H1: цена у хая последней свечи −{fmt_price(offset)}$\n"
                    f"База: high={fmt_price(base_high)}, low={fmt_price(base_low)}\n"
                    f"Цель: {fmt_price(target)}\n"
                    f"Текущая свеча: high={fmt_price(cur_high)}, low={fmt_price(cur_low)}"
                )
                notify(f"{symbol} H1 Signal", msg)
                log(f"[{symbol}] {msg}")
                sym_state["sent"] = True
                dirty = True
            else:
                log(f"[{symbol}] Условия выполнены, но MACD не OK — пропуск")
        else:
            log(f"[{symbol}] Ждём high >= {fmt_price(target)} (текущий high={fmt_price(cur_high)})")

    return dirty

def main():
    master = load_json(MASTER_CONFIG_PATH, {"enabled": False})
    if not master.get("enabled"): return log("Мастер-бот выключен")

    cfg = load_json(CONFIG_PATH, {"BTCUSDT": False, "STRKUSDT": False, "DOTUSDT": False})

    state = load_json(STATE_PATH, {})
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    any_dirty = False
    for symbol in SYMBOLS:
        if not cfg.get(symbol, False):
            log(f"[{symbol}] Выключен тумблером — пропуск")
            continue
        try:
            dirty = process_symbol(symbol, state, now_ms)
            if dirty:
                any_dirty = True
        except Exception as e:
            log(f"[{symbol}] Ошибка обработки: {e}")

    if any_dirty:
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
