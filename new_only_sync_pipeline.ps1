<#
.SYNOPSIS
    Runs the MTG Database Project image processing and pricing pipeline in sequence,
    pricing only cards that have never been priced.

.DESCRIPTION
    Executes, in order:
      1. CropAndOrient.py
      2. computerVisionProcessingNonAZ.py
      3. newCards.py
      4. pricingByID.py --new-only
      5. runAnalysisEngine.py
    Stops immediately if any step fails (non-zero exit code).
#>

$ErrorActionPreference = "Stop"

# Update this if your python isn't on PATH as "python"
$python = "python"

# Working directory VS Code uses when you "Run" a file (the workspace root)
$projectRoot = "E:\Projects\MTGDatabaseProject"

$steps = @(
    "E:\Projects\MTGDatabaseProject\ImageReaderCode\CropAndOrient.py",
    "E:\Projects\MTGDatabaseProject\ImageReaderCode\computerVisionProcessingNonAZ.py",
    "E:\Projects\MTGDatabaseProject\ProjectAdministration\newCards.py",
    "E:\Projects\MTGDatabaseProject\ProjectAdministration\pricingByID.py",
	"E:\Projects\MTGDatabaseProject\ProjectAdministration\runAnalysisEngine.py"
)

# Extra command-line arguments, keyed by script file name
$stepArgs = @{
    "pricingByID.py" = @("--new-only")
}

function Pause-Exit {
    param([int]$Code)
    Write-Host ""
    Write-Host "Press Enter to close this window..." -ForegroundColor Yellow
    Read-Host | Out-Null
    exit $Code
}

$stepNum = 1
foreach ($script in $steps) {

    if (-not (Test-Path $script)) {
        Write-Host "[$stepNum/$($steps.Count)] ERROR: Script not found: $script" -ForegroundColor Red
        Pause-Exit 1
    }

    Write-Host ""
    Write-Host "[$stepNum/$($steps.Count)] Running $script ..." -ForegroundColor Cyan

    $scriptDir = $projectRoot
    Push-Location $scriptDir
    $extraArgs = @($stepArgs[(Split-Path $script -Leaf)] | Where-Object { $_ })
    & $python $script @extraArgs
    $exitCode = $LASTEXITCODE
    Pop-Location

    if ($exitCode -ne 0) {
        Write-Host "[$stepNum/$($steps.Count)] FAILED (exit code $exitCode): $script" -ForegroundColor Red
        Pause-Exit $exitCode
    }

    Write-Host "[$stepNum/$($steps.Count)] Done: $script" -ForegroundColor Green
    $stepNum++
}

Write-Host ""
Write-Host "All steps completed successfully." -ForegroundColor Green
Pause-Exit 0