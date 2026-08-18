[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$projectDir = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $projectDir ".venv\Scripts\python.exe"
$runScript = Join-Path $projectDir "run.py"
$logPath = Join-Path $projectDir "data\install-autostart.log"

New-Item -ItemType Directory -Path (Split-Path -Parent $logPath) -Force | Out-Null
Start-Transcript -Path $logPath -Append | Out-Null

try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "Skript mora biti zagnan kot skrbnik."
    }

    if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
        throw "Python okolje ne obstaja: $pythonExe"
    }
    if (-not (Test-Path -LiteralPath $runScript -PathType Leaf)) {
        throw "Zagonska datoteka ne obstaja: $runScript"
    }

    $action = New-ScheduledTaskAction `
        -Execute $pythonExe `
        -Argument ('"{0}"' -f $runScript) `
        -WorkingDirectory $projectDir
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries
    $taskPrincipal = New-ScheduledTaskPrincipal `
        -UserId "SYSTEM" `
        -LogonType ServiceAccount `
        -RunLevel Highest

    Register-ScheduledTask `
        -TaskName "MojiRacuni" `
        -Description "Lokalni streznik in Gmail sinhronizacija za Moji eRacuni." `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $taskPrincipal `
        -Force | Out-Null

    Start-ScheduledTask -TaskName "MojiRacuni"

    $tailscaleService = Get-Service -Name "Tailscale" -ErrorAction SilentlyContinue
    if ($tailscaleService) {
        Restart-Service -Name "Tailscale" -Force
        $tailscaleService.WaitForStatus("Running", [TimeSpan]::FromSeconds(30))

        $tailscaleReady = $false
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            $savedErrorPreference = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            $tailscaleIp = & tailscale ip -4 2>$null
            $tailscaleExitCode = $LASTEXITCODE
            $ErrorActionPreference = $savedErrorPreference
            if ($tailscaleExitCode -eq 0 -and $tailscaleIp) {
                $tailscaleReady = $true
                break
            }
            Start-Sleep -Seconds 1
        }

        if ($tailscaleReady) {
            $savedErrorPreference = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & tailscale serve --bg --yes 8000
            $tailscaleExitCode = $LASTEXITCODE
            $ErrorActionPreference = $savedErrorPreference
            if ($tailscaleExitCode -ne 0) {
                Write-Warning "Tailscale Serve ni bilo mogoce nastaviti (izhodna koda $tailscaleExitCode)."
            }
        }
        else {
            Write-Warning "Tailscale po ponovnem zagonu storitve se ni pripravljen. Opravilo MojiRacuni je kljub temu namesceno."
        }
    }
    else {
        Write-Warning "Storitev Tailscale ni namescena. Opravilo MojiRacuni je kljub temu namesceno."
    }

    $healthy = $false
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        try {
            $response = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2
            if ($response.status -eq "ok") {
                $healthy = $true
                break
            }
        }
        catch {
            Start-Sleep -Seconds 1
        }
    }

    if (-not $healthy) {
        throw "Opravilo je namesceno, vendar health check na vratih 8000 ni uspel."
    }

    $taskInfo = Get-ScheduledTaskInfo -TaskName "MojiRacuni"
    Write-Output "Task state: $((Get-ScheduledTask -TaskName 'MojiRacuni').State)"
    Write-Output "Task last result: $($taskInfo.LastTaskResult)"
    Write-Output "MojiRacuni je namescen, zagnan in zdrav."
}
finally {
    Stop-Transcript | Out-Null
}
