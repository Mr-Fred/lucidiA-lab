# PowerShell 5.1 wrapper invoked by Windows Task Scheduler for Context A nightly curation.
param(
    [string]$DbPath = "data\lucidia.db",
    [string]$Sources = "",
    [string]$LlmBackend = "auto",
    [int]$BatchSize = 2,
    [int]$DigestLimit = 50,
    [switch]$DryRunLlm
)

$ErrorActionPreference = "Continue"
$PSDefaultParameterValues["Out-File:Encoding"] = "utf8"

# Resolve repository root from scripts\ and anchor working directory for relative paths.
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $RepoRoot

# Prepend user tool dirs when present so agy.exe resolves under Task Scheduler's minimal PATH.
$ExtraBins = @()
if ($env:LOCALAPPDATA) { $ExtraBins += Join-Path $env:LOCALAPPDATA "agy\bin" }
if ($env:USERPROFILE) { $ExtraBins += Join-Path $env:USERPROFILE ".local\bin" }
$ExistingBins = @($ExtraBins | Where-Object { Test-Path -LiteralPath $_ -PathType Container })
if ($ExistingBins.Count -gt 0) {
    $env:PATH = ($ExistingBins -join ";") + ";" + $env:PATH
}

# Ensure logs directory exists before appending run markers and subprocess output.
$LogDir = Join-Path $RepoRoot "logs"
if (-not (Test-Path -LiteralPath $LogDir -PathType Container)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
$LogFile = Join-Path $RepoRoot "logs\context_a_nightly.log"

# Build explicit argv list (omit empty --sources to avoid PS 5.1 empty-arg stripping).
$PyArgs = @(
    "scripts\context_a_nightly.py",
    "--db", $DbPath,
    "--llm-backend", $LlmBackend,
    "--batch-size", "$BatchSize",
    "--digest-limit", "$DigestLimit"
)
if ($Sources) { $PyArgs += @("--sources", $Sources) }
if ($DryRunLlm) { $PyArgs += "--dry-run-llm" }

$StartUtc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
"[$StartUtc] START context_a_nightly (backend=$LlmBackend batch_size=$BatchSize)" *>> $LogFile
& "$RepoRoot\.venv\Scripts\python.exe" @PyArgs 2>&1 | ForEach-Object { $_.ToString() } | Out-File -FilePath $LogFile -Append -Encoding utf8
$ExitCode = if ($null -ne $LASTEXITCODE) { [int]$LASTEXITCODE } else { 1 }
$EndUtc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
"[$EndUtc] END context_a_nightly (exit_code=$ExitCode)" *>> $LogFile
exit $ExitCode
