<#
.SYNOPSIS
Install or upgrade Code Syncer on Windows from this offline package (design 18.4).

.DESCRIPTION
Safe to run again: existing configuration and keys are never overwritten. Python and
Git are not bundled: they must already be installed, and the installation stops with
guidance when they are missing or too old.

.PARAMETER Role
'server' (Server or all-in-one, the default on a first install) or 'worker' (a
standalone Worker host, which never holds the master key). Remembered for upgrades.

.PARAMETER Service
Optionally register the 'code-syncer' Windows service running 'server', 'worker' or
'all-in-one', as the virtual account NT SERVICE\code-syncer, set to start manually.

.PARAMETER Python
The python.exe to use; by default Python 3.15 installed for all users is looked up.

.PARAMETER InstallRoot
Where releases go (default: Program Files\code-syncer).

.PARAMETER DataRoot
Configuration, keys, data and cache (default: ProgramData\code-syncer).
#>
[CmdletBinding()]
param(
    [ValidateSet('server', 'worker')] [string] $Role,
    [ValidateSet('server', 'worker', 'all-in-one')] [string] $Service,
    [string] $Python,
    [string] $InstallRoot = (Join-Path $env:ProgramFiles 'code-syncer'),
    [string] $DataRoot = (Join-Path $env:ProgramData 'code-syncer')
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
# Absolute, once: the config names it, and the service runs with it as working directory.
# PowerShell's own location ($PWD), which .NET's current directory need not follow.
$InstallRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallRoot)
$DataRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataRoot)

$PythonMinor = '3.15'
$GitMinimum = [version]'2.48'
$ServiceName = 'code-syncer'
$ServiceAccount = "NT SERVICE\$ServiceName"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Version = "$(Get-Content -Raw (Join-Path $Here 'VERSION'))".Trim()

function Fail([string] $Message) {
    Write-Host "install.ps1: $Message" -ForegroundColor Red
    exit 1
}

# Windows PowerShell 5.1 drops double quotes from arguments to programs: Python code is
# never passed inline, but run from a file.
function Invoke-Python([string] $Exe, [string] $Code) {
    $file = Join-Path ([IO.Path]::GetTempPath()) ("code-syncer-install-" + [Guid]::NewGuid() + '.py')
    [IO.File]::WriteAllText($file, $Code)
    try { & $Exe -I $file @args } finally { Remove-Item -Force $file -ErrorAction SilentlyContinue }
}

# Windows PowerShell 5.1 turns a program's redirected stderr into a terminating error
# under 'Stop': probes whose failure is an answer run with 'Continue'.
function Invoke-Probe([scriptblock] $Block) {
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Block 2>$null } finally { $ErrorActionPreference = $saved }
}

function Invoke-Checked([string] $What, [scriptblock] $Block) {
    & $Block
    if ($LASTEXITCODE -ne 0) { Fail "$What failed (exit code $LASTEXITCODE)" }
}

# --- Checks before anything changes -------------------------------------------------

$custom = $PSBoundParameters.ContainsKey('InstallRoot') -and $PSBoundParameters.ContainsKey('DataRoot')
$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
$admin = $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin -and ($Service -or -not $custom)) {
    Fail 'run from an elevated PowerShell (Run as administrator)'
}

$os = [Environment]::OSVersion.Version
if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    Fail 'only x86_64 (AMD64) Windows is supported'
}
$server = (Get-CimInstance Win32_OperatingSystem).ProductType -ne 1
if ($os.Major -lt 10 -or ($server -and $os.Build -lt 17763)) {
    Fail 'Windows 10 / Windows Server 2019 (build 17763) or later is required'
}

