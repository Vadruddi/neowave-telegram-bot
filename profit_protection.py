# -*- coding: utf-8 -*-
"""
Модуль Profit Protection (Защита прибыли и капитала Гленна Нили) + Форматирование сообщений Telegram.

Сохраняет активные сигналы в SQLite (signals.db), чтобы даже после перезагрузки ПК бот помнил открытые сделки.
Круглосуточно (24/7, даже в ночном тихом режиме) ведёт каждую активную сделку по этапам Нили:
1. Открытие сигнала -> карточка входа + расчёт лота + PNG Wave-график.
2. Risk to Zero (перевод стопа в безубыток и фиксация 1/3 на TP1).
3. Фиксация второй 1/3 на TP2 + перенос стопа на уровень TP1.
4. Финальная цель TP3 (соотношение Прибыль/Риск >= 3:1).
5. Досрочный выход по правилу закрытия бара (Into-the-Close / «Losing Like a Winner»), если поток Реки
   и линия MotionLine развернулись против сделки до касания жёсткого стопа.
"""

from __future__ import annotations

import html
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from config import DB_PATH
from neely_river_engine import FullAssetAnalysis, TradeSignal


@dataclass
class ActiveTradeRecord:
    signal_id: str
    asset: str
    display_name: str
    direction: int
    entry_price: float
    initial_stop: float
    current_stop: float
    tp1: float
    tp2: float
    tp3: float
    position_size_label: str
    status: str                 # "OPEN", "TP1_BE", "TP2_LOCKED"
    created_ts: float
    last_bar_checked_ts: int


@dataclass
class ProtectionEvent:
    signal_id: str
    asset: str
    event_type: str             # "TP1_BE", "TP2", "TP3_WIN", "EARLY_EXIT", "STOP_HIT"
    message_html: str


@dataclass
class PriceAlertRecord:
    alert_id: int
    chat_id: int
    asset: str
    display_name: str
    target_price: float
    condition: str              # "ABOVE" или "BELOW"
    created_price: float
    created_ts: float


_DB_LOCK = threading.RLock()


