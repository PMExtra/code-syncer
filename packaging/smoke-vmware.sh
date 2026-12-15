#!/bin/sh
# Run the Windows smoke test (smoke-windows.ps1, design 18.4) in a VMware Workstation VM:
# revert a snapshot, copy the package in, run it as the guest's Administrator, copy the
# log back and power the VM off. Run from Git Bash on the Windows host.
#
#   packaging/smoke-vmware.sh <vmx> <password-file> <snapshot> <package.zip> [out-dir]
#
# A snapshot with Python 3.15 and Git installed runs with -SkipDeps; one named "clean"
# runs the whole test and also needs the Python and Git installers next to the zip.
# The snapshot must predate any smoke run (no C:\smoke, C:\smoke-in or C:\smoke-out).
# The password file is plain text (ASCII or UTF-8 without BOM). vmrun takes the guest
# password on its command line, where other accounts on the host can see it: use a
# password that only this test VM has.
set -eu
export MSYS_NO_PATHCONV=1  # Git Bash would turn guest arguments such as /c into paths
[ $# -ge 4 ] || { sed -n '2,14p' "$0"; exit 2; }
vmx=$(cygpath -wa "$1") snapshot=$3 zip=$4 out=${5:-.}
password=$(tr -d '\r\n' < "$2")  # a file saved on Windows may end in CRLF
vmrun=${VMRUN:-"/c/Program Files/VMware/VMware Workstation/vmrun.exe"}
here=$(cd "$(dirname "$0")" && pwd -W)
guest() { "$vmrun" -T ws -gu Administrator -gp "$password" "$@"; }

if [ "$snapshot" = clean ]; then
    for pattern in 'python-3.15*-amd64.exe' 'Git-*-64-bit.exe'; do
        ls "$(dirname "$zip")"/$pattern >/dev/null 2>&1 \
            || { echo "the clean snapshot needs $pattern next to the zip" >&2; exit 2; }
    done
fi
[ -d "$out" ] || { echo "no such directory: $out" >&2; exit 2; }
[ -f "$zip" ] || { echo "no such package: $zip" >&2; exit 2; }

"$vmrun" -T ws revertToSnapshot "$vmx" "$snapshot"
trap '"$vmrun" -T ws stop "$vmx" hard >/dev/null 2>&1 || true' EXIT
"$vmrun" -T ws list | grep -qixF "$vmx" || "$vmrun" -T ws start "$vmx" nogui
# Ready when a guest operation works (checkToolsState is not reliable after a revert).
tries=0
until answer=$(guest fileExistsInGuest "$vmx" 'C:\Windows\System32\cmd.exe' 2>&1); do
    case $answer in
        *[Pp]assword*|*[Uu]ser\ name*) echo "the guest refuses the login: $answer" >&2; exit 1 ;;
    esac
    tries=$((tries + 1))
    [ $tries -lt 120 ] || { echo "the guest does not answer: $answer" >&2; exit 1; }
    sleep 5
done
# A powered-on snapshot resumes with its old clock and address.
guest runProgramInGuest "$vmx" 'C:\Windows\System32\w32tm.exe' /resync /force >/dev/null || true
guest runProgramInGuest "$vmx" 'C:\Windows\System32\ipconfig.exe' /renew >/dev/null || true

guest createDirectoryInGuest "$vmx" 'C:\smoke-in'
guest createDirectoryInGuest "$vmx" 'C:\smoke-out'
copy() { guest CopyFileFromHostToGuest "$vmx" "$(cygpath -wa "$1")" "C:\\smoke-in\\$(basename "$1")"; }
copy "$zip"
copy "$here/smoke-windows.ps1"
skip=-SkipDeps
if [ "$snapshot" = clean ]; then
    skip=
    for installer in "$(dirname "$zip")"/python-3.15*-amd64.exe "$(dirname "$zip")"/Git-*-64-bit.exe; do
        copy "$installer"
    done
fi
status=0
guest runProgramInGuest "$vmx" 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' \
    -NoProfile -ExecutionPolicy Bypass -File 'C:\smoke-in\smoke-windows.ps1' \
    -Shared 'C:\smoke-in' -Out 'C:\smoke-out' $skip || status=$?
guest CopyFileFromGuestToHost "$vmx" 'C:\smoke-out\smoke-windows.log' "$(cygpath -wa "$out")\\smoke-windows.log" \
    || { echo "no log came back (vmrun exit $status)" >&2; exit 1; }
grep -a -E '^(ok|FAIL|SMOKE)' "$out/smoke-windows.log" || true
[ "$status" = 0 ] || echo "vmrun exit $status: the smoke test failed or the guest call did not finish" >&2
grep -a -q 'SMOKE OK' "$out/smoke-windows.log" && [ "$status" = 0 ]
