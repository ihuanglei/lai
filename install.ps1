# One-line installer for LAI (Local AI) on Windows PowerShell
# Usage:
#   irm https://raw.githubusercontent.com/ihuanglei/lai/main/install.ps1 | iex
#
# Optional environment overrides:
#   $env:LAI_HOME      Install directory (default: .\lai, or current dir if already inside a LAI repo)
#   $env:LAI_BIN_DIR   Bin directory for `lai` command (default: $env:USERPROFILE\.local\bin)
#   $env:LAI_REPO_URL  Git repository URL (default: https://github.com/ihuanglei/lai.git)
#   $env:LAI_BRANCH    Git branch to track (default: main)

$ErrorActionPreference = "Stop"

$RepoUrl = if ($env:LAI_REPO_URL) { $env:LAI_REPO_URL } else { "https://github.com/ihuanglei/lai.git" }
$Branch = if ($env:LAI_BRANCH) { $env:LAI_BRANCH } else { "main" }
$Cwd = (Get-Location).Path
if ($env:LAI_HOME) {
    $InstallDir = $env:LAI_HOME
} elseif ((Test-Path (Join-Path $Cwd ".git")) -and (Test-Path (Join-Path $Cwd "lai.ps1"))) {
    $InstallDir = $Cwd
} else {
    $InstallDir = Join-Path $Cwd "lai"
}
$BinDir = if ($env:LAI_BIN_DIR) { $env:LAI_BIN_DIR } else { Join-Path $env:USERPROFILE ".local\bin" }

function Write-Info([string]$Msg) { Write-Host "[lai] $Msg" -ForegroundColor Cyan }
function Write-Ok([string]$Msg)   { Write-Host "[lai] $Msg" -ForegroundColor Green }
function Write-Warn([string]$Msg) { Write-Host "[lai] $Msg" -ForegroundColor Yellow }

# 1. Check prerequisites
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "git is required. Please install Git for Windows first: https://git-scm.com/download/win"
}

$pyCmd = $null
foreach ($candidate in @("python", "python3", "py")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $verOk = & $candidate -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null
        $ErrorActionPreference = $prevPref
        if ($verOk -eq "1") {
            $pyCmd = $candidate
            break
        }
    }
}
if (-not $pyCmd) {
    throw "Python >= 3.10 is required. Please install Python 3.10+ from https://www.python.org/downloads/"
}

# 2. Clone or fast-forward update repository
$gitDir = Join-Path $InstallDir ".git"
if (Test-Path $gitDir) {
    Write-Info "Updating existing installation in $InstallDir..."
    $dirty = & git -C $InstallDir status --porcelain
    if ($dirty) {
        Write-Warn "Uncommitted changes detected in $InstallDir; skipping git pull."
    } else {
        & git -C $InstallDir fetch --tags origin $Branch
        if ($LASTEXITCODE -ne 0) { throw "git fetch failed with exit code $LASTEXITCODE" }
        & git -C $InstallDir pull --ff-only origin $Branch
        if ($LASTEXITCODE -ne 0) { throw "git pull failed with exit code $LASTEXITCODE" }
    }
} elseif (Test-Path $InstallDir) {
    throw "$InstallDir already exists and is not a Git repository. Set `$env:LAI_HOME or remove it first."
} else {
    Write-Info "Cloning LAI into $InstallDir..."
    & git clone --branch $Branch $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { throw "git clone failed with exit code $LASTEXITCODE" }
}

$InstallDir = (Resolve-Path $InstallDir).Path

# 3. Create .venv and install Python dependencies
$venvDir = Join-Path $InstallDir ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$venvPip = Join-Path $venvDir "Scripts\pip.exe"
if (-not (Test-Path $venvPy)) {
    Write-Info "Creating Python virtual environment ($venvDir)..."
    & $pyCmd -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed with exit code $LASTEXITCODE" }
}

Write-Info "Installing Python dependencies..."
& $venvPip install --quiet -r (Join-Path $InstallDir "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed with exit code $LASTEXITCODE" }

# 4. Install global `lai.cmd` wrapper (works in PowerShell and cmd.exe, supports Unicode paths)
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$wrapper = Join-Path $BinDir "lai.cmd"
$ps1Path = Join-Path $InstallDir "lai.ps1"
$wrapperContent = "@echo off`r`nchcp 65001 >nul`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"$ps1Path`" %*`r`n"
[System.IO.File]::WriteAllText($wrapper, $wrapperContent, (New-Object System.Text.UTF8Encoding($false)))

# 5. Ensure BinDir is on the user's persistent PATH
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$pathParts = if ($userPath) { $userPath -split ";" | Where-Object { $_ } } else { @() }
$pathAdded = $false
if ($pathParts -notcontains $BinDir) {
    $newUserPath = ($pathParts + $BinDir) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
    $env:Path = "$BinDir;$env:Path"
    $pathAdded = $true
}

$prevPyPath = $env:PYTHONPATH
$env:PYTHONPATH = $InstallDir
$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$version = (& $venvPy -c "from core import get_version; print(get_version())" 2>$null | Out-String).Trim()
$ErrorActionPreference = $prevPref
$env:PYTHONPATH = $prevPyPath
if (-not $version) {
    $verFile = Join-Path $InstallDir "VERSION"
    $version = if (Test-Path $verFile) { (Get-Content -Raw $verFile).Trim() } else { "unknown" }
}

Write-Ok "LAI v$version installed successfully!"
Write-Host ""
Write-Host "  Install dir : $InstallDir"
Write-Host "  Command     : $wrapper"
Write-Host ""

if ($pathAdded) {
    Write-Info "Added $BinDir to your User PATH (available now; restart other terminals if needed)."
    Write-Host ""
}

Write-Host "Next steps:"
Write-Host "  lai            # Launch full-screen TUI (run /model config deepseek or /colab start)"
Write-Host "  lai update     # Check and apply future updates"
Write-Host "  lai help       # Show all CLI commands"