def init_db() -> None:
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS active_trades (
                    signal_id TEXT PRIMARY KEY,
                    asset TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    direction INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    initial_stop REAL NOT NULL,
                    current_stop REAL NOT NULL,
                    tp1 REAL NOT NULL,
                    tp2 REAL NOT NULL,
                    tp3 REAL NOT NULL,
                    position_size_label TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    last_bar_checked_ts INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_history (
                    signal_id TEXT PRIMARY KEY,
                    asset TEXT NOT NULL,
                    direction INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    closed_price REAL,
                    final_status TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    closed_ts REAL,
                    initial_stop REAL,
                    realized_r REAL DEFAULT 0.0
                )
                """
            )
            # Безопасная миграция для существующих баз данных
            cols = {row[1] for row in conn.execute("PRAGMA table_info(signal_history)").fetchall()}
            if "initial_stop" not in cols:
                conn.execute("ALTER TABLE signal_history ADD COLUMN initial_stop REAL")
            if "realized_r" not in cols:
                conn.execute("ALTER TABLE signal_history ADD COLUMN realized_r REAL DEFAULT 0.0")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS price_alerts (
                    alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    asset TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    target_price REAL NOT NULL,
                    condition TEXT NOT NULL,
                    created_price REAL NOT NULL,
                    created_ts REAL NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


def get_active_trades(asset: Optional[str] = None) -> List[ActiveTradeRecord]:
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            if asset:
                rows = conn.execute("SELECT * FROM active_trades WHERE asset = ? ORDER BY created_ts DESC", (asset,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM active_trades ORDER BY created_ts DESC").fetchall()
            return [ActiveTradeRecord(*r) for r in rows]
        finally:
            conn.close()


def can_open_new_signal(sig: TradeSignal, cooldown_sec: int = 2700) -> bool:
    """
    Не открывает новый сигнал по активу, если:
    - Уже есть активная сделка в том же направлении по этому активу;
    - Или аналогичный сигнал по этому активу уже отправлялся менее cooldown_sec (45 мин) назад.
    """
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            existing = conn.execute(
                "SELECT direction FROM active_trades WHERE asset = ?",
                (sig.asset,),
            ).fetchall()
            for (d,) in existing:
                if int(d) == sig.direction:
                    return False

            recent = conn.execute(
                "SELECT created_ts FROM signal_history WHERE asset = ? AND direction = ? ORDER BY created_ts DESC LIMIT 1",
                (sig.asset, sig.direction),
            ).fetchone()
            if recent and (time.time() - float(recent[0])) < cooldown_sec:
                return False
            return True
        finally:
            conn.close()


def register_new_signal(sig: TradeSignal) -> None:
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            # Если висела старая сделка противоположного направления — закрываем её разворотом в истории
            old_opp = conn.execute(
                "SELECT signal_id, direction, entry_price, initial_stop, status FROM active_trades WHERE asset = ? AND direction != ?",
                (sig.asset, sig.direction),
            ).fetchall()
            for old_sid, old_d, old_e, old_sl, old_st in old_opp:
                r_dist = max(abs(float(old_e) - float(old_sl)), 1e-8)
                cur_r = ((sig.entry_price - float(old_e)) * int(old_d)) / r_dist
                if old_st == "TP1_BE":
                    real_r = round((1.25 / 3.0) + (2.0 / 3.0) * cur_r, 2)
                elif old_st == "TP2_LOCKED":
                    real_r = round((1.25 / 3.0) + (2.20 / 3.0) + (1.0 / 3.0) * cur_r, 2)
                else:
                    real_r = round(cur_r, 2)
                conn.execute(
                    "UPDATE signal_history SET closed_price = ?, final_status = 'REVERSED', closed_ts = ?, realized_r = ? WHERE signal_id = ?",
                    (sig.entry_price, time.time(), real_r, old_sid),
                )
            conn.execute("DELETE FROM active_trades WHERE asset = ? AND direction != ?", (sig.asset, sig.direction))
            conn.execute(
                """
                INSERT OR REPLACE INTO active_trades
                (signal_id, asset, display_name, direction, entry_price, initial_stop, current_stop,
                 tp1, tp2, tp3, position_size_label, status, created_ts, last_bar_checked_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, 0)
                """,
                (
                    sig.signal_id,
                    sig.asset,
                    sig.display_name,
                    sig.direction,
                    sig.entry_price,
                    sig.stop_loss,
                    sig.stop_loss,
                    sig.tp1,
                    sig.tp2,
                    sig.tp3,
                    sig.position_size_label,
                    sig.created_ts,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO signal_history
                (signal_id, asset, direction, entry_price, closed_price, final_status, created_ts, closed_ts, initial_stop, realized_r)
                VALUES (?, ?, ?, ?, NULL, 'OPEN', ?, NULL, ?, 0.0)
                """,
                (sig.signal_id, sig.asset, sig.direction, sig.entry_price, sig.created_ts, sig.stop_loss),
            )
            conn.commit()
        finally:
            conn.close()


def close_active_trade_manually(asset: str) -> bool:
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            rows = conn.execute("SELECT signal_id FROM active_trades WHERE asset = ?", (asset,)).fetchall()
            if not rows:
                return False
            for (sid,) in rows:
                conn.execute(
                    "UPDATE signal_history SET final_status = 'MANUAL_CLOSE', closed_ts = ? WHERE signal_id = ?",
                    (time.time(), sid),
                )
            conn.execute("DELETE FROM active_trades WHERE asset = ?", (asset,))
            conn.commit()
            return True
        finally:
            conn.close()


def _fmt_p(asset: str, p: float) -> str:
    return f"{p:,.2f}" if asset == "XAUUSD" else f"{p:,.1f}"


