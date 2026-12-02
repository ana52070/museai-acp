"""会话级后台进程、增量输出及有界缓冲。"""
from __future__ import annotations

import codecs
import contextlib
import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tools import ToolResult


class BoundedOutput:
    """保留最近的字节；游标使用绝对偏移，便于报告丢失内容。"""

    def __init__(self, limit: int = 1024 * 1024):
        self.limit = max(1, limit)
        self.chunks: deque[bytes] = deque()
        self.size = 0
        self.total = 0

    def append(self, data: bytes) -> None:
        if not data:
            return
        self.total += len(data)
        self.chunks.append(data)
        self.size += len(data)
        while self.size > self.limit:
            excess = self.size - self.limit
            first = self.chunks.popleft()
            if len(first) > excess:
                self.chunks.appendleft(first[excess:])
                self.size -= excess
            else:
                self.size -= len(first)

    def since(self, cursor: int) -> tuple[bytes, int, int]:
        start = self.total - self.size
        dropped = max(0, start - cursor)
        return b"".join(self.chunks)[max(0, cursor - start):], self.total, dropped

    def text(self) -> str:
        raw, _, dropped = self.since(0)
        note = f"[discarded {dropped} oldest output bytes]\n" if dropped else ""
        return note + raw.decode("utf-8", errors="replace")


@dataclass
class _Shell:
    shell_id: str
    command: str
    proc: subprocess.Popen
    output: BoundedOutput
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    cursor: int = 0
    done: bool = False
    job: object = None
    reader: threading.Thread | None = None


def _windows_job(proc: subprocess.Popen):
    """让所有后代归属同一 Job，父进程先退出也能统一清理。"""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        kernel.CloseHandle(job)
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.AssignProcessToJobObject(job, int(proc._handle)):
        kernel.CloseHandle(job)
        raise ctypes.WinError(ctypes.get_last_error())
    # Popen 以挂起状态创建进程，先加入 Job 再恢复，封住后代抢先启动的窗口。
    native = ctypes.WinDLL("ntdll")
    native.NtResumeProcess.argtypes = [wintypes.HANDLE]
    native.NtResumeProcess.restype = ctypes.c_long
    status = native.NtResumeProcess(int(proc._handle))
    if status < 0:
        kernel.CloseHandle(job)
        raise OSError(f"could not resume background process: NTSTATUS {status:#x}")
    return kernel, job


class BackgroundManager:
    """一个会话拥有一个管理器；关闭后禁止启动新进程。"""

    def __init__(self, cwd: str, *, max_processes: int = 8, output_limit: int = 1024 * 1024):
        self.cwd = cwd
        self.max_processes = max_processes
        self.output_limit = output_limit
        self._shells: dict[str, _Shell] = {}
        self._condition = threading.Condition()
        self._closed = False

    def start(self, command: str) -> ToolResult:
        from .tools import ToolResult, _kill_tree, _process_group_kwargs

        if not isinstance(command, str) or not command.strip():
            return ToolResult(False, "command must not be empty")
        with self._condition:
            if self._closed:
                return ToolResult(False, "background shell manager is closed")
            if sum(not item.done for item in self._shells.values()) >= self.max_processes:
                return ToolResult(False, f"background shell concurrency limit ({self.max_processes}) reached")
            try:
                group_options = _process_group_kwargs()
                if os.name == "nt":
                    group_options["creationflags"] |= 0x00000004  # CREATE_SUSPENDED
                proc = subprocess.Popen(command, shell=True, cwd=self.cwd,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, **group_options)
                try:
                    job = _windows_job(proc)
                except OSError:
                    _kill_tree(proc)
                    proc.wait(timeout=5)
                    if proc.stdout:
                        proc.stdout.close()
                    raise
            except OSError as exc:
                return ToolResult(False, f"could not start background command: {exc}")
            shell_id = f"sh-{len(self._shells) + 1}"
            item = _Shell(shell_id, command, proc, BoundedOutput(self.output_limit), job=job)
            self._shells[shell_id] = item
            item.reader = threading.Thread(target=self._read, args=(item,), daemon=True,
                                           name=f"muse-{shell_id}")
            item.reader.start()
        # 短暂收集首批输出；不会等待长任务完成。
        result = self.output(shell_id, .05)
        result.output = f"started {shell_id}\n" + result.output
        return result

    def _read(self, item: _Shell) -> None:
        try:
            while raw := item.proc.stdout.read1(4096):
                with self._condition:
                    item.output.append(raw)
                    self._condition.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            item.proc.stdout.close()
            item.proc.wait()
            with self._condition:
                item.done = True
                item.ended = time.monotonic()
                self._condition.notify_all()

    def output(self, shell_id: str, wait_sec: float = 0, *,
               cancel_event: threading.Event | None = None) -> ToolResult:
        from .tools import ToolResult

        try:
            wait = float(0 if wait_sec is None else wait_sec)
        except (TypeError, ValueError):
            return ToolResult(False, "wait_sec must be between 0 and 60")
        if not 0 <= wait <= 60:
            return ToolResult(False, "wait_sec must be between 0 and 60")
        with self._condition:
            item = self._shells.get(shell_id)
            if item is None:
                return ToolResult(False, f"unknown shell_id {shell_id!r} in this session")
            deadline = time.monotonic() + wait
            while item.cursor == item.output.total and not item.done:
                if cancel_event is not None and cancel_event.is_set():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                timeout = min(remaining, 0.1) if cancel_event is not None else remaining
                self._condition.wait(timeout)
            raw, item.cursor, dropped = item.output.since(item.cursor)
            # 解码边界保持原始输出；UTF-8 尾部留到下次读取。
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            text = decoder.decode(raw, final=item.done)
            tail, _ = decoder.getstate()
            item.cursor -= len(tail)
            meta = self._summary(item)
            meta.update(new_bytes=len(raw) - len(tail), buffer_bytes=item.output.size, dropped_bytes=dropped)
            note = f"[discarded {dropped} oldest output bytes]\n" if dropped else ""
            status = f"{shell_id}: {meta['status']}; exit_code={meta['exit_code']}"
            return ToolResult(True, status + "\n" + note + text, meta=meta)

    def _summary(self, item: _Shell) -> dict:
        return {"shell_id": item.shell_id, "command": item.command,
                "status": "exited" if item.done else "running",
                "exit_code": item.proc.returncode if item.done else None,
                "duration_sec": (item.ended or time.monotonic()) - item.started,
                "pid": item.proc.pid}

    def list(self) -> list[dict]:
        with self._condition:
            return [self._summary(item) for item in self._shells.values()]

    def _stop(self, item: _Shell) -> None:
        from .tools import _kill_tree

        with self._condition:
            job_info = item.job
            item.job = None
        if job_info:
            kernel, job = job_info
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)
        _kill_tree(item.proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            item.proc.wait(timeout=5)
        if item.reader:
            item.reader.join(timeout=5)

    def kill(self, shell_id: str) -> ToolResult:
        from .tools import ToolResult

        with self._condition:
            item = self._shells.get(shell_id)
        if item is None:
            return ToolResult(False, f"unknown shell_id {shell_id!r} in this session")
        self._stop(item)
        return self.output(shell_id)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            items = list(self._shells.values())
        for item in items:
            self._stop(item)
