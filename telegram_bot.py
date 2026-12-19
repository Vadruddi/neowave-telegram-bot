# -*- coding: utf-8 -*-
"""
Интерактивный Telegram-бот + Фоновый сканер рынков Золота (XAUUSD) и Биткоина (BTC-USDT).
Не требует сторонних тяжёлых Telegram-фреймворков — работает напрямую через HTTPS Telegram Bot API,
что гарантирует 100% стабильность на любой версии Python (включая Python 3.15 и облачные Linux VPS).
"""

from __future__ import annotations

import datetime
import html
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

from chart_renderer import render_analysis_chart
from config import load_settings, register_chat_id, save_settings, update_setting
from data_feed import fetch_btc_data, fetch_eth_data, fetch_gold_data
from neely_river_engine import FullAssetAnalysis, analyze_asset_full, is_gold_forex_weekend
from profit_protection import (
    add_price_alert,
    can_open_new_signal,
    clear_signal_history,
    close_active_trade_manually,
    delete_price_alert,
    evaluate_price_alerts,
    evaluate_profit_protection,
    format_full_digest_html,
    format_signal_message_html,
    format_statistics_html,
    get_active_trades,
    get_price_alerts,
    init_db,
    register_new_signal,
)


BOT_MENU_COMMANDS: List[Dict[str, str]] = [
    {"command": "gold", "description": "Разбор Золота (XAUUSD Spot)"},
    {"command": "btc", "description": "Разбор Биткоина (BTC-USDT)"},
    {"command": "eth", "description": "Разбор Эфира (ETH-USDT)"},
    {"command": "risk_usd", "description": "Риск (стоп) в $ для BTC и ETH"},
    {"command": "stats", "description": "Статистика закрытых сделок"},
    {"command": "trades", "description": "Активные сделки в отслеживании"},
    {"command": "alert", "description": "Ценовые алерты (создать / список)"},
    {"command": "settings", "description": "Настройки бота и фильтра"},
    {"command": "help", "description": "Памятка по работе с ботом"},
    {"command": "start", "description": "Обновить главное меню"},
]