function Find-Python {
    if ($Python) { return $Python }
    foreach ($hive in 'HKLM:\SOFTWARE\Python\PythonCore', 'HKLM:\SOFTWARE\WOW6432Node\Python\PythonCore') {
        $key = Join-Path $hive "$PythonMinor\InstallPath"
        if (Test-Path $key) {
            $item = Get-ItemProperty $key
            if ($item.PSObject.Properties['ExecutablePath']) { return $item.ExecutablePath }
            return Join-Path $item.'(default)' 'python.exe'
        }
    }
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        $found = Invoke-Probe { & $launcher.Source "-$PythonMinor" -c 'import sys; print(sys.executable)' }
        if ($LASTEXITCODE -eq 0 -and $found) { return $found.Trim() }
    }
    return $null
}

$PythonGuide = @"
Python $PythonMinor (64-bit) installed for all users is required.
Install it from https://www.python.org/downloads/windows/ with "Install for all users"
(or pass -Python C:\path\to\python.exe), then run this script again.
"@

$pythonExe = Find-Python
if (-not $pythonExe -or -not (Test-Path $pythonExe)) { Fail "Python $PythonMinor not found.`n$PythonGuide" }
$probe = Invoke-Python $pythonExe @'
import platform, struct, sys, sysconfig
print("%d.%d" % sys.version_info[:2])
print(platform.machine())
print(struct.calcsize("P") * 8)
print(sysconfig.get_config_var("Py_GIL_DISABLED") or 0)
print(sys.base_prefix)
print(sys.version_info.releaselevel)
'@
if ($LASTEXITCODE -ne 0) { Fail "$pythonExe does not run.`n$PythonGuide" }
$minor, $machine, $bits, $freeThreaded, $basePrefix, $level = $probe
if ($minor -ne $PythonMinor) { Fail "$pythonExe is Python $minor.`n$PythonGuide" }
if ($machine -ne 'AMD64' -or $bits -ne '64') { Fail "$pythonExe is not 64-bit x86_64 Python.`n$PythonGuide" }
if ($level -ne 'final') { Fail "$pythonExe is a pre-release of Python $minor; install a final release.`n$PythonGuide" }
if ($freeThreaded -ne '0') { Fail "$pythonExe is a free-threaded build; use the standard build.`n$PythonGuide" }
# The service's virtual account cannot read a per-user installation.
$userRoot = (Split-Path -Parent $env:USERPROFILE).TrimEnd('\') + '\'
if ("$basePrefix\".StartsWith($userRoot, [StringComparison]::OrdinalIgnoreCase) -or $basePrefix -like '*\WindowsApps\*') {
    Fail "$pythonExe is installed for one user only ($basePrefix): a service cannot use it.`n$PythonGuide"
}

# Git for Windows: needed where a Worker runs (a worker host, or all-in-one).
$GitGuide = @"
Git for Windows $GitMinimum or later (64-bit, the full installer with Git LFS) is required
where a Worker runs: https://git-scm.com/download/win
"@
function Test-Git {
    $git = Get-Command git.exe -ErrorAction SilentlyContinue
    if (-not $git) { return "git is not on PATH" }
    $text = Invoke-Probe { & git.exe --version }
    if ($text -notmatch '(\d+)\.(\d+)') { return "cannot read the git version from '$text'" }
    if ([version]"$($Matches[1]).$($Matches[2])" -lt $GitMinimum) { return "found $text" }
    $exec = Invoke-Probe { & git.exe --exec-path }
    if (-not $exec) { return 'git --exec-path does not answer' }
    $root = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent ("$exec".Trim())))
    foreach ($tool in 'usr\bin\ssh.exe', 'usr\bin\sh.exe') {
        if (-not (Test-Path (Join-Path $root $tool))) { return "$tool is missing from $root (MinGit is not enough)" }
    }
    Invoke-Probe { & git.exe lfs version } | Out-Null
    if ($LASTEXITCODE -ne 0) { return 'git-lfs is missing' }
    return $null
}

