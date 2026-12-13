"""Per-request cancellation and process tree ownership for local child processes."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
import signal
import subprocess
import sys
from threading import Event
from time import monotonic

_current = ContextVar("trial_cancel", default=None)


@contextmanager
def cancellation_scope(cancel: Event):
    token = _current.set(cancel)
    try:
        yield
    finally:
        _current.reset(token)


def check_cancelled():
    cancel = _current.get()
    if cancel is not None and cancel.is_set():
        raise RuntimeError("试修已取消")


class ChildGroup:
    """A process group on POSIX, a job object on Windows (including grandchildren)."""
    def __init__(self, command, **kwargs):
        check_cancelled()
        self.job = None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            self.win = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = wintypes.HANDLE
            self.win.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
            self.win.CreateJobObjectW.restype = handle
            self.win.AssignProcessToJobObject.argtypes = (handle, handle)
            self.win.TerminateJobObject.argtypes = (handle, wintypes.UINT)
            self.win.CloseHandle.argtypes = (handle,)
            self.job = self.win.CreateJobObjectW(None, None)
            if not self.job:
                raise ctypes.WinError(ctypes.get_last_error())
            # Block a small Python launcher until it belongs to the job. Otherwise a
            # fast child could spawn a grandchild before AssignProcessToJobObject.
            launcher = (
                "import subprocess,sys; "
                "sys.exit(subprocess.call(sys.argv[1:],stdin=subprocess.DEVNULL) "
                "if sys.stdin.buffer.read(1)==b'1' else 1)"
            )
            command = [sys.executable, "-I", "-S", "-c", launcher, *command]
            kwargs["stdin"] = subprocess.PIPE
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        try:
            self.process = subprocess.Popen(command, **kwargs)
            if self.job and not self.win.AssignProcessToJobObject(self.job, int(self.process._handle)):
                error = ctypes.WinError(ctypes.get_last_error())
                self.process.kill()
                self.process.wait()
                raise error
            if self.job:
                self.process.stdin.write("1" if self.process.text_mode else b"1")
                self.process.stdin.close()
                self.process.stdin = None
        except BaseException:
            if hasattr(self, "process"):
                self.stop()
                for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
                    if pipe:
                        pipe.close()
            elif self.job:
                self.win.CloseHandle(self.job)
            raise

    def stop(self):
        if getattr(self, "stopped", False):
            return
        if self.job:
            try:
                if not self.win.TerminateJobObject(self.job, 1):
                    raise OSError("无法清理测试进程组")
            finally:
                self.win.CloseHandle(self.job)
                self.job = None
        elif os.name != "nt":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.process.poll() is None and os.name != 'nt':
            self.process.kill()
        self.process.wait(timeout=10)
        self.stopped = True


def run_managed(command, *, timeout, capture_output, **kwargs):
    """Use only with the runner's fixed, trusted commands."""
    if not capture_output:
        raise ValueError("test runner requires capture_output")
    group = ChildGroup(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, **kwargs)
    proc = group.process
    deadline = monotonic() + timeout
    try:
        while True:
            check_cancelled()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                stdout, stderr = proc.communicate(timeout=min(0.2, remaining))
                return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                if proc.poll() is not None:
                    # Parent has exited but a descendant still holds its pipe.
                    group.stop()
                    stdout, stderr = proc.communicate(timeout=2)
                    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
                continue
    finally:
        group.stop()
        try:
            proc.communicate(timeout=2)
        finally:
            proc.stdout.close()
            proc.stderr.close()