def add_price_alert(
    chat_id: int,
    asset: str,
    display_name: str,
    target_price: float,
    current_price: float,
) -> PriceAlertRecord:
    """Создаёт одноразовый ценовой алерт. Направление (ABOVE/BELOW) определяется автоматически от текущей цены."""
    init_db()
    condition = "ABOVE" if target_price >= current_price else "BELOW"
    now_ts = time.time()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.execute(
                """
                INSERT INTO price_alerts (chat_id, asset, display_name, target_price, condition, created_price, created_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(chat_id), asset, display_name, float(target_price), condition, float(current_price), now_ts),
            )
            conn.commit()
            aid = int(cur.lastrowid)
            return PriceAlertRecord(aid, int(chat_id), asset, display_name, float(target_price), condition, float(current_price), now_ts)
        finally:
            conn.close()


def get_price_alerts(chat_id: Optional[int] = None, asset: Optional[str] = None) -> List[PriceAlertRecord]:
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            clauses = []
            params: List[object] = []
            if chat_id is not None:
                clauses.append("chat_id = ?")
                params.append(int(chat_id))
            if asset is not None:
                clauses.append("asset = ?")
                params.append(asset)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(f"SELECT * FROM price_alerts {where} ORDER BY alert_id ASC", tuple(params)).fetchall()
            return [PriceAlertRecord(*r) for r in rows]
        finally:
            conn.close()


def delete_price_alert(alert_id: int) -> bool:
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.execute("DELETE FROM price_alerts WHERE alert_id = ?", (int(alert_id),))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def evaluate_price_alerts(analysis: FullAssetAnalysis) -> List[Tuple[int, str]]:
    """
    Проверяет все активные ценовые алерты по данному активу (с учётом внутриминутных M1-шпилей).
    Сработавший алерт АВТОМАТИЧЕСКИ УДАЛЯЕТСЯ и возвращается в виде [(chat_id, message_html), ...].
    """
    alerts = get_price_alerts(asset=analysis.data.asset)
    if not alerts:
        return []

    cur_p = analysis.data.last_price
    asset = analysis.data.asset
    triggered: List[Tuple[int, str]] = []

    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            for al in alerts:
                recent_m1 = [
                    b for b in (analysis.data.bars_m1[-3:] if analysis.data.bars_m1 else [])
                    if b.timestamp >= int(al.created_ts)
                ]
                hi_probe = max([cur_p] + [b.high for b in recent_m1])
                lo_probe = min([cur_p] + [b.low for b in recent_m1])

                hit = (al.condition == "ABOVE" and hi_probe >= al.target_price) or (
                    al.condition == "BELOW" and lo_probe <= al.target_price
                )
                if hit:
                    conn.execute("DELETE FROM price_alerts WHERE alert_id = ?", (al.alert_id,))
                    dir_txt = "📈 цена поднялась до уровня" if al.condition == "ABOVE" else "📉 цена опустилась до уровня"
                    msg = (
                        f"🔔 <b>АЛЕРТ СРАБОТАЛ — {html.escape(al.display_name)}!</b>\n\n"
                        f"• Целевой уровень: <code>{_fmt_p(asset, al.target_price)}</code> <i>({dir_txt})</i>\n"
                        f"• Текущая цена: <code>{_fmt_p(asset, cur_p)}</code>\n"
                        f"• <i>Алерт сработал 1 раз и автоматически удалён.</i>"
                    )
                    triggered.append((al.chat_id, msg))
            conn.commit()
        finally:
            conn.close()

    return triggered


def evaluate_profit_protection(analysis: FullAssetAnalysis) -> List[ProtectionEvent]:
    """
    Проверяет все активные сделки по данному активу по алгоритму Profit Protection Гленна Нили.
    Возвращает список готовых уведомлений для отправки в Telegram.
    """
    trades = get_active_trades(analysis.data.asset)
    if not trades:
        return []

    cur_p = analysis.data.last_price
    bars_m15 = analysis.data.bars_m15
    last_closed_bar = bars_m15[-2] if len(bars_m15) >= 2 else bars_m15[-1]
    events: List[ProtectionEvent] = []

    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            for tr in trades:
                d = tr.direction
                asset = tr.asset
                risk_r = max(abs(tr.entry_price - tr.initial_stop), 1e-8)
                cur_r = ((cur_p - tr.entry_price) * d) / risk_r

                # Учитываем внутриминутные касания (High/Low последних M1-свечей ПОСЛЕ входа), чтобы не пропустить касание TP/SL между сканами
                recent_m1 = [b for b in (analysis.data.bars_m1[-3:] if analysis.data.bars_m1 else []) if b.timestamp >= int(tr.created_ts)]
                hi_probe = max([cur_p] + [b.high for b in recent_m1])
                lo_probe = min([cur_p] + [b.low for b in recent_m1])

                # 1. ПРОВЕРКА КАСАНИЯ СТОП-ЛОССА (начального или уже переведённого в безубыток/TP1)
                stop_hit = (d == 1 and lo_probe <= tr.current_stop) or (d == -1 and hi_probe >= tr.current_stop)
                if stop_hit:
                    if tr.status == "OPEN":
                        msg = (
                            f"🛑 <b>СТОП-ЛОСС СРАБОТАЛ — {html.escape(tr.display_name)}</b>\n\n"
                            f"• Направление: <b>{'LONG' if d == 1 else 'SHORT'}</b>\n"
                            f"• Вход: <code>{_fmt_p(asset, tr.entry_price)}</code>  →  Выход по стопу NRT: <code>{_fmt_p(asset, tr.current_stop)}</code>\n"
                            f"• Результат: <b>-1.0R</b> (плановый контролируемый риск Нили — капитал защищён от глубокой просадки)."
                        )
                        final_st = "STOP_LOSS"
                        realized_r = -1.0
                    elif tr.status == "TP1_BE":
                        msg = (
                            f"🛡 <b>ВЫХОД ПО БЕЗУБЫТКУ — {html.escape(tr.display_name)}</b>\n\n"
                            f"• Остаток позиции (2/3) закрыт в точке безубытка <code>{_fmt_p(asset, tr.current_stop)}</code>.\n"
                            f"• Сделка завершена <b>В ПЛЮСЕ</b> за счёт ранее зафиксированной 1/3 на TP1 (правило Нили «Return OF capital»)."
                        )
                        final_st = "BREAKEVEN_AFTER_TP1"
                        realized_r = 0.42
                    else:
                        msg = (
                            f"✅ <b>ТРЕЙЛИНГ-СТОП В ПРИБЫЛИ — {html.escape(tr.display_name)}</b>\n\n"
                            f"• Финальная 1/3 закрыта по защитному стопу на уровне TP1 (<code>{_fmt_p(asset, tr.current_stop)}</code>).\n"
                            f"• Зафиксирована прибыль по двум ступеням TP1 + TP2!"
                        )
                        final_st = "TRAILED_PROFIT"
                        realized_r = 1.57

                    conn.execute("DELETE FROM active_trades WHERE signal_id = ?", (tr.signal_id,))
                    conn.execute(
                        "UPDATE signal_history SET closed_price = ?, final_status = ?, closed_ts = ?, realized_r = ? WHERE signal_id = ?",
                        (tr.current_stop, final_st, time.time(), realized_r, tr.signal_id),
                    )
                    events.append(ProtectionEvent(tr.signal_id, asset, "STOP_HIT", msg))
                    continue

                # 2. ПРОВЕРКА ДОСТИЖЕНИЯ ФИНАЛЬНОЙ ЦЕЛИ TP3 (3:1+)
                tp3_hit = (d == 1 and hi_probe >= tr.tp3) or (d == -1 and lo_probe <= tr.tp3)
                if tp3_hit:
                    msg = (
                        f"🏆 <b>ЦЕЛЬ TP3 ДОСТИГНУТА ({cur_r:+.1f}R) — {html.escape(tr.display_name)}!</b>\n\n"
                        f"• Направление: <b>{'LONG' if d == 1 else 'SHORT'}</b> (вход <code>{_fmt_p(asset, tr.entry_price)}</code>)\n"
                        f"• Текущая цена: <code>{_fmt_p(asset, cur_p)}</code> (цель TP3: <code>{_fmt_p(asset, tr.tp3)}</code>)\n"
                        f"• <b>Действие по Нили:</b> зафиксируйте финальную 1/3 позиции (или оставьте символический остаток под стоп на TP2 <code>{_fmt_p(asset, tr.tp2)}</code>, пока часовая Река ускоряется)."
                    )
                    tp3_r = round((1.25 + 2.20 + abs(tr.tp3 - tr.entry_price) / risk_r) / 3.0, 2)
                    conn.execute("DELETE FROM active_trades WHERE signal_id = ?", (tr.signal_id,))
                    conn.execute(
                        "UPDATE signal_history SET closed_price = ?, final_status = 'TP3_WIN', closed_ts = ?, realized_r = ? WHERE signal_id = ?",
                        (tr.tp3, time.time(), tp3_r, tr.signal_id),
                    )
                    events.append(ProtectionEvent(tr.signal_id, asset, "TP3_WIN", msg))
                    continue

                # 3. ПРОВЕРКА ДОСТИЖЕНИЯ TP2 (фиксация второй 1/3 + стоп на TP1)
                tp2_hit = (d == 1 and hi_probe >= tr.tp2) or (d == -1 and lo_probe <= tr.tp2)
                if tp2_hit and tr.status in ("OPEN", "TP1_BE"):
                    conn.execute(
                        "UPDATE active_trades SET status = 'TP2_LOCKED', current_stop = ? WHERE signal_id = ?",
                        (tr.tp1, tr.signal_id),
                    )
                    msg = (
                        f"💰 <b>ЦЕЛЬ TP2 ВЗЯТА ({cur_r:+.1f}R) — {html.escape(tr.display_name)}</b>\n\n"
                        f"• Текущая цена: <code>{_fmt_p(asset, cur_p)}</code> (уровень TP2: <code>{_fmt_p(asset, tr.tp2)}</code>)\n"
                        f"• <b>Действие Profit Protection:</b>\n"
                        f"  1) Закройте вторую <b>1/3</b> объёма в прибыль.\n"
                        f"  2) Перенесите стоп-лосс оставшейся 1/3 в плюс на уровень TP1: <code>{_fmt_p(asset, tr.tp1)}</code>.\n"
                        f"  3) Ждём финальную цель TP3: <code>{_fmt_p(asset, tr.tp3)}</code>."
                    )
                    events.append(ProtectionEvent(tr.signal_id, asset, "TP2", msg))
                    continue

                # 4. ПРОВЕРКА ДОСТИЖЕНИЯ TP1 — ГЛАВНОЕ ПРАВИЛО НИЛИ «RISK TO ZERO» (Безубыток + закрыть 1/3)
                tp1_hit = (d == 1 and hi_probe >= tr.tp1) or (d == -1 and lo_probe <= tr.tp1)
                if tp1_hit and tr.status == "OPEN":
                    conn.execute(
                        "UPDATE active_trades SET status = 'TP1_BE', current_stop = ? WHERE signal_id = ?",
                        (tr.entry_price, tr.signal_id),
                    )
                    msg = (
                        f"🛡 <b>ЗАЩИТА КАПИТАЛА (TP1 / Безубыток) — {html.escape(tr.display_name)}</b>\n\n"
                        f"• Цена достигла первого рубежа <code>{_fmt_p(asset, cur_p)}</code> (TP1: <code>{_fmt_p(asset, tr.tp1)}</code>, <b>{cur_r:+.2f}R</b>).\n"
                        f"• <b>Действие по канону Neely River («свести риск к нулю»):</b>\n"
                        f"  1) Зафиксируйте первую <b>1/3</b> позиции.\n"
                        f"  2) Немедленно переведите стоп-лосс на цену входа: <code>{_fmt_p(asset, tr.entry_price)}</code>.\n"
                        f"  3) Теперь риск по сделке = <b>0$</b>, даём прибыли расти к TP2 (<code>{_fmt_p(asset, tr.tp2)}</code>) и TP3 (<code>{_fmt_p(asset, tr.tp3)}</code>)!"
                    )
                    events.append(ProtectionEvent(tr.signal_id, asset, "TP1_BE", msg))
                    continue

                # 5. ПРАВИЛО «LOSING LIKE A WINNER» (досрочный выход на ЗАКРЫТИИ 15-минутной свечи при сломе потока)
                age_min = (time.time() - tr.created_ts) / 60.0
                if (
                    tr.status == "OPEN"
                    and age_min >= 30.0
                    and last_closed_bar.timestamp > tr.last_bar_checked_ts
                ):
                    conn.execute(
                        "UPDATE active_trades SET last_bar_checked_ts = ? WHERE signal_id = ?",
                        (last_closed_bar.timestamp, tr.signal_id),
                    )
                    flow_broken = (
                        analysis.nrt_m15.motion_line_dir == -d
                        and analysis.nrt_h1.motion_line_dir == -d
                        and cur_r < -0.35
                    )
                    if flow_broken:
                        conn.execute("DELETE FROM active_trades WHERE signal_id = ?", (tr.signal_id,))
                        conn.execute(
                            "UPDATE signal_history SET closed_price = ?, final_status = 'EARLY_EXIT_PROTECTION', closed_ts = ?, realized_r = ? WHERE signal_id = ?",
                            (cur_p, time.time(), round(cur_r, 2), tr.signal_id),
                        )
                        msg = (
                            f"⚠️ <b>PROFIT PROTECTION: ДОСРОЧНЫЙ ВЫХОД — {html.escape(tr.display_name)}</b>\n\n"
                            f"• По закрытию 15-минутной свечи и M15, и H1 линия контроля MotionLine развернулись против вашей позиции ({'LONG' if d == 1 else 'SHORT'}).\n"
                            f"• Текущая цена: <code>{_fmt_p(asset, cur_p)}</code> (результат <b>{cur_r:+.2f}R</b> вместо полного стопа -1.0R).\n"
                            f"• <b>Рекомендация Нили («проигрывать как победитель»):</b> закройте позицию вручную, не дожидаясь дальнего стопа <code>{_fmt_p(asset, tr.current_stop)}</code>."
                        )
                        events.append(ProtectionEvent(tr.signal_id, asset, "EARLY_EXIT", msg))
            conn.commit()
        finally:
            conn.close()

    return events


def clear_signal_history() -> None:
    """Очищает закрытую статистику сделок (по кнопке сброса)."""
    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute("DELETE FROM signal_history WHERE final_status != 'OPEN'")
            conn.commit()
        finally:
            conn.close()


def format_statistics_html(tz_offset_hours: int = 3) -> str:
    """Формирует полную статистику всех закрытых сделок (плюсы, минусы, Winrate, итог в R, последние 10 сделок)."""
    import datetime

    init_db()
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            rows = conn.execute(
                """
                SELECT asset, direction, entry_price, closed_price, final_status, created_ts, closed_ts, COALESCE(realized_r, 0.0)
                FROM signal_history
                WHERE final_status NOT IN ('OPEN', 'MANUAL_CLOSE')
                ORDER BY COALESCE(closed_ts, created_ts) DESC
                """
            ).fetchall()
            open_cnt = conn.execute("SELECT COUNT(*) FROM active_trades").fetchone()[0]
        finally:
            conn.close()

    if not rows:
        return (
            "📊 <b>СТАТИСТИКА СДЕЛОК БОТА (NEoWave + Neely River)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Закрытых сделок пока нет (в работе сейчас: {open_cnt}).</i>\n\n"
            "Как только первая сделка закроется по TP1/БУ, TP2, TP3, досрочному выходу или стоп-лоссу, "
            "здесь автоматически появятся все плюсы, минусы, Winrate и общий итог в R!"
        )

    wins = [r for r in rows if float(r[7]) > 0]
    losses = [r for r in rows if float(r[7]) <= 0]
    total_r = sum(float(r[7]) for r in rows)
    wr = (100.0 * len(wins) / len(rows)) if rows else 0.0

    def _asset_line(code: str, title: str) -> str:
        sub = [r for r in rows if r[0] == code]
        if not sub:
            return f"  • {title}: пока нет закрытых"
        w = sum(1 for r in sub if float(r[7]) > 0)
        l = len(sub) - w
        sr = sum(float(r[7]) for r in sub)
        swr = 100.0 * w / len(sub)
        return f"  • {title}: <b>{w}+ / {l}−</b> (WR {swr:.0f}%, <b>{sr:+.2f}R</b>)"

    st_labels = {
        "TP3_WIN": "🏆 TP3",
        "TRAILED_PROFIT": "✅ TP1+TP2",
        "BREAKEVEN_AFTER_TP1": "🛡 TP1+БУ",
        "STOP_LOSS": "🛑 Стоп",
        "EARLY_EXIT_PROTECTION": "⚠️ Досрочный",
        "REVERSED": "🔄 Разворот",
    }
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    recent_lines = []
    for asset, d, ep, cp, st, cts, clts, rr in rows[:10]:
        dt_str = datetime.datetime.fromtimestamp(float(clts or cts), tz).strftime("%d.%m %H:%M")
        icon = "🟢" if float(rr) > 0 else "🔴"
        sym = "XAU" if asset == "XAUUSD" else "BTC"
        d_str = "L" if int(d) == 1 else "S"
        st_ru = st_labels.get(st, st)
        cp_s = _fmt_p(asset, float(cp)) if cp is not None else "—"
        recent_lines.append(
            f"  {icon} <code>{dt_str}</code> {sym} {d_str} ({_fmt_p(asset, float(ep))}→{cp_s}) · <b>{float(rr):+.2f}R</b> <i>{st_ru}</i>"
        )

    return (
        "📊 <b>СТАТИСТИКА СДЕЛОК (NEoWave + Neely River)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📈 <b>Всего закрыто:</b> <code>{len(rows)}</code>  (в работе: {open_cnt})\n"
        f"✅ <b>Плюсов:</b> <code>{len(wins)}</code>  |  🛑 <b>Минусов:</b> <code>{len(losses)}</code>\n"
        f"🎯 <b>Winrate:</b> <b>{wr:.1f}%</b>  |  💰 <b>Итог:</b> <b>{total_r:+.2f}R</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>По инструментам:</b>\n"
        f"{_asset_line('XAUUSD', '🥇 Золото')}\n"
        f"{_asset_line('BTCUSDT', '₿ Биткоин')}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Последние закрытые сделки (до 10):</b>\n"
        + "\n".join(recent_lines)
    )


# =====================================================================
# ФОРМАТИРОВАНИЕ КАРТОЧЕК СИГНАЛА И РАЗБОРА ДЛЯ TELEGRAM (HTML)
# =====================================================================

def format_signal_message_html(sig: TradeSignal, analysis: FullAssetAnalysis) -> str:
    asset = sig.asset
    emoji = "🟢" if sig.direction == 1 else "🔴"
    reasons_block = "\n".join(f"  • {html.escape(r)}" for r in sig.reasons_ru)

    same_sweeps = [tf for tf, (sd, _) in analysis.ict_sweeps.items() if sd == sig.direction]
    opp_sweeps = [tf for tf, (sd, _) in analysis.ict_sweeps.items() if sd == -sig.direction]
    sweep_note = analysis.ict_sweeps_summary_ru or "нет активного свипа на D1/288m/H1/M15"
    if same_sweeps:
        sweep_note += f"  [✅ усиление сигнала: {', '.join(same_sweeps)}]"
    elif opp_sweeps:
        sweep_note += f"  [⚠️ встречный свип: {', '.join(opp_sweeps)}]"

    return (
        f"{emoji} <b>НОВЫЙ СИГНАЛ: {html.escape(sig.display_name)} — {sig.direction_str}</b>\n"
        f"<i>{html.escape(sig.setup_title_ru)}</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Цена входа:</b> <code>{_fmt_p(asset, sig.entry_price)}</code>\n"
        f"🛑 <b>Объективный Стоп NRT:</b> <code>{_fmt_p(asset, sig.stop_loss)}</code>\n"
        f"🛡 <b>TP1 (1/3 + Стоп в БУ):</b> <code>{_fmt_p(asset, sig.tp1)}</code>\n"
        f"💰 <b>TP2 (1/3 + Стоп на TP1):</b> <code>{_fmt_p(asset, sig.tp2)}</code>\n"
        f"🏆 <b>TP3 (Финальная 1/3):</b> <code>{_fmt_p(asset, sig.tp3)}</code>  <i>(R:R = {sig.rr_ratio}:1)</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Рекомендуемый объём ({sig.risk_percent_used}% риска):</b>\n"
        f"<code>{html.escape(sig.position_size_label)}</code>\n\n"
        f"🧠 <b>Логика NEoWave + Neely River ({sig.confidence_score:.0f}/100):</b>\n"
        f"{reasons_block}\n\n"
        f"🌊 <b>Кто у руля (H1):</b> {html.escape(analysis.nrt_h1.dominant_group_ru)}\n"
        f"📊 <b>Индекс MOAT:</b> {html.escape(analysis.moat.state_ru)}\n"
        f"⚡ <b>ICT Свипы (доп. инфо):</b> {html.escape(sweep_note)}"
    )


def format_full_digest_html(analysis: FullAssetAnalysis) -> str:
    d = analysis.data
    asset = d.asset
    bias_icon = "🟢 БЫЧИЙ" if analysis.top_down_bias_dir == 1 else (
        "🔴 МЕДВЕЖИЙ" if analysis.top_down_bias_dir == -1 else "🟡 НЕЙТРАЛЬНЫЙ (БАЛАНС)"
    )

    def _pat_line(rep) -> str:
        arrow = "▲" if rep.psych_trend_dir == 1 else "▼"
        if rep.primary_pattern:
            return f"{arrow} {html.escape(rep.primary_pattern.name_ru)} ({html.escape(rep.primary_pattern.subtype)})"
        return f"{arrow} {html.escape(rep.phase_label_ru)}"

    sup_txt = (
        f"<code>{_fmt_p(asset, analysis.moat.nearest_support_zone[0])} – {_fmt_p(asset, analysis.moat.nearest_support_zone[1])}</code>"
        if analysis.moat.nearest_support_zone
        else "нет вблизи"
    )
    res_txt = (
        f"<code>{_fmt_p(asset, analysis.moat.nearest_resistance_zone[0])} – {_fmt_p(asset, analysis.moat.nearest_resistance_zone[1])}</code>"
        if analysis.moat.nearest_resistance_zone
        else "свободный вакуум вверх"
    )

    rv = analysis.nrt_h1.river
    fifth_line = ""
    if analysis.neo_h1.fifth_ext_reversal_level is not None:
        fifth_line = (
            f"  • <b>Уровень слома 5-й растянутой (QOW #108):</b> "
            f"<code>{_fmt_p(asset, analysis.neo_h1.fifth_ext_reversal_level)}</code>\n"
        )
    text = (
        f"📊 <b>ПОЛНЫЙ РАЗБОР: {html.escape(d.display_name)}</b>\n"
        f"💵 <b>Текущая цена:</b> <code>{_fmt_p(asset, d.last_price)}</code>  <i>({html.escape(d.source_label)})</i>\n"
        f"🧭 <b>Top-Down Вектор:</b> <b>{bias_icon}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📐 <b>Иерархия волновых графиков NEoWave (1:5):</b>\n"
        f"  • <b>D1 (День):</b> {_pat_line(analysis.neo_d1)}\n"
        f"  • <b>288m (1/5 суток Нили):</b> {_pat_line(analysis.neo_288m)}\n"
        f"  • <b>H1 (Час):</b> {_pat_line(analysis.neo_h1)}\n"
        f"  • <b>M15 (Вход):</b> {_pat_line(analysis.neo_m15)}\n"
        f"  • <b>Фаза ясности H1:</b> {html.escape(analysis.neo_h1.phase_label_ru)}\n"
        f"{fifth_line}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🌊 <b>Поток Neely River (H1 Контролирующий):</b>\n"
        f"  • <b>Среда:</b> {html.escape(rv.environment_ru)} (Speed <b>{rv.river_speed_pct:.0f}%</b>)\n"
        f"  • <b>Положение в русле:</b> <b>{rv.position_in_river_pct:.0f}%</b> — {html.escape(rv.zone_ru)}\n"
        f"  • <b>Берега H1:</b> Юг <code>{_fmt_p(asset, rv.south_bank)}</code> | Центр <code>{_fmt_p(asset, rv.center_line)}</code> | Север <code>{_fmt_p(asset, rv.north_bank)}</code>\n"
        f"  • <b>Кто у руля:</b> {html.escape(analysis.nrt_h1.dominant_group_ru)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🧲 <b>Зоны ордеров M.O.A.T.:</b> {html.escape(analysis.moat.state_ru)}\n"
        f"  • Поддержка: {sup_txt}\n"
        f"  • Сопротивление: {res_txt}\n"
        f"⚡ <b>ICT Свипы (D1/288m/H1/M15):</b> {html.escape(analysis.ict_sweeps_summary_ru or 'нет активного свипа')}\n\n"
        f"🎯 <b>Торговый план сейчас:</b>\n"
        f"{html.escape(analysis.watch_hint_ru)}"
    )
    return text
