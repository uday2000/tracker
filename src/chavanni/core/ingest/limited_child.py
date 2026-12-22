"""Run PDF and Excel readers in one memory- and time-limited child process (#168 review).

Every PDF (with or without a password) and every Excel workbook is read in a separate Python
process. The child receives its job, password and file bytes on stdin as plain data; it never gets
a password through an argument or the environment. Results come back as plain JSON, never pickle.
The operating system limits the child's address space and CPU time; the parent also watches its
RSS (needed where RLIMIT_AS is unavailable, such as macOS) and kills/reaps it on timeout or memory
use. One child runs at a time; other callers wait. A killed, timed-out, out-of-memory or
unstartable child becomes one plain `IngestionError`, and the server carries on.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from typing import Any

from chavanni.core.ingest.models import (
    ChildBusyError,
    ChildTimeoutError,
    IngestionError,
    PasswordRequiredError,
)

PDF_REFUSAL = (
    "The PDF reader refused to process this file safely. It may be damaged, use unsupported features, "
    "exceed available memory, or take too long. For a valid large statement, split it or export "
    "a shorter period. This is not a simple file-size cutoff."
)
XLSX_REFUSAL = (
    "This Excel file is too large or too complex to open safely and was refused. Delete unused "
    "columns or save a shorter workbook."
)
CHILD_MEMORY_LIMIT = 1024 * 1024 * 1024
PDF_CHILD_MEMORY_LIMIT = 2 * 1024 * 1024 * 1024
CHILD_CPU_SECONDS = 60
CHILD_WALL_SECONDS = 60.0
PDF_CHILD_WALL_SECONDS = 300.0
CHILD_WAIT_SECONDS = 60.0
MAX_CHILD_STDOUT_BYTES = 64 * 1024 * 1024
_MEMORY_RESERVE = 256 * 1024 * 1024
_MIN_MEMORY_LIMIT = 128 * 1024 * 1024
PDF_CHILD_MIN_MEMORY_LIMIT = 512 * 1024 * 1024
_HEADER_BYTES = 4

_CHILD_LOCK = threading.Lock()


@contextlib.contextmanager
def _child_turn():
    """Wait briefly for the one child slot; a slow file gets a plain message, not a long wait."""
    if not _CHILD_LOCK.acquire(timeout=CHILD_WAIT_SECONDS):
        raise ChildBusyError(
            "Another PDF or Excel file is still being read after waiting a minute. "
            "Try again when it has finished."
        )
    try:
        yield
    finally:
        _CHILD_LOCK.release()

_CHILD_CODE = r"""
import json, sys

try:
    raw_len = sys.stdin.buffer.read(4)
    if len(raw_len) != 4:
        raise ValueError("short header")
    header_len = int.from_bytes(raw_len, "big")
    header = json.loads(sys.stdin.buffer.read(header_len).decode("utf-8"))
    data = sys.stdin.buffer.read()
    memory = int(header.get("memory_bytes") or 0)
    cpu = int(header.get("cpu_seconds") or 0)
    try:
        import resource

        if memory > 0:
            try:
                _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
                high = memory if hard == resource.RLIM_INFINITY else min(memory, int(hard))
                if high > 0:
                    resource.setrlimit(resource.RLIMIT_AS, (min(memory, high), high))
            except (OSError, ValueError):
                pass
        if cpu > 0:
            try:
                resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            except (OSError, ValueError):
                pass
    except Exception:
        pass
    from chavanni.core.ingest.child_jobs import pack_result_strings, run_child_job

    payload = pack_result_strings(run_child_job(header, data))
except MemoryError:
    payload = {"ok": False, "kind": "memory", "message": ""}
except BaseException:
    payload = {"ok": False, "kind": "refused", "message": ""}

try:
    out = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
except BaseException:
    out = b'{"ok":false,"kind":"refused","message":""}'
sys.stdout.buffer.write(out)
"""


def available_memory_bytes() -> int | None:
    """Free memory the operating system says is available, when it can be read cheaply."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return max(0, int(line.split()[1])) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return int(pages) * int(page_size)
    except (AttributeError, OSError, ValueError):
        pass
    return None


def child_memory_limit(
    *, maximum: int = CHILD_MEMORY_LIMIT, minimum: int = _MIN_MEMORY_LIMIT
) -> int:
    """Choose a per-job cap, adapting to free RAM without starving the application."""
    available = available_memory_bytes()
    if available is None:
        return maximum
    return min(maximum, max(minimum, available - _MEMORY_RESERVE))


