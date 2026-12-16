#!/bin/sh
# Сайты часто меняются, а yt-dlp быстро выпускает исправления — обновляемся при каждом старте.
if [ "${AUTO_UPDATE:-1}" = "1" ]; then
  echo "Обновляю yt-dlp…"
  timeout 120 pip install -q -U "yt-dlp[default]" || echo "Не удалось обновить yt-dlp, работаю на встроенной версии"
fi
exec python /app/server.py
