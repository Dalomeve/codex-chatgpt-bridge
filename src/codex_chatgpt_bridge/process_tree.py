"""Owned subprocess-tree primitives used by supervised Codex jobs."""

from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import sys
from contextlib import suppress
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    executable: str | None
    created_at: str | None


class ProcessTreeOwner:
    """Own one process tree without using broad process-name matching."""

    def __init__(self) -> None:
        self._job_handle: int | None = None
        self._process_group_id: int | None = None

    @staticmethod
    def subprocess_kwargs() -> dict[str, object]:
        if sys.platform == "win32":
            return {"creationflags": 0x00000200}  # CREATE_NEW_PROCESS_GROUP
        return {"start_new_session": True}

    def attach(self, pid: int) -> ProcessIdentity:
        if sys.platform == "win32":
            self._job_handle = _create_and_assign_windows_job(pid)
        else:
            self._process_group_id = pid
        return inspect_process(pid)

    async def terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        if sys.platform == "win32" and self._job_handle is not None:
            _windows_kernel32().TerminateJobObject(wintypes.HANDLE(self._job_handle), 1)
        elif self._process_group_id is not None:
            try:
                os.killpg(self._process_group_id, signal.SIGTERM)
            except ProcessLookupError:
                return
        else:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            if sys.platform != "win32" and self._process_group_id is not None:
                with suppress(ProcessLookupError):
                    os.killpg(self._process_group_id, signal.SIGKILL)
            else:
                process.kill()
            await process.wait()

    def close(self) -> None:
        if sys.platform == "win32" and self._job_handle is not None:
            _windows_kernel32().CloseHandle(wintypes.HANDLE(self._job_handle))
            self._job_handle = None


def inspect_process(pid: int) -> ProcessIdentity:
    """Return enough identity evidence to detect stale/reused persisted PIDs."""

    if sys.platform == "win32":
        return _inspect_windows_process(pid)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return ProcessIdentity(pid=pid, executable=None, created_at=None)
    executable: str | None = None
    with suppress(OSError):
        executable = str(Path(f"/proc/{pid}/exe").resolve(strict=True))
    return ProcessIdentity(pid=pid, executable=executable, created_at=None)


def process_identity_matches(
    pid: int, expected_executable: str | None, expected_created_at: str | None
) -> bool:
    identity = inspect_process(pid)
    if identity.executable is None and identity.created_at is None:
        return False
    if expected_created_at and identity.created_at != expected_created_at:
        return False
    if expected_executable and identity.executable:
        expected_name = Path(expected_executable).name.casefold()
        actual_name = Path(identity.executable).name.casefold()
        if expected_name not in {actual_name, "codex.cmd"}:
            return False
    return True


def _create_and_assign_windows_job(pid: int) -> int:
    kernel32 = _windows_kernel32()

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x00002000
    if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(job)
        raise OSError(error, "SetInformationJobObject failed")
    process = kernel32.OpenProcess(0x0100 | 0x0001 | 0x0400, False, pid)
    if not process:
        error = ctypes.get_last_error()
        kernel32.CloseHandle(job)
        raise OSError(error, "OpenProcess failed")
    try:
        if not kernel32.AssignProcessToJobObject(job, process):
            error = ctypes.get_last_error()
            kernel32.CloseHandle(job)
            raise OSError(error, "AssignProcessToJobObject failed")
    finally:
        kernel32.CloseHandle(process)
    return int(job)


def _inspect_windows_process(pid: int) -> ProcessIdentity:
    kernel32 = _windows_kernel32()
    process = kernel32.OpenProcess(0x1000, False, pid)
    if not process:
        return ProcessIdentity(pid=pid, executable=None, created_at=None)
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        executable = None
        if kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
            executable = buffer.value
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        created_at = None
        if kernel32.GetProcessTimes(
            process,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            ticks = (creation.dwHighDateTime << 32) + creation.dwLowDateTime
            created = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks / 10)
            created_at = created.isoformat()
        return ProcessIdentity(pid=pid, executable=executable, created_at=created_at)
    finally:
        kernel32.CloseHandle(process)


def _windows_kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32
