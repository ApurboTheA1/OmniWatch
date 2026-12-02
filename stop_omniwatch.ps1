param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DataDir = Join-Path $ProjectDir "data"
$CustomPidMode = [bool]$env:OMNIWATCH_PID_FILE
$PidFile = if ($env:OMNIWATCH_PID_FILE) { $env:OMNIWATCH_PID_FILE } else { Join-Path $DataDir "omniwatch.pid" }

function Stop-ProcessTree([int]$RootPid) {
    $children = @()
    try {
        $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $RootPid" -ErrorAction SilentlyContinue
    } catch {
        $children = @()
    }
    foreach ($child in $children) {
        if ($child.ProcessId) {
            Stop-ProcessTree -RootPid ([int]$child.ProcessId)
        }
    }
    $proc = Get-Process -Id $RootPid -ErrorAction SilentlyContinue
    if ($proc) {
        Stop-Process -Id $RootPid -Force -ErrorAction SilentlyContinue
        try {
            $proc.WaitForExit(3000) | Out-Null
        } catch {
        }
    }
}

$StoppedPids = New-Object System.Collections.Generic.List[int]

if (Test-Path $PidFile) {
    $raw = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    $parsedPid = 0
    if ($raw -and [int]::TryParse($raw.Trim(), [ref]$parsedPid)) {
        $existing = Get-Process -Id $parsedPid -ErrorAction SilentlyContinue
        if ($existing) {
            Stop-ProcessTree -RootPid $parsedPid
            $StoppedPids.Add($parsedPid)
        }
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

# If PID file was missing or stale in normal mode, also clean up any lingering main.py server in this workspace
if (-not $CustomPidMode) {
    try {
        $escapedDir = [Regex]::Escape($ProjectDir)
        $matchingProcs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue | Where-Object {
            $_.CommandLine -and $_.CommandLine -match $escapedDir -and $_.CommandLine -match "main\.py"
        }
        foreach ($m in $matchingProcs) {
            $mpid = [int]$m.ProcessId
            if (-not $StoppedPids.Contains($mpid)) {
                Stop-ProcessTree -RootPid $mpid
                $StoppedPids.Add($mpid)
            }
        }
    } catch {
    }
}

if ($StoppedPids.Count -gt 0) {
    Write-Host "OmniWatch stopped (PID(s): $($StoppedPids -join ', '))." -ForegroundColor Cyan
} else {
    Write-Host "OmniWatch is not running." -ForegroundColor Yellow
}
exit 0