# The host's role is chosen once and kept.
$roleFile = Join-Path $DataRoot 'role'
if (Test-Path $roleFile) {
    $kept = "$(Get-Content -Raw $roleFile)".Trim()
    if ($kept -notin 'server', 'worker') { Fail "$roleFile must contain 'server' or 'worker', not '$kept'" }
    if ($Role -and $Role -ne $kept) { Fail "this host is a '$kept' host ($roleFile); change that file to switch roles" }
    $Role = $kept
}
if (-not $Role) { $Role = 'server' }
if ($Service -eq 'worker' -and $Role -ne 'worker') { Fail "-Service worker needs a worker host (-Role worker)" }
if ($Service -in 'server', 'all-in-one' -and $Role -ne 'server') { Fail "-Service $Service needs a server host" }
$masterKey = Join-Path $DataRoot 'master_key'
if ($Role -eq 'worker' -and (Test-Path $masterKey)) {
    Fail "a Worker host must not hold the master key: move $masterKey off this host"
}

if ($DataRoot -match '\s') {
    # A Worker's run directories live below it, and ssh cannot use such a path (ADR-0025).
    Write-Warning "$DataRoot contains whitespace: SSH remotes will fail on a Worker using it"
}

$gitProblem = Test-Git
if ($gitProblem) {
    if ($Role -eq 'worker' -or $Service -eq 'all-in-one') { Fail "$gitProblem.`n$GitGuide" }
    Write-Warning "$gitProblem. All-in-one runs a Worker and needs it.`n$GitGuide"
}

# Migrations only go forward: an older release cannot run on the upgraded database.
$current = Join-Path $InstallRoot 'current'
$versionCheck = @'
import math, re, sys
def key(v):
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(?:\.post(\d+))?(?:\.dev(\d+))?", v)
    if m is None:
        print(f"unrecognised version: {v}")
        sys.exit(2)
    release = [int(x) for x in m[1].split(".")]
    while release and release[-1] == 0:
        release.pop()
    phase = ["a", "b", "rc"].index(m[2]) if m[2] else (-1 if m[5] and not m[4] else 3)
    return (release, phase, int(m[3] or 0), int(m[4] or -1), int(m[5]) if m[5] else math.inf)
sys.exit(key(sys.argv[2]) < key(sys.argv[1]))
'@
if ((Get-Item -Force -LiteralPath $current -ErrorAction SilentlyContinue) -and -not (Test-Path (Join-Path $current 'VERSION'))) {
    Fail "$current points to a release that is gone: cannot tell whether this is a downgrade; remove $current if you are sure"
}
if (Test-Path (Join-Path $current 'VERSION')) {
    $installed = (Get-Content -Raw (Join-Path $current 'VERSION')).Trim()
    $answer = Invoke-Python $pythonExe $versionCheck $installed $Version
    if ($LASTEXITCODE -eq 2) { Fail "cannot compare the versions: $answer" }
    if ($LASTEXITCODE -ne 0) { Fail "$installed is installed; downgrading to $Version is not supported" }
}

