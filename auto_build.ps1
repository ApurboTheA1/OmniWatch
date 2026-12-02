param(
    [int]$StartPhase = 1,
    [int]$EndPhase = 5
)

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$PhaseCommands = @{
    1 = "Read @SPEC.md and @AGENTS.md, then execute Phase 1 only using the omniwatch-phase-builder skill. Run uv run python scripts/verify_phase1.py and fix all errors. End your final message with PHASE_1_DONE."
    2 = "Read @SPEC.md and @AGENTS.md, then execute Phase 2 only using the omniwatch-phase-builder skill. Run uv run pytest tests/test_resolvers.py and fix all errors. End your final message with PHASE_2_DONE."
    3 = "Read @SPEC.md and @AGENTS.md, then execute Phase 3 only using the omniwatch-phase-builder skill. Run uv run pytest tests/test_tier1_and_obsidian.py and fix all errors. End your final message with PHASE_3_DONE."
    4 = "Read @SPEC.md and @AGENTS.md, then execute Phase 4 only using the omniwatch-phase-builder skill. Run uv run pytest tests/test_browser_sync.py and fix all errors. End your final message with PHASE_4_DONE."
    5 = "Read @SPEC.md and @AGENTS.md, then execute Phase 5 only using the omniwatch-phase-builder skill. Run uv run pytest tests/test_bot_handlers.py and fix all errors. End your final message with PHASE_5_DONE."
}

function Get-SleepSecondsFromOutput([string]$Text) {
    # Parses messages like "Resets in 4h 12m" or "Resets in 143h57m55s"
    if ($Text -match "Resets in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?") {
        $h = if ($Matches[1]) { [int]$Matches[1] } else { 0 }
        $m = if ($Matches[2]) { [int]$Matches[2] } else { 0 }
        $s = if ($Matches[3]) { [int]$Matches[3] } else { 0 }
        $total = ($h * 3600) + ($m * 60) + $s + 120 # +2 min safety buffer
        if ($total -gt 120) { return $total }
    }
    return 18120 # Default: 5 hours + 2 minutes
}

for ($phase = $StartPhase; $phase -le $EndPhase; $phase++) {
    $doneMarker = "PHASE_${phase}_DONE"
    $isResume = $false

    while ($true) {
        Write-Host "`n[$(Get-Date -Format 'HH:mm:ss')] Running Phase $phase (Resume=$isResume)..." -ForegroundColor Cyan

        if (-not $isResume) {
            $output = & agy -p $PhaseCommands[$phase] --model gemini-4-hydrogen --effort high --dangerously-skip-permissions 2>&1 | Out-String
        } else {
            $resumePrompt = "Quota has reset. Continue finishing Phase $phase, run its verification tests, fix any remaining issues, and end with $doneMarker."
            $output = & agy -c -p $resumePrompt --model gemini-4-hydrogen --effort high --dangerously-skip-permissions 2>&1 | Out-String
        }

        Write-Host $output

        if ($output -match $doneMarker) {
            Write-Host "[$(Get-Date -Format 'HH:mm:ss')] Phase $phase verified complete!" -ForegroundColor Green
            break
        }

        if ($output -match "quota|RESOURCE_EXHAUSTED|rate.?limit|Resets in") {
            $waitSec = Get-SleepSecondsFromOutput $output
            $wakeTime = (Get-Date).AddSeconds($waitSec).ToString("yyyy-MM-dd HH:mm:ss")
            Write-Host "[$(Get-Date -Format 'HH:mm:ss')] Quota hit. Auto-resuming at $wakeTime..." -ForegroundColor Yellow
            Start-Sleep -Seconds $waitSec
            $isResume = $true
        } else {
            Write-Host "[$(Get-Date -Format 'HH:mm:ss')] Stopped without completion marker or quota error. Check output above." -ForegroundColor Red
            exit 1
        }
    }
}