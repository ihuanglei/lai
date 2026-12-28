# LAI (Local AI) — Local-first terminal AI assistant (Windows PowerShell)
#
# Usage:
#   lai [-c] [file ...]                          Launch full-screen Textual TUI (default; -c continues last chat)
#   lai chat|tui [-c] [file ...]                 Explicit alias for launching Textual TUI
#   lai colab <start|sync|stop|status|usage|logs> [args...]
#                                                Manage Google Colab GPU runtime (optional backend)
#   lai connect <platform> [start|stop|...]      Manage chat connectors (e.g. Feishu)
#   lai update [--check]                         Check or update LAI from Git remote
#   lai version                                  Show current LAI version
#   lai help                                     Show this help message

$ErrorActionPreference = "Stop"

# Parse raw `$args` directly so leading flags like `-c`, `--model`, `-V`, `-h` are never swallowed.
$Subcommand = if ($args.Count -gt 0) { [string]$args[0] } else { "" }
$RestArgs = if ($args.Count -gt 1) { [string[]]($args[1..($args.Count - 1)]) } else { @() }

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
    Write-Host "LAI (Local AI) — Local-first terminal AI assistant"
    Write-Host ""
    Write-Host "Usage:"
    Write-Host "  lai [-c] [file ...]                          Launch full-screen Textual TUI (default)"
    Write-Host "  lai chat|tui [-c] [file ...]                 Explicit alias for launching Textual TUI"
    Write-Host "  lai colab <start|sync|stop|status|usage|logs> [args...]"
    Write-Host "                                               Manage Google Colab GPU runtime"
    Write-Host "  lai connect <platform> [start|stop|...]      Manage chat connectors (e.g. Feishu)"
    Write-Host "  lai update [--check]                         Check or update LAI from Git remote"
    Write-Host "  lai version                                  Show current LAI version"
    Write-Host "  lai help                                     Show this help message"
    exit 0
}

function Invoke-Colab([string[]]$ColabArgs) {
    $action = if ($ColabArgs.Count -gt 0) { $ColabArgs[0].ToLower() } else { "" }
    $more = if ($ColabArgs.Count -gt 1) { $ColabArgs[1..($ColabArgs.Count - 1)] } else { @() }

    if (-not $action -or $action -in @("help", "-h", "--help")) {
        Write-Host "Usage: lai colab <start [L4|T4] | sync [L4|T4] | stop | status | usage | logs>"
        exit 0
    }

    Require-Colab
    switch ($action) {
        "start" {
            $gpu = if ($more.Count -gt 0) { $more[0] } else { "L4" }
            $preset = Resolve-Preset $gpu

            Write-Host "[lai] 1/4 Creating Colab session: session=$Session, gpu=$($preset.Gpu)"
            & colab new -s $Session --gpu $preset.Gpu

            Write-Host "[lai] 2/4 Uploading scripts to $RemoteDir"
            Upload-Scripts

            Write-Host "[lai] 3/4 Checking GPU"
            & colab ssh -s $Session -- "nvidia-smi --query-gpu=name,memory.total --format=csv"

            Write-Host "[lai] 4/4 Initializing Ollama and loading model (model=$($preset.Model), ctx=$($preset.Ctx))"
            Run-RemoteInit $preset

            if ($env:LAI_SKIP_PIPE_DAEMON -ne "1") {
                & $pyBin -m core.pipe_daemon start -s $Session --remote-dir $RemoteDir
            }

            Write-Host ""
            Write-Host "[lai] Ready! Run 'lai' to start chatting, or 'lai colab stop' when finished."
        }
        "sync" {
            $gpu = if ($more.Count -gt 0) { $more[0] } else { "" }
            if (-not $gpu) {
                $prevPref = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                $gpuRaw = (& colab ssh -s $Session -- "nvidia-smi --query-gpu=name --format=csv,noheader" 2>$null) -join " "
                $ErrorActionPreference = $prevPref
                if ($gpuRaw -match "T4") { $gpu = "T4" } elseif ($gpuRaw -match "A100") { $gpu = "A100" } elseif ($gpuRaw -match "L4") { $gpu = "L4" } else { $gpu = "L4" }
                Write-Host "[lai] Detected remote GPU: $gpu"
            }
            $preset = Resolve-Preset $gpu
            Write-Host "[lai] Syncing scripts to ${Session}:${RemoteDir} (gpu=$gpu)"
            Upload-Scripts
            Write-Host "[lai] Initializing Ollama (model=$($preset.Model), ctx=$($preset.Ctx))"
            Run-RemoteInit $preset
            if ($env:LAI_SKIP_PIPE_DAEMON -ne "1") {
                & $pyBin -m core.pipe_daemon start -s $Session --remote-dir $RemoteDir
            }
        }
        "status" {
            & colab ssh -s $Session -- "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv && echo '--- ollama ps ---' && OLLAMA_HOST=127.0.0.1:11434 ollama ps"
        }
        "usage" {
            & colab usage
        }
        "logs" {
            & colab ssh -s $Session -- "tail -n 60 /tmp/ollama_server.log"
        }
        "stop" {
            $prevPref = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & $pyBin -m core.pipe_daemon stop -s $Session 2>$null
            $ErrorActionPreference = $prevPref
            Write-Host "[lai] Releasing Colab session: $Session"
            & colab stop -s $Session
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            Write-Host "[lai] Released; compute unit billing stopped."
        }
        default {
            Write-Error "[lai] Unknown colab subcommand: $action (available: start | sync | stop | status | usage | logs)"
            exit 1
        }
    }
}

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$ScriptDir;$($env:PYTHONPATH)" } else { $ScriptDir }
$env:LAI_SESSION = $Session
$pyBin = Get-PythonBin

switch ($Subcommand.ToLower()) {
    "" {
        & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir
    }
    { $_ -in @("chat", "tui") } {
        & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir @RestArgs
    }
    "colab" {
        Invoke-Colab $RestArgs
    }
    "connect" {
        & $pyBin -m connectors.cli @RestArgs
    }
    { $_ -in @("version", "-v", "--version") } {
        & $pyBin -m core.updater --version
    }
    "update" {
        & $pyBin -m core.updater @RestArgs
    }
    { $_ -in @("help", "-h", "--help") } {
        Show-Usage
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
if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }
