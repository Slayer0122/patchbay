﻿param(
    [switch]$DryRun,
    [switch]$NoBind,
    [switch]$NoPause,
    [switch]$NoShortcut
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Write-Step([string]$text) {
    Write-Host ""
    Write-Host "== $text ==" -ForegroundColor Cyan
}

function Write-Ok([string]$text) { Write-Host "  [OK] $text" -ForegroundColor Green }
function Write-Warn([string]$text) { Write-Host "  [!] $text" -ForegroundColor Yellow }
function Write-Err([string]$text) { Write-Host "  [X] $text" -ForegroundColor Red }

# ---------- 找 Python ----------
function Get-Python {
    $probes = @(
        @{ Exe = "py"; Args = @("-3.12") },
        @{ Exe = "py"; Args = @("-3") },
        @{ Exe = "python"; Args = @() },
        @{ Exe = "python3"; Args = @() }
    )
    foreach ($p in $probes) {
        $cmd = Get-Command $p.Exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        if ($cmd.Source -and $cmd.Source -match "\\WindowsApps\\") { continue }
        try {
            $all = @($p.Args) + @("-c", "import sys; print(sys.executable); print('%d.%d' % sys.version_info[:2])")
            $out = & $cmd.Source @all 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $out -or $out.Count -lt 2) { continue }
            $exe = ([string]$out[0]).Trim()
            $ver = ([string]$out[1]).Trim()
            if ((Test-Path $exe) -and ([version]$ver -ge [version]"3.10")) {
                return @{ Exe = $exe; Version = $ver }
            }
        } catch { }
    }

    $paths = @()
    $local = $env:LOCALAPPDATA
    if ($local) {
        foreach ($v in @("Python312", "Python311", "Python310")) {
            $paths += Join-Path $local "Programs\Python\$v\python.exe"
        }
    }
    if ($env:ProgramFiles) {
        foreach ($v in @("Python312", "Python311", "Python310")) {
            $paths += Join-Path $env:ProgramFiles "$v\python.exe"
        }
    }
    $paths += "C:\Python312\python.exe"
    foreach ($exe in $paths) {
        if (-not (Test-Path $exe)) { continue }
        try {
            $ver = & $exe -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver -and ([version]$ver -ge [version]"3.10")) {
                return @{ Exe = $exe; Version = ([string]$ver).Trim() }
            }
        } catch { }
    }
    return $null
}

function Get-PythonInstallerUrl([string]$version) {
    $arch = $env:PROCESSOR_ARCHITEW6432
    if (-not $arch) { $arch = $env:PROCESSOR_ARCHITECTURE }
    if ($arch -eq "ARM64") {
        return "https://www.python.org/ftp/python/$version/python-$version-arm64.exe"
    }
    if ($arch -eq "x86") {
        return "https://www.python.org/ftp/python/$version/python-$version.exe"
    }
    return "https://www.python.org/ftp/python/$version/python-$version-amd64.exe"
}

