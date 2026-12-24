# Drive Colab GPU + Ollama inference locally via google-colab-cli (Windows PowerShell)
#
# Usage:
#   lai [-c] [doc.md ...]      Launch full-screen Textual TUI (default; -c continues last chat)
#   lai start [L4|T4]          Start Colab runtime (default L4), install Ollama, pull model
#   lai sync [L4|T4]           Reuse existing session: upload scripts & run init_model.py
#   lai chat|tui [-c] [...]    Explicit alias for launching Textual TUI
#   lai connect feishu [...]   Connect LAI to Feishu via WebSocket
#   lai status                 Check remote GPU VRAM and Ollama status
#   lai usage                  Check Colab compute unit balance and burn rate
#   lai logs                   Tail remote Ollama server logs
#   lai stop                   Release Colab runtime (stops compute unit billing)
#   lai version                Show current LAI version
#   lai update [--check]       Check or update LAI from Git remote
#   lai help                   Show this help message

param(
    [Parameter(Position = 0)]
    [string]$Subcommand = "",

    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]]$RestArgs = @()
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Session = if ($env:LAI_SESSION) { $env:LAI_SESSION } else { "lai" }
$RemoteDir = "/content/lai"

function Get-PythonBin {
    $venvPy = Join-Path $ScriptDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) { return $venvPy }
    return "python"
}

function Require-Colab {
    if (-not (Get-Command colab -ErrorAction SilentlyContinue)) {
        Write-Error "[lai] 'colab' command not found. Please install google-colab-cli and ensure it is in PATH."
        exit 1
    }
}

function Resolve-Preset([string]$Gpu) {
    $gpuUpper = if ($Gpu) { $Gpu.ToUpper() } else { "L4" }
    $model = $env:OLLAMA_MODEL
    $ctx = $env:LAI_CTX_SIZE

    if (-not $model) {
        if ($gpuUpper -eq "L4") {
            $model = "hf.co/unsloth/Qwen3.5-35B-A3B-GGUF:UD-IQ4_XS"
            if (-not $ctx) { $ctx = "16384" }
        } else {
            $model = "qwen3:8b"
            if (-not $ctx) { $ctx = "8192" }
        }
    } elseif (-not $ctx) {
        $ctx = "8192"
    }

    return @{ Gpu = $gpuUpper; Model = $model; Ctx = $ctx }
}

function Upload-Scripts {
    & colab ssh -s $Session -- "mkdir -p $RemoteDir"
    & colab upload -s $Session (Join-Path $ScriptDir "config.py") "$RemoteDir/config.py"
    & colab upload -s $Session (Join-Path $ScriptDir "remote\init_model.py") "$RemoteDir/init_model.py"
    & colab upload -s $Session (Join-Path $ScriptDir "remote\infer.py") "$RemoteDir/infer.py"
}

function Run-RemoteInit($Preset) {
    $envStr = "OLLAMA_MODEL='$($Preset.Model)' LAI_CTX_SIZE='$($Preset.Ctx)'"
    & colab ssh -s $Session -- "$envStr python3 $RemoteDir/init_model.py"
}

function Show-Usage {
    Write-Host "Usage: lai <start|sync|chat|tui|status|usage|logs|stop|version|update> [args...]"
    exit 1
}

if (-not $Subcommand) { Show-Usage }

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$ScriptDir;$($env:PYTHONPATH)" } else { $ScriptDir }
$env:LAI_SESSION = $Session
$pyBin = Get-PythonBin

switch ($Subcommand.ToLower()) {
    "start" {
        Require-Colab
        $gpu = if ($RestArgs.Count -gt 0) { $RestArgs[0] } else { "L4" }
        $preset = Resolve-Preset $gpu

        Write-Host "[lai] 1/4 Creating Colab session: session=$Session, gpu=$($preset.Gpu)"
        & colab new -s $Session --gpu $preset.Gpu

        Write-Host "[lai] 2/4 Uploading scripts to $RemoteDir"
        Upload-Scripts

        Write-Host "[lai] 3/4 Checking GPU"
        & colab ssh -s $Session -- "nvidia-smi --query-gpu=name,memory.total --format=csv"

        Write-Host "[lai] 4/4 Initializing Ollama and loading model (model=$($preset.Model), ctx=$($preset.Ctx))"
        Run-RemoteInit $preset

        & $pyBin -m core.pipe_daemon start -s $Session --remote-dir $RemoteDir

        Write-Host ""
        Write-Host "[lai] Ready! Run 'lai chat' to start chatting, or 'lai stop' when finished."
    }
    "sync" {
        Require-Colab
        $gpu = if ($RestArgs.Count -gt 0) { $RestArgs[0] } else { "" }
        if (-not $gpu) {
            $gpuRaw = (& colab ssh -s $Session -- "nvidia-smi --query-gpu=name --format=csv,noheader" 2>$null) -join " "
            if ($gpuRaw -match "T4") { $gpu = "T4" } elseif ($gpuRaw -match "A100") { $gpu = "A100" } elseif ($gpuRaw -match "L4") { $gpu = "L4" } else { $gpu = "L4" }
            Write-Host "[lai] Detected remote GPU: $gpu"
        }
        $preset = Resolve-Preset $gpu
        Write-Host "[lai] Syncing scripts to ${Session}:${RemoteDir} (gpu=$gpu)"
        Upload-Scripts
        Write-Host "[lai] Initializing Ollama (model=$($preset.Model), ctx=$($preset.Ctx))"
        Run-RemoteInit $preset
        & $pyBin -m core.pipe_daemon start -s $Session --remote-dir $RemoteDir
    }
    { $_ -in @("chat", "tui") } {
        & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir @RestArgs
    }
    "connect" {
        & $pyBin -m connectors.cli @RestArgs
    }
    "status" {
        Require-Colab
        & colab ssh -s $Session -- "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv && echo '--- ollama ps ---' && OLLAMA_HOST=127.0.0.1:11434 ollama ps"
    }
    "usage" {
        Require-Colab
        & colab usage
    }
    "logs" {
        Require-Colab
        & colab ssh -s $Session -- "tail -n 60 /tmp/ollama_server.log"
    }
    "stop" {
        Require-Colab
        & $pyBin -m core.pipe_daemon stop -s $Session 2>$null
        Write-Host "[lai] Releasing Colab session: $Session"
        & colab stop -s $Session
        Write-Host "[lai] Released; compute unit billing stopped."
    }
    "version" {
        & $pyBin -m core.updater --version
    }
    "update" {
        & $pyBin -m core.updater @RestArgs
    }
    { $_ -in @("help", "-h", "--help") } {
        Show-Usage
    }
    "" {
        & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir
    }
    default {
        if ($Subcommand.StartsWith("-") -or (Test-Path $Subcommand)) {
            & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir $Subcommand @RestArgs
        } else {
            Write-Error "[lai] Unknown command or file not found: $Subcommand (run 'lai help' for usage)"
            exit 1
        }
    }
}
