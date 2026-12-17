---
title: NEoWave Signal Bot
emoji: 📈
colorFrom: purple
colorTo: indigo
sdk: docker
app_port: 7860
---

# NEoWave + Neely River Telegram Signal Bot (XAUUSD & BTC)

Автоматический сигнальный бот по системе Гленна Нили (**NEoWave** + **Neely River Trading** + **M.O.A.T.**) для Золота (`XAUUSD`) и Биткоина (`BTC-USDT`).

## Переменные окружения для облака (Render.com / Hugging Face Spaces)
- `TELEGRAM_BOT_TOKEN` — токен вашего бота от `@BotFather` (секрет!)
- `TELEGRAM_CHAT_ID` — ваш Telegram Chat ID (чтобы бот сразу знал, куда слать сигналы даже после перезапуска контейнера)
- `TZ_OFFSET_HOURS` — часовой пояс (по умолчанию `3` для UTC+3)
- `GOLD_DEPOSIT_USD` — депозит для расчёта лота Золота (по умолчанию `1000`)
- `BTC_DEPOSIT_USD` — депозит для расчёта объёма BTC (по умолчанию `1000`)
- `RISK_PERCENT` — риск на сделку в % (по умолчанию `1.0`)
