<#
CaspianGuard AI — отправить код и модель на Raspberry Pi и запустить.

Запуск из папки проекта (PowerShell):
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1 -Setup      # ПЕРВЫЙ раз: + установка (15-25 мин)
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1             # обновить код и перезапустить
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1 -Benchmark  # + замер скорости модели
    powershell -ExecutionPolicy Bypass -File tools\deploy_pi.ps1 -NoStart    # только скопировать, не запускать

Что копируется:
    * код — ровно то, что сохранено в git (git archive HEAD). Несохранённые правки НЕ попадут — сначала commit!
    * models/caspianguard_ncnn_model и models/caspianguard_480_ncnn_model (в git их нет)
    * .env (ключи Supabase), если есть — с правами "только владелец"
Вход — по SSH-ключу (%USERPROFILE%\.ssh\id_ed25519), пароль не нужен.
#>
param(
    [string]$PiHost = "caspianguard.local",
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
    Write-Host "  - вместо caspianguard.local можно указать IP: -PiHost 192.168.1.50"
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
    $models = @("models/caspianguard_ncnn_model", "models/caspianguard_480_ncnn_model") | Where-Object { Test-Path $_ }
    if (-not $models) { throw "Нет models/caspianguard_ncnn_model — запусти training\export.py" }
    & "$env:WINDIR\System32\tar.exe" -cf $modelsTar @models
    if ($LASTEXITCODE -ne 0) { throw "не удалось упаковать модели" }
    $commit = (& $git log --oneline -1)
    Write-Host "код: $commit"
    Write-Host ("модели: " + ($models -join ", "))
} finally {
    Pop-Location
}

Step "3. Копирование на Pi"
Invoke-Pi "mkdir -p ~/$RemoteDir ~/.caspianguard_upload"
$files = @($codeTar, $modelsTar)
$envFile = Join-Path $root ".env"
if (Test-Path $envFile) { $files += $envFile }
& scp @sshOpts @files "${target}:.caspianguard_upload/"
if ($LASTEXITCODE -ne 0) { throw "scp не смог скопировать файлы" }
$unpack = "cd ~/$RemoteDir && tar -xf ~/.caspianguard_upload/code.tar && rm -rf models/*_ncnn_model && " +
          "tar -xf ~/.caspianguard_upload/models.tar && " +
          "if [ -f ~/.caspianguard_upload/.env ]; then mv ~/.caspianguard_upload/.env .env && chmod 600 .env; fi && " +
          "rm -f ~/.caspianguard_upload/*.tar && echo 'распаковано в ~/$RemoteDir'"
Invoke-Pi $unpack

$hasVenv = (& ssh @sshOpts $target "test -x ~/$RemoteDir/.venv/bin/python && echo yes") -eq "yes"
if ($Setup -or -not $hasVenv) {
    Step "4. Установка на Pi (pi_setup.sh) — первый раз 15-25 минут"
    Invoke-Pi "bash ~/$RemoteDir/tools/pi_setup.sh" -Tty
} else {
    Step "4. Установка уже сделана (для переустановки: -Setup)"
}

if ($Benchmark) {
    Step "5. Замер скорости модели на Pi"
    Invoke-Pi "sudo systemctl stop caspianguard 2>/dev/null; cd ~/$RemoteDir && .venv/bin/python tools/benchmark_model.py"
}

if ($NoStart) {
    Step "Готово (без запуска: -NoStart)"
    exit 0
}
Step "6. Запуск сервиса caspianguard"
Write-Host "ВНИМАНИЕ: если ESP32 и аккумулятор подключены, моторы НАЧНУТ крутиться (патруль)!" -ForegroundColor Yellow
Write-Host "Лодка должна стоять на подставке или быть в воде." -ForegroundColor Yellow
Invoke-Pi "sudo systemctl restart caspianguard && sleep 8 && systemctl --no-pager --lines=15 status caspianguard"
Write-Host ""
Write-Host "Журнал в реальном времени:  ssh $target `"journalctl -u caspianguard -f`"" -ForegroundColor Green
Write-Host "Остановить:                 ssh $target `"sudo systemctl stop caspianguard`"" -ForegroundColor Green
