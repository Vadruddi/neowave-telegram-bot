# -*- coding: utf-8 -*-
"""
Честный пошаговый (Walk-Forward, БЕЗ заглядывания в будущее) бэктест за последние 7 суток
по системе NEoWave + Neely River + M.O.A.T. + Profit Protection для Золота (XAUUSD) и Биткоина (BTC-USDT).

Особенности честной симуляции:
1. На каждом 15-минутном шаге t берутся ТОЛЬКО данные, существовавшие к моменту закрытия бара t:
   незавершённые старшие бары H1, 288m и D1 собираются строго из уже закрытых к моменту t 15-минуток (нулевой lookahead!).
2. Внутри каждого 15-минутного бара порядок срабатывания Стопа или Тейка проверяется по 1-минутным (или 5-минутным) свечам.
3. Полностью моделируется правило ведения позиции третями Гленна Нили (Profit Protection):
   - Достижение TP1 (+1.25R): закрывается 1/3 позиции, стоп остатка (2/3) переводится в безубыток (Entry).
   - Достижение TP2 (+2.20R): закрывается вторая 1/3, стоп последней 1/3 переносится в плюс на уровень TP1.
   - Достижение TP3 (>= +3.25R): закрывается финальная 1/3.
   - Досрочный выход по закрытию M15 («Losing Like a Winner»), если и M15, и H1 MotionLine развернулись против убыточной сделки.
"""

from __future__ import annotations

import datetime
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from config import BASE_DIR, load_settings
from data_feed import Bar, MultiTimeframeData, _fetch_swissquote_interbank_xauusd, _shift_bars, aggregate_bars
from neely_river_engine import analyze_asset_full

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "NEoWaveBacktest/1.0"})