function Install-Python {
    $version = "3.12.10"
    Write-Warn "没有找到 Python 3.10+，准备自动安装 Python $version"
    Write-Host "  需要联网；按用户安装，通常不需要管理员权限。" -ForegroundColor DarkGray

    # 优先 winget；没有或失败就用官方安装包
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Host "  尝试 winget 安装..." -ForegroundColor DarkGray
        $wingetLog = Join-Path $env:TEMP "patchbay-winget.log"
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & winget install --id Python.Python.3.12 -e --source winget --scope user --silent `
                --accept-package-agreements --accept-source-agreements *> $wingetLog
            $code = $LASTEXITCODE
        } catch {
            $code = 1
        } finally {
            $ErrorActionPreference = $prev
        }
        if ($code -eq 0) {
            $py = Get-Python
            if ($py) { Write-Ok "Python 已安装：$($py.Exe)"; return $py }
        }
        Write-Warn "winget 没有装成功（日志：$wingetLog），改用官方安装包"
    }

    $url = Get-PythonInstallerUrl $version
    $out = Join-Path $env:TEMP (Split-Path $url -Leaf)
    Write-Host "  下载：$url" -ForegroundColor DarkGray
    try {
        Invoke-WebRequest -Uri $url -OutFile $out -UseBasicParsing -TimeoutSec 300
    } catch {
        Write-Err "下载失败：$($_.Exception.Message)"
        return $null
    }

    $sig = Get-AuthenticodeSignature $out
    if ($sig.Status -ne "Valid" -or -not $sig.SignerCertificate -or
        $sig.SignerCertificate.Subject -notmatch "Python Software Foundation") {
        Write-Err "安装包签名校验失败，已停止"
        return $null
    }

    Write-Host "  正在安装（可能需要一两分钟）..." -ForegroundColor DarkGray
    $installArgs = "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 Include_launcher=1 Include_pip=1"
    $proc = Start-Process -FilePath $out -ArgumentList $installArgs -Wait -PassThru
    if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010) {
        $py = Get-Python
        if ($py) { Write-Ok "Python 已安装：$($py.Exe)"; return $py }
        Write-Err "Python 安装程序退出码：$($proc.ExitCode)"
        return $null
    }

    $py = Get-Python
    if ($py) { Write-Ok "Python 已安装：$($py.Exe)"; return $py }
    Write-Err "安装完成但没有找到 python.exe，请重启后重试"
    return $null
}

# ---------- 通用查找 ----------
function Get-RunningPath([string]$name) {
    try {
        $p = Get-Process -Name $name -ErrorAction SilentlyContinue |
             Where-Object { $_.Path } | Select-Object -First 1
        if ($p -and $p.Path -and (Test-Path $p.Path)) { return $p.Path }
    } catch { }
    return $null
}

function Get-RegistryPaths([string]$pattern, [string]$exeName) {
    $roots = @(
        "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*",
        "HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*",
        "HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*"
    )
    foreach ($root in $roots) {
        $apps = Get-ItemProperty -Path $root -ErrorAction SilentlyContinue |
                Where-Object { $_.DisplayName -and ($_.DisplayName -match $pattern) }
        foreach ($app in $apps) {
            foreach ($raw in @($app.DisplayIcon, $app.InstallLocation)) {
                if (-not $raw) { continue }
                $p = ([string]$raw -split ",")[0].Trim().Trim('"')
                if (-not $p -or -not (Test-Path $p)) { continue }
                if (Test-Path $p -PathType Leaf) {
                    if ((Split-Path $p -Leaf) -ieq $exeName) { return $p }
                } else {
                    return $p
                }
            }
        }
    }
    return $null
}

function Get-ShortcutTarget([string]$pattern, [string]$exeName) {
    $dirs = @(
        (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"),
        (Join-Path $env:ProgramData "Microsoft\Windows\Start Menu\Programs")
    )
    try { $wsh = New-Object -ComObject WScript.Shell } catch { return $null }
    foreach ($dir in $dirs) {
        if (-not (Test-Path $dir)) { continue }
        $lnks = Get-ChildItem -Path $dir -Filter "*.lnk" -Recurse -ErrorAction SilentlyContinue |
                Where-Object { $_.BaseName -match $pattern }
        foreach ($lnk in $lnks) {
            try {
                $target = $wsh.CreateShortcut($lnk.FullName).TargetPath
                if ($target -and (Test-Path $target) -and ((Split-Path $target -Leaf) -ieq $exeName)) {
                    return $target
                }
            } catch { }
        }
    }
    return $null
}

# 豆包必须用内层 Application\app\Doubao.exe，外层 Launcher 会吃掉调试参数
function Resolve-DoubaoInner([string]$path) {
    if (-not $path) { return $null }
    if ($path -match '\\Application\\Doubao\.exe$') {
        $inner = Join-Path (Split-Path $path -Parent) "app\Doubao.exe"
        if (Test-Path $inner) { return $inner }
    }
    return $path
}

function Search-Exe([string]$base, [string]$name) {
    if (-not $base -or -not (Test-Path $base)) { return $null }
    $hit = Get-ChildItem -Path $base -Filter $name -Recurse -Depth 3 -ErrorAction SilentlyContinue |
           Select-Object -First 1
    if ($hit) { return $hit.FullName }
    return $null
}

function Select-Exe([string]$title) {
    try {
        Add-Type -AssemblyName System.Windows.Forms | Out-Null
        $dlg = New-Object System.Windows.Forms.OpenFileDialog
        $dlg.Title = $title
        $dlg.Filter = "可执行文件 (*.exe)|*.exe"
        if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { return $dlg.FileName }
    } catch { }
    return $null
}

# ---------- 找豆包 ----------
function Get-Doubao {
    $running = Get-RunningPath "Doubao"
    if ($running) { return (Resolve-DoubaoInner $running) }

    $cands = @()
    if ($env:LOCALAPPDATA) {
        $cands += Join-Path $env:LOCALAPPDATA "Doubao\Application\app\Doubao.exe"
        $cands += Join-Path $env:LOCALAPPDATA "Doubao\Application\Doubao.exe"
        $cands += Join-Path $env:LOCALAPPDATA "Programs\Doubao\Doubao.exe"
    }
    if ($env:ProgramFiles) { $cands += Join-Path $env:ProgramFiles "Doubao\Doubao.exe" }
    $pf86 = ${env:ProgramFiles(x86)}
    if ($pf86) { $cands += Join-Path $pf86 "Doubao\Doubao.exe" }
    foreach ($p in $cands) {
        if (Test-Path $p) { return (Resolve-DoubaoInner $p) }
    }

    $reg = Get-RegistryPaths "Doubao|豆包" "Doubao.exe"
    if ($reg) {
        if (Test-Path $reg -PathType Leaf) { return (Resolve-DoubaoInner $reg) }
        if (Test-Path $reg -PathType Container) {
            foreach ($rel in @("Doubao.exe", "Application\app\Doubao.exe", "Application\Doubao.exe", "app\Doubao.exe")) {
                $q = Join-Path $reg $rel
                if (Test-Path $q) { return (Resolve-DoubaoInner $q) }
            }
        }
    }

    $lnk = Get-ShortcutTarget "Doubao|豆包" "Doubao.exe"
    if ($lnk) { return (Resolve-DoubaoInner $lnk) }

    $bases = @()
    if ($env:LOCALAPPDATA) { $bases += Join-Path $env:LOCALAPPDATA "Doubao" }
    if ($env:ProgramFiles) { $bases += Join-Path $env:ProgramFiles "Doubao" }
    foreach ($b in $bases) {
        $hit = Search-Exe $b "Doubao.exe"
        if ($hit) { return (Resolve-DoubaoInner $hit) }
    }
    return $null
}

# ---------- 找 WorkBuddy ----------
function Get-WorkBuddy {
    $running = Get-RunningPath "WorkBuddy"
    if ($running) { return $running }

    $cands = @()
    if ($env:LOCALAPPDATA) {
        $cands += Join-Path $env:LOCALAPPDATA "Programs\WorkBuddy\WorkBuddy.exe"
        $cands += Join-Path $env:LOCALAPPDATA "WorkBuddy\WorkBuddy.exe"
    }
    if ($env:ProgramFiles) { $cands += Join-Path $env:ProgramFiles "WorkBuddy\WorkBuddy.exe" }
    $pf86 = ${env:ProgramFiles(x86)}
    if ($pf86) { $cands += Join-Path $pf86 "WorkBuddy\WorkBuddy.exe" }
    foreach ($p in $cands) {
        if (Test-Path $p) { return $p }
    }

    $reg = Get-RegistryPaths "WorkBuddy|Work Buddy" "WorkBuddy.exe"
    if ($reg) {
        if (Test-Path $reg -PathType Leaf) { return $reg }
        if (Test-Path $reg -PathType Container) {
            foreach ($rel in @("WorkBuddy.exe", "WorkBuddy\WorkBuddy.exe")) {
                $q = Join-Path $reg $rel
                if (Test-Path $q) { return $q }
            }
        }
    }

    $lnk = Get-ShortcutTarget "WorkBuddy|Work Buddy" "WorkBuddy.exe"
    if ($lnk) { return $lnk }

    $bases = @()
    if ($env:LOCALAPPDATA) {
        $bases += Join-Path $env:LOCALAPPDATA "Programs"
        $bases += Join-Path $env:LOCALAPPDATA "WorkBuddy"
    }
    foreach ($b in $bases) {
        $hit = Search-Exe $b "WorkBuddy.exe"
        if ($hit) { return $hit }
    }
    return $null
}

# ---------- 配置 ----------
function Read-Config {
    $path = Join-Path $Root "patchbay.local.json"
    $cfg = @{}
    if (-not (Test-Path $path)) { return $cfg }
    try {
        $obj = Get-Content -Path $path -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($prop in $obj.PSObject.Properties) { $cfg[$prop.Name] = $prop.Value }
    } catch {
        Copy-Item $path "$path.bak" -Force -ErrorAction SilentlyContinue
        Write-Warn "现有 patchbay.local.json 解析失败，已备份为 .bak，稍后重建"
    }
    return $cfg
}

function Save-Config($cfg) {
    if ($cfg.Count -eq 0) { return }
    $path = Join-Path $Root "patchbay.local.json"
    $json = $cfg | ConvertTo-Json -Depth 5
    [IO.File]::WriteAllText($path, $json + "`r`n", (New-Object Text.UTF8Encoding($false)))
}

# ---------- 依赖 ----------
function Test-Dependencies([string]$python) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $python -c "import playwright, webview, pystray, PIL, clr" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Install-Dependencies([string]$python) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $python -m pip --version 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Warn "pip 不可用，尝试 ensurepip..."
            & $python -m ensurepip --upgrade
        }
        $req = Join-Path $Root "requirements.txt"
        & $python -m pip install --disable-pip-version-check -r $req
        if ($LASTEXITCODE -ne 0) { throw "依赖安装失败" }
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Test-Server([string]$url) {
    try {
        Invoke-WebRequest -Uri "$url/" -UseBasicParsing -TimeoutSec 2 | Out-Null
        return $true
    } catch {
        return $false
    }
}

function New-DesktopShortcut([string]$python) {
    try {
        $desktop = [Environment]::GetFolderPath("Desktop")
        if (-not $desktop) { $desktop = Join-Path $env:USERPROFILE "Desktop" }
        $lnk = Join-Path $desktop "Patchbay.lnk"
        $pyw = Join-Path (Split-Path $python -Parent) "pythonw.exe"
        $wsh = New-Object -ComObject WScript.Shell
        $sc = $wsh.CreateShortcut($lnk)
        # 统一走 Patchbay.cmd：由它注入 PB_FORK=1，否则快捷方式直启 app.py 会丢分叉/合并
        $cmd = Join-Path $Root "Patchbay.cmd"
        if (Test-Path $cmd) {
            $sc.TargetPath = $cmd
        } elseif (Test-Path $pyw) {
            $sc.TargetPath = $pyw
            $sc.Arguments = "`"$Root\app.py`""
        } else {
            $sc.TargetPath = $cmd
        }
        $sc.WorkingDirectory = $Root
        $sc.Description = "Patchbay 跳线盘"
        $icon = Join-Path $Root ".runtime\pb.ico"
        if (Test-Path $icon) { $sc.IconLocation = "$icon,0" }
        $sc.Save()
        Write-Ok "已创建桌面快捷方式：Patchbay"
    } catch {
        Write-Warn "桌面快捷方式创建失败：$($_.Exception.Message)"
    }
}

