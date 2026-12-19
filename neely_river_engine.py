# -*- coding: utf-8 -*-
"""
Движок Neely River Trading (NRT) + Индекс M.O.A.T. + Топ-Даун Гибридный Генератор Сигналов.

Реализует торговую парадигму Гленна Нили:
1. Канал «Реки» в логарифмическом масштабе Base 2:
   - Северный берег (75%..100%) и Южный берег (0%..25%) — зоны турбулентности и водоворотов.
   - Горизонт событий (Event Horizon — рубежи 25% и 75%).
   - Середина реки (25%..75%) — зона ускорения чистого потока; детектор «Озеро vs Река» и River Speed (%).
2. MotionLine (усовершенствованная свинг-линия Нили по мотивам Ганна): отслеживает смену контроля по структурным пикам/впадинам.
3. Определение доминирующей группы трейдеров «у руля» (Who is in Charge):
   - Трендовики (Trend Followers) — ускорение в середине реки / пробой по потоку.
   - Охотники за скидками (Bargain Hunters) — коррекционный откат 33%..66% внутри реки с замедлением скорости (:3).
   - Ловцы вершин и доньев (Top & Bottom Pickers) — среда «Озеро» или отбой от берегов при экстремуме MOAT.
4. MOAT Index (Multiple Order Accumulation Tabulator): карта зон плотного скопления ордеров по M15 + H1 + 288m.
5. Объективный Стоп-Лосс NRT (точка, где все 3 группы теряют контроль над таймфреймом), расчёт лота под риск 1% (0.5% в средней фазе) и ступенчатые цели 1/3 + 1/3 + 1/3 с соотношением Прибыль/Риск >= 3:1.
"""

from __future__ import annotations

import datetime
import math
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from config import load_settings
from data_feed import Bar, MultiTimeframeData
from neowave_engine import NEoWaveReport, analyze_neowave
from wave_chart import Monowave, WaveChart, build_wave_chart, from_log2, to_log2


@dataclass
class RiverChannel:
    environment: str            # "RIVER_UP", "RIVER_DOWN", "LAKE"
    environment_ru: str
    slope_log2_per_unit: float
    width_log2: float
    river_speed_pct: float      # Скорость потока в % от нормы (как в сканере NRT Нили)
    # Значения границ канала на текущей (последней) точке времени
    north_bank: float           # 100%
    upper_horizon: float        # 75% (Event Horizon)
    center_line: float          # 50%
    lower_horizon: float        # 25% (Event Horizon)
    south_bank: float           # 0%
    position_in_river_pct: float  # Положение цены от 0% (южный берег) до 100% (северный берег)
    zone_ru: str
    # Координаты для отрисовки наклонных линий канала на PNG-графике (u_start, u_end и log2 на концах)
    u_start: int
    u_end: int
    south_log_start: float
    south_log_end: float

    def bounds_at_unit(self, u: int) -> Tuple[float, float, float, float, float]:
        """Возвращает (south, lower_eh, center, upper_eh, north) в ценах для точки времени u."""
        if self.u_end == self.u_start:
            frac = 1.0
        else:
            frac = (u - self.u_start) / (self.u_end - self.u_start)
        s_log = self.south_log_start + frac * (self.south_log_end - self.south_log_start)
        w = self.width_log2
        return (
            from_log2(s_log),
            from_log2(s_log + 0.25 * w),
            from_log2(s_log + 0.50 * w),
            from_log2(s_log + 0.75 * w),
            from_log2(s_log + 1.00 * w),
        )


@dataclass
class MOATProfile:
    oscillator: float                   # 0..100 (>=76 Перекупленность, <=24 Перепроданность)
    state_ru: str
    nearest_support_zone: Optional[Tuple[float, float]]
    nearest_resistance_zone: Optional[Tuple[float, float]]
    dense_zones: List[Tuple[float, float, float]]  # [(low_p, high_p, intensity_0_1), ...] для отрисовки на графике
    in_fast_vacuum: bool                # Находится ли цена в «вакууме» между зонами ордеров (быстрое скольжение)


@dataclass
class NeelyRiverState:
    timeframe: str
    river: RiverChannel
    motion_line_dir: int                # +1 (восходящий свинг-контроль) или -1 (нисходящий)
    motion_stop_price: float            # Структурный уровень слома MotionLine
    dominant_group_code: str            # "TREND_FOLLOWERS", "BARGAIN_HUNTERS", "TOP_BOTTOM_PICKERS"
    dominant_group_ru: str
    dominant_action_ru: str
    pullback_retracement_pct: float


@dataclass
class TradeSignal:
    signal_id: str
    asset: str
    display_name: str
    direction: int                      # +1 = LONG, -1 = SHORT
    direction_str: str                  # "LONG" / "SHORT"
    entry_timeframe: str                # "M15" (в контексте H1 + 288m + D1)
    created_ts: float
    entry_price: float
    stop_loss: float                    # Объективный стоп NRT, где все 3 группы теряют контроль
    breakeven_trigger: float            # Рубеж перевода риска в ноль (Risk to Zero)
    tp1: float                          # Фиксация 1/3 + стоп в безубыток
    tp2: float                          # Фиксация второй 1/3 + стоп на TP1
    tp3: float                          # Финальная 1/3 (3:1+ или цель NEoWave / старшего канала)
    rr_ratio: float                     # Итоговое соотношение Прибыль / Риск к TP3 (>= 3.0)
    confidence_score: float             # 0..100
    risk_percent_used: float            # 1.0% (или 0.5% в средней фазе Reverse Logic)
    risk_usd: float
    position_size_label: str            # Готовый расчёт лота для MT5 или объёма BTC/USDT для BingX
    setup_title_ru: str
    reasons_ru: List[str]
    futures_stop_loss: Optional[float] = None
    futures_basis: Optional[float] = None
    futures_source_label: str = ""