# Reinstalling the very version a running service of this installation uses would swap
# files it holds open; another version goes into its own directory, which is fine.
# Registering a service replaces the one of that name, wherever it was installed.
$named = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'" -ErrorAction SilentlyContinue
$ourPath = (Join-Path $InstallRoot 'current').TrimEnd('\') + '\'
$ours = $named | Where-Object { $_.PathName -and $_.PathName.IndexOf($ourPath, [StringComparison]::OrdinalIgnoreCase) -ge 0 }
$sameVersion = Test-Path (Join-Path (Join-Path $InstallRoot 'releases') $Version)
if (($Service -and $named -and $named.State -ne 'Stopped') -or
    ($ours -and $ours.State -ne 'Stopped' -and $sameVersion)) {
    Fail "stop the $ServiceName service first, then run this again"
}

# --- The release ----------------------------------------------------------------------

$releases = Join-Path $InstallRoot 'releases'
$dest = Join-Path $releases $Version
$stage = "$dest.new"
New-Item -ItemType Directory -Force -Path $releases | Out-Null
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Path $stage | Out-Null
foreach ($item in 'VERSION', 'bin', 'licenses', 'config.example.yaml', 'install.ps1') {
    Copy-Item -Recurse -Path (Join-Path $Here $item) -Destination $stage
}
Write-Host "==> creating the Python environment with $pythonExe"
$venvPython = Join-Path $stage 'venv\Scripts\python.exe'
Invoke-Checked 'creating the virtual environment' { & $pythonExe -I -m venv (Join-Path $stage 'venv') }
$wheels = Join-Path $Here 'wheels'
Invoke-Checked 'installing the dependencies' {
    & $venvPython -I -m pip install --quiet --no-index --find-links $wheels --require-hashes `
        --only-binary=:all: -r (Join-Path $wheels 'requirements.txt')
}
$own = Get-ChildItem -Path $wheels -Filter 'code_syncer-*.whl' | Select-Object -First 1
if (-not $own) { Fail "no code_syncer wheel in $wheels" }
Invoke-Checked 'installing Code Syncer' {
    & $venvPython -I -m pip install --quiet --no-index --no-deps $own.FullName
}
Invoke-Checked 'checking the installation' { & $venvPython -I -B -c 'import code_syncer' }

# The launchers pip made in venv\Scripts name the staging path: keep only the interpreter.
Get-ChildItem (Join-Path $stage 'venv\Scripts') -File |
    Where-Object { $_.Name -notin 'python.exe', 'pythonw.exe' } | Remove-Item -Force

# Swap the release in. Should a second rename fail (a file held open), the old release
# goes back, and 'current' is only changed once the new one is in place.
try {
    if (Test-Path $dest) {
        $old = "$dest.old"
        if (Test-Path $old) { Remove-Item -Recurse -Force $old }
        Rename-Item -Path $dest -NewName (Split-Path -Leaf $old)
        try {
            Rename-Item -Path $stage -NewName (Split-Path -Leaf $dest)
        } catch {
            $why = $_
            try { Rename-Item -Path $old -NewName (Split-Path -Leaf $dest) } catch {
                Fail "cannot put $dest in place ($why), nor put the old release back: it is at $old"
            }
            throw $why
        }
        Remove-Item -Recurse -Force $old -ErrorAction SilentlyContinue
    } else {
        Rename-Item -Path $stage -NewName (Split-Path -Leaf $dest)
    }
} catch {
    Fail "cannot put $dest in place ($_); close what uses it and run this again"
}
# 'current' is a directory junction. cmd's rmdir removes the link itself; PowerShell 5.1's
# Remove-Item -Recurse on a junction can delete the files it points to.
# Get-Item also finds a junction whose release was deleted, which Test-Path does not.
if (Get-Item -Force -LiteralPath $current -ErrorAction SilentlyContinue) {
    cmd.exe /c rmdir "$current" | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "cannot replace ${current}: it should be a directory junction" }
}
New-Item -ItemType Junction -Path $current -Target $dest | Out-Null

# The console entry: a native launcher running this release's Python isolated (-I). Made
# here, once the release has its final path, which the launcher records; not a .cmd,
# whose cmd.exe would ask "Terminate batch job (Y/N)?" after every Ctrl+C.
$launcher = @'
import sys
from pip._vendor.distlib.scripts import ScriptMaker
maker = ScriptMaker(None, sys.argv[1])
maker.executable = sys.executable
maker.variants = {""}
maker.make("code-syncer = code_syncer.cli:main", {"interpreter_args": ["-I"]})
'@
Invoke-Checked 'creating the code-syncer command' {
    Invoke-Python (Join-Path $dest 'venv\Scripts\python.exe') $launcher (Join-Path $dest 'bin')
}

# --- Configuration, keys and data -----------------------------------------------------

# Access first, before any secret is written: no inherited rights (ProgramData lets Users
# read); SYSTEM and Administrators only, plus the service account where a service is
# registered (a virtual account exists only once its service does).
New-Item -ItemType Directory -Force -Path $DataRoot | Out-Null
$system = '*S-1-5-18'
$admins = '*S-1-5-32-544'
Invoke-Checked 'setting access rights' {
    # Only the root drops inheritance; everything below inherits from it.
    icacls.exe $DataRoot /inheritance:r /grant:r "${system}:(OI)(CI)F" "${admins}:(OI)(CI)F" /C /Q | Out-Null
}
if (-not $admin) {
    # Installed without elevation into chosen directories (a trial, say): the installing
    # account keeps access, or it would lock itself out of its own installation.
    $me = '*' + $identity.Identity.User.Value
    Invoke-Checked 'granting the installing account access' {
        icacls.exe $DataRoot /grant "${me}:(OI)(CI)F" /C /Q | Out-Null
    }
}

if (-not (Test-Path $roleFile)) { Set-Content -Path $roleFile -Value $Role -Encoding ascii }
$config = Join-Path $DataRoot 'config.yaml'
if (-not (Test-Path $config)) {
    # The example names the default data root; another one is written in its place.
    $text = [IO.File]::ReadAllText((Join-Path $dest 'config.example.yaml'), [Text.Encoding]::UTF8)
    $text = $text.Replace('C:\ProgramData\code-syncer', $DataRoot.Replace("'", "''"))  # in '...'

    [IO.File]::WriteAllText($config, $text)
    Write-Host "created $config"
}
if ($Role -eq 'server' -and -not (Test-Path $masterKey)) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    Set-Content -Path "$masterKey.new" -Value ([Convert]::ToBase64String($bytes)) -Encoding ascii -NoNewline
    Move-Item "$masterKey.new" $masterKey
    Write-Host "created $masterKey (back it up: without it, stored credentials are lost)"
}
$state = if ($Role -eq 'server') { 'data' } else { 'cache' }
foreach ($dir in $state, 'logs') { New-Item -ItemType Directory -Force -Path (Join-Path $DataRoot $dir) | Out-Null }

# --- The optional service -------------------------------------------------------------

if ($Service) {
    $existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($existing) {
        if ($existing.Status -ne 'Stopped') { Fail "stop the $ServiceName service first, then run this again" }
        Invoke-Checked 'removing the old service' { sc.exe delete $ServiceName | Out-Null }
        if (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue) {
            Fail "the old $ServiceName service is only marked for deletion: close the Services console (and anything showing it), then run this again"
        }
    }
    $timeout = if ($Service -eq 'server') { 30000 } else { 90000 }
    $python = Join-Path $current 'venv\Scripts\python.exe'
    Invoke-Checked 'registering the service' {
        & (Join-Path $current 'bin\shawl.exe') add --name $ServiceName `
            --cwd $DataRoot --stop-timeout $timeout --kill-process-tree --restart-delay 5000 `
            --log-dir (Join-Path $DataRoot 'logs') `
            -- $python -I -m code_syncer $Service --config $config | Out-Null
    }
    Invoke-Checked 'configuring the service' {
        sc.exe config $ServiceName obj= $ServiceAccount start= demand | Out-Null
    }
    Invoke-Checked 'granting the service account read access' {
        icacls.exe $DataRoot /grant "${ServiceAccount}:(OI)(CI)RX" /C /Q | Out-Null
    }
    foreach ($dir in $state, 'logs') {
        Invoke-Checked "granting the service account write access to $dir" {
            icacls.exe (Join-Path $DataRoot $dir) /grant "${ServiceAccount}:(OI)(CI)M" /C /Q | Out-Null
        }
    }
    Write-Host "registered the $ServiceName service ($Service; manual start, not started)"
}

$start = if ($Service) { "Start-Service $ServiceName   (Set-Service $ServiceName -StartupType Automatic to start it at boot)" } `
    else { "$current\bin\code-syncer.exe $(if ($Role -eq 'server') { 'all-in-one' } else { 'worker' }) --config $config" }
Write-Host @"
Code Syncer $Version installed in $dest ($Role host).
Next steps:
  - edit $config (design 17)
  - $start
After an upgrade, restart the running service; migrations run on start. To reinstall
the same version, stop the service first.
"@
