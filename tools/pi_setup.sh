#!/usr/bin/env bash
# =====================================================================
#  CaspianGuard AI — подготовка Raspberry Pi 5 (Raspberry Pi OS Lite 64-bit)
#
#  Две части:
#    system — нужен sudo (пароль arlan вводится ОДИН раз), ~3 минуты:
#             apt-пакеты, права на USB-порт и камеры, systemd-сервис caspianguard (автозапуск),
#             разрешение управлять ТОЛЬКО этим сервисом без пароля (для tools/deploy_pi.ps1).
#    python — без sudo, 15–25 минут при первом запуске:
#             окружение .venv: PyTorch (CPU), ultralytics, ncnn, opencv-headless, pyserial; проверка.
#
#  Запуск на Pi из папки проекта:
#      bash tools/pi_setup.sh system     # первая часть (спросит пароль)
#      bash tools/pi_setup.sh python     # вторая часть
#      bash tools/pi_setup.sh            # обе подряд
#  С ПК первую часть удобно запустить так (пароль вводится в этом же окне):
#      ssh -t arlan@192.168.3.120 "bash ~/caspianguard/tools/pi_setup.sh system"
#  Можно запускать повторно: уже сделанное просто пропускается.
# =====================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(id -un)"
MODE="${1:-all}"
cd "$APP_DIR"
step() { echo; echo "=== $* ==="; }

setup_system() {
    step "system 1/4: системные пакеты (apt)"
    sudo -v   # спросить пароль один раз в начале
    sudo apt-get update -y
    # build-essential — на случай, если пакету не найдётся готовой сборки под ARM
    sudo apt-get install -y python3-venv python3-pip python3-dev build-essential libgl1 libglib2.0-0 v4l-utils

    step "system 2/4: права на USB-порт (ESP32) и камеры"
    sudo usermod -aG dialout,video "$USER_NAME"
    echo "пользователь $USER_NAME в группах dialout и video"

    step "system 3/4: systemd-сервис caspianguard (автозапуск при включении)"
    sed -e "s#__USER__#$USER_NAME#g" -e "s#__DIR__#$APP_DIR#g" tools/caspianguard.service \
        | sudo tee /etc/systemd/system/caspianguard.service >/dev/null
    sudo systemctl daemon-reload
    sudo systemctl enable caspianguard
    echo "сервис включён (стартует при каждом включении Pi)"

    step "system 4/4: управление сервисом без пароля (только start/stop/restart/status caspianguard)"
    local sc
    sc="$(command -v systemctl)"
    local rule="$USER_NAME ALL=(root) NOPASSWD: $sc start caspianguard, $sc stop caspianguard, $sc restart caspianguard, $sc status caspianguard"
    local tmp
    tmp="$(mktemp)"
    echo "$rule" > "$tmp"
    sudo visudo -cf "$tmp" >/dev/null     # проверка синтаксиса, иначе можно сломать sudo
    sudo install -m 440 -o root -g root "$tmp" /etc/sudoers.d/caspianguard
    rm -f "$tmp"
    echo "готово: $rule"
}

setup_python() {
    step "python 1/3: окружение .venv (первый раз 15–25 минут)"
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

    step "python 2/3: проверка"
    .venv/bin/python - <<'EOF'
import platform, cv2, ncnn, serial, torch, ultralytics
print(f"Python {platform.python_version()} | torch {torch.__version__} | ultralytics {ultralytics.__version__} "
      f"| OpenCV {cv2.__version__} | ncnn OK | pyserial {serial.__version__}")
from serial.tools import list_ports
ports = [f"{p.device} ({p.description})" for p in list_ports.comports() if p.vid]
print("USB-порты:", ", ".join(ports) or "нет (ESP32 не подключена)")
EOF
    echo "Камеры:"; v4l2-ctl --list-devices 2>/dev/null | grep -B1 -A2 -i usb || echo "  USB-камер не найдено"

    step "python 3/3: файлы"
    for m in models/caspianguard_ncnn_model models/caspianguard_480_ncnn_model; do
        [ -d "$m" ] && echo "модель: $m — есть" || echo "модель: $m — НЕТ (скопирует tools/deploy_pi.ps1)"
    done
    [ -f .env ] && echo ".env — есть (Supabase)" || echo ".env — нет: события будут копиться локально"
}

case "$MODE" in
    system) setup_system ;;
    python) setup_python ;;
    all)    setup_system; setup_python ;;
    *) echo "использование: bash tools/pi_setup.sh [system|python]"; exit 2 ;;
esac

echo
echo "ГОТОВО ($MODE). Полезное:"
echo "  замер скорости:   .venv/bin/python tools/benchmark_model.py"
echo "  проверка ESP32:   sudo systemctl stop caspianguard && .venv/bin/python tools/motor_test.py"
echo "  запуск/журнал:    sudo systemctl start caspianguard ; journalctl -u caspianguard -f"
