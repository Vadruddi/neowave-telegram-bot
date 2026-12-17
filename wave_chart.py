# -*- coding: utf-8 -*-
"""
Движок построения истинных волновых графиков Гленна Нили (Wave Charts — Глава 2–4 Mastering Elliott Wave).

Ключевые правила Нили, реализованные в этом модуле:
1. Вместо свечей/баров (которые ошибочно рисуют High и Low на одной вертикали) каждый период
   разворачивается в 2 равноудалённые по времени точки (1 экстремум = 1 единица времени)
   строго в хронологическом порядке их реального появления.
2. Первенство High или Low внутри периода определяется по младшему вспомогательному таймфрейму
   (~1/40 периода, QOW #45: 1m для M15, 5m/1m для H1, 15m для 288m, 1h для D1), а для более
   старых баров без минутной глубины — по направлению открытия/закрытия сессии.
3. Повторный экстремум у границы предыдущего периода отфильтровывается (QOW #456).
4. Последовательные однонаправленные отрезки объединяются в базовые элементы — МОНОВОЛНЫ (Monowaves).
5. Контроль сложности (Шаг 3 из 5-Step Wave Forecasting Process): для анализа отбирается окно
   строго от 13 до 55 моноволн (целевой диапазон 21–44 моноволны), а для оценки старших свинг-ног
   выполняется иерархическая компакция мелких откатов.
6. Все процентные изменения и скорости рассчитываются в логарифмической шкале Base 2 (QOW 6/11/2020).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from data_feed import Bar


def to_log2(price: float) -> float:
    return math.log2(max(price, 1e-9))


def from_log2(val: float) -> float:
    return 2.0 ** val


@dataclass
class WavePoint:
    time_unit: int          # Равноудалённый индекс времени (1 точка = 1 unit of time)
    timestamp: int          # Приблизительное Unix-время экстремума
    price: float
    log2_price: float
    kind: str               # "H" или "L"


@dataclass
class Monowave:
    index: int              # Порядковый индекс моноволны на графике
    start_unit: int
    end_unit: int
    start_ts: int
    end_ts: int
    start_price: float
    end_price: float
    start_log2: float
    end_log2: float
    direction: int          # +1 (рост) или -1 (снижение)
    time_units: int         # Длительность в единицах времени Нили (>= 1)
    price_change: float     # Абсолютное изменение цены
    abs_price: float        # |end_price - start_price|
    log2_change: float      # Изменение в Base-2 Log (отражает истинный % масштаб)
    abs_log2: float
    speed_log2: float       # Векторная скорость = abs_log2 / time_units (Ключ к тренду в NEoWave!)
    complexity: int = 1     # Число исходных моноволн внутри (1 для чистой моноволны, >1 после компакции)
    position_tag: str = ""  # Индикатор позиции Главы 3 MEW: ":3", ":5" или ":F3"


@dataclass
class WaveChart:
    timeframe: str
    period_sec: int
    points: List[WavePoint]             # Все точки хронологического Wave-графика
    raw_monowaves: List[Monowave]       # Все моноволны
    monowaves: List[Monowave]           # Рабочее окно с контролируемой сложностью (13..55 моноволн)
    swings: List[Monowave]              # Компактированные структурные ноги (для поиска паттернов 3-5-7-9 ног)


def _determine_high_low_order(bar: Bar, period_sec: int, sub_bars: List[Bar]) -> Tuple[Tuple[str, float, int], Tuple[str, float, int]]:
    """
    Возвращает два кортежа (kind, price, ts) в точном хронологическом порядке появления внутри bar.
    Использует младшие бары (правило 1/40 Нили), если они покрывают данный период.
    """
    t0 = bar.timestamp
    t1 = t0 + period_sec

    # Быстрый бинарный/линейный отбор младших баров внутри [t0, t1)
    inside = [sb for sb in sub_bars if t0 <= sb.timestamp < t1]
    if len(inside) >= 2:
        max_b = max(inside, key=lambda x: x.high)
        min_b = min(inside, key=lambda x: x.low)
        # Находим первый момент достижения максимума и минимума
        first_high_idx = next(i for i, x in enumerate(inside) if x.high >= max_b.high - 1e-9)
        first_low_idx = next(i for i, x in enumerate(inside) if x.low <= min_b.low + 1e-9)

        high_val = max(bar.high, max_b.high)
        low_val = min(bar.low, min_b.low)

        if first_low_idx < first_high_idx:
            return ("L", low_val, inside[first_low_idx].timestamp), ("H", high_val, inside[first_high_idx].timestamp)
        elif first_high_idx < first_low_idx:
            return ("H", high_val, inside[first_high_idx].timestamp), ("L", low_val, inside[first_low_idx].timestamp)
        else:
            # Оба экстремума внутри одной младшей свечи — судим по её Open/Close
            sb = inside[first_low_idx]
            if sb.close >= sb.open:
                return ("L", low_val, sb.timestamp), ("H", high_val, sb.timestamp + max(1, period_sec // 4))
            return ("H", high_val, sb.timestamp), ("L", low_val, sb.timestamp + max(1, period_sec // 4))

    # Резервное геометрическое восстановление по Open/Close самого бара:
    # В бычьем баре (Close >= Open) путь по умолчанию Open -> Low -> High -> Close;
    # в медвежьем (Close < Open) путь Open -> High -> Low -> Close.
    mid_ts = t0 + period_sec // 2
    if bar.close >= bar.open:
        return ("L", bar.low, t0 + period_sec // 4), ("H", bar.high, mid_ts + period_sec // 4)
    else:
        return ("H", bar.high, t0 + period_sec // 4), ("L", bar.low, mid_ts + period_sec // 4)


def _build_monowaves_from_points(points: List[WavePoint]) -> List[Monowave]:
    """Склеивает хронологические точки в моноволны (объединяя последовательные однонаправленные участки)."""
    if len(points) < 2:
        return []

    # Сначала формируем цепочку разворотных экстремумов (pivots)
    pivots: List[WavePoint] = [points[0]]
    cur_dir = 0

    for pt in points[1:]:
        prev = pivots[-1]
        diff = pt.price - prev.price
        if abs(diff) <= 1e-10:
            continue
        step_dir = 1 if diff > 0 else -1
        if cur_dir == 0:
            cur_dir = step_dir
            pivots.append(pt)
        elif step_dir == cur_dir:
            # Продолжение того же направления — сдвигаем конец текущей моноволны на новый экстремум и время!
            pivots[-1] = pt
        else:
            # Разворот цены — рождается новая моноволна
            cur_dir = step_dir
            pivots.append(pt)

    monos: List[Monowave] = []
    for idx in range(len(pivots) - 1):
        p0 = pivots[idx]
        p1 = pivots[idx + 1]
        dt = max(1, p1.time_unit - p0.time_unit)
        dp = p1.price - p0.price
        dlog = p1.log2_price - p0.log2_price
        direction = 1 if dp >= 0 else -1
        monos.append(
            Monowave(
                index=idx,
                start_unit=p0.time_unit,
                end_unit=p1.time_unit,
                start_ts=p0.timestamp,
                end_ts=p1.timestamp,
                start_price=p0.price,
                end_price=p1.price,
                start_log2=p0.log2_price,
                end_log2=p1.log2_price,
                direction=direction,
                time_units=dt,
                price_change=dp,
                abs_price=abs(dp),
                log2_change=dlog,
                abs_log2=abs(dlog),
                speed_log2=abs(dlog) / dt,
                complexity=1,
            )
        )
    return monos


def _assign_chapter3_position_tags(waves: List[Monowave]) -> None:
    """
    Присваивает предварительные структурные метки Главы 3 Mastering Elliott Wave (:3, :5, :F3)
    на основе правил ретрейсмента (61.8%), времени и относительной скорости соседних волн.
    """
    n = len(waves)
    for i, w in enumerate(waves):
        if i == 0:
            w.position_tag = ":5"
            continue
        prev = waves[i - 1]
        retr = w.abs_log2 / max(prev.abs_log2, 1e-9)

        if retr <= 0.618 and w.time_units >= prev.time_units:
            # Классический коррекционный признак NEoWave: откат <= 61.8% за равное или большее время
            w.position_tag = ":3"
        elif retr < 0.382 and w.speed_log2 < prev.speed_log2:
            # Малая коррекция младшей степени в начале/внутри структуры
            w.position_tag = ":F3"
        elif retr >= 1.0 and w.time_units <= prev.time_units:
            # Полное перекрытие предыдущей волны за меньшее время — импульсная/трендовая нога :5
            w.position_tag = ":5"
        elif w.speed_log2 > prev.speed_log2 * 1.15 and retr > 0.618:
            w.position_tag = ":5"
        else:
            # Проверяем следующую волну, если она уже завершена (пост-конструктивный взгляд Гл. 3)
            if i + 1 < n:
                nxt = waves[i + 1]
                if nxt.abs_log2 >= w.abs_log2 and nxt.time_units < w.time_units:
                    w.position_tag = ":3"
                elif nxt.abs_log2 <= 0.618 * w.abs_log2 and nxt.time_units >= w.time_units:
                    w.position_tag = ":5"
                else:
                    w.position_tag = ":3" if retr < 0.85 else ":5"
            else:
                w.position_tag = ":3" if retr <= 0.618 else ":5"


def compact_swings(monowaves: List[Monowave], target_min: int = 9, target_max: int = 18) -> List[Monowave]:
    """
    Иерархическая компакция (Глава 7 MEW + Rule of Similarity & Balance 1/3):
    Последовательно сворачивает внутренние микро-тройки (где средняя контртрендовая волна < 1/3
    соседних однонаправленных волн по цене/времени и не пробивает начало первой волны) в единую
    структурную ногу с сохранением счётчика внутренней сложности (complexity = сумма моноволн).
    Позволяет объективно выделять крупные паттерны из 3, 5, 7 и 9 ног (Zigzag/Flat, Triangle/Impulse,
    Diametric, Symmetrical).
    """
    swings = list(monowaves)
    if len(swings) <= target_min:
        _assign_chapter3_position_tags(swings)
        return swings

    max_passes = 30
    for _ in range(max_passes):
        if len(swings) <= target_max:
            # Проверяем, остались ли совсем крошечные шумовые откаты (< 22% соседних волн)
            tiny_candidates = []
            for i in range(1, len(swings) - 1):
                w_prev, w_mid, w_next = swings[i - 1], swings[i], swings[i + 1]
                if w_prev.direction == w_next.direction and w_mid.direction != w_prev.direction:
                    # Условие ненарушения начала w_prev и выхода w_next за конец w_prev
                    valid_prog = (
                        (w_prev.direction == 1 and w_mid.end_price > w_prev.start_price and w_next.end_price > w_prev.end_price)
                        or (w_prev.direction == -1 and w_mid.end_price < w_prev.start_price and w_next.end_price < w_prev.end_price)
                    )
                    if valid_prog:
                        ratio = w_mid.abs_log2 / max(min(w_prev.abs_log2, w_next.abs_log2), 1e-9)
                        if ratio < 0.25:
                            tiny_candidates.append((w_mid.abs_log2 * w_mid.time_units, i))
            if not tiny_candidates or len(swings) - 2 < target_min:
                break
            _, merge_idx = min(tiny_candidates, key=lambda x: x[0])
        else:
            # Находим самую мелкую внутреннюю коррекцию, нарушающую порог 1/3 степени (Similarity & Balance)
            candidates = []
            for i in range(1, len(swings) - 1):
                w_prev, w_mid, w_next = swings[i - 1], swings[i], swings[i + 1]
                if w_prev.direction == w_next.direction and w_mid.direction != w_prev.direction:
                    valid_prog = (
                        (w_prev.direction == 1 and w_mid.end_price > w_prev.start_price and w_next.end_price >= w_prev.end_price)
                        or (w_prev.direction == -1 and w_mid.end_price < w_prev.start_price and w_next.end_price <= w_prev.end_price)
                    )
                    if valid_prog:
                        score = w_mid.abs_log2 * max(1, w_mid.time_units)
                        candidates.append((score, i))
            if not candidates:
                break
            _, merge_idx = min(candidates, key=lambda x: x[0])

        # Сжимаем тройку (merge_idx - 1, merge_idx, merge_idx + 1) в одну структурную волну
        a = swings[merge_idx - 1]
        b = swings[merge_idx]
        c = swings[merge_idx + 1]
        dt = max(1, c.end_unit - a.start_unit)
        dp = c.end_price - a.start_price
        dlog = c.end_log2 - a.start_log2
        merged = Monowave(
            index=a.index,
            start_unit=a.start_unit,
            end_unit=c.end_unit,
            start_ts=a.start_ts,
            end_ts=c.end_ts,
            start_price=a.start_price,
            end_price=c.end_price,
            start_log2=a.start_log2,
            end_log2=c.end_log2,
            direction=a.direction,
            time_units=dt,
            price_change=dp,
            abs_price=abs(dp),
            log2_change=dlog,
            abs_log2=abs(dlog),
            speed_log2=abs(dlog) / dt,
            complexity=a.complexity + b.complexity + c.complexity,
        )
        swings = swings[: merge_idx - 1] + [merged] + swings[merge_idx + 2 :]

    for idx, sw in enumerate(swings):
        sw.index = idx
    _assign_chapter3_position_tags(swings)
    return swings


def build_wave_chart(
    bars: List[Bar],
    timeframe: str,
    period_sec: int,
    sub_bars: Optional[List[Bar]] = None,
    target_monowaves: int = 44,
) -> WaveChart:
    """
    Строит полный Wave Chart Гленна Нили для заданного таймфрейма:
    - Восстанавливает хронологический порядок High и Low внутри каждого периода.
    - Формирует равноудалённые точки времени (time_unit = 0, 1, 2, ...).
    - Выделяет моноволны и ограничивает рабочее окно сложностью 13..55 моноволн (цель ~34-44).
    """
    sub = sub_bars or []
    points: List[WavePoint] = []
    unit_counter = 0

    # Берём достаточный хвост баров (обычно 80 баров дают ~80-110 моноволн, откуда вырезается окно 34-48)
    recent_bars = bars[-110:] if len(bars) > 110 else list(bars)

    for b in recent_bars:
        if abs(b.high - b.low) < 1e-10:
            points.append(
                WavePoint(
                    time_unit=unit_counter,
                    timestamp=b.timestamp,
                    price=b.close,
                    log2_price=to_log2(b.close),
                    kind="H",
                )
            )
            unit_counter += 1
            continue

        first_pt, second_pt = _determine_high_low_order(b, period_sec, sub)

        # Правило QOW #456 (фильтрация повторного экстремума на стыке периодов):
        # если первая точка нового бара практически равна последней точке предыдущего бара (<0.01% разницы),
        # пропускаем дубликат, чтобы не искажать отсчёт единиц времени.
        for kind, price, ts in (first_pt, second_pt):
            if points and kind == points[-1].kind and abs(price - points[-1].price) / max(price, 1e-9) < 0.0001:
                continue
            points.append(
                WavePoint(
                    time_unit=unit_counter,
                    timestamp=ts,
                    price=price,
                    log2_price=to_log2(price),
                    kind=kind,
                )
            )
            unit_counter += 1

    raw_monos = _build_monowaves_from_points(points)
    _assign_chapter3_position_tags(raw_monos)

    # Шаг 3 Нили: Контроль сложности рабочего окна (13 <= N <= 55 моноволн)
    clamped_target = max(21, min(52, target_monowaves))
    if len(raw_monos) > clamped_target:
        working_monos = [
            Monowave(
                index=i,
                start_unit=m.start_unit,
                end_unit=m.end_unit,
                start_ts=m.start_ts,
                end_ts=m.end_ts,
                start_price=m.start_price,
                end_price=m.end_price,
                start_log2=m.start_log2,
                end_log2=m.end_log2,
                direction=m.direction,
                time_units=m.time_units,
                price_change=m.price_change,
                abs_price=m.abs_price,
                log2_change=m.log2_change,
                abs_log2=m.abs_log2,
                speed_log2=m.speed_log2,
                complexity=m.complexity,
                position_tag=m.position_tag,
            )
            for i, m in enumerate(raw_monos[-clamped_target:])
        ]
        _assign_chapter3_position_tags(working_monos)
    else:
        working_monos = list(raw_monos)

    # Для выделения крупных волновых ног (паттерны 3, 5, 7, 9 сегментов) компактируем чуть более широкое окно
    base_for_swings = raw_monos[-75:] if len(raw_monos) > 75 else raw_monos
    swings = compact_swings(base_for_swings, target_min=10, target_max=16)

    return WaveChart(
        timeframe=timeframe,
        period_sec=period_sec,
        points=points,
        raw_monowaves=raw_monos,
        monowaves=working_monos,
        swings=swings,
    )
