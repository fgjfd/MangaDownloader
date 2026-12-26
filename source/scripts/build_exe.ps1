#requires -Version 5.1
<#
.SYNOPSIS
  构建「通用漫画下载器」Windows EXE（Win10/11 主构建 / Win7 兼容构建）。

.DESCRIPTION
  - Win10/11 主构建：推荐 Python 3.12 + pywebview（原生 WebView2 窗口）；未安装 pywebview 时自动回退 Edge/Chrome --app 窗口。
  - Win7 兼容构建：Python 3.8.10 + PyInstaller 5.13.2（不打包 pywebview），产物为 通用漫画下载器_win7.exe。
  - 前端产物来自 frontend/ 的 vite build（输出到 web_dist/），脚本默认会先构建前端；已有 web_dist/ 时可用 -SkipFrontend。
  - 构建后自动同步 sites_data/*.py（排除 __pycache__），保留 dist/config.json 与 dist/cookies，并运行 EXE --self-test 自检。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1 -Target win10 -PythonExe "C:\Users\27427\AppData\Local\Programs\Python\Python312\python.exe"
  powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1 -Target all
#>
[CmdletBinding()]
param(
    [ValidateSet('win10', 'win7', 'all')]
    [string]$Target = 'win10',
    [string]$PythonExe = 'python',
    [string]$Python38 = 'C:\Users\27427\AppData\Local\Programs\Python\Python38\python.exe',
    [switch]$SkipFrontend
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $RepoRoot

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Fail([string]$msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

function Resolve-Python([string]$preferred, [string]$fallback) {
    if ($preferred -and (Test-Path -LiteralPath $preferred)) { return (Resolve-Path -LiteralPath $preferred).Path }
    if ($fallback -and (Test-Path -LiteralPath $fallback)) { return (Resolve-Path -LiteralPath $fallback).Path }
    if ($preferred) {
        $cmd = Get-Command $preferred -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return $null
}

function Invoke-Native([string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { Fail ("命令失败（exit {0}）: {1} {2}" -f $LASTEXITCODE, $exe, ($arguments -join ' ')) }
}

function Ensure-Frontend {
    if ($SkipFrontend) {
        if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'web_dist\index.html'))) {
            Fail 'web_dist/index.html 不存在；请去掉 -SkipFrontend 或先构建前端。'
        }
        Write-Step '跳过前端构建（-SkipFrontend）'
        return
    }
    Write-Step '构建前端（frontend -> web_dist）'
    Push-Location -LiteralPath (Join-Path $RepoRoot 'frontend')
    try {
        $npm = Get-Command npm -ErrorAction SilentlyContinue
        if (-not $npm) { Fail '未找到 npm（构建前端需要 Node.js 18+）。' }
        if (Test-Path -LiteralPath 'package-lock.json') {
            & npm ci
        } else {
            & npm install
        }
        if ($LASTEXITCODE -ne 0) { Fail 'npm 安装依赖失败' }
        & npm run build
        if ($LASTEXITCODE -ne 0) { Fail '前端 vite build 失败' }
    } finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'web_dist\index.html'))) { Fail '前端构建后缺少 web_dist/index.html' }
}

function Backup-UserData {
    $backup = Join-Path $RepoRoot '.build_backup'
    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Recurse -Force }
    New-Item -ItemType Directory -Path $backup | Out-Null
    foreach ($name in @('config.json', 'cookies')) {
        $src = Join-Path $RepoRoot ("dist\{0}" -f $name)
        if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $backup $name) -Recurse -Force }
    }
    return $backup
}

function Restore-UserData([string]$backup) {
    $distDir = Join-Path $RepoRoot 'dist'
    if (-not (Test-Path -LiteralPath $distDir)) { New-Item -ItemType Directory -Path $distDir | Out-Null }
    foreach ($name in @('config.json', 'cookies')) {
        $src = Join-Path $backup $name
        $dst = Join-Path $distDir $name
        if (Test-Path -LiteralPath $src) {
            # Remove the previous target first; otherwise Copy-Item nests cookies/cookies/cookies on every build.
            if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Recurse -Force }
            Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
        }
    }
    $cookiesDir = Join-Path $distDir 'cookies'
    if (-not (Test-Path -LiteralPath $cookiesDir)) { New-Item -ItemType Directory -Path $cookiesDir | Out-Null }
    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Recurse -Force }
}

function Sync-SitesData {
    $srcDir = Join-Path $RepoRoot 'sites_data'
    $dstDir = Join-Path $RepoRoot 'dist\sites_data'
    if (-not (Test-Path -LiteralPath $dstDir)) { New-Item -ItemType Directory -Path $dstDir | Out-Null }
    Get-ChildItem -LiteralPath $dstDir -Filter '*_crawler.py' -File -ErrorAction SilentlyContinue | Remove-Item -Force
    Copy-Item -Path (Join-Path $srcDir '*_crawler.py') -Destination $dstDir -Force
    $cache = Join-Path $dstDir '__pycache__'
    if (Test-Path -LiteralPath $cache) { Remove-Item -LiteralPath $cache -Recurse -Force }
    $count = @(Get-ChildItem -LiteralPath $dstDir -Filter '*_crawler.py' -File).Count
    Write-Host ("    dist/sites_data 已同步 {0} 个爬虫文件" -f $count)
}

function Sync-WebDist {
    $webSrc = Join-Path $RepoRoot 'web_dist'
    if (Test-Path -LiteralPath $webSrc) {
        $webDst = Join-Path $RepoRoot 'dist\web_dist'
        if (Test-Path -LiteralPath $webDst) { Remove-Item -LiteralPath $webDst -Recurse -Force }
        Copy-Item -LiteralPath $webSrc -Destination $webDst -Recurse -Force
        Write-Host '    dist/web_dist synced (hot-updatable)'
    }
}

function Sync-LegalDoc {
    $src = Join-Path $RepoRoot 'LEGAL.md'
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination (Join-Path $RepoRoot 'dist\LEGAL.md') -Force
        Write-Host '    dist/LEGAL.md copied'
    }
}

function Sync-DownloadLinks {
    $src = Join-Path $RepoRoot 'download_links.json'
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination (Join-Path $RepoRoot 'dist\download_links.json') -Force
        Write-Host '    dist/download_links.json copied'
    }
}

function Build-One([string]$label, [string]$specFile, [string]$exeName, [string]$pythonPath, [string]$selfTestName) {
    if (-not (Test-Path -LiteralPath $specFile)) { Fail "缺少 spec 文件: $specFile" }
    if (-not $pythonPath) { Fail "$label 构建环境缺失（未找到 Python 解释器）" }
    Write-Step ("构建 {0}（{1}）" -f $label, $pythonPath)
    $pyVersion = & $pythonPath --version 2>&1
    Write-Host ("    " + ($pyVersion -join ' '))
    $piVersion = & $pythonPath -m PyInstaller --version 2>&1
    if ($LASTEXITCODE -ne 0) { Fail "$label 缺少 PyInstaller：请先 `"$pythonPath`" -m pip install pyinstaller" }
    Write-Host ("    PyInstaller " + ($piVersion -join ' '))

    Invoke-Native $pythonPath @('-m', 'PyInstaller', $specFile, '--noconfirm', '--clean')
    $exePath = Join-Path $RepoRoot ("dist\{0}" -f $exeName)
    if (-not (Test-Path -LiteralPath $exePath)) { Fail "构建后未找到 EXE: $exePath" }
    Sync-SitesData
    Sync-WebDist
    Sync-LegalDoc
    Sync-DownloadLinks

    $selfTestJson = Join-Path $RepoRoot ("dist\{0}" -f $selfTestName)
    if (Test-Path -LiteralPath $selfTestJson) { Remove-Item -LiteralPath $selfTestJson -Force }
    Write-Step ("运行 EXE 自检: {0} --self-test" -f $exeName)
    $proc = Start-Process -FilePath $exePath -ArgumentList @('--self-test', ('"{0}"' -f $selfTestJson)) -Wait -PassThru
    if (-not (Test-Path -LiteralPath $selfTestJson)) { Fail "$exeName 自检未生成结果文件（exit $($proc.ExitCode)）" }
    $result = Get-Content -LiteralPath $selfTestJson -Raw -Encoding UTF8 | ConvertFrom-Json
    Write-Host ("    self-test exit={0} ok={1} sites={2} assets={3} server={4}" -f $proc.ExitCode, $result.ok, $result.sites_count, $result.web_assets_ok, $result.server_ok)
    if ($proc.ExitCode -ne 0 -or -not $result.ok -or [int]$result.sites_count -lt 15 -or -not $result.web_assets_ok -or -not $result.server_ok) {
        Fail ("$exeName 自检失败，详见 {0}" -f $selfTestJson)
    }
    $sizeMb = [math]::Round((Get-Item -LiteralPath $exePath).Length / 1MB, 1)
    Write-Host ("    OK: dist\{0} ({1} MB)" -f $exeName, $sizeMb) -ForegroundColor Green
}

if (-not (Get-Command npm -ErrorAction SilentlyContinue) -and -not $SkipFrontend) { Fail '未找到 npm；请安装 Node.js 18+ 或使用 -SkipFrontend。' }
Ensure-Frontend
$backup = Backup-UserData
try {
    if ($Target -in @('win10', 'all')) {
        $py = Resolve-Python $PythonExe $null
        Build-One 'Win10/11 主构建' '通用漫画下载器.spec' '通用漫画下载器.exe' $py 'exe-self-test-win10.json'
    }
    if ($Target -in @('win7', 'all')) {
        $py38 = Resolve-Python $Python38 $null
        if (-not $py38) { Fail "Win7 构建需要 Python 3.8 + PyInstaller 5.13.2；未找到: $Python38（可用 -Python38 指定 python.exe）" }
        Build-One 'Win7 兼容构建' '通用漫画下载器_win7.spec' '通用漫画下载器_win7.exe' $py38 'exe-self-test-win7.json'
    }
} finally {
    Restore-UserData $backup
}

Write-Step '构建完成'
$finalExe = Join-Path $RepoRoot 'dist\通用漫画下载器.exe'
if (Test-Path -LiteralPath $finalExe) {
    Write-Host ('    dist\通用漫画下载器.exe: {0} MB' -f [math]::Round((Get-Item -LiteralPath $finalExe).Length / 1MB, 1))
}
exit 0