def _process_rss_bytes(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    if sys.platform == "darwin":
        try:
            probe = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            text = probe.stdout.strip()
            if text.isdigit():
                return int(text) * 1024
        except (OSError, subprocess.SubprocessError):
            pass
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessMemoryCounters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
            if not handle:
                return None
            try:
                counters = _ProcessMemoryCounters()
                counters.cb = ctypes.sizeof(counters)
                if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    return int(counters.WorkingSetSize)
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    return None


def _child_command() -> list[str]:
    """Start the reader using the correct entry point in source and frozen builds."""
    if getattr(sys, "frozen", False):
        # In a PyInstaller build sys.executable is Chavanni.exe, not python.exe.
        # The Windows entry point recognizes this private mode and runs _CHILD_CODE.
        return [sys.executable, "--chavanni-ingest-child"]
    return [sys.executable, "-P", "-c", _CHILD_CODE]


def run_limited_job(
    job: str,
    data: bytes,
    *,
    password: str | None = None,
    options: dict[str, Any] | None = None,
    refusal_message: str,
    timeout: float | None = None,
    memory_limit: int = CHILD_MEMORY_LIMIT,
    minimum_memory_limit: int = _MIN_MEMORY_LIMIT,
) -> Any:
    """Run one PDF/Excel job in a limited child and return the raw JSON value.

    Raises `IngestionError` (or `PasswordRequiredError` reported by the child) with no child left
    behind. Password is sent only in the JSON header on stdin.
    """
    memory = child_memory_limit(maximum=memory_limit, minimum=minimum_memory_limit)
    wall = float(timeout if timeout is not None else CHILD_WALL_SECONDS)
    cpu = max(1, int(wall))
    header = {
        "job": job,
        "password": password,
        "options": options or {},
        "memory_bytes": memory,
        "cpu_seconds": cpu,
    }
    # Plain ASCII: a file name from the command line may hold bytes that are not valid UTF-8.
    header_bytes = json.dumps(header, separators=(",", ":")).encode("ascii")
    payload = (
        len(header_bytes).to_bytes(_HEADER_BYTES, "big") + header_bytes + data
    )

    max_stdout = int(MAX_CHILD_STDOUT_BYTES)
    with _child_turn():
        try:
            proc = subprocess.Popen(
                _child_command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=dict(os.environ),
            )
        except (OSError, ValueError):
            raise IngestionError(refusal_message) from None

        stop = threading.Event()
        killed = threading.Event()
        too_large = threading.Event()
        out_chunks: list[bytes] = []
        out_total = 0

        def watch_memory() -> None:
            while not stop.wait(0.05):
                rss = _process_rss_bytes(proc.pid)
                if rss is None:
                    return
                if rss > memory:
                    killed.set()
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return

        def write_input() -> None:
            try:
                assert proc.stdin is not None
                step = 1024 * 1024
                for offset in range(0, len(payload), step):
                    proc.stdin.write(payload[offset : offset + step])
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        def read_output() -> None:
            nonlocal out_total
            try:
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        return
                    out_total += len(chunk)
                    if out_total > max_stdout:
                        too_large.set()
                        killed.set()
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        return
                    out_chunks.append(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except OSError:
                    pass

        watcher = threading.Thread(target=watch_memory, name="chavanni-child-watch", daemon=True)
        writer = threading.Thread(target=write_input, name="chavanni-child-write", daemon=True)
        reader = threading.Thread(target=read_output, name="chavanni-child-read", daemon=True)
        watcher.start()
        writer.start()
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=wall)
        except subprocess.TimeoutExpired:
            timed_out = True
            killed.set()
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001 - already refused; make sure it is gone
                pass
        finally:
            stop.set()
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            writer.join(timeout=2)
            reader.join(timeout=2)
            watcher.join(timeout=1)

        if timed_out:
            raise ChildTimeoutError(
                "Reading this PDF or Excel file took too long and was stopped. Try again, "
                "or split the file or delete unused columns."
            )
        if too_large.is_set():
            raise IngestionError(refusal_message)
        if killed.is_set():
            raise IngestionError(
                "The file reader refused to continue at its memory safety limit. Close other memory-intensive "
                "applications and retry, or use a shorter statement period."
            )
        if proc.returncode != 0:
            raise IngestionError(
                "The file reader refused or stopped unexpectedly. The file may be damaged, use an unsupported "
                "feature, or have exhausted available memory."
            )
        try:
            result = json.loads(b"".join(out_chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise IngestionError(refusal_message) from None
        if not isinstance(result, dict):
            raise IngestionError(refusal_message)
        from chavanni.core.ingest.child_jobs import unpack_result_strings

        result = unpack_result_strings(result)
        if result.get("ok"):
            return result.get("value")
        kind = str(result.get("kind") or "")
        message = str(result.get("message") or "")
        if kind == "memory":
            raise IngestionError(
                "The file reader refused to continue because it ran out of memory while processing this statement. "
                "Close other memory-intensive applications and retry, or export a shorter period."
            )
        if kind == "password":
            raise PasswordRequiredError(
                message
                or "Incorrect or missing CAS PDF password. Enter the password or save it in Settings."
            )
        if kind == "ingestion" and message:
            raise IngestionError(message)
        raise IngestionError(refusal_message)

__all__ = [
    "CHILD_CPU_SECONDS",
    "CHILD_MEMORY_LIMIT",
    "CHILD_WALL_SECONDS",
    "MAX_CHILD_STDOUT_BYTES",
    "PDF_CHILD_MEMORY_LIMIT",
    "PDF_CHILD_MIN_MEMORY_LIMIT",
    "PDF_CHILD_WALL_SECONDS",
    "PDF_REFUSAL",
    "XLSX_REFUSAL",
    "available_memory_bytes",
    "child_memory_limit",
    "run_limited_job",
]