# ================= 主流程 =================
Write-Host "Patchbay 一键配置" -ForegroundColor White
Write-Host "目录：$Root" -ForegroundColor DarkGray

Write-Step "1/4 查找 Python"
$py = Get-Python
if (-not $py -and -not $DryRun) {
    $py = Install-Python
}
if (-not $py) {
    Write-Err "没有找到可用的 Python 3.10+"
    Write-Host "  请手动安装 Python 3.12，安装时勾选 Add Python to PATH：" -ForegroundColor Yellow
    Write-Host "  https://www.python.org/downloads/windows/" -ForegroundColor Yellow
    if (-not $DryRun) { Start-Process "https://www.python.org/downloads/windows/" }
    exit 1
}
Write-Ok ("Python {0}：{1}" -f $py.Version, $py.Exe)

Write-Step "2/4 查找豆包 / WorkBuddy"
$doubao = Get-Doubao
$workbuddy = Get-WorkBuddy
if ($doubao) { Write-Ok "豆包：$doubao" } else { Write-Warn "没找到豆包桌面端" }
if ($workbuddy) { Write-Ok "WorkBuddy：$workbuddy" } else { Write-Warn "没找到 WorkBuddy" }

if (-not $DryRun) {
    if (-not $doubao) {
        Write-Warn "请手动选择豆包内层 Application\app\Doubao.exe"
        $pick = Select-Exe "选择豆包内层 Doubao.exe"
        if ($pick) {
            $pick = Resolve-DoubaoInner $pick
            if ((Split-Path $pick -Leaf) -ieq "Doubao.exe") {
                $doubao = $pick
                Write-Ok "豆包：$doubao"
            } else {
                Write-Warn "选择的不是 Doubao.exe，已忽略"
            }
        }
    }
    if (-not $workbuddy) {
        Write-Warn "请手动选择 WorkBuddy.exe"
        $pick = Select-Exe "选择 WorkBuddy.exe"
        if ($pick) {
            if ((Split-Path $pick -Leaf) -ieq "WorkBuddy.exe") {
                $workbuddy = $pick
                Write-Ok "WorkBuddy：$workbuddy"
            } else {
                Write-Warn "选择的不是 WorkBuddy.exe，已忽略"
            }
        }
    }
}

