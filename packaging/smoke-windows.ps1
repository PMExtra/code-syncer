<#
.SYNOPSIS
Smoke-test the Windows offline package as an administrator on a clean Windows (design 18.4).

.DESCRIPTION
Runs in Windows Sandbox (smoke-windows.wsb offline, smoke-windows-online.wsb with a
network) or, with -SkipDeps, on a machine that already has Python and Git (a VM
snapshot). Checks, in order: refusal without Python, refusal of a Worker without Git
(both skipped with -SkipDeps), installation with the service, ACLs, service start,
/healthz, the built-in Worker, stop through Shawl's Ctrl+C, a database the service
cannot write and its repair (design 18.5), recovery after the command is killed, a
repeated install, an upgrade while the service runs and the refusal to downgrade.
Writes smoke-windows.log to Out and ends with "SMOKE OK" or "SMOKE FAILED".

.PARAMETER Shared
The folder with code-syncer-*-windows-x86_64.zip and, without -SkipDeps,
python-3.15*-amd64.exe and Git-*-64-bit.exe (read-only is enough).

.PARAMETER Out
A writable folder for the log.

.PARAMETER SkipDeps
Python 3.15 and Git are already installed (a VM snapshot, for instance): skip the
refusals without them and their installation, and check they are there instead. Shared
then only needs the package zip.
#>
param(
    [Parameter(Mandatory)] [string] $Shared,
    [Parameter(Mandatory)] [string] $Out,
    [switch] $SkipDeps
)
$ErrorActionPreference = 'Stop'
Start-Transcript -Path (Join-Path $Out 'smoke-windows.log') -Force | Out-Null
$failed = $false
function Check([string] $What, [bool] $Ok, $Detail = $null) {
    if ($Ok) { Write-Host "ok    $What" } else {
        Write-Host "FAIL  $What"
        if ($null -ne $Detail) { Write-Host ($Detail | Out-String) }
        $script:failed = $true
    }
}
# Runs an installer with a time limit; its own log goes to Out, so a hang can be diagnosed.
# Offline, Windows waits about two minutes per signed MSI for a revocation check, so the
# Python installer leaves out the components the package does not need.
function Install-Offline([string] $Path, [string[]] $Arguments) {
    Write-Host "...   installing $(Split-Path $Path -Leaf)"
    $process = Start-Process $Path -ArgumentList $Arguments -PassThru
    $null = $process.Handle  # without a handle taken early, PowerShell 5.1 may lose ExitCode
    if (-not $process.WaitForExit(1800000)) {
        $process.Kill()
        throw "$(Split-Path $Path -Leaf) did not finish in 30 minutes"
    }
    # 3010: installed, a restart is pending.
    if ($process.ExitCode -notin 0, 3010) { throw "$(Split-Path $Path -Leaf) exited with $($process.ExitCode)" }
}

