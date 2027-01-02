# Idempotent Windows Task Scheduler setup for Lucidia Lab Context A nightly curation.
param(
    [string]$TaskName = "LucidiaLab-ContextA-Nightly",
    [string]$At = "02:00",
    [switch]$DryRun,
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

# Fail closed if task name is blank or schedule time is not strict 24-hour HH:MM.
if ([string]::IsNullOrWhiteSpace($TaskName)) {
    throw "Invalid -TaskName: value must not be empty."
}
if (-not ($At -match '^(?:[01]\d|2[0-3]):[0-5]\d\z')) {
    throw "Invalid -At time '$At'. Expected 24-hour HH:MM (00:00-23:59)."
}

# Resolve repository root and verify the Windows nightly runner exists before registering.
$RepoRoot = Split-Path -Parent $PSScriptRoot
$RunnerScript = Join-Path $RepoRoot "scripts\run_windows_nightly.ps1"
if (-not (Test-Path -LiteralPath $RunnerScript -PathType Leaf)) {
    throw "Missing nightly runner script: $RunnerScript"
}

$ActionArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunnerScript`""

if ($Unregister) {
    if ($DryRun) {
        Write-Output "[DRY-RUN] Would unregister scheduled task: $TaskName"
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Unregistered scheduled task (if present): $TaskName"
    exit 0
}

if ($DryRun) {
    Write-Output "[DRY-RUN] Scheduled Task Registration Plan"
    Write-Output "  TaskName=$TaskName"
    Write-Output "  Schedule=Daily @ $At"
    Write-Output "  WorkingDirectory=$RepoRoot"
    Write-Output "  Execute=powershell.exe"
    Write-Output "  Arguments=$ActionArgs"
    Write-Output "  StartWhenAvailable=True"
    Write-Output "  MultipleInstances=IgnoreNew"
    exit 0
}

# Register daily scheduled task with catch-up on wake and overlap prevention.
$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument $ActionArgs `
    -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $At
$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Lucidia Lab Context A Nightly Curation (Local SQLite WAL + Digests)" `
    -Force | Out-Null

Write-Output "Registered scheduled task '$TaskName' (Daily at $At, StartWhenAvailable=True)."
exit 0
