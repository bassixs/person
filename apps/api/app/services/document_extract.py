"""Run the upload parser in an expendable, resource-limited process."""

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from app.knowledge.extract import Extracted, UnsupportedFormat, extract

_TIME_SECONDS = 12
_MEMORY_BYTES = 512 * 1024 * 1024
_API_ROOT = Path(__file__).resolve().parents[2]


def extract_upload(data: bytes, filename: str) -> Extracted:
    from app.errors import ApiError

    environment = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR"}
    }
    creation_flags = 0
    if sys.platform == "win32":
        creation_flags = subprocess.CREATE_NO_WINDOW
    try:
        process = subprocess.run(
            [sys.executable, "-EB", "-m", "app.services.document_extract", filename],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_TIME_SECONDS,
            check=True,
            cwd=_API_ROOT,
            env=environment,
            creationflags=creation_flags,
        )
        result = json.loads(process.stdout)
    except subprocess.TimeoutExpired as exc:
        raise ApiError(422, "extraction_timeout", "Превышено время разбора файла") from exc
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        raise ApiError(422, "extraction_failed", "Не удалось безопасно разобрать файл") from exc
    if "unsupported" in result:
        raise UnsupportedFormat(result["unsupported"])
    return Extracted(**result)


def _limit_windows_memory():
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong),
            ("job_time", ctypes.c_longlong),
            ("flags", wintypes.DWORD),
            ("working_min", ctypes.c_size_t),
            ("working_max", ctypes.c_size_t),
            ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits),
            ("io_counters", ctypes.c_ulonglong * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    api.CreateJobObjectW.restype = wintypes.HANDLE
    api.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    limits = ExtendedLimits()
    limits.basic.flags = 0x100 | 0x8  # PROCESS_MEMORY | ACTIVE_PROCESS
    limits.basic.active_process_limit = 1
    limits.process_memory = _MEMORY_BYTES
    job = api.CreateJobObjectW(None, None)
    if not job or not api.SetInformationJobObject(
        job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    if not api.AssignProcessToJobObject(job, api.GetCurrentProcess()):
        raise ctypes.WinError(ctypes.get_last_error())


def _worker() -> None:
    if sys.platform == "win32":
        _limit_windows_memory()
    else:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_BYTES, _MEMORY_BYTES))
    try:
        result = asdict(extract(sys.stdin.buffer.read(), sys.argv[1]))
    except UnsupportedFormat as exc:
        result = {"unsupported": str(exc)}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    _worker()