try {
    $zip = Get-ChildItem $Shared -Filter 'code-syncer-*-windows-x86_64.zip' | Select-Object -First 1
    $work = 'C:\smoke'
    New-Item -ItemType Directory -Force $work | Out-Null
    # .NET's own zip support: Expand-Archive needs a module that may fail to load.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip.FullName, $work)
    $package = Get-ChildItem $work -Directory | Select-Object -First 1
    $install = Join-Path $package.FullName 'install.ps1'
    $ps = { param($Arguments) & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $install @Arguments 2>&1 }

    if ($SkipDeps) {
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine')
        # Where install.ps1 looks first (install.ps1 also accepts WOW6432Node).
        $pythonKeys = 'HKLM:\SOFTWARE\Python\PythonCore\3.15\InstallPath',
            'HKLM:\SOFTWARE\WOW6432Node\Python\PythonCore\3.15\InstallPath'
        $python = @($pythonKeys | Where-Object { Test-Path $_ }).Count -gt 0
        $git = Get-Command git.exe -ErrorAction SilentlyContinue
        Check 'Python 3.15 (all users) and Git are installed already' ($python -and $null -ne $git) `
            "Python 3.15: $python; git: $($git.Source)"
    } else {
        $result = & $ps -Arguments @()
        Check 'refuses without Python, with guidance' ($LASTEXITCODE -ne 0 -and "$result" -match 'Install for all users') $result

        $python = Get-ChildItem $Shared -Filter 'python-3.15*-amd64.exe' | Select-Object -First 1
        Install-Offline $python.FullName '/quiet', 'InstallAllUsers=1', 'PrependPath=1', `
            'Include_test=0', 'Include_doc=0', 'Include_tcltk=0', 'Include_dev=0', 'Include_launcher=0', 'Shortcuts=0', `
            '/log', ('"{0}"' -f (Join-Path $Out 'python-install.log'))
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine')

        $result = & $ps -Arguments @('-Role', 'worker')
        Check 'refuses a Worker without Git, with guidance' ($LASTEXITCODE -ne 0 -and "$result" -match 'git-scm.com') $result

        $git = Get-ChildItem $Shared -Filter 'Git-*-64-bit.exe' | Select-Object -First 1
        Install-Offline $git.FullName '/VERYSILENT', '/NORESTART', '/SUPPRESSMSGBOXES', ('/LOG="{0}"' -f (Join-Path $Out 'git-install.log'))
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    }

    $result = & $ps -Arguments @('-Service', 'all-in-one')
    Check 'installs and registers the service' ($LASTEXITCODE -eq 0) $result
    $svc = Get-CimInstance Win32_Service -Filter "Name='code-syncer'"
    Check 'service runs as NT SERVICE\code-syncer, manual start' ($svc.StartName -eq 'NT SERVICE\code-syncer' -and $svc.StartMode -eq 'Manual') $svc
    Check 'the service runs the release through current' ($svc.PathName -match [regex]::Escape('code-syncer\current\')) $svc.PathName
    $aclCheck = {
        $acl = (icacls.exe 'C:\ProgramData\code-syncer') -join "`n"
        ($acl -notmatch 'BUILTIN\\Users' -and $acl -match 'NT SERVICE\\code-syncer')
    }
    Check 'data root: no Users, service account read' (& $aclCheck) (icacls.exe 'C:\ProgramData\code-syncer')
    $exe = 'C:\Program Files\code-syncer\current\bin\code-syncer.exe'
    $version = & $exe --version 2>&1
    Check 'bin\code-syncer.exe runs' ($LASTEXITCODE -eq 0) $version

    Start-Service code-syncer
    $health = $null
    foreach ($i in 1..60) {
        try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/healthz' -TimeoutSec 2; break } catch { Start-Sleep 1 }
    }
    Check '/healthz answers' ($null -ne $health -and $health.status -eq 'ok') $health
    # Shawl may quote each line of the command's output; the password stays out of reports.
    $readLog = { ((Get-ChildItem 'C:\ProgramData\code-syncer\logs' -Recurse -File -ErrorAction SilentlyContinue | Get-Content -Raw) -join "`n") }
    $log = & $readLog
    $password = if ($log -match 'password: ([^\s"'']+)') { $Matches[1] } else { $null }
    $shown = { param($Text) $Text -replace 'password: \S+', 'password: <hidden>' }
    Check 'the initial administrator is printed' ($null -ne $password) (& $shown $log)
    $web = $null
    $me = $null
    try {
        $me = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8080/api/v1/auth/login' -SessionVariable web `
            -ContentType 'application/json' -Body (@{ username = 'admin'; password = $password } | ConvertTo-Json)
        Check 'the initial administrator logs in' $true
    } catch { Check 'the initial administrator logs in' $false $_ }
    if ($me) {
        try {
            Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8080/api/v1/auth/password' -WebSession $web `
                -Headers @{ 'X-CSRF-Token' = $me.csrf_token } -ContentType 'application/json' `
                -Body (@{ old_password = $password; new_password = 'smoke test horse battery' } | ConvertTo-Json) | Out-Null
            Check 'the initial password can be changed' $true
        } catch { Check 'the initial password can be changed' $false $_ }
        $online = $false
        $workers = $null
        foreach ($i in 1..30) {
            try {
                $workers = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/api/v1/admin/workers' -WebSession $web
                if (@($workers.items | Where-Object { $_.builtin -and $_.online }).Count -gt 0) { $online = $true; break }
            } catch { $workers = $_ }
            Start-Sleep 2
        }
        Check 'the built-in worker is online' $online $workers
    }
    Stop-Service code-syncer
    $log = & $readLog
    $workerStopped = $log.LastIndexOf('built-in worker stopped')  # the last stop, should
    $serverStopped = $log.LastIndexOf('Finished server process')  # Shawl have restarted it
    Check 'the built-in worker stopped before the Server' ($workerStopped -ge 0 -and $serverStopped -gt $workerStopped) (& $shown $log)
    Check 'no traceback in the service log' ($log -notmatch 'Traceback') (& $shown $log)

    # Switching between service and console (design 18.5): a database the service
    # account cannot write is named with the repair command, which then fixes it.
    $db = 'C:\ProgramData\code-syncer\data\code-syncer.db'
    icacls.exe $db /inheritance:r /grant:r 'BUILTIN\Administrators:F' 'NT AUTHORITY\SYSTEM:F' | Out-Null
    Start-Service code-syncer  # Shawl keeps running and restarts the failing command
    foreach ($i in 1..30) { if ((& $readLog) -match 'repair-permissions') { break }; Start-Sleep 1 }
    Stop-Service code-syncer
    $log = & $readLog
    # Shawl quotes the command's lines, doubling the backslashes of the path.
    Check 'the service names a database it cannot write, with the repair command' `
        ($log -match 'code-syncer\.db \(needs write' -and $log -match 'repair-permissions') (& $shown $log)
    $ErrorActionPreference = 'Continue'  # its output on stderr is not a failure here
    $repair = & $exe repair-permissions --config 'C:\ProgramData\code-syncer\config.yaml' --yes 2>&1
    $ErrorActionPreference = 'Stop'
    Check 'repair-permissions repairs it' ($LASTEXITCODE -eq 0) $repair
    # Its reset drops install.ps1's grants: it must put them back itself.
    $dataAcl = (icacls.exe 'C:\ProgramData\code-syncer\data') -join "`n"
    Check 'ACLs right after the repair' ((& $aclCheck) -and $dataAcl -match 'NT SERVICE\\code-syncer:\(OI\)\(CI\)\(M\)') $dataAcl
    Start-Service code-syncer
    $health = $null
    foreach ($i in 1..60) {
        try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/healthz' -TimeoutSec 2; break } catch { Start-Sleep 1 }
    }
    Check 'the service starts after the repair' ($null -ne $health -and $health.status -eq 'ok') (& $shown (& $readLog))

    # Recovery: Shawl starts the command again after it dies (--restart-delay 5000).
    # The interpreters only: Shawl's own command line names the command too.
    $ours = { @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'code_syncer all-in-one' }) }
    $before = & $ours
    $before | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep 2
    $health = $null
    foreach ($i in 1..60) {
        try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/healthz' -TimeoutSec 2; break } catch { Start-Sleep 1 }
    }
    $after = & $ours
    $restarted = $before.Count -gt 0 -and $after.Count -gt 0 -and
        -not ($after.ProcessId | Where-Object { $before.ProcessId -contains $_ })
    Check 'Shawl starts the service command again after it is killed' ($restarted -and $null -ne $health) ($before + $after)
    Stop-Service code-syncer  # reinstalling the running version is refused

    $result = & $ps -Arguments @()
    Check 'a repeated install works' ($LASTEXITCODE -eq 0) $result
    Check 'ACLs still right after it' (& $aclCheck) (icacls.exe 'C:\ProgramData\code-syncer')

    # Upgrade while the service runs: install the next version, then restart it.
    Start-Service code-syncer
    $old = [version](Get-Content (Join-Path $package.FullName 'VERSION') -Raw).Trim()
    $next = '{0}.{1}.{2}' -f $old.Major, $old.Minor, ($old.Build + 1)
    $upgrade = Join-Path $work 'upgrade'
    Copy-Item $package.FullName $upgrade -Recurse
    Set-Content -Path (Join-Path $upgrade 'VERSION') -Value $next -Encoding ascii
    $result = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $upgrade 'install.ps1') 2>&1
    Check "installs $next while the service runs" ($LASTEXITCODE -eq 0) $result
    Restart-Service code-syncer
    $health = $null
    foreach ($i in 1..60) {
        try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/healthz' -TimeoutSec 2; break } catch { Start-Sleep 1 }
    }
    $target = (Get-Item 'C:\Program Files\code-syncer\current').Target
    Check "after a restart the service runs $next" ($null -ne $health -and "$target" -match [regex]::Escape("releases\$next")) $target
    Stop-Service code-syncer
    $versionFile = Join-Path $package.FullName 'VERSION'
    Set-Content -Path $versionFile -Value '0.0.1' -Encoding ascii
    $result = & $ps -Arguments @()
    Check 'refuses to downgrade' ($LASTEXITCODE -ne 0 -and "$result" -match 'downgrading') $result
}
catch {
    Write-Host "FAIL  $_"
    $failed = $true
}
if ($failed) { Write-Host 'SMOKE FAILED' } else { Write-Host 'SMOKE OK' }
Stop-Transcript | Out-Null
exit [int]$failed
