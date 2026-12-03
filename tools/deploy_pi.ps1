<#
CaspianGuard AI — отправить код и модель на Raspberry Pi и запустить.

Запуск из папки проекта (PowerShell):
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1 -Setup      # ПЕРВЫЙ раз: + Python-часть (15-25 мин)
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1             # обновить код и перезапустить
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1 -Benchmark  # + замер скорости модели
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1 -NoStart    # только скопировать, не запускать

Что копируется:
    * код — ровно то, что сохранено в git (git archive HEAD). Несохранённые правки НЕ попадут — сначала commit!
    * models/caspianguard_ncnn_model и models/caspianguard_480_ncnn_model (в git их нет) — ЕСЛИ они есть на этом ПК.
      Нет папки models (например, другой ноутбук) — модели не копируются, на Pi остаются те, что уже там лежат.
    * .env (ключи Supabase), если есть — с правами "только владелец"
Вход — по SSH-ключу (%USERPROFILE%\.ssh\id_ed25519), пароль не нужен.
Системную часть установки (нужен пароль sudo) один раз запускаешь сам:
    ssh -t arlan@192.168.3.120 "bash ~/caspianguard/tools/pi_setup.sh system"
#>
param(
    [string]$PiHost = "192.168.3.120",
    [string]$User = "arlan",
    [string]$RemoteDir = "caspianguard",
    [switch]$Setup,
    [switch]$NoStart,
    [switch]$Benchmark
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$target = "$User@$PiHost"
$sshOpts = @("-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes")
$git = (Get-Command git -ErrorAction SilentlyContinue).Source
if (-not $git) { $git = "C:\Program Files\Git\cmd\git.exe" }

function Step($text) { Write-Host ""; Write-Host "=== $text ===" -ForegroundColor Cyan }
function Invoke-Pi([string]$cmd, [switch]$Tty) {
    $opts = $sshOpts
    if ($Tty) { $opts = @("-t") + $sshOpts }
    & ssh @opts $target $cmd
    if ($LASTEXITCODE -ne 0) { throw "Команда на Pi завершилась с ошибкой ($LASTEXITCODE): $cmd" }
}

Step "1. Связь с Pi ($target)"
& ssh @sshOpts $target "uname -a"
if ($LASTEXITCODE -ne 0) {
    Write-Host "Нет связи с Pi. Проверь:" -ForegroundColor Red
    Write-Host "  - Pi включён и прошло 1-2 минуты после включения;"
    Write-Host "  - Pi и этот ПК в одной сети Wi-Fi (её задавали в Raspberry Pi Imager);"
    Write-Host "  - в Imager был вставлен ключ из %USERPROFILE%\.ssh\id_ed25519.pub;"
    Write-Host "  - адрес Pi мог смениться (роутер выдал другой): узнай его в роутере и укажи -PiHost 192.168.x.x"
    exit 1
}

Step "2. Упаковка кода и модели"
Push-Location $root
try {
    $dirty = & $git status --porcelain --untracked-files=no
    if ($dirty) {
        Write-Host "ВНИМАНИЕ: есть несохранённые в git изменения — на Pi уйдёт последняя сохранённая версия:" -ForegroundColor Yellow
        $dirty | ForEach-Object { Write-Host "   $_" }
    }
    $tmp = Join-Path $env:TEMP "caspianguard_deploy"
    New-Item -ItemType Directory -Force $tmp | Out-Null
    $codeTar = Join-Path $tmp "code.tar"
    $modelsTar = Join-Path $tmp "models.tar"
    & $git archive --format=tar -o $codeTar HEAD
    if ($LASTEXITCODE -ne 0) { throw "git archive не сработал" }
    $models = @(@("models/caspianguard_ncnn_model", "models/caspianguard_480_ncnn_model") | Where-Object { Test-Path $_ })
    if (Test-Path $modelsTar) { Remove-Item $modelsTar -Force }   # не отправить старый архив от прошлого раза
    if ($models.Count -gt 0) {
        & "$env:WINDIR\System32\tar.exe" -cf $modelsTar @models
        if ($LASTEXITCODE -ne 0) { throw "не удалось упаковать модели" }
    }
    $commit = (& $git log --oneline -1)
    Write-Host "код: $commit"
    if ($models.Count -gt 0) {
        Write-Host ("модели: " + ($models -join ", "))
    } else {
        Write-Host "модели: на этом ПК нет папки models — не копирую, на Pi остаются прежние" -ForegroundColor Yellow
    }
} finally {
    Pop-Location
}

Step "3. Копирование на Pi"
Invoke-Pi "mkdir -p ~/$RemoteDir ~/.caspianguard_upload && rm -f ~/.caspianguard_upload/*.tar"
$files = @($codeTar)
if ($models.Count -gt 0) { $files += $modelsTar }
$envFile = Join-Path $root ".env"
if (Test-Path $envFile) { $files += $envFile }
& scp @sshOpts @files "${target}:.caspianguard_upload/"
if ($LASTEXITCODE -ne 0) { throw "scp не смог скопировать файлы" }
# старые модели на Pi удаляются, только если пришли новые
$unpack = "cd ~/$RemoteDir && tar -xf ~/.caspianguard_upload/code.tar && " +
          "if [ -f ~/.caspianguard_upload/models.tar ]; then rm -rf models/*_ncnn_model && " +
          "tar -xf ~/.caspianguard_upload/models.tar; else echo 'модели не менялись'; fi && " +
          "if [ -f ~/.caspianguard_upload/.env ]; then mv ~/.caspianguard_upload/.env .env && chmod 600 .env; fi && " +
          "rm -f ~/.caspianguard_upload/*.tar && echo 'распаковано в ~/$RemoteDir'"
Invoke-Pi $unpack

$hasVenv = (& ssh @sshOpts $target "test -x ~/$RemoteDir/.venv/bin/python && echo yes") -eq "yes"
if ($Setup -or -not $hasVenv) {
    Step "4. Установка Python-части на Pi (pi_setup.sh python) — первый раз 15-25 минут"
    Invoke-Pi "bash ~/$RemoteDir/tools/pi_setup.sh python"
} else {
    Step "4. Python-часть уже установлена (для переустановки: -Setup)"
}
$hasSystem = (& ssh @sshOpts $target "test -f /etc/sudoers.d/caspianguard -a -f /etc/systemd/system/caspianguard.service && echo yes") -eq "yes"
if (-not $hasSystem) {
    Write-Host ""
    Write-Host "Системная часть ещё не сделана (сервис, права). Запусти ОДИН раз и введи пароль arlan:" -ForegroundColor Yellow
    Write-Host "    ssh -t $target `"bash ~/$RemoteDir/tools/pi_setup.sh system`"" -ForegroundColor Yellow
}

if ($Benchmark) {
    Step "5. Замер скорости модели на Pi"
    Invoke-Pi "sudo -n systemctl stop caspianguard 2>/dev/null; cd ~/$RemoteDir && .venv/bin/python tools/benchmark_model.py"
}

if ($NoStart -or -not $hasSystem) {
    Step "Готово: сервис не запускаю (-NoStart или нет системной части)"
    exit 0
}
Step "6. Запуск сервиса caspianguard"
Write-Host "ВНИМАНИЕ: если ESP32 и аккумулятор подключены, моторы НАЧНУТ крутиться (патруль)!" -ForegroundColor Yellow
Write-Host "Лодка должна стоять на подставке или быть в воде." -ForegroundColor Yellow
Invoke-Pi "sudo -n systemctl restart caspianguard && sleep 8 && systemctl --no-pager --lines=15 status caspianguard"
Write-Host ""
Write-Host "Журнал в реальном времени:  ssh $target `"journalctl -u caspianguard -f`"" -ForegroundColor Green
Write-Host "Остановить:                 ssh $target `"sudo -n systemctl stop caspianguard`"" -ForegroundColor Green
