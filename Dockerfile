FROM python:3.12-slim

# Устанавливаем шрифты DejaVu для чёткой кириллицы на PNG Wave-графиках
RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем только исходный код бота (без локальных секретов settings.json)
COPY config.py data_feed.py wave_chart.py neowave_engine.py neely_river_engine.py chart_renderer.py profit_protection.py telegram_bot.py main.py ./

ENV PYTHONUNBUFFERED=1
ENV PORT=7860

EXPOSE 7860

CMD ["python", "main.py", "--headless"]