Write-Step "3/4 写入 patchbay.local.json"
$cfg = Read-Config
$changed = $false
if ($doubao -and (-not $cfg["doubao_exe"] -or -not (Test-Path ([string]$cfg["doubao_exe"])))) {
    $cfg["doubao_exe"] = $doubao
    $changed = $true
}
if ($workbuddy -and (-not $cfg["workbuddy_exe"] -or -not (Test-Path ([string]$cfg["workbuddy_exe"])))) {
    $cfg["workbuddy_exe"] = $workbuddy
    $changed = $true
}
if ($changed) {
    Save-Config $cfg
    Write-Ok "配置已写入"
} else {
    Write-Ok "配置已是最新"
}

if ($DryRun) {
    Write-Host ""
    Write-Host "DryRun：跳过依赖检查、启动与绑定。" -ForegroundColor DarkGray
    exit 0
}

Write-Step "4/4 检查依赖"
if (Test-Dependencies $py.Exe) {
    Write-Ok "依赖已就绪"
} else {
    Write-Warn "缺少依赖，开始安装（首次可能需要几分钟）..."
    Install-Dependencies $py.Exe
    if (-not (Test-Dependencies $py.Exe)) {
        throw "依赖安装后仍无法导入，请手动运行：`"$($py.Exe)`" -m pip install -r requirements.txt"
    }
    Write-Ok "依赖安装完成"
}

Write-Step "启动 Patchbay"
$port = 8765
if ($cfg["ui_port"]) {
    try { $port = [int]$cfg["ui_port"] } catch { }
}
$base = "http://127.0.0.1:$port"
$started = $false
if (-not (Test-Server $base)) {
    $pyw = Join-Path (Split-Path $py.Exe -Parent) "pythonw.exe"
    if (-not (Test-Path $pyw)) { $pyw = $py.Exe }
    $cmd = Join-Path $Root "Patchbay.cmd"
    if (Test-Path $cmd) {
        # 走 Patchbay.cmd 以注入 PB_FORK=1；cmd 内部 start pythonw 后立即退出
        $startArgs = @{
            FilePath = "cmd.exe"
            ArgumentList = @("/c", "`"$cmd`"")
            WorkingDirectory = $Root
            WindowStyle = "Hidden"
        }
    } else {
        $startArgs = @{
            FilePath = $pyw
            ArgumentList = @("`"$Root\app.py`"")
            WorkingDirectory = $Root
        }
        if ($pyw -eq $py.Exe) { $startArgs["WindowStyle"] = "Hidden" }
    }
    Start-Process @startArgs
    $started = $true
    Write-Host "  正在启动..." -ForegroundColor DarkGray
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Server $base) { break }
    }
}
if (-not (Test-Server $base)) {
    Write-Err "Patchbay 没有在 $base 启动"
    Write-Host "  请手动运行 python app.py 查看报错；日志在 .runtime\app.log" -ForegroundColor Yellow
    exit 1
}
Write-Ok "界面已就绪：$base"
if (-not $started) { Start-Process $base }

if ($NoBind) {
    Write-Host ""
    Write-Host "已跳过自动连接，请到界面点「刷新」。" -ForegroundColor DarkGray
} else {
    Write-Step "连接并拉起客户端"
    Write-Warn "连接 WorkBuddy 会重启它，请先保存手头内容"
    try {
        # V2：绑定按钮已删除，连接检测并入刷新；这里用只读会话列表触发连接
        Invoke-RestMethod -Uri "$base/api/sessions?target=doubao" -Method Get | Out-Null
        Invoke-RestMethod -Uri "$base/api/sessions?target=workbuddy" -Method Get | Out-Null
    } catch {
        Write-Warn "自动连接请求失败，请到界面点「刷新」重试"
    }

    $d = $null
    $w = $null
    for ($i = 0; $i -lt 50; $i++) {
        Start-Sleep -Seconds 2
        try {
            $st = Invoke-RestMethod -Uri "$base/api/state" -TimeoutSec 3
            $d = $st.bound.doubao
            $w = $st.bound.workbuddy
            if ($d -and $w) { break }
        } catch { break }
    }
    if ($d) {
        if ($d.ok) { Write-Ok "豆包：已连接" }
        else {
            Write-Warn ("豆包：失败 - " + $d.why)
            Write-Host "  如果豆包已经开着，请完全退出后再在界面点一次「刷新」" -ForegroundColor Yellow
        }
    } else {
        Write-Warn "豆包：连接未完成，请到界面查看"
    }
    if ($w) {
        if ($w.ok) { Write-Ok "WorkBuddy：已连接" }
        else { Write-Warn ("WorkBuddy：失败 - " + $w.why) }
    } else {
        Write-Warn "WorkBuddy：连接未完成，请到界面查看"
    }
}

if (-not $NoShortcut) { New-DesktopShortcut $py.Exe }

Write-Host ""
Write-Host "完成。接下来：" -ForegroundColor White
Write-Host "  1. 点左侧「新建」，两边各选一条已有会话"
Write-Host "  2. 输入第一句话并回车"
Write-Host ""

if (-not $NoPause) {
    Write-Host "按任意键关闭此窗口..." -ForegroundColor DarkGray
    try { $null = $Host.UI.RawUI.ReadKey("NoEcho,IncludeKeyDown") } catch { }
}
