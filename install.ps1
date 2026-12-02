# One-command installer for Vidhive (Windows PowerShell).
# Usage from an unpacked release archive or cloned repo:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
# Or directly from GitHub:
#   irm https://raw.githubusercontent.com/Yda4nik/Vidhive/main/install.ps1 | iex

$ErrorActionPreference = "Stop"

function New-RandomHex([int]$Bytes) {
    $buf = New-Object byte[] $Bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($buf)
    return ($buf | ForEach-Object { $_.ToString("x2") }) -join ""
}

Write-Host "`n>>> Проверяю Docker..." -ForegroundColor Cyan
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker не найден. Установите Docker Desktop: https://www.docker.com/products/docker-desktop/"
}
docker info *> $null
if ($LASTEXITCODE -ne 0) {
    throw "Docker Desktop не запущен. Запустите Docker Desktop и повторите установку."
}

if (-not (Test-Path "deploy\docker-compose.yml")) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        throw "Запустите скрипт из папки Vidhive или установите Git."
    }
    if (Test-Path "Vidhive\.git") {
        Write-Host "`n>>> Обновляю папку Vidhive..." -ForegroundColor Cyan
        git -C Vidhive pull --ff-only
    } else {
        Write-Host "`n>>> Скачиваю Vidhive..." -ForegroundColor Cyan
        git clone --depth 1 https://github.com/Yda4nik/Vidhive.git Vidhive
    }
    Set-Location Vidhive
}

$envFile = "deploy\.env"
if (-not (Test-Path $envFile)) {
    Write-Host "`n>>> Создаю $envFile со случайными ключами..." -ForegroundColor Cyan
    $pgPass = New-RandomHex 16
    $secKey = New-RandomHex 32
    $agtTok = New-RandomHex 32

    $lines = Get-Content "deploy\.env.example" -Encoding UTF8 | ForEach-Object {
        if ($_ -match "^POSTGRES_PASSWORD=") { "POSTGRES_PASSWORD=$pgPass" }
        elseif ($_ -match "^VIDHIVE_SECRET_KEY=") { "VIDHIVE_SECRET_KEY=$secKey" }
        elseif ($_ -match "^VIDHIVE_AGENT_TOKEN=") { "VIDHIVE_AGENT_TOKEN=$agtTok" }
        else { $_ }
    }
    Set-Content -Path $envFile -Value $lines -Encoding UTF8
    Write-Host "Файл $envFile создан." -ForegroundColor Green
} else {
    Write-Host "Использую существующий $envFile." -ForegroundColor Green
}

Write-Host "`n>>> Собираю и запускаю контейнеры Vidhive..." -ForegroundColor Cyan
Push-Location deploy
try {
    docker compose up --build -d
    if ($LASTEXITCODE -ne 0) { throw "Не удалось запустить docker compose." }
} finally {
    Pop-Location
}

Write-Host "`n>>> Жду готовности координатора..." -ForegroundColor Cyan
$ready = $false
for ($i = 0; $i -lt 45; $i++) {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2
        if ($resp.status -eq "ok") { $ready = $true; break }
    } catch {
        Start-Sleep -Seconds 2
    }
}

Write-Host ""
if ($ready) {
    Write-Host "Vidhive успешно запущен!" -ForegroundColor Green
} else {
    Write-Host "Контейнеры запущены, координатор ещё запускается (проверьте: cd deploy; docker compose logs -f coordinator)." -ForegroundColor Yellow
}
Write-Host "Откройте в браузере для первоначальной настройки (/setup):"
Write-Host "  http://localhost:8000"
