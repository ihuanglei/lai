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
$RemoteDir = if ($env:LAI_REMOTE_DIR) { $env:LAI_REMOTE_DIR } else { "/content/lai" }

function Get-PythonBin {
    $venvPy = Join-Path $ScriptDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) { return $venvPy }
    return "python"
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

$env:PYTHONPATH = if ($env:PYTHONPATH) { "$ScriptDir;$($env:PYTHONPATH)" } else { $ScriptDir }
$env:LAI_SESSION = $Session
$env:LAI_REMOTE_DIR = $RemoteDir
$pyBin = Get-PythonBin

switch ($Subcommand.ToLower()) {
    "" {
        & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir
    }
    { $_ -in @("chat", "tui") } {
        & $pyBin -m ui.tui --session $Session --remote-dir $RemoteDir @RestArgs
    }
    "colab" {
        & $pyBin -m core.backends.colab_cli @RestArgs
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
            Write-Error "[lai] Unknown command or missing file: $Subcommand (run 'lai help' for usage)"
            exit 1
        }
    }
}
exit $LASTEXITCODE
