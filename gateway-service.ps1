# Patchbay 网关常驻启动脚本（幂等）
# 用法：powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File D:\patchbay\gateway-service.ps1
# 已在运行（/health 200）→ 直接退出；否则用 pythonw 隐藏启动 wb-proxy（账号/用量/catalog 均指到 .runtime\gateway）。
# 2026-12-17：从 Patchbay 内置拉起改为独立常驻，Patchbay 与 DSH 都当客户端连 8788。

$ErrorActionPreference = 'SilentlyContinue'
$Port = 8788
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Core = Join-Path $Root 'patchbay\gateway_core'
$Data = Join-Path $Root '.runtime\gateway'

function Test-GatewayHealth {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -UseBasicParsing
        return ($r.StatusCode -eq 200 -and $r.Content -match '"ok"\s*:\s*true')
    } catch {
        return $false
    }
}

if (Test-GatewayHealth) { exit 0 }

$py = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $py) {
    foreach ($c in @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\pythonw.exe'),
        'C:\Python312\pythonw.exe'
    )) {
        if (Test-Path $c) { $py = $c; break }
    }
}
if (-not $py) { exit 1 }

$env:ACCOUNTS_DIR            = Join-Path $Data 'accounts'
$env:WB_PROXY_USAGE_DIR      = Join-Path $Data 'usage'
$env:WB_PROXY_CATALOG_DIR    = Join-Path $Data 'catalog'
$env:WB_PROXY_DEFAULT_REALM  = 'cn'

foreach ($d in @($env:ACCOUNTS_DIR, $env:WB_PROXY_USAGE_DIR, $env:WB_PROXY_CATALOG_DIR)) {
    if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}

$script = Join-Path $Core 'wb_proxy.py'
if (-not (Test-Path $script)) { exit 1 }

Start-Process -FilePath $py -WorkingDirectory $Core -WindowStyle Hidden -ArgumentList @(
    $script,
    '--host', '127.0.0.1',
    '--port', "$Port",
    '--accounts-dir', $env:ACCOUNTS_DIR,
    '--usage-dir', $env:WB_PROXY_USAGE_DIR
)

for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    if (Test-GatewayHealth) { exit 0 }
}
exit 1
