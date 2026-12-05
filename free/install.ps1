# Install hermes BigBrain (free plugin) into the active Hermes home
$ErrorActionPreference = "Continue"

$hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { "$env:LOCALAPPDATA/hermes" }
$target = Join-Path $hermesHome "plugins/bigbrain"
$source = Join-Path $PSScriptRoot "free/bigbrain"

if (Test-Path $target) {
    Remove-Item -Recurse -Force $target
}
New-Item -ItemType Directory -Path $target -Force | Out-Null
Copy-Item -Path (Join-Path $source "*") -Destination $target -Recurse -Force

Write-Host "Installed BigBrain free plugin to $target"
Write-Host ""
Write-Host "Activate:"
Write-Host "  hermes config set memory.provider bigbrain"
Write-Host "  hermes config set memory.memory_char_limit 20000"
Write-Host "  hermes config set memory.user_char_limit 6875"
Write-Host "  hermes gateway restart   # BigBrain autoloads on restart"
Write-Host ""
Write-Host "Paid version: set memory.provider bigbrain_paid and install paid/bigbrain_paid.py"
