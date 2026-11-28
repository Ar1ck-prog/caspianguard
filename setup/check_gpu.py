"""Этап 0: проверка, что PyTorch видит видеокарту (RTX 5070, архитектура Blackwell).

Запуск:  .venv\\Scripts\\python.exe setup\\check_gpu.py
Выход с кодом 0 — всё хорошо, 1 — CUDA не работает.
"""
import sys
import time

import torch


def main() -> int:
    print(f"Python      : {sys.version.split()[0]}")
    print(f"PyTorch     : {torch.__version__}")
    print(f"CUDA сборка : {torch.version.cuda}")

    if not torch.cuda.is_available():
        print("\n[ОШИБКА] torch.cuda.is_available() = False")
        print("Скорее всего установлен PyTorch без CUDA или старый драйвер NVIDIA.")
        return 1

    idx = torch.cuda.current_device()
    name = torch.cuda.get_device_name(idx)
    major, minor = torch.cuda.get_device_capability(idx)
    mem_gb = torch.cuda.get_device_properties(idx).total_memory / 1024**3
    arch_list = torch.cuda.get_arch_list()

    print(f"cuda        : True")
    print(f"Видеокарта  : {name}")
    print(f"Архитектура : sm_{major}{minor}  (Blackwell = sm_120)")
    print(f"Память      : {mem_gb:.1f} ГБ")
    print(f"PyTorch умеет: {' '.join(arch_list)}")

    if f"sm_{major}{minor}" not in arch_list:
        print(f"\n[ОШИБКА] Эта сборка PyTorch не содержит кода для sm_{major}{minor}.")
        print("Нужен PyTorch с CUDA 12.8 или новее.")
        return 1

    # Реальный тест: умножение матриц на видеокарте и сверка с процессором.
    a = torch.randn(4096, 4096, device="cuda")
    b = torch.randn(4096, 4096, device="cuda")
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    for _ in range(10):
        c = a @ b
    torch.cuda.synchronize()
    dt = time.perf_counter() - t0
    tflops = 10 * 2 * 4096**3 / dt / 1e12

    ref = (a[:64].cpu() @ b.cpu())
    err = (c[:64].cpu() - ref).abs().max().item()
    print(f"Тест GPU    : {tflops:.1f} TFLOPS (fp32), расхождение с CPU {err:.2e}")
    if err > 1e-1:
        print("[ОШИБКА] Результат на видеокарте не совпал с процессором.")
        return 1

    print("\nВСЁ ГОТОВО: видеокарта работает с PyTorch.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