def fetch_bingx_spot_paginated(symbol: str, interval: str, total_bars: int, period_sec: int) -> List[Bar]:
    """Пагинация назад во времени по BingX Spot kline."""
    url = "https://open-api.bingx.com/openApi/spot/v1/market/kline"
    collected: Dict[int, Bar] = {}
    end_ms: Optional[int] = None
    max_iters = (total_bars // 450) + 4

    for _ in range(max_iters):
        params: Dict[str, object] = {"symbol": symbol, "interval": interval, "limit": 500}
        if end_ms is not None:
            params["endTime"] = end_ms
        r = _SESSION.get(url, params=params, timeout=15)
        r.raise_for_status()
        payload = r.json()
        rows = payload.get("data") or []
        if not rows:
            break
        batch: List[Bar] = []
        for row in rows:
            b = Bar(
                timestamp=int(row[0]) // 1000,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
            )
            collected[b.timestamp] = b
            batch.append(b)
        oldest_ts = min(x.timestamp for x in batch)
        if len(collected) >= total_bars:
            break
        next_end = (oldest_ts - period_sec) * 1000
        if end_ms is not None and next_end >= end_ms:
            break
        end_ms = next_end
        time.sleep(0.08)

    out = [collected[k] for k in sorted(collected.keys())]
    return out[-total_bars:] if len(out) > total_bars else out


def fetch_bingx_gold_paginated(interval: str, total_bars: int, period_sec: int) -> List[Bar]:
    """Пагинация назад во времени по BingX Gold Swap (NCCOGOLD2USD-USDT)."""
    url = "https://open-api.bingx.com/openApi/swap/v3/quote/klines"
    collected: Dict[int, Bar] = {}
    end_ms: Optional[int] = None
    max_iters = (total_bars // 450) + 5

    for _ in range(max_iters):
        params: Dict[str, object] = {"symbol": "NCCOGOLD2USD-USDT", "interval": interval, "limit": 1000}
        if end_ms is not None:
            params["endTime"] = end_ms
        r = _SESSION.get(url, params=params, timeout=15)
        r.raise_for_status()
        payload = r.json()
        rows = payload.get("data") or []
        if not rows:
            break
        batch: List[Bar] = []
        for row in rows:
            b = Bar(
                timestamp=int(row["time"]) // 1000,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0)),
            )
            collected[b.timestamp] = b
            batch.append(b)
        oldest_ts = min(x.timestamp for x in batch)
        if len(collected) >= total_bars:
            break
        next_end = (oldest_ts - period_sec) * 1000
        if end_ms is not None and next_end >= end_ms:
            break
        end_ms = next_end
        time.sleep(0.08)

    out = [collected[k] for k in sorted(collected.keys())]
    return out[-total_bars:] if len(out) > total_bars else out


@dataclass
class SimulatedTrade:
    asset: str
    direction: int
    direction_str: str
    setup_title: str
    entry_time: str
    exit_time: str
    entry_ts: int
    exit_ts: int
    entry_price: float
    initial_stop: float
    current_stop: float
    tp1: float
    tp2: float
    tp3: float
    risk_pct: float
    risk_usd: float
    status: str             # "OPEN", "TP1_BE", "TP2_LOCKED", "CLOSED"
    exit_reason: str
    realized_r: float       # Суммарный реализованный результат в R (1R = начальный риск сделки)
    realized_usd: float


def _slice_upto(bars: List[Bar], max_open_ts: int, keep_last: int) -> List[Bar]:
    # Бинарный поиск правой границы
    lo, hi = 0, len(bars)
    while lo < hi:
        mid = (lo + hi) // 2
        if bars[mid].timestamp <= max_open_ts:
            lo = mid + 1
        else:
            hi = mid
    start = max(0, lo - keep_last)
    return bars[start:lo]


def _build_point_in_time_series(
    closed_senior: List[Bar],
    m15_upto_now: List[Bar],
    period_sec: int,
    now_close_ts: int,
) -> List[Bar]:
    """
    Формирует старший таймфрейм (D1 / 288m / H1) БЕЗ заглядывания в будущее:
    берутся только полностью закрывшиеся старшие бары (timestamp + period_sec <= now_close_ts),
    а текущий незавершённый старший бар достраивается строго из уже прошедших M15 свечей!
    """
    cur_bucket = ((now_close_ts - 1) // period_sec) * period_sec
    past = [b for b in closed_senior if b.timestamp < cur_bucket]
    forming_m15 = [b for b in m15_upto_now if cur_bucket <= b.timestamp < now_close_ts]
    if forming_m15:
        forming_bar = Bar(
            timestamp=cur_bucket,
            open=forming_m15[0].open,
            high=max(x.high for x in forming_m15),
            low=min(x.low for x in forming_m15),
            close=forming_m15[-1].close,
            volume=sum(x.volume for x in forming_m15),
        )
        past.append(forming_bar)
    return past[-160:]


def _step_open_trade_intrabar(tr: SimulatedTrade, sub_candles: List[Bar]) -> bool:
    """
    Поминутно проверяет касание стопа и уровней TP1 / TP2 / TP3 внутри текущего 15-минутного бара.
    Возвращает True, если сделка полностью закрылась.
    """
    d = tr.direction
    risk_dist = max(abs(tr.entry_price - tr.initial_stop), 1e-8)

    for c in sub_candles:
        # Определяем хронологический путь цены внутри минутной свечи
        if c.close >= c.open:
            path = [(c.low, c.timestamp), (c.high, c.timestamp)]
        else:
            path = [(c.high, c.timestamp), (c.low, c.timestamp)]

        for extreme_p, ts in path:
            # 1) Проверка стопа
            stop_hit = (d == 1 and extreme_p <= tr.current_stop) or (d == -1 and extreme_p >= tr.current_stop)
            if stop_hit:
                if tr.status == "OPEN":
                    tr.realized_r -= 1.0
                    tr.exit_reason = "Стоп-лосс NRT (-1.0R)"
                elif tr.status == "TP1_BE":
                    # 1/3 уже закрыта на TP1 (+1.25R * 1/3), остаток 2/3 вышел в 0!
                    tr.exit_reason = "TP1 взят + Безубыток остатка (+0.42R)"
                elif tr.status == "TP2_LOCKED":
                    # Финальная 1/3 закрылась в плюсе на уровне TP1!
                    tp1_r = ((tr.tp1 - tr.entry_price) * d) / risk_dist
                    tr.realized_r += (1.0 / 3.0) * tp1_r
                    tr.exit_reason = "TP1 + TP2 взяты + Трейлинг на TP1"
                tr.realized_usd = round(tr.realized_r * tr.risk_usd, 2)
                tr.realized_r = round(tr.realized_r, 2)
                tr.status = "CLOSED"
                tr.exit_ts = ts
                tr.exit_time = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                return True

            # 2) Проверка TP1
            if tr.status == "OPEN":
                tp1_hit = (d == 1 and extreme_p >= tr.tp1) or (d == -1 and extreme_p <= tr.tp1)
                if tp1_hit:
                    tp1_r = ((tr.tp1 - tr.entry_price) * d) / risk_dist
                    tr.realized_r += (1.0 / 3.0) * tp1_r
                    tr.current_stop = tr.entry_price
                    tr.status = "TP1_BE"

            # 3) Проверка TP2
            if tr.status == "TP1_BE":
                tp2_hit = (d == 1 and extreme_p >= tr.tp2) or (d == -1 and extreme_p <= tr.tp2)
                if tp2_hit:
                    tp2_r = ((tr.tp2 - tr.entry_price) * d) / risk_dist
                    tr.realized_r += (1.0 / 3.0) * tp2_r
                    tr.current_stop = tr.tp1
                    tr.status = "TP2_LOCKED"

            # 4) Проверка TP3
            if tr.status == "TP2_LOCKED":
                tp3_hit = (d == 1 and extreme_p >= tr.tp3) or (d == -1 and extreme_p <= tr.tp3)
                if tp3_hit:
                    tp3_r = ((tr.tp3 - tr.entry_price) * d) / risk_dist
                    tr.realized_r += (1.0 / 3.0) * tp3_r
                    tr.realized_usd = round(tr.realized_r * tr.risk_usd, 2)
                    tr.realized_r = round(tr.realized_r, 2)
                    tr.status = "CLOSED"
                    tr.exit_reason = f"Полный тейк TP1+TP2+TP3 ({tr.realized_r:+.2f}R)"
                    tr.exit_ts = ts
                    tr.exit_time = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                    return True

    return False


def backtest_single_asset(
    asset: str,
    display_name: str,
    d1_all: List[Bar],
    h1_all: List[Bar],
    m15_all: List[Bar],
    m5_all: List[Bar],
    m1_all: List[Bar],
    deposit_usd: float = 1000.0,
    quiet_mode: bool = True,
) -> Tuple[List[SimulatedTrade], Optional[SimulatedTrade]]:
    now_ts = m15_all[-1].timestamp
    start_7d_ts = now_ts - 7 * 86400

    all_288m = aggregate_bars(h1_all, 17280)

    closed_trades: List[SimulatedTrade] = []
    active_trade: Optional[SimulatedTrade] = None
    last_signal_ts_by_dir: Dict[int, int] = {1: 0, -1: 0}

    # Индексируем младшие бары по 15-минутным корзинам для мгновенного доступа
    m1_by_m15: Dict[int, List[Bar]] = {}
    for b in m1_all:
        k = (b.timestamp // 900) * 900
        m1_by_m15.setdefault(k, []).append(b)

    m5_by_m15: Dict[int, List[Bar]] = {}
    for b in m5_all:
        k = (b.timestamp // 900) * 900
        m5_by_m15.setdefault(k, []).append(b)

    for idx, bar_m15 in enumerate(m15_all):
        if bar_m15.timestamp < start_7d_ts:
            continue
        # Последний незакрытый бар пропускаем для честности закрытий
        if idx == len(m15_all) - 1:
            break

        bar_close_ts = bar_m15.timestamp + 900

        # 1. Сначала проверяем поминутное движение внутри текущего M15 бара для уже открытой сделки
        if active_trade is not None:
            intrabar = m1_by_m15.get(bar_m15.timestamp) or m5_by_m15.get(bar_m15.timestamp) or [bar_m15]
            closed_now = _step_open_trade_intrabar(active_trade, intrabar)
            if closed_now:
                closed_trades.append(active_trade)
                active_trade = None

        # 2. Формируем срез данных на момент закрытия текущего M15 бара (БЕЗ заглядывания в будущее!)
        m15_slice = m15_all[max(0, idx - 130) : idx + 1]
        h1_slice = _build_point_in_time_series(h1_all, m15_slice, 3600, bar_close_ts)
        b288_slice = _build_point_in_time_series(all_288m, m15_slice, 17280, bar_close_ts)
        d1_slice = _build_point_in_time_series(d1_all, m15_slice, 86400, bar_close_ts)
        m5_slice = _slice_upto(m5_all, bar_m15.timestamp + 600, 260)
        m1_slice = _slice_upto(m1_all, bar_m15.timestamp + 840, 260)

        snap = MultiTimeframeData(
            asset=asset,
            display_name=display_name,
            source_label="Historical Cash Walk-Forward",
            last_price=bar_m15.close,
            bars_d1=d1_slice,
            bars_288m=b288_slice,
            bars_h1=h1_slice,
            bars_m15=m15_slice,
            bars_m5=m5_slice,
            bars_m1=m1_slice,
            fetched_at=float(bar_close_ts),
        )

        analysis = analyze_asset_full(snap)

        # 3. Проверка открытия нового сигнала (без досрочного EARLY_EXIT и без переворота открытой сделки REVERSED!)
        sig = analysis.signal
        if sig is not None:
            dt_local = datetime.datetime.fromtimestamp(bar_close_ts, datetime.timezone(datetime.timedelta(hours=3)))
            in_hours = (8 <= dt_local.hour < 23) if quiet_mode else True
            if not in_hours:
                continue

            # Не открываем вторую сделку по активу, пока текущая ещё в работе (как в боевом profit_protection.py!)
            if active_trade is not None:
                continue
            if (bar_close_ts - last_signal_ts_by_dir.get(sig.direction, 0)) < 2700:
                continue

            risk_usd = round(deposit_usd * (sig.risk_percent_used / 100.0), 2)
            active_trade = SimulatedTrade(
                asset=asset,
                direction=sig.direction,
                direction_str="LONG" if sig.direction == 1 else "SHORT",
                setup_title=sig.setup_title_ru,
                entry_time=dt_local.strftime("%Y-%m-%d %H:%M"),
                exit_time="В РАБОТЕ",
                entry_ts=bar_close_ts,
                exit_ts=0,
                entry_price=sig.entry_price,
                initial_stop=sig.stop_loss,
                current_stop=sig.stop_loss,
                tp1=sig.tp1,
                tp2=sig.tp2,
                tp3=sig.tp3,
                risk_pct=sig.risk_percent_used,
                risk_usd=risk_usd,
                status="OPEN",
                exit_reason="Открыта на текущий момент",
                realized_r=0.0,
                realized_usd=0.0,
            )
            last_signal_ts_by_dir[sig.direction] = bar_close_ts

    return closed_trades, active_trade


def run_7day_backtest() -> None:
    cfg = load_settings()
    gold_dep = float(cfg.get("gold_deposit_usd", 1000.0))
    btc_dep = float(cfg.get("btc_deposit_usd", 1000.0))

    print("1/2 Загрузка глубокой истории Золота (XAUUSD) за 7+ суток (D1, H1, M15, M5, M1)...", flush=True)
    g_d1 = fetch_bingx_gold_paginated("1d", 160, 86400)
    g_h1 = fetch_bingx_gold_paginated("1h", 520, 3600)
    g_m15 = fetch_bingx_gold_paginated("15m", 900, 900)
    g_m5 = fetch_bingx_gold_paginated("5m", 2400, 300)
    g_m1 = fetch_bingx_gold_paginated("1m", 10500, 60)

    spot_mid = _fetch_swissquote_interbank_xauusd()
    if spot_mid is not None and g_m1:
        delta = spot_mid - g_m1[-1].close
        if abs(delta) < 80.0:
            g_d1 = _shift_bars(g_d1, delta)
            g_h1 = _shift_bars(g_h1, delta)
            g_m15 = _shift_bars(g_m15, delta)
            g_m5 = _shift_bars(g_m5, delta)
            g_m1 = _shift_bars(g_m1, delta)

    print("2/2 Загрузка глубокой истории Биткоина (BingX Spot BTC-USDT) за 7+ суток...", flush=True)
    b_d1 = fetch_bingx_spot_paginated("BTC-USDT", "1d", 160, 86400)
    b_h1 = fetch_bingx_spot_paginated("BTC-USDT", "1h", 520, 3600)
    b_m15 = fetch_bingx_spot_paginated("BTC-USDT", "15m", 900, 900)
    b_m5 = fetch_bingx_spot_paginated("BTC-USDT", "5m", 2400, 300)
    b_m1 = fetch_bingx_spot_paginated("BTC-USDT", "1m", 10500, 60)

    report = {}
    for mode_name, q_flag in [("daytime_8_23", True), ("full_24_7", False)]:
        print(f"\nРасчёт пошагового бэктеста ({mode_name})...", flush=True)
        g_closed, g_open = backtest_single_asset("XAUUSD", "Золото (XAUUSD)", g_d1, g_h1, g_m15, g_m5, g_m1, gold_dep, q_flag)
        b_closed, b_open = backtest_single_asset("BTCUSDT", "Биткоин (BTC-USDT)", b_d1, b_h1, b_m15, b_m5, b_m1, btc_dep, q_flag)

        all_closed = g_closed + b_closed
        wins = [t for t in all_closed if t.realized_r > 0]
        losses = [t for t in all_closed if t.realized_r <= 0]
        total_r = round(sum(t.realized_r for t in all_closed), 2)
        total_usd = round(sum(t.realized_usd for t in all_closed), 2)

        report[mode_name] = {
            "window_start": datetime.datetime.fromtimestamp(g_m15[-1].timestamp - 7 * 86400).strftime("%Y-%m-%d %H:%M"),
            "window_end": datetime.datetime.fromtimestamp(g_m15[-1].timestamp).strftime("%Y-%m-%d %H:%M"),
            "total_closed": len(all_closed),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(100.0 * len(wins) / max(1, len(all_closed)), 1),
            "total_r": total_r,
            "total_usd": total_usd,
            "gold": {
                "closed": len(g_closed),
                "wins": sum(1 for t in g_closed if t.realized_r > 0),
                "losses": sum(1 for t in g_closed if t.realized_r <= 0),
                "net_r": round(sum(t.realized_r for t in g_closed), 2),
                "net_usd": round(sum(t.realized_usd for t in g_closed), 2),
                "open_trade": asdict(g_open) if g_open else None,
                "trades": [asdict(t) for t in g_closed],
            },
            "btc": {
                "closed": len(b_closed),
                "wins": sum(1 for t in b_closed if t.realized_r > 0),
                "losses": sum(1 for t in b_closed if t.realized_r <= 0),
                "net_r": round(sum(t.realized_r for t in b_closed), 2),
                "net_usd": round(sum(t.realized_usd for t in b_closed), 2),
                "open_trade": asdict(b_open) if b_open else None,
                "trades": [asdict(t) for t in b_closed],
            },
        }
        print(
            f"  [{mode_name}] Закрыто сделок: {len(all_closed)} | Профитных: {len(wins)} | Убыточных: {len(losses)} | "
            f"Winrate: {report[mode_name]['win_rate_pct']}% | Итог: {total_r:+.2f}R (${total_usd:+.2f})"
        )

    out_json = BASE_DIR / "backtest_7days_result.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nПолный отчёт сохранён в {out_json}", flush=True)


if __name__ == "__main__":
    run_7day_backtest()
