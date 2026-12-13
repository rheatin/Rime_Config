<#
.SYNOPSIS
    Rime unified cross-platform thin entrypoint (Windows PowerShell)
.DESCRIPTION
    Local usage:
      .\rime.ps1 init [-Auto] [-ResetKey] [-SkipWizard]
      .\rime.ps1 apply [-Force] [-Quiet]
      .\rime.ps1 sync [-Auto] [-Quiet]
      .\rime.ps1 status
      .\rime.ps1 update-lock [-Commit]
    Remote one-liner bootstrap:
      irm https://raw.githubusercontent.com/rheatin/Rime_Config/main/rime.ps1 | iex
#>

$ErrorActionPreference = "Stop"

$RepoUrl = if ($env:RIME_REPO_URL) { $env:RIME_REPO_URL } else { "https://github.com/rheatin/Rime_Config.git" }

function Refresh-SessionPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @($machinePath, $userPath) | Where-Object { $_ }
    if ($parts.Count -gt 0) {
        $env:Path = $parts -join ";"
    }
}

function Test-PythonCandidate {
    param(
        [string]$Exe,
        [string[]]$ExtraArgs = @()
    )
    if (-not $Exe) {
        return $false
    }
    if ($Exe -match 'WindowsApps\\python3?\.exe$') {
        return $false
    }
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $global:LASTEXITCODE = 0
        $null = & $Exe @ExtraArgs -c "import sys; sys.exit(0 if sys.version_info >= (3, 7) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Find-PythonCommand {
    foreach ($cmd in @("python", "python3")) {
        $foundList = Get-Command $cmd -All -ErrorAction SilentlyContinue
        foreach ($found in $foundList) {
            if ($found -and $found.Source -and (Test-PythonCandidate -Exe $found.Source)) {
                return ,@($found.Source)
            }
        }
    }

    $pyLaunchers = Get-Command "py" -All -ErrorAction SilentlyContinue
    foreach ($pyLauncher in $pyLaunchers) {
        if ($pyLauncher -and $pyLauncher.Source -and (Test-PythonCandidate -Exe $pyLauncher.Source -ExtraArgs @("-3"))) {
            return ,@($pyLauncher.Source, "-3")
        }
    }

    $searchGlobs = [System.Collections.Generic.List[string]]::new()
    if ($env:LOCALAPPDATA) {
        [void]$searchGlobs.Add((Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe"))
    }
    if ($env:ProgramFiles) {
        [void]$searchGlobs.Add((Join-Path $env:ProgramFiles "Python3*\python.exe"))
    }

    foreach ($glob in $searchGlobs) {
        $candidates = Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
        foreach ($item in $candidates) {
            if (Test-PythonCandidate -Exe $item.FullName) {
                return ,@($item.FullName)
            }
        }
    }

    return $null
}

# 1. Locate local repository or bootstrap via git clone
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
            Write-Host "[INFO] Git not found. Installing Git.Git via winget..." -ForegroundColor Cyan
            winget install --id Git.Git -e --accept-package-agreements --accept-source-agreements
            Refresh-SessionPath
        } else {
            Write-Error "[ERROR] git not found. Please install Git for Windows first."
            exit 1
        }
    }
    if (-not (Test-Path (Join-Path $RepoDir ".git"))) {
        Write-Host "[INFO] Cloning Rime_Config repository into $RepoDir ..." -ForegroundColor Cyan
        git clone $RepoUrl $RepoDir
    } elseif (-not (Test-Path (Join-Path $RepoDir "tools\rime_ctl.py"))) {
        Write-Host "[INFO] Updating Rime_Config repository in $RepoDir ..." -ForegroundColor Cyan
        git -C $RepoDir pull --rebase --autostash origin main
    }
}

# 2. Ensure Python 3.7+ is available
$PyCmd = Find-PythonCommand
if (-not $PyCmd) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "[INFO] Python 3 not found. Installing Python 3.12 via winget..." -ForegroundColor Cyan
        winget install --id Python.Python.3.12 -e --accept-package-agreements --accept-source-agreements
        Refresh-SessionPath
        $PyCmd = Find-PythonCommand
    }
}
if (-not $PyCmd) {
    Write-Error "[ERROR] No usable Python 3 (>= 3.7) interpreter found. Please install Python 3 first."
    exit 1
}

# 3. Map PowerShell-style flags (-Auto/-Force/-Quiet/etc.) and forward to tools/rime_ctl.py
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

# 4. Enforce UTF-8 for Python stdio and PowerShell console output
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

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