@dataclass
class FullAssetAnalysis:
    data: MultiTimeframeData
    chart_d1: WaveChart
    chart_288m: WaveChart
    chart_h1: WaveChart
    chart_m15: WaveChart
    neo_d1: NEoWaveReport
    neo_288m: NEoWaveReport
    neo_h1: NEoWaveReport
    neo_m15: NEoWaveReport
    nrt_h1: NeelyRiverState
    nrt_m15: NeelyRiverState
    moat: MOATProfile
    top_down_bias_dir: int              # Сводный вектор старших ТФ (+1 / -1 / 0)
    top_down_summary_ru: str
    signal: Optional[TradeSignal]       # Готовый сигнал, если все условия сошлись прямо сейчас
    watch_hint_ru: str                  # Что ждём, если сигнала прямо в эту минуту нет
    ict_sweeps: Dict[str, Tuple[int, Optional[float]]] = field(default_factory=dict)
    ict_sweeps_summary_ru: str = ""


def detect_liquidity_sweep(bars: List[Bar], lookback: int = 24, recent_n: int = 3) -> Tuple[int, Optional[float]]:
    """
    Информационный детектор ICT Liquidity Sweep (снятие ликвидности) на одном таймфрейме.
    НЕ влияет на фильтр сигналов — служит только как визуальное доп. подтверждение для трейдера.
    """
    if len(bars) < lookback + recent_n + 2:
        return 0, None

    hist = bars[-(lookback + recent_n):-recent_n]
    recent = bars[-recent_n:]
    last_bar = recent[-1]

    pool_high = max(b.high for b in hist)
    pool_low = min(b.low for b in hist)

    if any(b.low < pool_low for b in recent) and last_bar.close > pool_low:
        min_pierce = min(b.low for b in recent)
        bar_range = max(last_bar.high - last_bar.low, 1e-9)
        if (pool_low - min_pierce) >= bar_range * 0.08:
            return 1, pool_low

    if any(b.high > pool_high for b in recent) and last_bar.close < pool_high:
        max_pierce = max(b.high for b in recent)
        bar_range = max(last_bar.high - last_bar.low, 1e-9)
        if (max_pierce - pool_high) >= bar_range * 0.08:
            return -1, pool_high

    return 0, None


def _build_ict_sweeps_summary(asset: str, data: MultiTimeframeData) -> Tuple[Dict[str, Tuple[int, Optional[float]]], str]:
    sweeps = {
        "D1": detect_liquidity_sweep(data.bars_d1, lookback=20, recent_n=2),
        "288m": detect_liquidity_sweep(data.bars_288m, lookback=22, recent_n=2),
        "H1": detect_liquidity_sweep(data.bars_h1, lookback=24, recent_n=3),
        "M15": detect_liquidity_sweep(data.bars_m15, lookback=24, recent_n=3),
    }
    fmt = (lambda p: f"{p:.2f}") if asset in ("XAUUSD", "ETHUSDT") else (lambda p: f"{p:.1f}")
    bull = [f"{tf} ({fmt(lvl)})" for tf, (d, lvl) in sweeps.items() if d == 1 and lvl is not None]
    bear = [f"{tf} ({fmt(lvl)})" for tf, (d, lvl) in sweeps.items() if d == -1 and lvl is not None]
    parts: List[str] = []
    if bull:
        parts.append("🟢 Снята нижняя ликвидность (бычий свип): " + ", ".join(bull))
    if bear:
        parts.append("🔴 Снята верхняя ликвидность (медвежий свип): " + ", ".join(bear))
    summary = " | ".join(parts) if parts else "нет активного свипа на D1/288m/H1/M15"
    return sweeps, summary


# =====================================================================
# 1. ПОСТРОЕНИЕ КАНАЛА РЕКИ (NEELY RIVER CHANNEL) И MOTIONLINE
# =====================================================================

