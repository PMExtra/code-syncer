"""Windows: run git and every process it starts inside one Job Object (ADR-0026).

Windows has no process groups to signal. A Job Object set to kill on close ends git's
helpers (git-lfs, git-remote-https, ssh) with it, also when the worker itself dies.
git starts suspended and only runs once it is in the job, so nothing it starts can
escape. ``ctypes`` only: no extra dependency.
"""

from __future__ import annotations

import subprocess
import sys

CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000  # its own hidden console: the worker's Ctrl+C stays away
KILLED_EXIT_CODE = 1  # never 0: a git ended by the worker must not look successful


class JobError(OSError):
    pass


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in ("r", "w", "o", "rb", "wb", "ob")]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long

    def _check(ok: object, what: str) -> None:
        if not ok:
            raise JobError(f"{what}: {ctypes.WinError(ctypes.get_last_error())}")

    class Job:
        """One git and its descendants; ``terminate`` ends them all."""

        def __init__(self) -> None:
            handle = _kernel32.CreateJobObjectW(None, None)
            _check(handle, "CreateJobObject")
            self._handle: int | None = handle
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            try:
                _check(
                    _kernel32.SetInformationJobObject(
                        handle,
                        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                        ctypes.byref(limits),
                        ctypes.sizeof(limits),
                    ),
                    "SetInformationJobObject",
                )
            except BaseException:
                self.close()
                raise

        def start(self, proc: subprocess.Popen[bytes]) -> None:
            """Put a process started with CREATE_SUSPENDED in the job, then let it run."""
            process = int(proc._handle)  # type: ignore[attr-defined]  # Windows Popen
            _check(_kernel32.AssignProcessToJobObject(self._handle, process), "AssignProcess")
            status = _ntdll.NtResumeProcess(process)
            if status != 0:
                raise JobError(f"NtResumeProcess: NTSTATUS {status & 0xFFFFFFFF:#010x}")

        def terminate(self) -> bool:
            """End every process in the job; False if Windows refused."""
            if self._handle is None:
                return False
            return bool(_kernel32.TerminateJobObject(self._handle, KILLED_EXIT_CODE))

        def close(self) -> None:
            """Also ends whatever is still running in the job (kill on close)."""
            if self._handle is not None:
                _kernel32.CloseHandle(self._handle)
                self._handle = None
