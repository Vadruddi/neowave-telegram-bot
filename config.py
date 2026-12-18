# -*- coding: utf-8 -*-
"""
Конфигурация и хранилище настроек пользователя NEoWave + Neely River Telegram Bot.
Все настройки сохраняются автоматически в settings.json, чтобы новичку не нужно было править код.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "settings.json"
DB_PATH = BASE_DIR / "signals.db"
CHARTS_DIR = BASE_DIR / "charts"
CHARTS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS: Dict[str, Any] = {
    "telegram_token": "",
    "chat_ids": [],
    "owner_chat_id": None,
    # Управление риском: для Золота (% депозита), для BTC и ETH — фиксированный стоп в долларах ($)
    "gold_deposit_usd": 1000.0,
    "btc_deposit_usd": 1000.0,
    "eth_deposit_usd": 1000.0,
    "crypto_risk_usd": 30.0,
    "risk_percent": 1.0,
    # Умный дневной режим: новые входы с 08:00 до 23:00 по часовому поясу трейдера (UTC+3 по умолчанию), ведение открытых — 24/7
    "quiet_mode_enabled": True,
    "active_hour_start": 8,
    "active_hour_end": 23,
    "timezone_offset_hours": 3,
    # Интервал сканирования рынка (сек.)
    "scan_interval_sec": 60,
    # Настройки источников данных
    "btc_exchange": "BingX",
    "btc_spot_symbol": "BTC-USDT",
    "eth_spot_symbol": "ETH-USDT",
    "gold_mt5_symbol": "XAUUSD",
    # Ручная поправка цены XAUUSD под спред конкретного брокера MT5 (если мост MT5 не запущен)
    "gold_broker_offset_usd": 0.0,
    "use_swissquote_spot_calibration": True,
    # Порог качества сигнала: "strict" (только сильные подтверждения) или "normal" (интрадей поток + волны)
    "signal_sensitivity": "normal",
}

_LOCK = threading.RLock()


def load_settings() -> Dict[str, Any]:
    with _LOCK:
        data = dict(DEFAULT_SETTINGS)
        if SETTINGS_PATH.exists():
            try:
                raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data.update(raw)
            except Exception:
                pass
        else:
            save_settings(data)
        return data


def save_settings(data: Dict[str, Any]) -> None:
    with _LOCK:
        merged = dict(DEFAULT_SETTINGS)
        merged.update(data)
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS_PATH)


def update_setting(key: str, value: Any) -> Dict[str, Any]:
    with _LOCK:
        cfg = load_settings()
        cfg[key] = value
        save_settings(cfg)
        return cfg


def register_chat_id(chat_id: int) -> bool:
    """Регистрирует Chat ID пользователя при нажатии /start в Telegram. Возвращает True, если новый."""
    with _LOCK:
        cfg = load_settings()
        chat_ids: List[int] = [int(x) for x in cfg.get("chat_ids", [])]
        if cfg.get("owner_chat_id") is None:
            cfg["owner_chat_id"] = int(chat_id)
        is_new = int(chat_id) not in chat_ids
        if is_new:
            chat_ids.append(int(chat_id))
            cfg["chat_ids"] = chat_ids
        save_settings(cfg)
        return is_new
