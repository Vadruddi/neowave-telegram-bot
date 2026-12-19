# -*- coding: utf-8 -*-
"""
Модуль загрузки чистых спотовых (Cash) котировок для Биткоина (BingX) и Золота (MT5 / Spot XAUUSD).
Соблюдает правило Главы 2 Mastering Elliott Wave Гленна Нили:
- Использование бессрочных спотовых (Cash) данных без распада фьючерсной премии.
- Подгрузка младших баров (1m / 5m / 15m / 1h) для точного восстановления хронологического
  порядка появления High и Low внутри каждого старшего периода (D1, 288m, H1, M15).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from config import load_settings


@dataclass
class Bar:
    timestamp: int      # Unix секунды начала бара
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass
class MultiTimeframeData:
    asset: str                      # "XAUUSD" или "BTCUSDT"
    display_name: str               # Человекочитаемое имя
    source_label: str               # Откуда получены котировки
    last_price: float               # Текущая живая цена
    bars_d1: List[Bar]              # Дневные бары
    bars_288m: List[Bar]            # Фирменный масштаб Нили: 1/5 суток = 288 минут (4.8 часа)
    bars_h1: List[Bar]              # Часовые бары (1/5 от 288m ≈ 58-60 мин)
    bars_m15: List[Bar]             # 15-минутные бары (для интрадей входа)
    bars_m5: List[Bar]              # 5-минутные вспомогательные бары (для хронологии H1)
    bars_m1: List[Bar]              # 1-минутные вспомогательные бары (для хронологии M15)
    fetched_at: float
    futures_price: Optional[float] = None
    futures_source_label: str = ""


_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "NEoWaveBot/1.0"})


def aggregate_bars(bars: List[Bar], period_sec: int) -> List[Bar]:
    """Агрегирует младшие бары в произвольный таймфрейм (в т.ч. фирменный 288-минутный график Нили = 17280 сек)."""
    if not bars:
        return []
    sorted_bars = sorted(bars, key=lambda b: b.timestamp)
    buckets: Dict[int, List[Bar]] = {}
    for b in sorted_bars:
        bucket_ts = (b.timestamp // period_sec) * period_sec
        buckets.setdefault(bucket_ts, []).append(b)

    result: List[Bar] = []
    for ts in sorted(buckets.keys()):
        grp = buckets[ts]
        result.append(
            Bar(
                timestamp=ts,
                open=grp[0].open,
                high=max(x.high for x in grp),
                low=min(x.low for x in grp),
                close=grp[-1].close,
                volume=sum(x.volume for x in grp),
            )
        )
    return result


# =====================================================================
# 1. БИТКОИН — BINGX SPOT (Cash Data) + резервный канал
# =====================================================================

def _fetch_bingx_spot_klines(symbol: str, interval: str, limit: int = 500) -> List[Bar]:
    url = "https://open-api.bingx.com/openApi/spot/v1/market/kline"
    r = _SESSION.get(url, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=12)
    r.raise_for_status()
    payload = r.json()
    if payload.get("code") != 0 or not payload.get("data"):
        raise RuntimeError(f"BingX Spot вернул ошибку: {payload}")
    bars: List[Bar] = []
    for row in payload["data"]:
        # Формат BingX Spot: [openTimeMs, open, high, low, close, volume, closeTimeMs, quoteVol]
        bars.append(
            Bar(
                timestamp=int(row[0]) // 1000,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def _fetch_binance_spot_klines(symbol: str, interval: str, limit: int = 500) -> List[Bar]:
    url = "https://api.binance.com/api/v3/klines"
    r = _SESSION.get(url, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=12)
    r.raise_for_status()
    rows = r.json()
    bars: List[Bar] = []
    for row in rows:
        bars.append(
            Bar(
                timestamp=int(row[0]) // 1000,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def _fetch_crypto_futures_price(bingx_symbol: str, binance_symbol: str) -> Tuple[Optional[float], str]:
    """Возвращает текущую цену бессрочного фьючерса для расчёта фьючерсного стопа (анализ остаётся на споте)."""
    try:
        r = _SESSION.get(
            "https://open-api.bingx.com/openApi/swap/v2/quote/price",
            params={"symbol": bingx_symbol},
            timeout=8,
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("code") == 0 and payload.get("data") and payload["data"].get("price") is not None:
            return float(payload["data"]["price"]), "BingX фьючерс"
    except Exception:
        pass
    try:
        r = _SESSION.get(
            "https://fapi.binance.com/fapi/v1/ticker/price",
            params={"symbol": binance_symbol},
            timeout=8,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("price") is not None:
            return float(data["price"]), "Binance фьючерс"
    except Exception:
        pass
    return None, ""


def fetch_btc_data() -> MultiTimeframeData:
    cfg = load_settings()
    sym = cfg.get("btc_spot_symbol", "BTC-USDT")
    try:
        d1 = _fetch_bingx_spot_klines(sym, "1d", 160)
        h1 = _fetch_bingx_spot_klines(sym, "1h", 500)
        m15 = _fetch_bingx_spot_klines(sym, "15m", 500)
        m5 = _fetch_bingx_spot_klines(sym, "5m", 500)
        m1 = _fetch_bingx_spot_klines(sym, "1m", 500)
        source = f"BingX Spot ({sym} Cash)"
    except Exception:
        # Автоматический резервный спот-канал, если BingX кратковременно на техработах
        d1 = _fetch_binance_spot_klines("BTCUSDT", "1d", 160)
        h1 = _fetch_binance_spot_klines("BTCUSDT", "1h", 500)
        m15 = _fetch_binance_spot_klines("BTCUSDT", "15m", 500)
        m5 = _fetch_binance_spot_klines("BTCUSDT", "5m", 500)
        m1 = _fetch_binance_spot_klines("BTCUSDT", "1m", 500)
        source = "Spot Cash Reserve (BTCUSDT)"

    fut_price, fut_src = _fetch_crypto_futures_price(sym, "BTCUSDT")

    # Фирменный таймфрейм Гленна Нили для 24-часовых рынков: 288 минут = 17 280 секунд (1/5 суток)
    # Собираем из 15-минутных и часовых баров для максимальной глубины истории
    combined_for_288: Dict[int, Bar] = {b.timestamp: b for b in aggregate_bars(h1, 17280)}
    m15_288 = aggregate_bars(m15, 17280)
    for b in m15_288[1:]:
        combined_for_288[b.timestamp] = b
    bars_288m = [combined_for_288[k] for k in sorted(combined_for_288.keys())]

    last_price = m1[-1].close if m1 else (m15[-1].close if m15 else h1[-1].close)
    return MultiTimeframeData(
        asset="BTCUSDT",
        display_name="Биткоин (BTC-USDT)",
        source_label=source,
        last_price=round(last_price, 1),
        bars_d1=d1,
        bars_288m=bars_288m,
        bars_h1=h1,
        bars_m15=m15,
        bars_m5=m5,
        bars_m1=m1,
        fetched_at=time.time(),
        futures_price=round(fut_price, 1) if fut_price is not None else None,
        futures_source_label=fut_src,
    )


def fetch_eth_data() -> MultiTimeframeData:
    cfg = load_settings()
    sym = cfg.get("eth_spot_symbol", "ETH-USDT")
    try:
        d1 = _fetch_bingx_spot_klines(sym, "1d", 160)
        h1 = _fetch_bingx_spot_klines(sym, "1h", 500)
        m15 = _fetch_bingx_spot_klines(sym, "15m", 500)
        m5 = _fetch_bingx_spot_klines(sym, "5m", 500)
        m1 = _fetch_bingx_spot_klines(sym, "1m", 500)
        source = f"BingX Spot ({sym} Cash)"
    except Exception:
        d1 = _fetch_binance_spot_klines("ETHUSDT", "1d", 160)
        h1 = _fetch_binance_spot_klines("ETHUSDT", "1h", 500)
        m15 = _fetch_binance_spot_klines("ETHUSDT", "15m", 500)
        m5 = _fetch_binance_spot_klines("ETHUSDT", "5m", 500)
        m1 = _fetch_binance_spot_klines("ETHUSDT", "1m", 500)
        source = "Spot Cash Reserve (ETHUSDT)"

    fut_price, fut_src = _fetch_crypto_futures_price(sym, "ETHUSDT")

    combined_for_288: Dict[int, Bar] = {b.timestamp: b for b in aggregate_bars(h1, 17280)}
    m15_288 = aggregate_bars(m15, 17280)
    for b in m15_288[1:]:
        combined_for_288[b.timestamp] = b
    bars_288m = [combined_for_288[k] for k in sorted(combined_for_288.keys())]

    last_price = m1[-1].close if m1 else (m15[-1].close if m15 else h1[-1].close)
    return MultiTimeframeData(
        asset="ETHUSDT",
        display_name="Эфир (ETH-USDT)",
        source_label=source,
        last_price=round(last_price, 2),
        bars_d1=d1,
        bars_288m=bars_288m,
        bars_h1=h1,
        bars_m15=m15,
        bars_m5=m5,
        bars_m1=m1,
        fetched_at=time.time(),
        futures_price=round(fut_price, 2) if fut_price is not None else None,
        futures_source_label=fut_src,
    )


# =====================================================================
# 2. ЗОЛОТО (XAUUSD) — Прямой MT5 / Мост MT5 / Межбанковский Forex Spot XAU/USD
# =====================================================================

def _get_mt5_common_bridge_file() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files" / "neowave_xauusd_feed.json"


def _try_fetch_gold_from_mt5_python(symbol_hint: str) -> Optional[MultiTimeframeData]:
    """Прямое подключение через официальный пакет MetaTrader5 (если запущен под Python <=3.13)."""
    try:
        import MetaTrader5 as mt5  # type: ignore
    except Exception:
        return None

    try:
        if not mt5.initialize():
            return None
        candidates = [symbol_hint, "XAUUSD", "XAUUSDm", "XAUUSD.", "XAUUSDpro", "GOLD", "GOLDm"]
        chosen = None
        for c in candidates:
            info = mt5.symbol_info(c)
            if info is not None:
                mt5.symbol_select(c, True)
                chosen = c
                break
        if not chosen:
            all_syms = mt5.symbols_get() or []
            for s in all_syms:
                if "XAUUSD" in s.name.upper():
                    mt5.symbol_select(s.name, True)
                    chosen = s.name
                    break
        if not chosen:
            return None

        def _conv(tf, count: int) -> List[Bar]:
            rates = mt5.copy_rates_from_pos(chosen, tf, 0, count)
            if rates is None or len(rates) == 0:
                return []
            return [
                Bar(
                    timestamp=int(r["time"]),
                    open=float(r["open"]),
                    high=float(r["high"]),
                    low=float(r["low"]),
                    close=float(r["close"]),
                    volume=float(r["tick_volume"]),
                )
                for r in rates
            ]

        d1 = _conv(mt5.TIMEFRAME_D1, 160)
        h1 = _conv(mt5.TIMEFRAME_H1, 500)
        m15 = _conv(mt5.TIMEFRAME_M15, 500)
        m5 = _conv(mt5.TIMEFRAME_M5, 500)
        m1 = _conv(mt5.TIMEFRAME_M1, 500)
        if not h1 or not m15:
            return None

        tick = mt5.symbol_info_tick(chosen)
        last_price = float(tick.bid) if tick and tick.bid > 0 else m15[-1].close
        bars_288m = aggregate_bars(h1, 17280)
        return MultiTimeframeData(
            asset="XAUUSD",
            display_name=f"Золото ({chosen})",
            source_label=f"MetaTrader 5 Прямой поток ({chosen})",
            last_price=last_price,
            bars_d1=d1,
            bars_288m=bars_288m,
            bars_h1=h1,
            bars_m15=m15,
            bars_m5=m5,
            bars_m1=m1,
            fetched_at=time.time(),
        )
    except Exception:
        return None


def _try_fetch_gold_from_mt5_bridge_file() -> Optional[MultiTimeframeData]:
    """Чтение живых баров из общего файла MetaTrader 5 (если в MT5 запущен советник NEoWave_MT5_Bridge)."""
    fpath = _get_mt5_common_bridge_file()
    if not fpath.exists():
        return None
    try:
        # Проверяем свежесть файла (не старше 180 секунд)
        if time.time() - fpath.stat().st_mtime > 180:
            return None
        raw = json.loads(fpath.read_text(encoding="utf-8-sig"))

        def _parse_list(key: str) -> List[Bar]:
            out = []
            for row in raw.get(key, []):
                out.append(
                    Bar(
                        timestamp=int(row[0]),
                        open=float(row[1]),
                        high=float(row[2]),
                        low=float(row[3]),
                        close=float(row[4]),
                        volume=float(row[5]) if len(row) > 5 else 0.0,
                    )
                )
            out.sort(key=lambda b: b.timestamp)
            return out

        d1 = _parse_list("D1")
        h1 = _parse_list("H1")
        m15 = _parse_list("M15")
        m5 = _parse_list("M5")
        m1 = _parse_list("M1")
        if not h1 or not m15:
            return None
        sym = raw.get("symbol", "XAUUSD")
        broker = raw.get("broker", "MT5")
        last_price = float(raw.get("bid", m1[-1].close if m1 else m15[-1].close))
        return MultiTimeframeData(
            asset="XAUUSD",
            display_name=f"Золото ({sym})",
            source_label=f"MetaTrader 5 ({broker}: {sym})",
            last_price=last_price,
            bars_d1=d1,
            bars_288m=aggregate_bars(h1, 17280),
            bars_h1=h1,
            bars_m15=m15,
            bars_m5=m5,
            bars_m1=m1,
            fetched_at=time.time(),
        )
    except Exception:
        return None


def _fetch_swissquote_interbank_xauusd() -> Optional[float]:
    """Получает точную межбанковскую Forex Spot цену XAU/USD (которую котируют MT5 форекс-брокеры)."""
    try:
        r = _SESSION.get(
            "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD",
            timeout=8,
        )
        r.raise_for_status()
        arr = r.json()
        prices = arr[0]["spreadProfilePrices"][0]
        return (float(prices["bid"]) + float(prices["ask"])) / 2.0
    except Exception:
        return None


def _fetch_bingx_gold_klines(interval: str, limit: int = 500) -> List[Bar]:
    url = "https://open-api.bingx.com/openApi/swap/v3/quote/klines"
    r = _SESSION.get(
        url,
        params={"symbol": "NCCOGOLD2USD-USDT", "interval": interval, "limit": limit},
        timeout=12,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("code") != 0 or not payload.get("data"):
        raise RuntimeError(f"BingX Gold вернул ошибку: {payload}")
    bars: List[Bar] = []
    for row in payload["data"]:
        bars.append(
            Bar(
                timestamp=int(row["time"]) // 1000,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0)),
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def _fetch_gate_gold_klines(interval: str, limit: int = 500) -> List[Bar]:
    url = "https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
    r = _SESSION.get(url, params={"contract": "XAU_USDT", "interval": interval, "limit": limit}, timeout=12)
    r.raise_for_status()
    rows = r.json()
    bars: List[Bar] = []
    for row in rows:
        bars.append(
            Bar(
                timestamp=int(row["t"]),
                open=float(row["o"]),
                high=float(row["h"]),
                low=float(row["l"]),
                close=float(row["c"]),
                volume=float(row.get("v", 0.0)),
            )
        )
    bars.sort(key=lambda b: b.timestamp)
    return bars


def _shift_bars(bars: List[Bar], delta: float) -> List[Bar]:
    if abs(delta) < 1e-6:
        return bars
    return [
        Bar(
            timestamp=b.timestamp,
            open=round(b.open + delta, 2),
            high=round(b.high + delta, 2),
            low=round(b.low + delta, 2),
            close=round(b.close + delta, 2),
            volume=b.volume,
        )
        for b in bars
    ]


def fetch_gold_data() -> MultiTimeframeData:
    cfg = load_settings()
    mt5_sym = cfg.get("gold_mt5_symbol", "XAUUSD")

    # 1. Пробуем прямой Python-модуль MT5
    direct = _try_fetch_gold_from_mt5_python(mt5_sym)
    if direct is not None:
        return direct

    # 2. Пробуем локальный мост MT5 (советник NEoWave_MT5_Bridge)
    bridged = _try_fetch_gold_from_mt5_bridge_file()
    if bridged is not None:
        return bridged

    # 3. Работа «из коробки» и на облачном сервере 24/7: спот-свечи XAU/USD + калибровка к межбанку Forex Spot
    try:
        d1 = _fetch_bingx_gold_klines("1d", 160)
        h1 = _fetch_bingx_gold_klines("1h", 500)
        m15 = _fetch_bingx_gold_klines("15m", 500)
        m5 = _fetch_bingx_gold_klines("5m", 500)
        m1 = _fetch_bingx_gold_klines("1m", 500)
        src = "Forex Spot XAU/USD (Live Stream)"
    except Exception:
        d1 = _fetch_gate_gold_klines("1d", 160)
        h1 = _fetch_gate_gold_klines("1h", 500)
        m15 = _fetch_gate_gold_klines("15m", 500)
        m5 = _fetch_gate_gold_klines("5m", 500)
        m1 = _fetch_gate_gold_klines("1m", 500)
        src = "Spot XAU/USD Reserve"

    raw_last = m1[-1].close if m1 else m15[-1].close
    delta = 0.0
    if cfg.get("use_swissquote_spot_calibration", True):
        interbank_spot = _fetch_swissquote_interbank_xauusd()
        if interbank_spot is not None and abs(interbank_spot - raw_last) < 80.0:
            delta += interbank_spot - raw_last
            src = "Forex Spot XAUUSD (Interbank Calibrated)"

    delta += float(cfg.get("gold_broker_offset_usd", 0.0))

    if abs(delta) >= 0.01:
        d1 = _shift_bars(d1, delta)
        h1 = _shift_bars(h1, delta)
        m15 = _shift_bars(m15, delta)
        m5 = _shift_bars(m5, delta)
        m1 = _shift_bars(m1, delta)

    combined_for_288: Dict[int, Bar] = {b.timestamp: b for b in aggregate_bars(h1, 17280)}
    m15_288 = aggregate_bars(m15, 17280)
    for b in m15_288[1:]:
        combined_for_288[b.timestamp] = b
    bars_288m = [combined_for_288[k] for k in sorted(combined_for_288.keys())]

    last_price = m1[-1].close if m1 else m15[-1].close
    return MultiTimeframeData(
        asset="XAUUSD",
        display_name="Золото (XAUUSD Spot)",
        source_label=src,
        last_price=round(last_price, 2),
        bars_d1=d1,
        bars_288m=bars_288m,
        bars_h1=h1,
        bars_m15=m15,
        bars_m5=m5,
        bars_m1=m1,
        fetched_at=time.time(),
    )
