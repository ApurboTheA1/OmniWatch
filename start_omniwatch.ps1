param(
    [switch]$Stop,
    [switch]$Status,
    [switch]$NoBrowser,
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DataDir = Join-Path $ProjectDir "data"
$PidFile = if ($env:OMNIWATCH_PID_FILE) { $env:OMNIWATCH_PID_FILE } else { Join-Path $DataDir "omniwatch.pid" }
$LogFile = if ($env:OMNIWATCH_LOG_FILE) { $env:OMNIWATCH_LOG_FILE } else { Join-Path $DataDir "omniwatch.log" }
$ErrFile = "$LogFile.err"
$EnvFile = if ($env:OMNIWATCH_ENV_FILE) { $env:OMNIWATCH_ENV_FILE } else { Join-Path $ProjectDir ".env" }

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $PidFile) | Out-Null
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogFile) | Out-Null

function Get-DotEnvConfig([string]$Path) {
    $cfg = @{
        WEB_HOST          = "127.0.0.1"
        WEB_PORT          = "8000"
        AUTO_OPEN_BROWSER = "true"
    }
    if (Test-Path $Path) {
        foreach ($line in Get-Content $Path -ErrorAction SilentlyContinue) {
            $trimmed = $line.Trim()
            if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
            $idx = $trimmed.IndexOf("=")
            if ($idx -lt 1) { continue }
            $k = $trimmed.Substring(0, $idx).Trim()
            $v = $trimmed.Substring($idx + 1).Trim().Trim('"').Trim("'")
            if ($cfg.ContainsKey($k) -and $v) {
                $cfg[$k] = $v
            }
        }
    }
    if ($env:WEB_HOST) { $cfg["WEB_HOST"] = $env:WEB_HOST }
    if ($env:WEB_PORT) { $cfg["WEB_PORT"] = $env:WEB_PORT }
    if ($env:AUTO_OPEN_BROWSER) { $cfg["AUTO_OPEN_BROWSER"] = $env:AUTO_OPEN_BROWSER }
    return $cfg
}

function Get-AppProcess {
    if (-not (Test-Path $PidFile)) {
        return $null
    }
    $raw = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $raw) {
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        return $null
    }
    $parsedPid = 0
    if (-not [int]::TryParse($raw.Trim(), [ref]$parsedPid)) {
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        return $null
    }
    $proc = Get-Process -Id $parsedPid -ErrorAction SilentlyContinue
    if (-not $proc) {
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        return $null
    }
    return $proc
}

function Resolve-LaunchCommand {
    $venvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) {
        return @{
            FilePath     = $venvPython
            ArgumentList = @("main.py")
        }
    }
    $uvCmd = Get-Command "uv" -ErrorAction SilentlyContinue
    if ($uvCmd) {
        return @{
            FilePath     = $uvCmd.Source
            ArgumentList = @("run", "python", "main.py")
        }
    }
    $sysPython = Get-Command "python" -ErrorAction SilentlyContinue
    if ($sysPython) {
        return @{
            FilePath     = $sysPython.Source
            ArgumentList = @("main.py")
        }
    }
    throw "Could not find .venv\Scripts\python.exe, uv, or python on PATH."
}

$cfg = Get-DotEnvConfig $EnvFile
$BindHost = $cfg["WEB_HOST"]
$HealthHost = if ($BindHost -in @("0.0.0.0", "::", "")) { "127.0.0.1" } else { $BindHost }
$Port = $cfg["WEB_PORT"]
$BaseUrl = "http://${HealthHost}:${Port}"
$HealthUrl = "${BaseUrl}/health"
$ShouldOpenBrowser = (-not $NoBrowser) -and ($cfg["AUTO_OPEN_BROWSER"].ToLower() -notin @("false", "0", "no", "off"))

if ($Stop) {
    $stopScript = Join-Path $ProjectDir "stop_omniwatch.ps1"
    & $stopScript
    exit $LASTEXITCODE
}

if ($Status) {
    $Proc = Get-AppProcess
    if ($Proc) {
        Write-Host "OmniWatch is RUNNING (PID: $($Proc.Id)) at $BaseUrl" -ForegroundColor Green
    } else {
        Write-Host "OmniWatch is STOPPED." -ForegroundColor Yellow
    }
    exit 0
}

$Existing = Get-AppProcess
if ($Existing) {
    Write-Host "OmniWatch is already running (PID: $($Existing.Id)) at $BaseUrl" -ForegroundColor Yellow
    if ($ShouldOpenBrowser) {
        Start-Process $BaseUrl
    }
    exit 0
}

Set-Location $ProjectDir
$Launch = Resolve-LaunchCommand

if ($Foreground) {
    Write-Host "Starting OmniWatch in foreground at $BaseUrl ..." -ForegroundColor Green
    & $Launch.FilePath @($Launch.ArgumentList)
    exit $LASTEXITCODE
}

$Proc = Start-Process -FilePath $Launch.FilePath `
    -ArgumentList $Launch.ArgumentList `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Hidden `
    -RedirectStandardOutput $LogFile `
    -RedirectStandardError $ErrFile `
    -PassThru

$Proc.Id | Out-File -FilePath $PidFile -Encoding ascii

$Healthy = $false
for ($i = 0; $i -lt 30; $i++) {
    if ($Proc.HasExited) {
        break
    }
    try {
        $resp = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 1
        if ($resp.StatusCode -eq 200) {
            $Healthy = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 400
    }
}

if ($Proc.HasExited) {
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    Write-Host "OmniWatch failed to start (exit code: $($Proc.ExitCode))." -ForegroundColor Red
    if (Test-Path $ErrFile) {
        Get-Content $ErrFile -Tail 20 | Write-Host -ForegroundColor Red
    }
    exit 1
}

if ($Healthy) {
    Write-Host "OmniWatch started (PID: $($Proc.Id)) at $BaseUrl" -ForegroundColor Green
} else {
    Write-Host "OmniWatch started (PID: $($Proc.Id)) at $BaseUrl (health check still warming up; see $LogFile)" -ForegroundColor Yellow
}

if ($ShouldOpenBrowser) {
    Start-Process $BaseUrl
}
