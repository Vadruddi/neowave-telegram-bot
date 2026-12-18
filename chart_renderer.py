# -*- coding: utf-8 -*-
"""
Генератор профессиональных визуальных PNG Wave-графиков для отправки в Telegram.
Строит истинный хронологический Wave Chart Гленна Нили в логарифмической шкале Base 2:
- Равноудалённые моноволны (1 экстремум = 1 единица времени) и компактированные структурные волны (:3 / :5).
- Метки волн распознанного паттерна NEoWave (1-2-3-4-5, A-B-C, A-B-C-D-E, Диаметрик A-G, Симметрик A-I)
  и пунктирная трендовая линия подтверждения (2-4 / 0-B / B-D).
- Трёхзонный канал Neely River (Северный и Южный берега турбулентности 25%, Горизонт событий, Середина реки).
- Зоны скопления лимитных ордеров индекса M.O.A.T.
- Уровни торгового плана (Вход, Объективный Стоп NRT, Безубыток/TP1, TP2, TP3).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from config import CHARTS_DIR
from neely_river_engine import FullAssetAnalysis, NeelyRiverState, TradeSignal
from neowave_engine import NEoWaveReport
from wave_chart import WaveChart, from_log2, to_log2


def _load_font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if mono:
        candidates = [
            "consolab.ttf" if bold else "consola.ttf",
            "DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf",
            "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
            "courbd.ttf" if bold else "cour.ttf",
        ]
    else:
        candidates = [
            "segoeuib.ttf" if bold else "segoeui.ttf",
            "arialbd.ttf" if bold else "arial.ttf",
            "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        ]
    for name in candidates:
        for base in (win_fonts, Path("/usr/share/fonts/truetype/dejavu")):
            fp = base / name
            if fp.exists():
                try:
                    return ImageFont.truetype(str(fp), size=size)
                except Exception:
                    pass
    return ImageFont.load_default()


def _fmt_p(asset: str, p: float) -> str:
    return f"{p:.2f}" if asset in ("XAUUSD", "ETHUSDT") else f"{p:.1f}"


def render_analysis_chart(
    analysis: FullAssetAnalysis,
    focus_tf: str = "M15",
    override_signal: Optional[TradeSignal] = None,
) -> Path:
    """
    Рисует PNG-карточку Wave-графика (1360x860) и возвращает путь к сохранённому файлу.
    focus_tf: "M15" (для сигнала входа) или "H1" (для обзорного интрадей-потока).
    """
    if focus_tf == "H1":
        chart: WaveChart = analysis.chart_h1
        neo: NEoWaveReport = analysis.neo_h1
        nrt: NeelyRiverState = analysis.nrt_h1
    else:
        chart = analysis.chart_m15
        neo = analysis.neo_m15
        nrt = analysis.nrt_m15

    sig = override_signal or analysis.signal
    asset = analysis.data.asset
    cur_price = analysis.data.last_price

    W, H = 1360, 860
    img = Image.new("RGBA", (W, H), (13, 17, 26, 255))
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    odraw = ImageDraw.Draw(overlay)

    f_title = _load_font(23, bold=True)
    f_sub = _load_font(15, bold=False)
    f_sub_b = _load_font(15, bold=True)
    f_small = _load_font(13, bold=False)
    f_mono = _load_font(13, bold=True, mono=True)
    f_badge = _load_font(14, bold=True)

    # 1. ВЕРХНЯЯ ИНФОРМАЦИОННАЯ ПАНЕЛЬ
    draw.rectangle([0, 0, W, 118], fill=(19, 25, 38, 255))
    draw.line([(0, 118), (W, 118)], fill=(45, 58, 84, 255), width=2)

    bias_color = (46, 213, 115) if analysis.top_down_bias_dir == 1 else (
        (255, 92, 92) if analysis.top_down_bias_dir == -1 else (245, 195, 68)
    )
    draw.text((24, 16), f"{analysis.data.display_name}  •  NEoWave Chart ({chart.timeframe})", font=f_title, fill=(242, 246, 252))
    draw.text(
        (24, 50),
        f"Цена: {_fmt_p(asset, cur_price)}   |   Источник: {analysis.data.source_label}   |   Моноволн в окне: {len(chart.monowaves)} (шкала Base-2 Log)",
        font=f_sub,
        fill=(172, 186, 212),
    )

    pat_txt = (
        f"{neo.primary_pattern.name_ru} [{neo.primary_pattern.subtype}]"
        if neo.primary_pattern
        else neo.phase_label_ru
    )
    if len(pat_txt) > 52:
        pat_txt = pat_txt[:51] + "…"
    grp_short = nrt.dominant_group_ru.split("(")[0].strip()
    status_line = f"NEoWave: {pat_txt}  |  NRT: {grp_short} (Speed {nrt.river.river_speed_pct:.0f}%)"
    if len(status_line) > 96:
        status_line = status_line[:95] + "…"
    draw.text(
        (24, 80),
        status_line,
        font=f_sub_b,
        fill=bias_color,
    )

    # Плашка MOAT справа вверху
    moat_col = (255, 107, 107) if analysis.moat.oscillator >= 76 else (
        (46, 213, 115) if analysis.moat.oscillator <= 24 else (94, 172, 255)
    )
    draw.rounded_rectangle([W - 335, 16, W - 20, 104], radius=10, fill=(26, 34, 52, 255), outline=moat_col, width=2)
    draw.text((W - 318, 26), f"Индекс M.O.A.T.: {analysis.moat.oscillator:.0f} / 100", font=f_sub_b, fill=moat_col)
    d1_arrow = "▲ D1" if analysis.neo_d1.psych_trend_dir == 1 else "▼ D1"
    m288_arrow = "▲ 288m" if analysis.neo_288m.psych_trend_dir == 1 else "▼ 288m"
    h1_arrow = "▲ H1" if analysis.nrt_h1.motion_line_dir == 1 else "▼ H1"
    m15_arrow = "▲ M15" if analysis.nrt_m15.motion_line_dir == 1 else "▼ M15"
    draw.text((W - 318, 54), f"Top-Down: {d1_arrow} | {m288_arrow} | {h1_arrow} | {m15_arrow}", font=f_small, fill=(214, 224, 242))
    env_short = analysis.nrt_h1.river.environment_ru.split("(")[0].strip()
    draw.text((W - 318, 76), f"Поток H1: {env_short} ({analysis.nrt_h1.river.position_in_river_pct:.0f}% русла)", font=f_small, fill=(162, 176, 202))

    # 2. ОБЛАСТЬ ПОСТРОЕНИЯ WAVE CHART (Base-2 Logarithmic Y)
    left_x, top_y = 32, 138
    right_x, bot_y = W - 190, H - 64
    plot_w = right_x - left_x
    plot_h = bot_y - top_y

    # Собираем точки рабочего окна моноволн
    monos = chart.monowaves
    if not monos:
        out_path = CHARTS_DIR / f"{asset}_{int(time.time())}.png"
        img.convert("RGB").save(out_path, "PNG")
        return out_path

    u_min = monos[0].start_unit
    u_max = monos[-1].end_unit
    # Оставляем справа запас ~12% под проекцию канала, целей и линий подтверждения
    u_span = max(4, u_max - u_min)
    u_proj_max = u_max + max(3, int(u_span * 0.14))

    all_prices: List[float] = [cur_price]
    for m in monos:
        all_prices.extend([m.start_price, m.end_price])
    all_prices.extend([nrt.river.north_bank, nrt.river.south_bank])
    if sig and sig.asset == asset:
        all_prices.extend([sig.entry_price, sig.stop_loss, sig.tp1, sig.tp2, sig.tp3])

    p_min = min(all_prices)
    p_max = max(all_prices)
    log_min = to_log2(p_min)
    log_max = to_log2(p_max)
    pad = max((log_max - log_min) * 0.08, 0.0012)
    log_min -= pad
    log_max += pad

    def x_of(u: float) -> int:
        return int(left_x + ((u - u_min) / max(1.0, float(u_proj_max - u_min))) * plot_w)

    def y_of_log(lg: float) -> int:
        return int(bot_y - ((lg - log_min) / max(1e-8, log_max - log_min)) * plot_h)

    def y_of_p(p: float) -> int:
        return y_of_log(to_log2(p))

    # Сетка Base-2 Log и правая шкала цен
    odraw.rectangle([left_x, top_y, right_x, bot_y], fill=(16, 21, 33, 255), outline=(40, 52, 76, 255), width=1)
    grid_steps = 8
    for g in range(grid_steps + 1):
        lg = log_min + (g / grid_steps) * (log_max - log_min)
        gy = y_of_log(lg)
        gp = from_log2(lg)
        odraw.line([(left_x, gy), (right_x, gy)], fill=(30, 39, 58, 190), width=1)
        draw.text((right_x + 10, gy - 8), _fmt_p(asset, gp), font=f_mono, fill=(138, 154, 184))

    # 3. ЗОНЫ СКОПЛЕНИЯ ОРДЕРОВ M.O.A.T.
    for z_lo, z_hi, intensity in analysis.moat.dense_zones:
        y1, y2 = y_of_p(z_hi), y_of_p(z_lo)
        if y2 < top_y or y1 > bot_y:
            continue
        y1 = max(top_y, min(bot_y, y1))
        y2 = max(top_y, min(bot_y, y2))
        if y2 - y1 >= 3:
            alpha = int(18 + 26 * intensity)
            odraw.rectangle([left_x + 1, y1, right_x - 1, y2], fill=(116, 92, 235, alpha))

    # 4. КАНАЛ NEELY RIVER (Северный и Южный берега 25% + Горизонт событий + Центр реки)
    rv = nrt.river
    ru0 = max(u_min, rv.u_start)
    ru1 = u_proj_max
    s0, leh0, c0, ueh0, n0 = rv.bounds_at_unit(ru0)
    s1, leh1, c1, ueh1, n1 = rv.bounds_at_unit(ru1)
    rx0, rx1 = x_of(ru0), x_of(ru1)

    # Закраска берегов турбулентности (верхние 25% и нижние 25%) и середины реки
    north_poly = [(rx0, y_of_p(n0)), (rx1, y_of_p(n1)), (rx1, y_of_p(ueh1)), (rx0, y_of_p(ueh0))]
    south_poly = [(rx0, y_of_p(leh0)), (rx1, y_of_p(leh1)), (rx1, y_of_p(s1)), (rx0, y_of_p(s0))]
    center_poly = [(rx0, y_of_p(ueh0)), (rx1, y_of_p(ueh1)), (rx1, y_of_p(leh1)), (rx0, y_of_p(leh0))]

    odraw.polygon(north_poly, fill=(235, 87, 87, 26))
    odraw.polygon(south_poly, fill=(46, 213, 115, 26))
    odraw.polygon(center_poly, fill=(56, 152, 255, 16))

    # Линии берегов и Горизонта событий (Event Horizon 25% / 75%)
    odraw.line([(rx0, y_of_p(n0)), (rx1, y_of_p(n1))], fill=(235, 105, 105, 185), width=2)
    odraw.line([(rx0, y_of_p(s0)), (rx1, y_of_p(s1))], fill=(62, 218, 132, 185), width=2)
    odraw.line([(rx0, y_of_p(c0)), (rx1, y_of_p(c1))], fill=(90, 168, 255, 130), width=1)

    # Пунктир для Event Horizon (25% и 75%)
    def _dashed_line(p_a: Tuple[int, int], p_b: Tuple[int, int], color: Tuple[int, int, int, int], width: int = 1, dash: int = 9):
        x1, y1 = p_a
        x2, y2 = p_b
        dist = max(1.0, ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5)
        steps = int(dist // dash)
        for s in range(0, max(1, steps), 2):
            t_a = s / max(1, steps)
            t_b = min(1.0, (s + 1) / max(1, steps))
            xa = int(x1 + (x2 - x1) * t_a)
            ya = int(y1 + (y2 - y1) * t_a)
            xb = int(x1 + (x2 - x1) * t_b)
            yb = int(y1 + (y2 - y1) * t_b)
            odraw.line([(xa, ya), (xb, yb)], fill=color, width=width)

    _dashed_line((rx0, y_of_p(ueh0)), (rx1, y_of_p(ueh1)), (255, 177, 66, 155), width=1)
    _dashed_line((rx0, y_of_p(leh0)), (rx1, y_of_p(leh1)), (255, 177, 66, 155), width=1)

    # Налагаем полупрозрачный слой зон СТРОГО внутри рамки графика [left_x, top_y, right_x, bot_y]
    clipped_overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    crop_region = overlay.crop((left_x, top_y, right_x, bot_y))
    clipped_overlay.paste(crop_region, (left_x, top_y))
    img = Image.alpha_composite(img, clipped_overlay)
    draw = ImageDraw.Draw(img)
    draw.rectangle([left_x, top_y, right_x, bot_y], outline=(45, 58, 84, 255), width=1)

    # 5. ТРЕНДОВАЯ ЛИНИЯ ПОДТВЕРЖДЕНИЯ NEoWave (2-4 / 0-B / B-D)
    if neo.primary_pattern and neo.primary_pattern.confirmation_line:
        cl = neo.primary_pattern.confirmation_line
        cu1 = max(u_min, cl.u1)
        cu2 = min(u_proj_max, u_max + 4)
        cp1 = cl.price_at(cu1)
        cp2 = cl.price_at(cu2)
        overlay2 = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay2)
        _dashed_line((x_of(cu1), y_of_p(cp1)), (x_of(cu2), y_of_p(cp2)), (255, 215, 0, 230), width=2, dash=10)
        img = Image.alpha_composite(img, overlay2)
        draw = ImageDraw.Draw(img)
        draw.text((x_of(cu2) - 72, y_of_p(cp2) - 18), f"Линия {cl.name}", font=f_small, fill=(255, 215, 0))

    # 6. ОТРИСОВКА ХРОНОЛОГИЧЕСКИХ МОНОВОЛН И КОМПАКТИРОВАННЫХ СТРУКТУРНЫХ СВИНГОВ
    # Сначала тонкая линия всех моноволн (показывает каждую точку High/Low во времени)
    mono_xy: List[Tuple[int, int]] = [(x_of(monos[0].start_unit), y_of_p(monos[0].start_price))]
    for m in monos:
        mono_xy.append((x_of(m.end_unit), y_of_p(m.end_price)))
    if len(mono_xy) >= 2:
        draw.line(mono_xy, fill=(108, 196, 255), width=2)
        for px, py in mono_xy:
            draw.ellipse([px - 2, py - 2, px + 2, py + 2], fill=(168, 224, 255))

    # Поверх рисуем компактированные структурные ноги (swings), попадающие в окно графика
    vis_swings = [s for s in chart.swings if s.end_unit >= u_min]
    if vis_swings:
        sw_xy: List[Tuple[int, int]] = []
        first_u = max(u_min, vis_swings[0].start_unit)
        if vis_swings[0].start_unit >= u_min:
            sw_xy.append((x_of(first_u), y_of_p(vis_swings[0].start_price)))
        for s in vis_swings:
            sw_xy.append((x_of(s.end_unit), y_of_p(s.end_price)))
        if len(sw_xy) >= 2:
            draw.line(sw_xy, fill=(248, 250, 255), width=3)

        # Метки Главы 3 (:3 / :5) на последних ключевых свингах
        for s in vis_swings[-7:]:
            if s.position_tag:
                sx, sy = x_of(s.end_unit), y_of_p(s.end_price)
                offset_y = -18 if s.direction == 1 else 6
                tag_col = (120, 240, 170) if s.position_tag == ":5" else (255, 200, 110)
                draw.text((sx - 8, sy + offset_y), s.position_tag, font=f_small, fill=tag_col)

    # Метки распознанного паттерна NEoWave (1-2-3-4-5 / A-B-C-D-E / A-G / A-I) в круглых значках
    if neo.primary_pattern:
        for lu, lp, ltxt in neo.primary_pattern.labels:
            if lu < u_min:
                continue
            lx, ly = x_of(lu), y_of_p(lp)
            by = ly - 24 if lp >= cur_price else ly + 24
            by = max(top_y + 16, min(bot_y - 16, by))
            draw.ellipse([lx - 13, by - 13, lx + 13, by + 13], fill=(255, 196, 45), outline=(20, 24, 34), width=2)
            draw.text((lx - 5, by - 9), ltxt, font=f_badge, fill=(15, 18, 26))

    # 7. УРОВНИ СДЕЛКИ (ВХОД, ОБЪЕКТИВНЫЙ СТОП NRT, БЕЗУБЫТОК/TP1, TP2, TP3)
    used_badge_ys: List[int] = []

    def _draw_price_level(price: float, title: str, color: Tuple[int, int, int], start_u: int):
        ly = y_of_p(price)
        if not (top_y <= ly <= bot_y):
            return
        sx = x_of(max(u_min, start_u))
        draw.line([(sx, ly), (right_x, ly)], fill=color, width=2)
        by = ly
        for prev_y in used_badge_ys:
            if abs(by - prev_y) < 23:
                by = prev_y + 23 if by >= prev_y else prev_y - 23
        by = max(top_y + 12, min(bot_y - 12, by))
        used_badge_ys.append(by)
        draw.rounded_rectangle([right_x + 4, by - 11, W - 8, by + 11], radius=5, fill=color)
        draw.text((right_x + 9, by - 8), f"{title} {_fmt_p(asset, price)}", font=f_mono, fill=(12, 16, 24))

    if sig and sig.asset == asset:
        anchor_u = max(u_min, u_max - 8)
        _draw_price_level(sig.entry_price, "ВХОД", (88, 178, 255), anchor_u)
        _draw_price_level(sig.stop_loss, "СТОП", (255, 92, 92), anchor_u)
        _draw_price_level(sig.tp1, "TP1/БУ", (130, 232, 158), anchor_u)
        _draw_price_level(sig.tp2, "TP2", (64, 218, 128), anchor_u)
        _draw_price_level(sig.tp3, "TP3", (255, 212, 68), anchor_u)
    else:
        # Отмечаем текущую живую цену и структурный стоп MotionLine
        _draw_price_level(cur_price, "ЦЕНА", (108, 196, 255), max(u_min, u_max - 4))
        _draw_price_level(nrt.motion_stop_price, "ML-Контроль", (255, 145, 95), max(u_min, u_max - 6))

    # 8. НИЖНЯЯ ЛЕГЕНДА ДЛЯ ТРЕЙДЕРА
    f_leg = _load_font(12, bold=False)
    draw.text(
        (left_x, bot_y + 18),
        "Голубая линия: моноволны High/Low (NEoWave)  |  Белая: структурные волны (:5 импульс, :3 коррекция)  |  "
        "Красный/Зелёный края: берега Neely River (25% Event Horizon)  |  Фиолетовые зоны: ордера MOAT",
        font=f_leg,
        fill=(146, 162, 192),
    )

    out_path = CHARTS_DIR / f"{asset}_{focus_tf}_{int(time.time())}.png"
    # Удаляем старые временные картинки (> 40 штук), чтобы не засорять диск
    try:
        old = sorted(CHARTS_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime)
        for p in old[:-40]:
            p.unlink(missing_ok=True)
    except Exception:
        pass

    img.convert("RGB").save(out_path, "PNG")
    return out_path