def compute_river_channel(chart: WaveChart, current_price: float) -> RiverChannel:
    if chart.monowaves:
        u0 = chart.monowaves[0].start_unit
        pts = [pt for pt in chart.points if pt.time_unit >= u0]
    else:
        pts = chart.points[-46:] if len(chart.points) > 46 else chart.points
    if len(pts) < 6:
        p = current_price
        return RiverChannel(
            environment="LAKE",
            environment_ru="Озеро (боковой штиль)",
            slope_log2_per_unit=0.0,
            width_log2=0.01,
            river_speed_pct=100.0,
            north_bank=p * 1.01,
            upper_horizon=p * 1.005,
            center_line=p,
            lower_horizon=p * 0.995,
            south_bank=p * 0.99,
            position_in_river_pct=50.0,
            zone_ru="Середина",
            u_start=0,
            u_end=1,
            south_log_start=to_log2(p * 0.99),
            south_log_end=to_log2(p * 0.99),
        )

    xs = [float(pt.time_unit) for pt in pts]
    ys = [pt.log2_price for pt in pts]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs) or 1.0
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
    intercept = mean_y - slope * mean_x

    residuals = [y - (slope * x + intercept) for x, y in zip(xs, ys)]
    sorted_res = sorted(residuals)
    # Берём 95%-й охват канала, чтобы единичный шпиль не раздувал берега реки
    lo_res = sorted_res[max(0, int(0.04 * (n - 1)))]
    hi_res = sorted_res[min(n - 1, int(0.96 * (n - 1)))]
    width = max(hi_res - lo_res, 1e-5)

    u_start = pts[0].time_unit
    u_end = pts[-1].time_unit
    south_start = (slope * u_start + intercept) + lo_res
    south_end = (slope * u_end + intercept) + lo_res

    cur_log = to_log2(current_price)
    pos_pct = ((cur_log - south_end) / width) * 100.0

    # Определение среды: Озеро vs Река (сравнение вертикального сноса реки за окно с шириной русла)
    total_drift = slope * max(1, u_end - u_start)
    if abs(total_drift) < 0.38 * width:
        env = "LAKE"
        env_ru = "Озеро (бестрендовый баланс / накопление)"
    elif total_drift > 0:
        env = "RIVER_UP"
        env_ru = "Восходящая Река (приток капитала вверх)"
    else:
        env = "RIVER_DOWN"
        env_ru = "Нисходящая Река (отток капитала вниз)"

    # Расчёт River Speed (% текущей скорости последних волн к медианной скорости графика)
    monos = chart.monowaves
    if len(monos) >= 6:
        med_spd = sorted(m.speed_log2 for m in monos)[len(monos) // 2] or 1e-6
        recent_spd = (monos[-1].speed_log2 * 0.6 + monos[-2].speed_log2 * 0.4)
        river_speed_pct = round(min(350.0, max(20.0, (recent_spd / med_spd) * 100.0)), 0)
    else:
        river_speed_pct = 100.0

    south_p = from_log2(south_end)
    low_eh_p = from_log2(south_end + 0.25 * width)
    center_p = from_log2(south_end + 0.50 * width)
    up_eh_p = from_log2(south_end + 0.75 * width)
    north_p = from_log2(south_end + width)

    if pos_pct >= 75.0:
        zone_ru = "Северный берег (верхние 25% — зона турбулентности/сопротивления)"
    elif pos_pct <= 25.0:
        zone_ru = "Южный берег (нижние 25% — зона турбулентности/поддержки)"
    else:
        zone_ru = "Середина реки (25%..75% — зона чистого ускорения за Горизонтом событий)"

    return RiverChannel(
        environment=env,
        environment_ru=env_ru,
        slope_log2_per_unit=slope,
        width_log2=width,
        river_speed_pct=river_speed_pct,
        north_bank=north_p,
        upper_horizon=up_eh_p,
        center_line=center_p,
        lower_horizon=low_eh_p,
        south_bank=south_p,
        position_in_river_pct=round(pos_pct, 1),
        zone_ru=zone_ru,
        u_start=u_start,
        u_end=u_end,
        south_log_start=south_start,
        south_log_end=south_end,
    )


def compute_motion_line_and_control(chart: WaveChart, river: RiverChannel, moat: MOATProfile, current_price: float) -> NeelyRiverState:
    """
    Рассчитывает MotionLine (свинг-контроль по Ганну/Нили) и определяет, какая из 3 групп
    трейдеров (Trend Followers, Bargain Hunters, Top/Bottom Pickers) контролирует рынок.
    """
    monos = chart.monowaves
    swings = chart.swings
    if len(monos) < 4:
        return NeelyRiverState(
            timeframe=chart.timeframe,
            river=river,
            motion_line_dir=1,
            motion_stop_price=river.south_bank,
            dominant_group_code="TOP_BOTTOM_PICKERS",
            dominant_group_ru="Ловцы вершин и доньев",
            dominant_action_ru="Ожидание формирования структуры",
            pullback_retracement_pct=0.0,
        )

    # MotionLine отслеживает пробои подтверждённых свинг-пиков и свинг-впадин
    ml_dir = 1
    last_swing_low = min(monos[0].start_price, monos[0].end_price)
    last_swing_high = max(monos[0].start_price, monos[0].end_price)

    ref_waves = swings if len(swings) >= 4 else monos
    for i in range(1, len(ref_waves)):
        prev_w = ref_waves[i - 1]
        cur_w = ref_waves[i]
        if prev_w.direction == 1:
            last_swing_high = prev_w.end_price
            last_swing_low = prev_w.start_price
        else:
            last_swing_low = prev_w.end_price
            last_swing_high = prev_w.start_price

        if cur_w.direction == 1 and cur_w.end_price > last_swing_high:
            ml_dir = 1
        elif cur_w.direction == -1 and cur_w.end_price < last_swing_low:
            ml_dir = -1

    # Актуализируем ближайшую структурную опору MotionLine по последним 4 моноволнам
    recent_lows = [min(m.start_price, m.end_price) for m in monos[-4:]]
    recent_highs = [max(m.start_price, m.end_price) for m in monos[-4:]]
    motion_stop = min(recent_lows) if ml_dir == 1 else max(recent_highs)

    # Оценка глубины текущего отката (для Bargain Hunters в зоне 33%..66%)
    w_prev = ref_waves[-2]
    w_cur = ref_waves[-1]
    retr_pct = (w_cur.abs_log2 / max(w_prev.abs_log2, 1e-9)) * 100.0 if w_cur.direction != w_prev.direction else 0.0

    # Определение доминирующей из 3 групп трейдеров Нили
    pos = river.position_in_river_pct
    if river.environment == "LAKE" or pos >= 82.0 or pos <= 18.0 or moat.oscillator >= 80 or moat.oscillator <= 20:
        if river.environment != "LAKE" and river.river_speed_pct >= 135.0 and (
            (river.environment == "RIVER_UP" and ml_dir == 1 and pos > 55)
            or (river.environment == "RIVER_DOWN" and ml_dir == -1 and pos < 45)
        ):
            grp_code = "TREND_FOLLOWERS"
            grp_ru = "Трендовики (Trend Followers)"
            act_ru = "Мощный пробойный поток — работа строго по направлению течения, контртренд запрещён"
        else:
            grp_code = "TOP_BOTTOM_PICKERS"
            grp_ru = "Ловцы вершин и доньев (Top & Bottom Pickers)"
            act_ru = "Цена в зоне прибрежной турбулентности / среды Озера — входы только от границ со строгим подтверждением"
    elif 28.0 <= retr_pct <= 70.0 and w_cur.speed_log2 <= w_prev.speed_log2 * 0.95:
        grp_code = "BARGAIN_HUNTERS"
        grp_ru = "Охотники за скидками (Bargain Hunters, зона отката 33–66%)"
        act_ru = f"Замедленный откат {retr_pct:.0f}% против основного потока — лучшая зона входа по тренду с коротким риском"
    elif 25.0 < pos < 75.0 and river.river_speed_pct >= 95.0:
        grp_code = "TREND_FOLLOWERS"
        grp_ru = "Трендовики (Trend Followers)"
        act_ru = "Цена в середине реки за Горизонтом событий (25%) — фаза направленного ускорения"
    else:
        grp_code = "BARGAIN_HUNTERS"
        grp_ru = "Охотники за скидками (Bargain Hunters)"
        act_ru = "Плавное накопление внутри русла — вход на завершении локальной коррекции"

    return NeelyRiverState(
        timeframe=chart.timeframe,
        river=river,
        motion_line_dir=ml_dir,
        motion_stop_price=motion_stop,
        dominant_group_code=grp_code,
        dominant_group_ru=grp_ru,
        dominant_action_ru=act_ru,
        pullback_retracement_pct=round(retr_pct, 1),
    )


# =====================================================================
# 2. ИНДЕКС M.O.A.T. (MULTIPLE ORDER ACCUMULATION TABULATOR)
# =====================================================================

def compute_moat_profile(data: MultiTimeframeData) -> MOATProfile:
    """
    Математический индекс Нили (QOW #1020):
    Картирует зоны скопления ордеров путём наложения диапазонов [Low..High] баров сразу нескольких
    таймфреймов (M15 + H1 + 288m) в логарифмической сетке цен, плюс вычисляет осциллятор перекупленности/перепроданности.
    """
    cur_p = data.last_price
    sample_bars = (data.bars_m15[-120:] if data.bars_m15 else []) + (data.bars_h1[-100:] if data.bars_h1 else []) + (
        data.bars_288m[-45:] if data.bars_288m else []
    )
    if len(sample_bars) < 20:
        return MOATProfile(50.0, "Нейтрально", None, None, [], False)

    min_p = min(b.low for b in sample_bars)
    max_p = max(b.high for b in sample_bars)
    min_log = to_log2(min_p)
    max_log = to_log2(max_p)
    span = max(max_log - min_log, 1e-5)

    num_bins = 36
    step = span / num_bins
    weights = [0.0] * num_bins

    # Часовые и 288m бары имеют больший вес накопления ордеров
    weighted_sets: List[Tuple[List[Bar], float]] = [
        (data.bars_m15[-120:], 1.0),
        (data.bars_h1[-100:], 2.0),
        (data.bars_288m[-45:], 3.0),
    ]
    for bset, w_mult in weighted_sets:
        for b in bset:
            lo_idx = max(0, min(num_bins - 1, int((to_log2(b.low) - min_log) / step)))
            hi_idx = max(0, min(num_bins - 1, int((to_log2(b.high) - min_log) / step)))
            span_bins = max(1, hi_idx - lo_idx + 1)
            # Узкая проторговка концентрирует больше лимитных ордеров на единицу цены
            density = w_mult / (span_bins ** 0.5)
            for idx in range(lo_idx, hi_idx + 1):
                weights[idx] += density

    max_w = max(weights) or 1.0
    norm_w = [w / max_w for w in weights]

    # Выделяем локальные пики плотности ордеров (интенсивность >= 0.62)
    dense_zones: List[Tuple[float, float, float]] = []
    i = 0
    while i < num_bins:
        if norm_w[i] >= 0.62:
            j = i
            peak = norm_w[i]
            while j + 1 < num_bins and norm_w[j + 1] >= 0.58:
                j += 1
                peak = max(peak, norm_w[j])
            z_lo = from_log2(min_log + i * step)
            z_hi = from_log2(min_log + (j + 1) * step)
            dense_zones.append((z_lo, z_hi, round(peak, 2)))
            i = j + 1
        else:
            i += 1

    supports = [(lo, hi) for lo, hi, _ in dense_zones if hi < cur_p * 0.9995]
    resistances = [(lo, hi) for lo, hi, _ in dense_zones if lo > cur_p * 1.0005]
    nearest_sup = supports[-1] if supports else None
    nearest_res = resistances[0] if resistances else None

    cur_bin = max(0, min(num_bins - 1, int((to_log2(cur_p) - min_log) / step)))
    in_vacuum = norm_w[cur_bin] <= 0.35

    # Осциллятор MOAT: мультитаймфреймовое отклонение от средневзвешенных центров накопления ордеров
    def _tf_pos(bars: List[Bar], lookback: int) -> float:
        sl = bars[-lookback:] if len(bars) >= lookback else bars
        if not sl:
            return 50.0
        lo = min(b.low for b in sl)
        hi = max(b.high for b in sl)
        if hi <= lo:
            return 50.0
        # Комбинация положения в диапазоне и импульса закрытий
        raw_pct = ((cur_p - lo) / (hi - lo)) * 100.0
        gains = sum(max(0.0, sl[k].close - sl[k - 1].close) for k in range(1, len(sl)))
        losses = sum(max(0.0, sl[k - 1].close - sl[k].close) for k in range(1, len(sl)))
        rsi_like = 100.0 * gains / max(gains + losses, 1e-9)
        return 0.55 * raw_pct + 0.45 * rsi_like

    osc = round(0.45 * _tf_pos(data.bars_m15, 28) + 0.35 * _tf_pos(data.bars_h1, 24) + 0.20 * _tf_pos(data.bars_288m, 14), 1)
    if osc >= 77.0:
        state_ru = f"Перекупленность MOAT ({osc:.0f}/100 — риск истощения покупок)"
    elif osc <= 23.0:
        state_ru = f"Перепроданность MOAT ({osc:.0f}/100 — сжатая пружина для отскока)"
    elif in_vacuum:
        state_ru = f"Нейтрально / Вакуум ордеров ({osc:.0f}/100 — быстрое скольжение цены)"
    else:
        state_ru = f"Баланс внутри зоны ордеров ({osc:.0f}/100)"

    return MOATProfile(
        oscillator=osc,
        state_ru=state_ru,
        nearest_support_zone=nearest_sup,
        nearest_resistance_zone=nearest_res,
        dense_zones=dense_zones,
        in_fast_vacuum=in_vacuum,
    )


# =====================================================================
# 3. ТОП-ДАУН СИНТЕЗ И ГЕНЕРАЦИЯ ТОРГОВОГО СИГНАЛА
# =====================================================================

def _format_position_size(
    asset: str,
    entry: float,
    stop: float,
    deposit_usd: float,
    risk_pct: float,
    direction: int = 1,
    fixed_risk_usd: Optional[float] = None,
) -> Tuple[float, str]:
    risk_usd = round(float(fixed_risk_usd), 2) if fixed_risk_usd is not None else round(deposit_usd * (risk_pct / 100.0), 2)
    dist = abs(entry - stop)
    if dist <= 1e-8:
        return risk_usd, "—"

    if asset == "XAUUSD":
        # В MetaTrader 5 стандартный 1.00 лот XAUUSD = 100 тройских унций ($1 движения = $100 на 1.00 лот)
        raw_lots = risk_usd / (dist * 100.0)
        lots = max(0.01, math.floor(raw_lots * 100.0) / 100.0)
        actual_risk = round(lots * dist * 100.0, 2)
        if raw_lots < 0.01:
            return risk_usd, f"0.01 лота MT5 (мин. лот даст риск ~${actual_risk:.2f} при целевом ${risk_usd:.2f})"
        return risk_usd, f"{lots:.2f} лота MT5 (риск ${actual_risk:.2f} = {risk_pct:.1f}% от ${deposit_usd:.0f})"
    # Учитываем круговую комиссию BingX (0.05% вход + 0.05% стоп = 0.10%), чтобы реальный минус по стопу был ровно risk_usd!
    eff_dist = dist + entry * 0.0010
    action_ru = "КУПИТЬ" if direction == 1 else "ПРОДАТЬ"
    if asset == "ETHUSDT":
        eth_qty = risk_usd / eff_dist
        notional_usdt = eth_qty * entry
        return risk_usd, f"{action_ru} {eth_qty:.3f} ETH (~${notional_usdt:.0f} на BingX, с учётом ком.)"
    # BTC на BingX: количество монет BTC = risk_usd / eff_dist
    btc_qty = risk_usd / eff_dist
    notional_usdt = btc_qty * entry
    return risk_usd, f"{action_ru} {btc_qty:.4f} BTC (~${notional_usdt:.0f} на BingX, с учётом ком.)"


def is_gold_forex_weekend(now_utc: Optional[datetime.datetime] = None) -> bool:
    """Форекс-рынок золота (XAUUSD) закрыт с пятницы 22:00 UTC до воскресенья 23:00 UTC."""
    dt = now_utc or datetime.datetime.now(datetime.timezone.utc)
    wd, hr = dt.weekday(), dt.hour
    return (wd == 4 and hr >= 22) or wd == 5 or (wd == 6 and hr < 23)


def _round_price(asset: str, p: float) -> float:
    return round(p, 2) if asset in ("XAUUSD", "ETHUSDT") else round(p, 1)


def analyze_asset_full(data: MultiTimeframeData, btc_top_down_dir: Optional[int] = None) -> FullAssetAnalysis:
    cfg = load_settings()
    tick = 0.05 if data.asset == "XAUUSD" else (0.1 if data.asset == "ETHUSDT" else 1.0)

    # Шаг 2-3: Строим истинные хронологические Wave Charts на связке масштабов 1:5
    chart_d1 = build_wave_chart(data.bars_d1, "D1 (Дневной)", 86400, sub_bars=data.bars_h1, target_monowaves=34)
    chart_288m = build_wave_chart(data.bars_288m, "288m (1/5 суток)", 17280, sub_bars=data.bars_m15, target_monowaves=38)
    chart_h1 = build_wave_chart(data.bars_h1, "H1 (Часовой)", 3600, sub_bars=data.bars_m5, target_monowaves=44)
    chart_m15 = build_wave_chart(data.bars_m15, "M15 (15-мин Интрадей)", 900, sub_bars=data.bars_m1, target_monowaves=44)

    # Шаг 4-5 Нили: NEoWave анализ сверху вниз
    neo_d1 = analyze_neowave(chart_d1, tick_size=tick)
    neo_288m = analyze_neowave(chart_288m, tick_size=tick)
    neo_h1 = analyze_neowave(chart_h1, tick_size=tick)
    neo_m15 = analyze_neowave(chart_m15, tick_size=tick)

    # Индекс MOAT и каналы Neely River на рабочих интрадей-таймфреймах H1 (контролирующий) и M15 (точка входа)
    moat = compute_moat_profile(data)
    river_h1 = compute_river_channel(chart_h1, data.last_price)
    river_m15 = compute_river_channel(chart_m15, data.last_price)
    nrt_h1 = compute_motion_line_and_control(chart_h1, river_h1, moat, data.last_price)
    nrt_m15 = compute_motion_line_and_control(chart_m15, river_m15, moat, data.last_price)

    # Сводный Top-Down вектор (D1 + 288m + H1 River)
    votes = 0.0
    votes += 1.0 * neo_d1.psych_trend_dir
    votes += 1.3 * neo_288m.psych_trend_dir
    if river_h1.environment == "RIVER_UP":
        votes += 1.6
    elif river_h1.environment == "RIVER_DOWN":
        votes -= 1.6
    votes += 0.9 * nrt_h1.motion_line_dir

    if votes >= 1.2:
        td_dir = 1
        td_summary = "Старший контекст БЫЧИЙ (поток капитала и векторная скорость направлены ВВЕРХ)"
    elif votes <= -1.2:
        td_dir = -1
        td_summary = "Старший контекст МЕДВЕЖИЙ (поток капитала и векторная скорость направлены ВНИЗ)"
    else:
        td_dir = 0
        td_summary = "Разнонаправленный старший фон (переходная фаза / баланс покупателей и продавцов)"

    # =================================================================
    # ПРОВЕРКА УСЛОВИЙ ГИБРИДНОГО СИГНАЛА (NEoWave + Neely River + MOAT)
    # =================================================================
    cur_p = data.last_price
    candidate_dir = 0
    score = 0.0
    reasons: List[str] = []
    setup_title = ""

    # Сценарий А: Полноценный импульсный / трендовый сигнал по потоку H1 Реки + M15 триггер
    h1_flow_dir = 1 if river_h1.environment == "RIVER_UP" else (-1 if river_h1.environment == "RIVER_DOWN" else nrt_h1.motion_line_dir)

    # Проверяем триггеры на M15 и H1 (запоздалый H1 Type 1 и контртрендовый MOAT_BANK убраны по итогам 30-дн. теста)
    m15_last_mono = chart_m15.monowaves[-1] if chart_m15.monowaves else None
    strict_mode = cfg.get("signal_sensitivity") == "strict"

    # 1) Высокоточный пробойный сигнал M15 Type 1 (активен в режиме Стандарт; в Строгом — только чистая Река H1)
    if not strict_mode and neo_m15.type1_confirmed_dir != 0 and nrt_m15.motion_line_dir == neo_m15.type1_confirmed_dir:
        candidate_dir = neo_m15.type1_confirmed_dir
        score += 48.0
        setup_title = "Волновое подтверждение Type 1 + Смена контроля"
        reasons.append(neo_m15.type1_note)

    # 2) Главный поток: Река H1 (Bargain Hunters 33-66% откат и Ускорение потока за Горизонтом событий)
    if candidate_dir == 0 and river_h1.environment in ("RIVER_UP", "RIVER_DOWN"):
        r_dir = 1 if river_h1.environment == "RIVER_UP" else -1
        in_good_zone = (r_dir == 1 and 18.0 <= river_h1.position_in_river_pct <= 58.0) or (
            r_dir == -1 and 42.0 <= river_h1.position_in_river_pct <= 82.0
        )
        m15_turned = m15_last_mono is not None and m15_last_mono.direction == r_dir and nrt_m15.motion_line_dir == r_dir
        if in_good_zone and m15_turned:
            if nrt_h1.dominant_group_code == "BARGAIN_HUNTERS" or (25.0 <= nrt_m15.pullback_retracement_pct <= 72.0):
                candidate_dir = r_dir
                score += 44.0
                setup_title = "Поток Реки: Вход с Bargain Hunters (откат 33–66% по течению)"
                reasons.append(f"H1 в режиме «{river_h1.environment_ru}», цена оттолкнулась в зоне {river_h1.position_in_river_pct:.0f}% русла.")
            elif 25.0 < river_h1.position_in_river_pct < 75.0 and river_m15.river_speed_pct >= 110.0:
                candidate_dir = r_dir
                score += 42.0
                setup_title = "Поток Реки: Прорыв за Горизонт событий (25%) в зоне ускорения"
                reasons.append(
                    f"Выход в середину реки с ускорением потока (River Speed {river_m15.river_speed_pct:.0f}% от нормы) под контролем Трендовиков."
                )

    # Строгий запрет входа ПРОТИВ цвета старшего Top-Down кружочка (🟢 только LONG, 🔴 только SHORT, 🟡 можно в обе стороны)
    if candidate_dir != 0 and td_dir != 0 and candidate_dir == -td_dir:
        candidate_dir = 0

    # Запрет входа по Эфиру ПРОТИВ старшего Top-Down Вектора Биткоина (BTC на ETH не смотрит!)
    btc_blocked_note = ""
    if (
        data.asset == "ETHUSDT"
        and candidate_dir != 0
        and btc_top_down_dir is not None
        and btc_top_down_dir != 0
        and candidate_dir == -btc_top_down_dir
    ):
        btc_lbl = "🟢 БЫЧИЙ" if btc_top_down_dir == 1 else "🔴 МЕДВЕЖИЙ"
        btc_blocked_note = f"Вход по Эфиру заблокирован встречным Top-Down Вектором BTC ({btc_lbl}). "
        candidate_dir = 0

    # Дополнительные баллы подтверждения от Top-Down NEoWave, Type 2, паттернов и MOAT
    if candidate_dir != 0:
        if td_dir == candidate_dir:
            score += 16.0
            reasons.append(f"Согласие со старшим Top-Down трендом (D1 + 288m): {'ВВЕРХ' if td_dir == 1 else 'ВНИЗ'}.")

        if neo_m15.type2_confirmed_dir == candidate_dir:
            score += 14.0
            reasons.append(neo_m15.type2_note)
        elif neo_h1.type2_confirmed_dir == candidate_dir:
            score += 15.0
            reasons.append(neo_h1.type2_note)

        for rep in (neo_h1, neo_m15):
            if rep.primary_pattern and rep.primary_pattern.expected_next_dir == candidate_dir:
                score += 14.0
                reasons.append(
                    f"Структура {rep.timeframe}: завершение «{rep.primary_pattern.name_ru}» ({rep.primary_pattern.subtype})."
                )
                break

        # Фильтр против покупки прямо в потолок Северного берега при перекупленности MOAT (и наоборот)
        if candidate_dir == 1 and (moat.oscillator >= 83.0 or river_h1.position_in_river_pct >= 90.0):
            score -= 25.0
        elif candidate_dir == -1 and (moat.oscillator <= 17.0 or river_h1.position_in_river_pct <= 10.0):
            score -= 25.0

        # Защита Neely River (среда «Озеро» / Top & Bottom Pickers):
        # В боковике на H1 запрещены входы из самой середины диапазона (35%..65% русла и нейтральный MOAT 35..65)
        if river_h1.environment == "LAKE" and 35.0 <= river_h1.position_in_river_pct <= 65.0 and 35.0 <= moat.oscillator <= 65.0:
            score -= 22.0

        if moat.in_fast_vacuum:
            score += 6.0
            reasons.append("MOAT фиксирует «вакуум ордеров» впереди — зона быстрого прохождения цены.")

    min_threshold = 58.0
    trade_signal: Optional[TradeSignal] = None
    gold_weekend_closed = (data.asset == "XAUUSD") and is_gold_forex_weekend()
    if gold_weekend_closed:
        candidate_dir = 0

    if candidate_dir != 0 and score >= min_threshold:
        # ОБЪЕКТИВНЫЙ СТОП-ЛОСС NRT: точка, где все 3 группы трейдеров теряют контроль над M15
        recent_bars = data.bars_m15[-16:]
        atr_m15 = sum(b.high - b.low for b in recent_bars) / max(1, len(recent_bars))
        buffer = max(tick * 3, atr_m15 * 0.35)

        # Адекватная защита от слишком узкого стопа (учитываем шпили и спред фьючерса BingX / MT5)
        if data.asset == "ETHUSDT":
            min_dist = max(atr_m15 * 1.60, cur_p * 0.0075)
            max_dist = max(atr_m15 * 4.5, cur_p * 0.018)
        elif data.asset == "BTCUSDT":
            min_dist = max(atr_m15 * 1.45, cur_p * 0.0055)
            max_dist = max(atr_m15 * 4.2, cur_p * 0.015)
        else:
            min_dist = max(atr_m15 * 1.25, cur_p * 0.0025)
            max_dist = max(atr_m15 * 4.0, cur_p * 0.012)

        if candidate_dir == 1:
            struct_low = min(nrt_m15.motion_stop_price, min(b.low for b in data.bars_m15[-5:]))
            if neo_m15.primary_pattern and neo_m15.primary_pattern.expected_next_dir == 1:
                struct_low = min(struct_low, neo_m15.primary_pattern.invalidation_price)
            raw_stop = struct_low - buffer
            stop_dist = min(max(cur_p - raw_stop, min_dist), max_dist)
            stop_price = _round_price(data.asset, cur_p - stop_dist)
        else:
            struct_high = max(nrt_m15.motion_stop_price, max(b.high for b in data.bars_m15[-5:]))
            if neo_m15.primary_pattern and neo_m15.primary_pattern.expected_next_dir == -1:
                struct_high = max(struct_high, neo_m15.primary_pattern.invalidation_price)
            raw_stop = struct_high + buffer
            stop_dist = min(max(raw_stop - cur_p, min_dist), max_dist)
            stop_price = _round_price(data.asset, cur_p + stop_dist)

        risk_dist = abs(cur_p - stop_price)
        be_trigger = _round_price(data.asset, cur_p + candidate_dir * (1.0 * risk_dist))
        tp1 = _round_price(data.asset, cur_p + candidate_dir * (1.25 * risk_dist))
        tp2 = _round_price(data.asset, cur_p + candidate_dir * (2.20 * risk_dist))

        # TP3 строится минимум на 3.2R (правило 3:1 Нили!) или дальше, если цель паттерна NEoWave / берег H1 выше
        base_tp3 = cur_p + candidate_dir * (3.25 * risk_dist)
        if neo_h1.primary_pattern and neo_h1.primary_pattern.projected_target and neo_h1.primary_pattern.expected_next_dir == candidate_dir:
            pat_t = neo_h1.primary_pattern.projected_target
            if abs(pat_t - cur_p) <= 6.0 * risk_dist and (pat_t - cur_p) * candidate_dir > 3.25 * risk_dist:
                base_tp3 = pat_t
        tp3 = _round_price(data.asset, base_tp3)
        rr = round(abs(tp3 - cur_p) / max(risk_dist, 1e-9), 2)

        # Управление риском:
        # - Для Золота (XAUUSD) — без изменений (% депозита, в средней фазе снижение вдвое).
        # - Для BTC и ETH — строго полная фиксированная сумма стопа в долларах (crypto_risk_usd), БЕЗ снижения!
        base_risk_pct = float(cfg.get("risk_percent", 1.0))
        if data.asset == "XAUUSD":
            if neo_h1.predictability_phase == "MIDDLE_REVERSE_LOGIC":
                used_risk_pct = round(min(1.0, base_risk_pct * 0.5), 2)
                reasons.append(f"Включён фильтр Reverse Logic (средняя фаза на H1): риск автоматически снижен до {used_risk_pct}%.")
            else:
                used_risk_pct = base_risk_pct
            dep = float(cfg.get("gold_deposit_usd", 1000.0))
            risk_usd, pos_label = _format_position_size(data.asset, cur_p, stop_price, dep, used_risk_pct, direction=candidate_dir)
        else:
            used_risk_pct = base_risk_pct
            fixed_usd = max(1.0, float(cfg.get("crypto_risk_usd", 30.0)))
            dep = float(cfg.get("eth_deposit_usd", 1000.0) if data.asset == "ETHUSDT" else cfg.get("btc_deposit_usd", 1000.0))
            risk_usd, pos_label = _format_position_size(
                data.asset, cur_p, stop_price, dep, used_risk_pct, direction=candidate_dir, fixed_risk_usd=fixed_usd
            )

        # Уникальный ID сигнала с точностью до секунды (чтобы повторный вход не затирал закрытый стоп в статистике!)
        sig_id = f"{data.asset}_{'L' if candidate_dir == 1 else 'S'}_{int(time.time())}"

        # Для BTC и ETH рассчитываем цену стоп-лосса на фьючерсах с учётом живой разницы со спотом (Золото не трогаем)
        fut_sl: Optional[float] = None
        fut_basis: Optional[float] = None
        fut_src = ""
        if data.asset in ("BTCUSDT", "ETHUSDT") and data.futures_price is not None and data.futures_price > 0:
            raw_basis = data.futures_price - cur_p
            fut_basis = _round_price(data.asset, raw_basis)
            fut_sl = _round_price(data.asset, stop_price + raw_basis)
            fut_src = data.futures_source_label or "фьючерс"

        trade_signal = TradeSignal(
            signal_id=sig_id,
            asset=data.asset,
            display_name=data.display_name,
            direction=candidate_dir,
            direction_str="LONG (ПОКУПКА)" if candidate_dir == 1 else "SHORT (ПРОДАЖА)",
            entry_timeframe="M15 (контекст H1 / 288m / D1)",
            created_ts=time.time(),
            entry_price=_round_price(data.asset, cur_p),
            stop_loss=stop_price,
            breakeven_trigger=be_trigger,
            tp1=tp1,
            tp2=tp2,
            tp3=tp3,
            rr_ratio=rr,
            confidence_score=min(98.0, round(score, 0)),
            risk_percent_used=used_risk_pct,
            risk_usd=risk_usd,
            position_size_label=pos_label,
            setup_title_ru=setup_title,
            reasons_ru=reasons,
            futures_stop_loss=fut_sl,
            futures_basis=fut_basis,
            futures_source_label=fut_src,
        )
        watch_hint = "Сформирован активный сигнал входа!"
    else:
        if gold_weekend_closed:
            watch_hint = (
                "⏸ Выходной день: Форекс-рынок золота закрыт (Пт 22:00 – Вс 23:00 UTC). "
                "Новые сигналы по золоту отключены до открытия рынка в понедельник."
            )
        else:
            # Объясняем простыми словами для трейдера, чего именно ждёт алгоритм прямо сейчас
            _fp = (lambda p: f"{p:.2f}") if data.asset in ("XAUUSD", "ETHUSDT") else (lambda p: f"{p:.1f}")
            if river_h1.environment == "LAKE":
                watch_hint = (
                    f"{btc_blocked_note}Рынок на H1 в фазе «Озеро» (боковой баланс, позиция {river_h1.position_in_river_pct:.0f}% канала). "
                    f"Ждём выхода из баланса ({_fp(river_h1.south_bank)} – {_fp(river_h1.north_bank)}) или чёткого M15 Type 1."
                )
            elif river_h1.environment == "RIVER_UP":
                if river_h1.position_in_river_pct > 58.0:
                    watch_hint = (
                        f"{btc_blocked_note}На H1 восходящая Река, цена уже высоко у Северного берега ({river_h1.position_in_river_pct:.0f}% русла, MOAT {moat.oscillator:.0f}/100) — "
                        f"покупать на хаях рискованно. Ждём замедленного отката в зону {_fp(river_h1.lower_horizon)}–{_fp(river_h1.center_line)} и разворота M15 вверх."
                    )
                else:
                    watch_hint = (
                        f"{btc_blocked_note}На H1 восходящая Река, цена уже в зоне отката ({river_h1.position_in_river_pct:.0f}% русла). "
                        f"Ждём разворота M15 вверх и пробоя свинг-контроля {_fp(nrt_m15.motion_stop_price)} для входа в LONG с коротким стопом."
                    )
            else:
                if river_h1.position_in_river_pct < 42.0:
                    watch_hint = (
                        f"{btc_blocked_note}На H1 нисходящая Река, цена уже низко у Южного берега ({river_h1.position_in_river_pct:.0f}% русла) — "
                        f"продавать на низах рискованно. Ждём отскока 33–66% в зону {_fp(river_h1.center_line)}–{_fp(river_h1.upper_horizon)}."
                    )
                else:
                    watch_hint = (
                        f"{btc_blocked_note}На H1 нисходящая Река, цена поднялась к верхней зоне сопротивления ({river_h1.position_in_river_pct:.0f}% русла). "
                        f"Ждём разворота M15 вниз (пробоя контроля ML {_fp(nrt_m15.motion_stop_price)}) для SHORT, либо закрепления выше берега для смены тренда."
                    )

    ict_sweeps, ict_summary = _build_ict_sweeps_summary(data.asset, data)

    return FullAssetAnalysis(
        data=data,
        chart_d1=chart_d1,
        chart_288m=chart_288m,
        chart_h1=chart_h1,
        chart_m15=chart_m15,
        neo_d1=neo_d1,
        neo_288m=neo_288m,
        neo_h1=neo_h1,
        neo_m15=neo_m15,
        nrt_h1=nrt_h1,
        nrt_m15=nrt_m15,
        moat=moat,
        top_down_bias_dir=td_dir,
        top_down_summary_ru=td_summary,
        signal=trade_signal,
        watch_hint_ru=watch_hint,
        ict_sweeps=ict_sweeps,
        ict_sweeps_summary_ru=ict_summary,
    )
