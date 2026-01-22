#!/bin/bash
# Script para ejecutar el bot de multas via crontab
# Ejemplo crontab (cada día a las 8:00):
#   0 8 * * * /home/chrims/Documents/toshify/py-multas-generales/run_bot.sh

cd /home/chrims/Documents/toshify/py-multas-generales
source venv/bin/activate
python main.py
