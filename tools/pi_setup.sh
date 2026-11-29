#!/usr/bin/env bash
# =====================================================================
#  CaspianGuard AI — подготовка Raspberry Pi 5 (Raspberry Pi OS Lite 64-bit)
#
#  Запускать НА PI из папки проекта (tools/deploy_pi.ps1 -Setup делает это сам):
#      bash ~/caspianguard/tools/pi_setup.sh
#  Можно запускать повторно: уже сделанное просто пропускается.
#
#  Что делает:
#    1) apt: Python, venv, библиотеки для OpenCV, v4l-utils (камеры)
#    2) пользователя — в группы dialout (USB-порт ESP32) и video (камеры)
#    3) окружение .venv: PyTorch (CPU), ultralytics, ncnn, opencv-headless, pyserial ...
#    4) проверка: всё импортируется, ESP32 и камеры видны
#    5) systemd-сервис caspianguard (автозапуск при включении)
# =====================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(id -un)"
cd "$APP_DIR"
step() { echo; echo "=== $* ==="; }

step "1/5 Системные пакеты (apt) — 2–5 минут"
sudo apt-get update -y
# build-essential — на случай, если какому-то пакету не найдётся готовой сборки под ARM и его придётся компилировать
sudo apt-get install -y python3-venv python3-pip python3-dev build-essential libgl1 libglib2.0-0 v4l-utils

step "2/5 Права на USB-порт и камеры"
sudo usermod -aG dialout,video "$USER_NAME"
echo "пользователь $USER_NAME в группах dialout и video"

step "3/5 Python-окружение .venv — 10–20 минут при первом запуске"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip wheel
# PyTorch только для процессора (без лишних сотен мегабайт)
.venv/bin/pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
.venv/bin/pip install -r requirements-pi.txt
# ultralytics тянет opencv-python с поддержкой окон — на Lite без экрана он не нужен и мешает
if .venv/bin/pip show opencv-python >/dev/null 2>&1; then
    .venv/bin/pip uninstall -y opencv-python
    .venv/bin/pip install --force-reinstall --no-deps opencv-python-headless
fi

step "4/5 Проверка"
.venv/bin/python - <<'EOF'
import platform, cv2, ncnn, serial, torch, ultralytics
print(f"Python {platform.python_version()} | torch {torch.__version__} | ultralytics {ultralytics.__version__} "
      f"| OpenCV {cv2.__version__} | ncnn OK | pyserial {serial.__version__}")
from serial.tools import list_ports
ports = [f"{p.device} ({p.description})" for p in list_ports.comports()]
print("USB-порты:", ", ".join(ports) or "нет (ESP32 не подключена?)")
EOF
echo "Камеры:"; v4l2-ctl --list-devices 2>/dev/null || echo "  камер не найдено"
for m in models/caspianguard_ncnn_model models/caspianguard_480_ncnn_model; do
    [ -d "$m" ] && echo "модель: $m — есть" || echo "модель: $m — НЕТ (скопирует tools/deploy_pi.ps1)"
done
[ -f .env ] && echo ".env — есть (Supabase)" || echo ".env — нет: события будут копиться локально"

step "5/5 Автозапуск (systemd)"
sed -e "s#__USER__#$USER_NAME#g" -e "s#__DIR__#$APP_DIR#g" tools/caspianguard.service \
    | sudo tee /etc/systemd/system/caspianguard.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable caspianguard
echo "Сервис caspianguard включён: стартует при каждом включении Pi."
echo
echo "ГОТОВО. Дальше:"
echo "  замер скорости:   .venv/bin/python tools/benchmark_model.py"
echo "  проверка ESP32:   sudo systemctl stop caspianguard && .venv/bin/python tools/motor_test.py"
echo "  запустить:        sudo systemctl start caspianguard   журнал: journalctl -u caspianguard -f"
