# -*- coding: utf-8 -*-
"""
Главная точка входа NEoWave & Neely River Telegram Bot.
- По умолчанию открывает удобное русскоязычное окно управления для Windows.
- С флагом `--headless` запускается в консольном режиме 24/7 (идеально для переноса на облачный VPS сервер!).
- С флагом `--self-test` выполняет полную диагностику анализа и генерации PNG Wave-графиков по живым рынкам.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
import threading
import time
from typing import Optional

from chart_renderer import render_analysis_chart
from config import register_chat_id, update_setting
from profit_protection import format_full_digest_html, get_active_trades
from telegram_bot import NEoWaveBotService


def _apply_cloud_env_settings() -> None:
    """Подхватывает настройки из переменных окружения облака (Render / Hugging Face / VPS)."""
    env_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if env_token:
        update_setting("telegram_token", env_token)

    env_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if env_chat_id:
        for part in env_chat_id.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                register_chat_id(int(part))

    env_float_map = {
        "GOLD_DEPOSIT_USD": "gold_deposit_usd",
        "BTC_DEPOSIT_USD": "btc_deposit_usd",
        "ETH_DEPOSIT_USD": "eth_deposit_usd",
        "CRYPTO_RISK_USD": "crypto_risk_usd",
        "RISK_PERCENT": "risk_percent",
        "GOLD_BROKER_OFFSET_USD": "gold_broker_offset_usd",
    }
    for env_key, cfg_key in env_float_map.items():
        val = os.environ.get(env_key, "").strip()
        if val:
            try:
                update_setting(cfg_key, float(val.replace(",", ".")))
            except ValueError:
                pass

    env_tz = os.environ.get("TZ_OFFSET_HOURS", "").strip()
    if env_tz:
        try:
            update_setting("timezone_offset_hours", int(env_tz))
        except ValueError:
            pass

    env_sens = os.environ.get("SIGNAL_SENSITIVITY", "").strip().lower()
    if env_sens in ("normal", "strict"):
        update_setting("signal_sensitivity", env_sens)

    env_quiet = os.environ.get("QUIET_MODE_ENABLED", "").strip().lower()
    if env_quiet in ("0", "false", "no", "off"):
        update_setting("quiet_mode_enabled", False)
    elif env_quiet in ("1", "true", "yes", "on"):
        update_setting("quiet_mode_enabled", True)


def _start_health_server(svc: NEoWaveBotService, port: int) -> Optional[http.server.ThreadingHTTPServer]:
    """Лёгкий HTTP-сервер /health для Render.com, Hugging Face Spaces и UptimeRobot (24/7)."""
    started_at = time.time()

    class HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path not in ("/", "/health", "/ping"):
                self.send_response(404)
                self.end_headers()
                return
            xau = svc.latest_analysis.get("XAUUSD")
            btc = svc.latest_analysis.get("BTCUSDT")
            eth = svc.latest_analysis.get("ETHUSDT")
            payload = {
                "status": "ok",
                "bot_running": svc.is_running,
                "bot_username": svc.bot_username,
                "uptime_sec": int(time.time() - started_at),
                "active_trades": len(get_active_trades()),
                "xauusd_price": xau.data.last_price if xau else None,
                "btcusdt_price": btc.data.last_price if btc else None,
                "ethusdt_price": eth.data.last_price if eth else None,
            }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()

        def log_message(self, format: str, *args) -> None:
            # Не засоряем консоль каждыми пингами UptimeRobot
            return

    try:
        srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
        t = threading.Thread(target=srv.serve_forever, name="HealthServer", daemon=True)
        t.start()
        print(f"HTTP Health-сервер запущен на порту {port} (/health)", flush=True)
        return srv
    except Exception as e:
        print(f"Не удалось запустить HTTP Health-сервер на порту {port}: {e}", flush=True)
        return None


def run_headless() -> None:
    _apply_cloud_env_settings()

    svc = NEoWaveBotService()
    svc.start()

    port_str = os.environ.get("PORT", "7860").strip()
    health_srv = None
    if port_str.isdigit() and int(port_str) > 0:
        health_srv = _start_health_server(svc, int(port_str))

    stop_flag = threading.Event()

    def _on_signal(signum, frame) -> None:
        stop_flag.set()

    try:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
    except Exception:
        pass

    print("Бот работает в серверном режиме 24/7 (Ctrl+C для остановки)...", flush=True)
    try:
        while not stop_flag.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        svc.stop()
        if health_srv:
            health_srv.shutdown()


def run_self_test() -> None:
    print("=== САМОПРОВЕРКА NEoWave + Neely River + MOAT ===", flush=True)
    svc = NEoWaveBotService()
    for asset in ("XAUUSD", "BTCUSDT", "ETHUSDT"):
        analysis = svc.run_single_asset_analysis(asset)
        png_path = render_analysis_chart(analysis, focus_tf="H1")
        png_m15 = render_analysis_chart(analysis, focus_tf="M15")
        print(f"\n[{asset}] {analysis.data.display_name} | Источник: {analysis.data.source_label}")
        print(f"  Текущая цена: {analysis.data.last_price}")
        print(
            f"  Моноволны в окнах (контроль 13..55): D1={len(analysis.chart_d1.monowaves)}, "
            f"288m={len(analysis.chart_288m.monowaves)}, H1={len(analysis.chart_h1.monowaves)}, M15={len(analysis.chart_m15.monowaves)}"
        )
        print(f"  Top-Down: {analysis.top_down_summary_ru}")
        print(f"  NEoWave H1 фаза: {analysis.neo_h1.phase_label_ru}")
        if analysis.neo_h1.primary_pattern:
            p = analysis.neo_h1.primary_pattern
            print(f"  NEoWave H1 паттерн: {p.name_ru} [{p.subtype}] (score={p.score})")
        print(f"  Neely River H1: {analysis.nrt_h1.river.environment_ru} | В русле: {analysis.nrt_h1.river.position_in_river_pct}% | У руля: {analysis.nrt_h1.dominant_group_ru}")
        print(f"  MOAT Index: {analysis.moat.state_ru}")
        print(f"  Сигнал сейчас: {analysis.signal.setup_title_ru if analysis.signal else 'Ожидание сетапа — ' + analysis.watch_hint_ru}")
        print(f"  PNG Wave-графики сохранены: {png_path.name} ({png_path.stat().st_size} байт), {png_m15.name} ({png_m15.stat().st_size} байт)")
        _ = format_full_digest_html(analysis)
    print("\n=== ВСЕ МОДУЛИ ПРОШЛИ ПРОВЕРКУ БЕЗ ОШИБОК ===", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="NEoWave & Neely River Telegram Signal Bot")
    parser.add_argument("--headless", action="store_true", help="Серверный режим 24/7 без графического окна")
    parser.add_argument("--self-test", action="store_true", help="Тестовый прогон по живым котировкам Золота и BTC")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
    elif args.headless:
        run_headless()
    else:
        from gui_app import run_gui

        run_gui()


if __name__ == "__main__":
    main()