MAIN_REPLY_KEYBOARD = {
    "keyboard": [
        [{"text": "🥇 Золото (XAUUSD)"}, {"text": "₿ Биткоин (BTC)"}, {"text": "🔷 Эфир (ETH)"}],
        [{"text": "💵 Риск $ (BTC/ETH)"}, {"text": "🔔 Алерты"}],
        [{"text": "📊 Статистика"}, {"text": "📌 Активные сделки"}],
        [{"text": "⚙️ Настройки"}, {"text": "❓ Памятка"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


def _trader_now(cfg: Optional[Dict[str, Any]] = None) -> datetime.datetime:
    """Текущее время в часовом поясе трейдера (по умолчанию UTC+3), чтобы на облачном UTC-сервере расписание не сбивалось."""
    c = cfg if cfg is not None else load_settings()
    tz_hours = int(c.get("timezone_offset_hours", 3))
    tz = datetime.timezone(datetime.timedelta(hours=tz_hours))
    return datetime.datetime.now(tz)


def is_within_active_hours(cfg: Dict[str, Any]) -> bool:
    if not cfg.get("quiet_mode_enabled", True):
        return True
    now_h = _trader_now(cfg).hour
    start_h = int(cfg.get("active_hour_start", 8))
    end_h = int(cfg.get("active_hour_end", 23))
    if start_h <= end_h:
        return start_h <= now_h < end_h
    return now_h >= start_h or now_h < end_h


class NEoWaveBotService:
    def __init__(
        self,
        log_callback: Optional[Callable[[str], None]] = None,
        status_callback: Optional[Callable[[str, FullAssetAnalysis], None]] = None,
    ) -> None:
        self.log_cb = log_callback
        self.status_cb = status_callback
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._scan_thread: Optional[threading.Thread] = None
        self._http = requests.Session()
        self._update_offset = 0
        self.bot_username: str = ""
        self.latest_analysis: Dict[str, FullAssetAnalysis] = {}
        self._pending_alert_asset: Dict[int, str] = {}
        self._pending_crypto_risk: set[int] = set()
        self._scan_lock = threading.Lock()
        init_db()

    def log(self, msg: str) -> None:
        ts = _trader_now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        if self.log_cb:
            try:
                self.log_cb(line)
            except Exception:
                pass
        else:
            print(line, flush=True)

    @property
    def is_running(self) -> bool:
        return self._poll_thread is not None and self._poll_thread.is_alive()

    # =================================================================
    # TELEGRAM BOT API ВЫЗОВЫ
    # =================================================================

    def _api_url(self, token: str, method: str) -> str:
        return f"https://api.telegram.org/bot{token.strip()}/{method}"

    def verify_token(self, token: str) -> Dict[str, Any]:
        r = self._http.get(self._api_url(token, "getMe"), timeout=10)
        data = r.json()
        if not data.get("ok"):
            raise ValueError(data.get("description", "Неверный токен Telegram-бота"))
        return data["result"]

    def send_text(
        self,
        chat_id: int,
        text_html: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> None:
        token = load_settings().get("telegram_token", "").strip()
        if not token:
            return
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        try:
            r = self._http.post(self._api_url(token, "sendMessage"), data=payload, timeout=15)
            resp = r.json()
            if not resp.get("ok"):
                self.log(f"Telegram sendMessage отклонён: {resp.get('description', r.status_code)}")
        except Exception as e:
            self.log(f"Ошибка отправки сообщения в Telegram: {e}")

    def send_photo(
        self,
        chat_id: int,
        photo_path: Path,
        caption_html: str = "",
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> None:
        token = load_settings().get("telegram_token", "").strip()
        if not token:
            return
        # Если подпись длиннее лимита Telegram для фото (1024 символа), шлём фото с заголовком и следом полный текст
        short_cap = caption_html if len(caption_html) <= 980 else ""
        data: Dict[str, Any] = {"chat_id": chat_id, "parse_mode": "HTML"}
        if short_cap:
            data["caption"] = short_cap
        if reply_markup is not None and short_cap:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        try:
            with open(photo_path, "rb") as f:
                r = self._http.post(
                    self._api_url(token, "sendPhoto"),
                    data=data,
                    files={"photo": (photo_path.name, f, "image/png")},
                    timeout=25,
                )
            resp = r.json()
            if not resp.get("ok"):
                self.log(f"Telegram sendPhoto отклонён: {resp.get('description', r.status_code)}")
            if not short_cap and caption_html:
                self.send_text(chat_id, caption_html, reply_markup=reply_markup)
        except Exception as e:
            self.log(f"Ошибка отправки Wave-графика в Telegram: {e}")

    def broadcast_text(self, text_html: str) -> None:
        for cid in load_settings().get("chat_ids", []):
            self.send_text(int(cid), text_html, reply_markup=MAIN_REPLY_KEYBOARD)

    def broadcast_photo_and_text(self, photo_path: Path, text_html: str) -> None:
        for cid in load_settings().get("chat_ids", []):
            self.send_photo(int(cid), photo_path, caption_html=text_html, reply_markup=MAIN_REPLY_KEYBOARD)

    # =================================================================
    # ЗАПУСК И ОСТАНОВКА СЕРВИСА
    # =================================================================

    def _register_bot_menu(self, token: str) -> None:
        """Регистрирует список всех команд и синюю кнопку «≡ Меню» слева от поля ввода Telegram."""
        try:
            self._http.post(
                self._api_url(token, "setMyCommands"),
                json={"commands": BOT_MENU_COMMANDS},
                timeout=10,
            )
            self._http.post(
                self._api_url(token, "setChatMenuButton"),
                json={"menu_button": {"type": "commands"}},
                timeout=10,
            )
        except Exception as e:
            self.log(f"Не удалось зарегистрировать кнопку Меню: {e}")

    def start(self) -> None:
        if self.is_running:
            return
        cfg = load_settings()
        token = cfg.get("telegram_token", "").strip()
        if not token:
            raise ValueError("Сначала вставьте токен Telegram-бота (от @BotFather)!")

        me = self.verify_token(token)
        try:
            self._http.post(self._api_url(token, "deleteWebhook"), timeout=8)
        except Exception:
            pass
        self._register_bot_menu(token)
        self.bot_username = me.get("username", "")
        self._stop_event.clear()

        self._poll_thread = threading.Thread(target=self._poll_loop, name="TelegramPoll", daemon=True)
        self._scan_thread = threading.Thread(target=self._scan_loop, name="MarketScanner", daemon=True)
        self._poll_thread.start()
        self._scan_thread.start()
        self.log(f"Бот @{self.bot_username} успешно запущен! Сканируем Золото (XAUUSD), Биткоин (BTC) и Эфир (ETH).")

        if not cfg.get("chat_ids"):
            self.log(f"Откройте в Telegram @{self.bot_username} и нажмите кнопку «Запустить / Start», чтобы привязать ваш аккаунт.")

    def stop(self) -> None:
        self._stop_event.set()
        self.log("Остановка фонового сканера и Telegram-соединения...")

    # =================================================================
    # СКАНЕР РЫНКОВ И ВЕДЕНИЕ СДЕЛОК (PROFIT PROTECTION)
    # =================================================================

    def run_single_asset_analysis(self, asset: str) -> FullAssetAnalysis:
        btc_td_dir: Optional[int] = None
        if asset == "ETHUSDT":
            btc_an = self.latest_analysis.get("BTCUSDT")
            if btc_an is None or (time.time() - btc_an.data.fetched_at) > 180:
                try:
                    btc_an = self.run_single_asset_analysis("BTCUSDT")
                except Exception:
                    btc_an = None
            if btc_an is not None:
                btc_td_dir = btc_an.top_down_bias_dir

        if asset == "XAUUSD":
            data = fetch_gold_data()
        elif asset == "ETHUSDT":
            data = fetch_eth_data()
        else:
            data = fetch_btc_data()
        analysis = analyze_asset_full(data, btc_top_down_dir=btc_td_dir)
        self.latest_analysis[asset] = analysis
        if self.status_cb:
            try:
                self.status_cb(asset, analysis)
            except Exception:
                pass
        return analysis

    def scan_once(self, force_send_digest_to: Optional[int] = None) -> None:
        with self._scan_lock:
            cfg = load_settings()
            has_subscribers = bool(cfg.get("chat_ids"))
            allow_new_entries = is_within_active_hours(cfg)

            for asset in ("XAUUSD", "BTCUSDT", "ETHUSDT"):
                if self._stop_event.is_set() and force_send_digest_to is None:
                    break
                if asset == "XAUUSD" and force_send_digest_to is None and is_gold_forex_weekend():
                    continue
                try:
                    analysis = self.run_single_asset_analysis(asset)
                except Exception as e:
                    self.log(f"Ошибка обновления данных {asset}: {e}")
                    continue

                # 1. Ведение уже открытых сделок по Profit Protection работает 24/7 ВСЕГДА!
                events = evaluate_profit_protection(analysis)
                for ev in events:
                    self.log(f"[Profit Protection {asset}] Событие {ev.event_type}")
                    if has_subscribers:
                        self.broadcast_text(ev.message_html)

                # 1б. Проверка пользовательских ценовых алертов (24/7, одноразовые с автоудалением)
                alert_hits = evaluate_price_alerts(analysis)
                for target_cid, alert_html in alert_hits:
                    self.log(f"[Алерт {asset}] Сработал и удалён для Chat ID {target_cid}")
                    self.send_text(target_cid, alert_html, reply_markup=MAIN_REPLY_KEYBOARD)

                # 2. Отправка нового сигнала входа (если мы в активных дневных часах и нет дубля)
                sig = analysis.signal
                if sig is not None:
                    if can_open_new_signal(sig):
                        if allow_new_entries or force_send_digest_to is not None:
                            register_new_signal(sig)
                            chart_path = render_analysis_chart(analysis, focus_tf="M15", override_signal=sig)
                            msg_html = format_signal_message_html(sig, analysis)
                            self.log(
                                f"СИГНАЛ {sig.asset} {sig.direction_str} @ {sig.entry_price} | Стоп {sig.stop_loss} | TP3 {sig.tp3}"
                            )
                            if has_subscribers:
                                self.broadcast_photo_and_text(chart_path, msg_html)
                        else:
                            self.log(
                                f"Ночной тихий режим: пропущен новый вход по {sig.asset} ({sig.direction_str}), чтобы не будить ночью."
                            )

                # 3. Если пользователь нажал кнопку ручной отправки разбора (из окна Windows или Telegram)
                if force_send_digest_to is not None:
                    focus = "M15" if analysis.signal else "H1"
                    chart_path = render_analysis_chart(analysis, focus_tf=focus)
                    digest_html = format_full_digest_html(analysis)
                    self.send_photo(force_send_digest_to, chart_path, caption_html=digest_html, reply_markup=MAIN_REPLY_KEYBOARD)

    def _scan_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.scan_once()
            except Exception as e:
                self.log(f"Сбой в цикле сканирования: {e}")

            wait_sec = max(20, int(load_settings().get("scan_interval_sec", 60)))
            for _ in range(wait_sec):
                if self._stop_event.is_set():
                    break
                time.sleep(1)

    # =================================================================
    # ОБРАБОТКА КОМАНД И КНОПОК ПОЛЬЗОВАТЕЛЯ В TELEGRAM
    # =================================================================

    def _build_settings_markup_and_text(self) -> Tuple[str, Dict[str, Any]]:
        cfg = load_settings()
        tz_off = int(cfg.get("timezone_offset_hours", 3))
        tz_str = f"UTC{tz_off:+d}"
        q_txt = (
            f"Умный дневной ({cfg['active_hour_start']:02d}:00 – {cfg['active_hour_end']:02d}:00 {tz_str}, сделки 24/7)"
            if cfg.get("quiet_mode_enabled", True)
            else "Круглосуточно 24/7"
        )
        sens_txt = "Строгий (только чистая Река H1)" if cfg.get("signal_sensitivity") == "strict" else "Стандарт (Река H1 + M15 Type 1)"
        offset = float(cfg.get("gold_broker_offset_usd", 0.0))

        c_risk = float(cfg.get("crypto_risk_usd", 30.0))
        c_risk_s = f"{c_risk:.0f}" if abs(c_risk - round(c_risk)) < 0.005 else f"{c_risk:.2f}"
        txt = (
            f"⚙️ <b>НАСТРОЙКИ БОТА</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 <b>Стоп/риск BTC и ETH:</b> <code>${c_risk_s}</code> <i>(всегда полная сумма, без снижения)</i>\n"
            f"🥇 <b>Депозит для Золота (MT5):</b> <code>${cfg['gold_deposit_usd']:.0f}</code> (риск <code>{cfg['risk_percent']}%</code>)\n"
            f"🕒 <b>Режим новых сигналов:</b> {q_txt}\n"
            f"🎚 <b>Фильтр входов:</b> {sens_txt}\n"
            f"🔧 <b>Поправка цены XAUUSD под брокера:</b> <code>{offset:+.2f}$</code>\n\n"
            f"<i>Команды:</i> <code>/risk_usd 50</code> | <code>/gold 2500</code> | <code>/offset +1.20</code>"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "Риск 0.5%", "callback_data": "risk:0.5"},
                    {"text": "Риск 1.0%", "callback_data": "risk:1.0"},
                    {"text": "Риск 1.5%", "callback_data": "risk:1.5"},
                    {"text": "Риск 2.0%", "callback_data": "risk:2.0"},
                ],
                [
                    {"text": "Деп $500", "callback_data": "dep:500"},
                    {"text": "Деп $1,000", "callback_data": "dep:1000"},
                    {"text": "Деп $3,000", "callback_data": "dep:3000"},
                    {"text": "Деп $10,000", "callback_data": "dep:10000"},
                ],
                [
                    {"text": "☀️ 08:00–23:00", "callback_data": "hours:8_23"},
                    {"text": "🌍 10:00–22:00", "callback_data": "hours:10_22"},
                    {"text": "🌙 24/7 Всегда", "callback_data": "hours:24_7"},
                ],
                [
                    {"text": "⚖️ Стандарт (Река+Type1)", "callback_data": "sens:normal"},
                    {"text": "💎 Строгий (Чистая Река)", "callback_data": "sens:strict"},
                ],
            ]
        }
        return txt, kb

    def _build_crypto_risk_markup_and_text(self) -> Tuple[str, Dict[str, Any]]:
        c_risk = float(load_settings().get("crypto_risk_usd", 30.0))
        c_risk_s = f"{c_risk:.0f}" if abs(c_risk - round(c_risk)) < 0.005 else f"{c_risk:.2f}"
        txt = (
            f"💵 <b>РИСК (СТОП) В ДОЛЛАРАХ — BTC и ETH</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"• Текущая сумма стопа: <b><code>${c_risk_s}</code></b>\n"
            f"• Действует на <b>Биткоин (BTC)</b> и <b>Эфир (ETH)</b> (всегда на полную сумму, без снижения).\n"
            f"• В каждом сигнале бот сразу посчитает, <b>сколько именно BTC или ETH нужно КУПИТЬ / ПРОДАТЬ</b>.\n"
            f"• <i>Золото (XAUUSD) эта настройка не затрагивает.</i>\n\n"
            f"👇 <b>Нажмите готовую сумму или просто отправьте своё число в чат</b> (например: <code>25</code> или <code>75</code>):"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "$5", "callback_data": "crisk:5"},
                    {"text": "$10", "callback_data": "crisk:10"},
                    {"text": "$20", "callback_data": "crisk:20"},
                    {"text": "$30", "callback_data": "crisk:30"},
                ],
                [
                    {"text": "$50", "callback_data": "crisk:50"},
                    {"text": "$100", "callback_data": "crisk:100"},
                    {"text": "$200", "callback_data": "crisk:200"},
                    {"text": "$500", "callback_data": "crisk:500"},
                ],
            ]
        }
        return txt, kb

    def _build_alerts_markup_and_text(self, chat_id: int) -> Tuple[str, Dict[str, Any]]:
        alerts = get_price_alerts(chat_id=chat_id)
        lines = [
            "🔔 <b>ЦЕНОВЫЕ АЛЕРТЫ (одноразовые)</b>\n"
            "Выберите актив ниже и введите нужную цену — бот пришлёт уведомление 1 раз при её достижении и сам удалит алерт.\n"
        ]
        kb_rows: List[List[Dict[str, str]]] = [
            [
                {"text": "🥇 Золото (XAUUSD)", "callback_data": "alert_new:XAUUSD"},
                {"text": "₿ Биткоин (BTC)", "callback_data": "alert_new:BTCUSDT"},
                {"text": "🔷 Эфир (ETH)", "callback_data": "alert_new:ETHUSDT"},
            ]
        ]
        if alerts:
            lines.append("<b>Ваши активные алерты:</b>")
            for al in alerts:
                p_str = f"{al.target_price:.2f}" if al.asset in ("XAUUSD", "ETHUSDT") else f"{al.target_price:.1f}"
                arrow = "📈 ≥" if al.condition == "ABOVE" else "📉 ≤"
                lines.append(f"  • {html.escape(al.display_name)}: {arrow} <code>{p_str}</code>")
                kb_rows.append([{"text": f"✖ Удалить {al.asset} {p_str}", "callback_data": f"alert_del:{al.alert_id}"}])
        else:
            lines.append("<i>Активных алертов пока нет.</i>")
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        chat = msg.get("chat", {})
        chat_id = int(chat.get("id", 0))
        if not chat_id:
            return
        text = (msg.get("text") or "").strip()

        # Автоматическая привязка пользователя при первом обращении
        cfg = load_settings()
        owner_id = cfg.get("owner_chat_id")
        if owner_id is not None and int(owner_id) != chat_id and chat_id not in [int(x) for x in cfg.get("chat_ids", [])]:
            self.send_text(chat_id, "🔒 Это персональный торговый бот владельца.")
            return

        is_new = register_chat_id(chat_id)
        if is_new:
            self.log(f"Привязан ваш Telegram аккаунт (Chat ID: {chat_id})!")

        if text.startswith("/start"):
            welcome = (
                "👋 <b>Добро пожаловать в сигнальный торговый бот!</b>\n\n"
                "Бот в реальном времени строит истинные хронологические <b>Wave Charts</b> (порядка High/Low по 1-минутным данным в шкале Base-2 Log) для:\n"
                "• 🥇 <b>Золота (XAUUSD)</b>\n"
                "• ₿ <b>Биткоина (BTC-USDT BingX)</b>\n"
                "• 🔷 <b>Эфира (ETH-USDT BingX)</b>\n\n"
                "Когда волновая структура, поток канала и зоны ордеров <b>M.O.A.T.</b> сходятся, бот автоматически пришлёт карточку входа, расчёт объёма, картинку Wave-графика и проведёт сделку через безубыток до тейка по системе <b>Profit Protection</b>.\n\n"
                "👇 <b>Используйте кнопки меню внизу экрана:</b>"
            )
            self.send_text(chat_id, welcome, reply_markup=MAIN_REPLY_KEYBOARD)
            return

        if text.startswith("/gold "):
            try:
                val = max(50.0, float(text.split()[1].replace(",", ".")))
                update_setting("gold_deposit_usd", val)
                self.send_text(chat_id, f"✅ Депозит для расчёта лота Золота (MT5) обновлён: <b>${val:,.0f}</b>", MAIN_REPLY_KEYBOARD)
            except Exception:
                self.send_text(chat_id, "Пример команды: <code>/gold 2000</code>", MAIN_REPLY_KEYBOARD)
            return

        if text.startswith("/btc "):
            try:
                val = max(50.0, float(text.split()[1].replace(",", ".")))
                update_setting("btc_deposit_usd", val)
                self.send_text(chat_id, f"✅ Депозит для расчёта объёма Биткоина (BingX) обновлён: <b>${val:.0f}</b>", MAIN_REPLY_KEYBOARD)
            except Exception:
                self.send_text(chat_id, "Пример команды: <code>/btc 2000</code>", MAIN_REPLY_KEYBOARD)
            return

        if text.startswith("/eth "):
            try:
                val = max(50.0, float(text.split()[1].replace(",", ".")))
                update_setting("eth_deposit_usd", val)
                self.send_text(chat_id, f"✅ Депозит для расчёта объёма Эфира (BingX) обновлён: <b>${val:.0f}</b>", MAIN_REPLY_KEYBOARD)
            except Exception:
                self.send_text(chat_id, "Пример команды: <code>/eth 2000</code>", MAIN_REPLY_KEYBOARD)
            return

        if text.startswith("/offset "):
            try:
                val = float(text.split()[1].replace(",", "."))
                update_setting("gold_broker_offset_usd", val)
                self.send_text(chat_id, f"✅ Поправка цены XAUUSD под вашего брокера MT5 установлена: <b>{val:+.2f}$</b>", MAIN_REPLY_KEYBOARD)
            except Exception:
                self.send_text(chat_id, "Пример команды: <code>/offset +0.80</code> или <code>/offset 0</code>", MAIN_REPLY_KEYBOARD)
            return

        if text.startswith("/risk_usd "):
            try:
                val = max(1.0, float(text.split()[1].replace("$", "").replace(",", ".")))
                update_setting("crypto_risk_usd", val)
                self._pending_crypto_risk.discard(chat_id)
                v_s = f"{val:.0f}" if abs(val - round(val)) < 0.005 else f"{val:.2f}"
                self.send_text(chat_id, f"✅ Сумма стопа для BTC и ETH установлена: <b>${v_s}</b>", MAIN_REPLY_KEYBOARD)
            except Exception:
                self.send_text(chat_id, "Пример команды: <code>/risk_usd 50</code>", MAIN_REPLY_KEYBOARD)
            return

        if "Риск $" in text or text.lower() == "/risk_usd":
            self._pending_alert_asset.pop(chat_id, None)
            self._pending_crypto_risk.add(chat_id)
            rk_txt, rk_kb = self._build_crypto_risk_markup_and_text()
            self.send_text(chat_id, rk_txt, reply_markup=rk_kb)
            return

        if "Алерты" in text or text.lower() == "/alert":
            self._pending_alert_asset.pop(chat_id, None)
            self._pending_crypto_risk.discard(chat_id)
            al_txt, al_kb = self._build_alerts_markup_and_text(chat_id)
            self.send_text(chat_id, al_txt, reply_markup=al_kb)
            return

        # Если пользователь сейчас вводит сумму стопа в $ после нажатия «💵 Риск $ (BTC/ETH)»
        if chat_id in self._pending_crypto_risk:
            menu_words = ("Золото", "Биткоин", "Эфир", "Статистика", "Алерты", "Искать сигнал", "Активные сделки", "Настройки", "Памятка", "Риск", "/")
            if not any(w in text for w in menu_words):
                raw_num = text.replace("$", "").replace(" ", "").replace(",", ".")
                try:
                    val = float(raw_num)
                    if val < 1.0:
                        raise ValueError("< 1")
                except Exception:
                    self.send_text(
                        chat_id,
                        "⚠️ Введите сумму стопа в долларах числом ≥ 1 (например: <code>25</code> или <code>50</code>), или нажмите любую кнопку меню.",
                        reply_markup=MAIN_REPLY_KEYBOARD,
                    )
                    return
                self._pending_crypto_risk.discard(chat_id)
                update_setting("crypto_risk_usd", val)
                v_s = f"{val:.0f}" if abs(val - round(val)) < 0.005 else f"{val:.2f}"
                self.send_text(
                    chat_id,
                    f"✅ <b>Риск (стоп) для BTC и ETH установлен: ${v_s}</b>\n"
                    f"В каждом сигнале по Биткоину и Эфиру бот будет считать точное количество монет ровно под стоп <b>${v_s}</b>.",
                    reply_markup=MAIN_REPLY_KEYBOARD,
                )
                return
            self._pending_crypto_risk.discard(chat_id)

        # Если пользователь сейчас вводит цену после выбора актива в меню «🔔 Алерты»
        if chat_id in self._pending_alert_asset:
            menu_words = ("Золото", "Биткоин", "Эфир", "Риск", "Алерты", "Статистика", "Искать сигнал", "Активные сделки", "Настройки", "Памятка", "/")
            if not any(w in text for w in menu_words):
                raw_num = text.replace(" ", "").replace(",", ".")
                try:
                    target_p = float(raw_num)
                    if target_p <= 0:
                        raise ValueError("<= 0")
                except Exception:
                    self.send_text(
                        chat_id,
                        "⚠️ Не похоже на число. Введите цену цифрами (например: <code>46000</code> или <code>3695.5</code>), или нажмите любую кнопку меню для отмены.",
                        reply_markup=MAIN_REPLY_KEYBOARD,
                    )
                    return

                asset = self._pending_alert_asset.pop(chat_id)
                cur_a = self.latest_analysis.get(asset)
                if cur_a is None:
                    try:
                        cur_a = self.run_single_asset_analysis(asset)
                    except Exception:
                        cur_a = None
                cur_p = cur_a.data.last_price if cur_a else target_p
                disp = "🥇 Золото (XAUUSD)" if asset == "XAUUSD" else ("🔷 Эфир (ETH-USDT)" if asset == "ETHUSDT" else "₿ Биткоин (BTC-USDT)")
                rec = add_price_alert(chat_id, asset, disp, target_p, cur_p)
                p_str = f"{rec.target_price:.2f}" if asset in ("XAUUSD", "ETHUSDT") else f"{rec.target_price:.1f}"
                c_str = f"{cur_p:.2f}" if asset in ("XAUUSD", "ETHUSDT") else f"{cur_p:.1f}"
                cond_ru = "📈 при росте до уровня" if rec.condition == "ABOVE" else "📉 при падении до уровня"
                self.send_text(
                    chat_id,
                    f"✅ <b>Алерт установлен!</b>\n\n"
                    f"• Актив: <b>{html.escape(disp)}</b>\n"
                    f"• Целевая цена: <code>{p_str}</code> <i>({cond_ru})</i>\n"
                    f"• Текущая цена: <code>{c_str}</code>\n\n"
                    f"<i>Как только цена дойдёт до уровня, я пришлю уведомление 1 раз и автоматически удалю алерт.</i>",
                    reply_markup=MAIN_REPLY_KEYBOARD,
                )
                return
            else:
                self._pending_alert_asset.pop(chat_id, None)

        if "Золото" in text or text.lower() in ("/xau", "/gold"):
            self.send_text(chat_id, "⏳ Строю хронологический Wave-график и провожу Top-Down разбор Золота (XAUUSD)...")
            try:
                analysis = self.run_single_asset_analysis("XAUUSD")
                focus = "M15" if analysis.signal else "H1"
                cp = render_analysis_chart(analysis, focus_tf=focus)
                self.send_photo(chat_id, cp, caption_html=format_full_digest_html(analysis), reply_markup=MAIN_REPLY_KEYBOARD)
                if analysis.signal:
                    self.send_text(chat_id, format_signal_message_html(analysis.signal, analysis), reply_markup=MAIN_REPLY_KEYBOARD)
            except Exception as e:
                self.send_text(chat_id, f"⚠️ Ошибка загрузки котировок Золота: {html.escape(str(e))}")
            return

        if "Биткоин" in text or text.lower() in ("/btc_scan", "/btc"):
            self.send_text(chat_id, "⏳ Строю хронологический Wave-график и провожу Top-Down разбор Биткоина (BingX)...")
            try:
                analysis = self.run_single_asset_analysis("BTCUSDT")
                focus = "M15" if analysis.signal else "H1"
                cp = render_analysis_chart(analysis, focus_tf=focus)
                self.send_photo(chat_id, cp, caption_html=format_full_digest_html(analysis), reply_markup=MAIN_REPLY_KEYBOARD)
                if analysis.signal:
                    self.send_text(chat_id, format_signal_message_html(analysis.signal, analysis), reply_markup=MAIN_REPLY_KEYBOARD)
            except Exception as e:
                self.send_text(chat_id, f"⚠️ Ошибка загрузки котировок Биткоина: {html.escape(str(e))}")
            return

        if "Эфир" in text or text.lower() in ("/eth_scan", "/eth"):
            self.send_text(chat_id, "⏳ Строю хронологический Wave-график и провожу Top-Down разбор Эфира (ETH-USDT BingX)...")
            try:
                analysis = self.run_single_asset_analysis("ETHUSDT")
                focus = "M15" if analysis.signal else "H1"
                cp = render_analysis_chart(analysis, focus_tf=focus)
                self.send_photo(chat_id, cp, caption_html=format_full_digest_html(analysis), reply_markup=MAIN_REPLY_KEYBOARD)
                if analysis.signal:
                    self.send_text(chat_id, format_signal_message_html(analysis.signal, analysis), reply_markup=MAIN_REPLY_KEYBOARD)
            except Exception as e:
                self.send_text(chat_id, f"⚠️ Ошибка загрузки котировок Эфира: {html.escape(str(e))}")
            return

        if "Статистика" in text or text.lower() == "/stats":
            tz_off = int(load_settings().get("timezone_offset_hours", 3))
            stats_html = format_statistics_html(tz_offset_hours=tz_off)
            kb = {"inline_keyboard": [[{"text": "🗑 Сбросить статистику", "callback_data": "stats:reset"}]]}
            self.send_text(chat_id, stats_html, reply_markup=kb)
            return

        if "Искать сигнал" in text:
            self.send_text(chat_id, "🔍 Проверяю Золото и Биткоин на наличие готовой точки входа прямо сейчас...")
            found_any = False
            for asset in ("XAUUSD", "BTCUSDT", "ETHUSDT"):
                try:
                    analysis = self.run_single_asset_analysis(asset)
                    if analysis.signal:
                        found_any = True
                        if can_open_new_signal(analysis.signal):
                            register_new_signal(analysis.signal)
                        cp = render_analysis_chart(analysis, focus_tf="M15", override_signal=analysis.signal)
                        self.send_photo(
                            chat_id,
                            cp,
                            caption_html=format_signal_message_html(analysis.signal, analysis),
                            reply_markup=MAIN_REPLY_KEYBOARD,
                        )
                except Exception as e:
                    self.log(f"Ошибка ручного поиска по {asset}: {e}")
            if not found_any:
                g = self.latest_analysis.get("XAUUSD")
                b = self.latest_analysis.get("BTCUSDT")
                summary = (
                    "🛡 <b>Прямо в эту минуту безопасной точки входа нет</b> («сигналы редки, но надёжны — не торгуй в шуме»).\n\n"
                    f"🥇 <b>Золото:</b> {html.escape(g.watch_hint_ru if g else 'ожидание обновления')}\n\n"
                    f"₿ <b>Биткоин:</b> {html.escape(b.watch_hint_ru if b else 'ожидание обновления')}\n\n"
                    "<i>Как только условие выполнится, бот автоматически пришлёт сигнал!</i>"
                )
                self.send_text(chat_id, summary, reply_markup=MAIN_REPLY_KEYBOARD)
            return

        if "Активные сделки" in text or text.lower() == "/trades":
            trades = get_active_trades()
            if not trades:
                self.send_text(
                    chat_id,
                    "📌 Сейчас нет активных сопровождаемых сигналов.\nБот продолжает сканировать Золото и Биткоин каждую минуту.",
                    reply_markup=MAIN_REPLY_KEYBOARD,
                )
                return
            lines = ["📌 <b>АКТИВНЫЕ СИГНАЛЫ ПОД ЗАЩИТОЙ PROFIT PROTECTION:</b>\n"]
            inline_btns = []
            for tr in trades:
                cur_a = self.latest_analysis.get(tr.asset)
                cur_p = cur_a.data.last_price if cur_a else tr.entry_price
                r_dist = max(abs(tr.entry_price - tr.initial_stop), 1e-8)
                cur_r = ((cur_p - tr.entry_price) * tr.direction) / r_dist
                st_map = {
                    "OPEN": "В работе (ждём TP1 для перевода в БУ)",
                    "TP1_BE": "🛡 В БЕЗУБЫТКЕ (1/3 закрыта на TP1)",
                    "TP2_LOCKED": "💰 Стоп в плюсе на TP1 (2/3 уже закрыты)",
                }
                fp = (lambda v: f"{v:.2f}") if tr.asset in ("XAUUSD", "ETHUSDT") else (lambda v: f"{v:.1f}")
                lines.append(
                    f"• <b>{html.escape(tr.display_name)}</b> — <b>{'LONG' if tr.direction == 1 else 'SHORT'}</b>\n"
                    f"  Вход: <code>{fp(tr.entry_price)}</code> | Текущая: <code>{fp(cur_p)}</code> (<b>{cur_r:+.2f}R</b>)\n"
                    f"  Текущий стоп: <code>{fp(tr.current_stop)}</code> | Цели: <code>{fp(tr.tp1)}</code> / <code>{fp(tr.tp2)}</code> / <code>{fp(tr.tp3)}</code>\n"
                    f"  Статус: {st_map.get(tr.status, tr.status)}\n"
                )
                inline_btns.append([{"text": f"✖ Снять с ведения {tr.asset}", "callback_data": f"close:{tr.asset}"}])
            self.send_text(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": inline_btns})
            return

        if "Настройки" in text or text.lower() == "/settings":
            st_txt, st_kb = self._build_settings_markup_and_text()
            self.send_text(chat_id, st_txt, reply_markup=st_kb)
            return

        if "Памятка" in text or text.lower() == "/help":
            guide = (
                "📘 <b>КАК РАБОТАТЬ ПО СИГНАЛАМ БОТА:</b>\n\n"
                "1️⃣ <b>Главное правило капитала:</b> <i>«Возврат КАПИТАЛА важнее доходности НА капитал»</i>. Задайте комфортную сумму стопа в долларах через кнопку <b>💵 Риск $ (BTC/ETH)</b> (бот сам считает точное количество монет для покупки/продажи).\n\n"
                "2️⃣ <b>Вход и объективный стоп:</b> стоп ставится не «на глаз», а за точку, где контроль над таймфреймом теряют все 3 группы участников (Трендовики, Охотники за откатами и Ловцы вершин). По Эфиру входы против Top-Down Вектора Биткоина дополнительно заблокированы.\n\n"
                "3️⃣ <b>Ведение третями (1/3 + 1/3 + 1/3):</b>\n"
                "  • На <b>TP1</b> закройте первую 1/3 и сразу перенесите стоп на точку входа (риск = 0$!).\n"
                "  • На <b>TP2</b> закройте вторую 1/3 и подтяните стоп на уровень TP1.\n"
                "  • Последнюю 1/3 держите до <b>TP3</b> (соотношение ≥ 3:1 покрывает 3 мелких стопа одной победой).\n\n"
                "4️⃣ <b>Средняя фаза (Reverse Logic):</b> когда волновая структура находится в запутанной середине коррекции, система опирается на границы канала и зоны ордеров <b>MOAT</b>."
            )
            self.send_text(chat_id, guide, reply_markup=MAIN_REPLY_KEYBOARD)
            return

        self.send_text(chat_id, "Выберите нужное действие кнопками меню внизу 👇", reply_markup=MAIN_REPLY_KEYBOARD)

    def _handle_callback(self, cb: Dict[str, Any]) -> None:
        token = load_settings().get("telegram_token", "").strip()
        cb_id = cb.get("id")
        data = cb.get("data", "")
        msg = cb.get("message", {})
        chat_id = int(msg.get("chat", {}).get("id", 0))

        ack_text = "Готово!"
        if data.startswith("crisk:"):
            val = max(1.0, float(data.split(":")[1]))
            update_setting("crypto_risk_usd", val)
            if chat_id:
                self._pending_crypto_risk.discard(chat_id)
            v_s = f"{val:.0f}" if abs(val - round(val)) < 0.005 else f"{val:.2f}"
            ack_text = f"Стоп BTC/ETH: ${v_s}"
            if chat_id:
                self.send_text(
                    chat_id,
                    f"✅ <b>Риск (стоп) для BTC и ETH обновлён: ${v_s}</b>\n"
                    f"Теперь в каждом сигнале по Биткоину и Эфиру бот посчитает, сколько именно монет КУПИТЬ / ПРОДАТЬ под стоп <b>${v_s}</b>.",
                    MAIN_REPLY_KEYBOARD,
                )
        elif data.startswith("risk:"):
            val = float(data.split(":")[1])
            update_setting("risk_percent", val)
            ack_text = f"Риск установлен: {val}%"
        elif data.startswith("dep:"):
            val = float(data.split(":")[1])
            cfg = load_settings()
            cfg["gold_deposit_usd"] = val
            cfg["btc_deposit_usd"] = val
            cfg["eth_deposit_usd"] = val
            save_settings(cfg)
            ack_text = f"Депозиты обновлены: ${val:.0f}"
        elif data.startswith("hours:"):
            mode = data.split(":")[1]
            cfg = load_settings()
            if mode == "24_7":
                cfg["quiet_mode_enabled"] = False
                ack_text = "Включён режим 24/7"
            elif mode == "10_22":
                cfg["quiet_mode_enabled"] = True
                cfg["active_hour_start"] = 10
                cfg["active_hour_end"] = 22
                ack_text = "Часы сигналов: 10:00–22:00"
            else:
                cfg["quiet_mode_enabled"] = True
                cfg["active_hour_start"] = 8
                cfg["active_hour_end"] = 23
                ack_text = "Часы сигналов: 08:00–23:00"
            save_settings(cfg)
        elif data.startswith("sens:"):
            mode = data.split(":")[1]
            update_setting("signal_sensitivity", mode)
            ack_text = "Режим фильтра обновлён"
        elif data.startswith("close:"):
            asset = data.split(":")[1]
            close_active_trade_manually(asset)
            ack_text = f"Сигнал {asset} снят с ведения"
            if chat_id:
                self.send_text(chat_id, f"✅ Сделка по <b>{html.escape(asset)}</b> вручную снята с отслеживания.", MAIN_REPLY_KEYBOARD)
        elif data.startswith("alert_new:"):
            asset = data.split(":")[1]
            if chat_id:
                self._pending_crypto_risk.discard(chat_id)
                self._pending_alert_asset[chat_id] = asset
                cur_a = self.latest_analysis.get(asset)
                if cur_a is None:
                    try:
                        cur_a = self.run_single_asset_analysis(asset)
                    except Exception:
                        cur_a = None
                cur_p = cur_a.data.last_price if cur_a else None
                disp = "🥇 Золото (XAUUSD)" if asset == "XAUUSD" else ("🔷 Эфир (ETH-USDT)" if asset == "ETHUSDT" else "₿ Биткоин (BTC-USDT)")
                ex = "3700 или 3650.5" if asset == "XAUUSD" else ("1500 или 1420.5" if asset == "ETHUSDT" else "46000 или 44200")
                cur_line = (
                    f"\n• Текущая цена: <code>{cur_p:.2f}</code>" if (cur_p and asset in ("XAUUSD", "ETHUSDT"))
                    else (f"\n• Текущая цена: <code>{cur_p:.1f}</code>" if cur_p else "")
                )
                ack_text = f"Введите цену для {asset}"
                self.send_text(
                    chat_id,
                    f"🔔 <b>Новый алерт — {disp}</b>{cur_line}\n\n"
                    f"Отправьте в чат нужную цену (например: <code>{ex}</code>):",
                    reply_markup=MAIN_REPLY_KEYBOARD,
                )
        elif data.startswith("alert_del:"):
            aid = int(data.split(":")[1])
            delete_price_alert(aid)
            ack_text = "Алерт удалён"
            if chat_id:
                al_txt, al_kb = self._build_alerts_markup_and_text(chat_id)
                self.send_text(chat_id, f"🗑 <b>Алерт удалён.</b>\n\n{al_txt}", reply_markup=al_kb)
        elif data == "stats:reset":
            clear_signal_history()
            ack_text = "Статистика очищена"
            if chat_id:
                self.send_text(chat_id, "🗑 <b>Статистика закрытых сделок сброшена.</b> Отсчёт начат заново.", MAIN_REPLY_KEYBOARD)

        if token and cb_id:
            try:
                self._http.post(
                    self._api_url(token, "answerCallbackQuery"),
                    data={"callback_query_id": cb_id, "text": ack_text},
                    timeout=8,
                )
            except Exception:
                pass

        if chat_id and not data.startswith(("close:", "alert_new:", "alert_del:", "stats:", "crisk:")):
            st_txt, st_kb = self._build_settings_markup_and_text()
            self.send_text(chat_id, f"✅ <b>{html.escape(ack_text)}</b>\n\n{st_txt}", reply_markup=st_kb)

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            token = load_settings().get("telegram_token", "").strip()
            if not token:
                time.sleep(2)
                continue
            try:
                r = self._http.get(
                    self._api_url(token, "getUpdates"),
                    params={"offset": self._update_offset, "timeout": 20},
                    timeout=26,
                )
                payload = r.json()
                if not payload.get("ok"):
                    if payload.get("error_code") == 409:
                        self.log(
                            "ВНИМАНИЕ (409 Conflict): запущена вторая копия бота! "
                            "Закройте бота на ПК, если он уже работает на сервере."
                        )
                        time.sleep(8)
                    else:
                        time.sleep(3)
                    continue
                for upd in payload.get("result", []):
                    self._update_offset = max(self._update_offset, int(upd["update_id"]) + 1)
                    if "message" in upd:
                        threading.Thread(target=self._handle_message, args=(upd["message"],), daemon=True).start()
                    elif "callback_query" in upd:
                        threading.Thread(target=self._handle_callback, args=(upd["callback_query"],), daemon=True).start()
            except Exception:
                time.sleep(3)
