<#
.SYNOPSIS
    Rime 统一跨平台薄入口 (Windows PowerShell)
.DESCRIPTION
    本地用法:
      .\rime.ps1 init [-Auto] [-ResetKey] [-SkipWizard]
      .\rime.ps1 apply [-Force] [-Quiet]
      .\rime.ps1 sync [-Auto] [-Quiet]
      .\rime.ps1 status
      .\rime.ps1 update-lock [-Commit]
    远程一键引导:
      irm https://raw.githubusercontent.com/rheatin/Rime_Config/main/rime.ps1 | iex
#>

$ErrorActionPreference = "Stop"

$RepoUrl = if ($env:RIME_REPO_URL) { $env:RIME_REPO_URL } else { "https://github.com/rheatin/Rime_Config.git" }

function Refresh-SessionPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machinePath;$userPath"
}

function Find-PythonCommand {
    foreach ($cmd in @("python", "python3")) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue
        if ($found -and $found.Source -notmatch "WindowsApps\\python3?\.exe$") {
            return ,@($found.Source)
        }
    }
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        return ,@($pyLauncher.Source, "-3")
    }
    return $null
}

# 1. 定位本地仓库或远程引导克隆
$RepoDir = ""
$ScriptPath = $MyInvocation.MyCommand.Path
if ($ScriptPath) {
    $CandidateDir = Split-Path -Parent $ScriptPath
    if (Test-Path (Join-Path $CandidateDir "tools\rime_ctl.py")) {
        $RepoDir = $CandidateDir
    }
}

if (-not $RepoDir) {
    $RepoDir = if ($env:RIME_CONFIG_DIR) { $env:RIME_CONFIG_DIR } else { Join-Path $env:USERPROFILE "Rime_Config" }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            Write-Host "📦 未检测到 Git，正在通过 winget 安装 Git.Git..." -ForegroundColor Cyan
            winget install --id Git.Git -e --accept-package-agreements --accept-source-agreements
            Refresh-SessionPath
        } else {
            Write-Error "❌ 未找到 git，请先安装 Git for Windows。"
            exit 1
        }
    }
    if (-not (Test-Path (Join-Path $RepoDir ".git"))) {
        Write-Host "📥 正在克隆配置仓库至 $RepoDir ..." -ForegroundColor Cyan
        git clone $RepoUrl $RepoDir
    } elseif (-not (Test-Path (Join-Path $RepoDir "tools\rime_ctl.py"))) {
        Write-Host "📡 正在更新配置仓库 $RepoDir ..." -ForegroundColor Cyan
        git -C $RepoDir pull --rebase --autostash origin main
    }
}

# 2. 确保 Python 3 可用
$PyCmd = Find-PythonCommand
if (-not $PyCmd) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "📦 未检测到 Python 3，正在通过 winget 安装 Python 3.12..." -ForegroundColor Cyan
        winget install --id Python.Python.3.12 -e --accept-package-agreements --accept-source-agreements
        Refresh-SessionPath
        $PyCmd = Find-PythonCommand
    }
}
if (-not $PyCmd) {
    Write-Error "❌ 未找到可用的 Python 3 解释器，请先安装 Python 3。"
    exit 1
}

# 3. 兼容 PowerShell 风格参数 (-Auto/-Force/-Quiet 等) 并透传给 tools/rime_ctl.py
$FlagMap = @{
    "-auto"        = "--auto"
    "-force"       = "--force"
    "-quiet"       = "--quiet"
    "-q"           = "--quiet"
    "-resetkey"    = "--reset-key"
    "-reset-key"   = "--reset-key"
    "-skipwizard"  = "--skip-wizard"
    "-skip-wizard" = "--skip-wizard"
    "-nodeploy"    = "--no-deploy"
    "-no-deploy"   = "--no-deploy"
    "-commit"      = "--commit"
}

$Forwarded = [System.Collections.Generic.List[string]]::new()
if ($args.Count -eq 0) {
    [void]$Forwarded.Add("init")
} else {
    foreach ($a in $args) {
        $lower = ([string]$a).ToLowerInvariant()
        if ($FlagMap.ContainsKey($lower)) {
            [void]$Forwarded.Add($FlagMap[$lower])
        } else {
            [void]$Forwarded.Add([string]$a)
        }
    }
}

$CtlScript = Join-Path $RepoDir "tools\rime_ctl.py"
$PyExe = $PyCmd[0]
$PyArgs = @()
if ($PyCmd.Count -gt 1) {
    $PyArgs += $PyCmd[1..($PyCmd.Count - 1)]
}
$PyArgs += $CtlScript
$PyArgs += $Forwarded.ToArray()

& $PyExe @PyArgs
exit $LASTEXITCODE
