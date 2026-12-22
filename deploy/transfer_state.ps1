# Run on Windows AFTER stopping the local bot.
# Usage: .\deploy\transfer_state.ps1 -Server ubuntu@<ORACLE_PUBLIC_IP>
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$LocalRoot = "C:\Users\a4763\Downloads\thanaweya-telegram-bot"
)

$ErrorActionPreference = "Stop"
$Remote = "${Server}:/opt/thanaweya-bot"

# 1) Code + config (NO .env, NO PDFs)
$codeFiles = @("bot.py", "sources.json", "requirements.txt", ".env.example", ".gitignore")
foreach ($f in $codeFiles) {
    scp "$LocalRoot\$f" "${Remote}/$f"
}

# 2) Deploy unit files
ssh $Server "mkdir -p /tmp/thanaweya-deploy"
scp "$LocalRoot\deploy\*" "${Server}:/tmp/thanaweya-deploy/"

# 3) State files (preserve seen/latest/hashes/stats/state/storage_index)
$stateFiles = @(
    "data\seen.json",
    "data\latest.json",
    "data\hashes.json",
    "data\source_stats.json",
    "data\state.json",
    "data\storage_index.json"
)
foreach ($f in $stateFiles) {
    $full = Join-Path $LocalRoot $f
    if (Test-Path $full) {
        scp $full "${Remote}/$f"
        Write-Host "Transferred $f"
    } else {
        Write-Host "Skipped missing $f" -ForegroundColor Yellow
    }
}

# 4) Ensure remote dirs and permissions
ssh $Server "mkdir -p /opt/thanaweya-bot/data/downloads && sudo chown -R ubuntu:ubuntu /opt/thanaweya-bot"
Write-Host "Transfer complete. Now run setup_oracle_ubuntu.sh on the server."
