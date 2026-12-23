# One-line installer for LAI (Local AI) on Windows PowerShell
# Usage:
#   irm https://raw.githubusercontent.com/ihuanglei/lai/main/install.ps1 | iex
#
# Optional environment overrides:
#   $env:LAI_HOME      Install directory (default: $env:USERPROFILE\.lai-app)
#   $env:LAI_BIN_DIR   Bin directory for `lai` command (default: $env:USERPROFILE\.local\bin)
#   $env:LAI_REPO_URL  Git repository URL (default: https://github.com/ihuanglei/lai.git)
#   $env:LAI_BRANCH    Git branch to track (default: main)

$ErrorActionPreference = "Stop"

$RepoUrl = if ($env:LAI_REPO_URL) { $env:LAI_REPO_URL } else { "https://github.com/ihuanglei/lai.git" }
$Branch = if ($env:LAI_BRANCH) { $env:LAI_BRANCH } else { "main" }
$InstallDir = if ($env:LAI_HOME) { $env:LAI_HOME } else { Join-Path $env:USERPROFILE ".lai-app" }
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
        $verOk = & $candidate -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null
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
        & git -C $InstallDir pull --ff-only origin $Branch
    }
} elseif (Test-Path $InstallDir) {
    throw "$InstallDir already exists and is not a Git repository. Set `$env:LAI_HOME or remove it first."
} else {
    Write-Info "Cloning LAI into $InstallDir..."
    & git clone --branch $Branch $RepoUrl $InstallDir
}

# 3. Create .venv and install Python dependencies
$venvDir = Join-Path $InstallDir ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$venvPip = Join-Path $venvDir "Scripts\pip.exe"
if (-not (Test-Path $venvPy)) {
    Write-Info "Creating Python virtual environment ($venvDir)..."
    & $pyCmd -m venv $venvDir
}

Write-Info "Installing Python dependencies..."
& $venvPip install --quiet -r (Join-Path $InstallDir "requirements.txt")

# 4. Install global `lai.cmd` wrapper (works in PowerShell and cmd.exe)
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$wrapper = Join-Path $BinDir "lai.cmd"
$ps1Path = Join-Path $InstallDir "lai.ps1"
$wrapperContent = "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"$ps1Path`" %*`r`n"
Set-Content -Path $wrapper -Value $wrapperContent -Encoding Ascii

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

$version = "unknown"
$verFile = Join-Path $InstallDir "VERSION"
if (Test-Path $verFile) {
    $version = (Get-Content -Raw $verFile).Trim()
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

if (-not (Get-Command colab -ErrorAction SilentlyContinue)) {
    Write-Warn "'colab' CLI was not found in PATH. Install google-colab-cli before running 'lai start'."
    Write-Host ""
}

Write-Host "Next steps:"
Write-Host "  lai chat       # Launch full-screen TUI (run /start inside TUI to start Colab)"
Write-Host "  lai start      # Start Colab L4 GPU runtime and initialize Ollama"
Write-Host "  lai update     # Check and apply future updates"
Write-Host "  lai stop       # Release Colab runtime to stop billing"
