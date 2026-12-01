"""Own and terminate a generated-code process and all its descendants."""

import os
import signal
import subprocess
import sys


class ProcessTree:
    def __init__(self, process):
        self.process = process
        self.job = None
        self._terminated = False
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]

        class IOCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", IOCounters),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            getattr(self.api, name).argtypes = args
            getattr(self.api, name).restype = result
        self.job = self.api.CreateJobObjectW(None, None)
        if not self.job:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.api.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not self.api.AssignProcessToJobObject(self.job, int(process._handle if hasattr(process, "_handle") else process.sentinel)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise

    def terminate(self):
        if os.name == "nt":
            if not self.job or self._terminated:
                return
            self._terminated = True
            if not self.api.TerminateJobObject(self.job, 1):
                import ctypes
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            if self._terminated:
                return
            self._terminated = True
            pid = getattr(self.process, "pid", None)
            if pid is None:
                return
            try:
                terminate_descendants(pid)
            except Exception:
                pass
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    self.process.kill()
                except OSError:
                    pass

    def close(self):
        if os.name == "nt":
            if self.job:
                self.api.CloseHandle(self.job)
                self.job = None
        else:
            if not self._terminated:
                self.terminate()


def _parent_map() -> dict[int, int]:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class ProcessEntry(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        kernel.Process32FirstW.restype = wintypes.BOOL
        kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        kernel.Process32NextW.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
        if snapshot is None or int(snapshot) == -1 or int(snapshot) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        mapping: dict[int, int] = {}
        try:
            found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while found:
                mapping[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            kernel.CloseHandle(snapshot)
        return mapping
    mapping = {}
    if os.path.isdir("/proc"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/status", encoding="utf-8") as handle:
                    lines = handle.readlines()
            except OSError:
                continue
            for line in lines:
                if line.startswith("PPid:"):
                    mapping[int(entry)] = int(line.split()[1])
                    break
        return mapping
    try:
        output = subprocess.check_output(
            ["ps", "-axo", "pid=,ppid="],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return mapping
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            mapping[int(parts[0])] = int(parts[1])
    return mapping


def descendant_pids(root: int) -> list[int]:
    """Return descendants of root, each process after its own descendants."""
    children: dict[int, list[int]] = {}
    for pid, parent in _parent_map().items():
        if pid != parent:
            children.setdefault(parent, []).append(pid)
    ordered: list[int] = []
    seen = {root}

    def visit(pid: int) -> None:
        for child in children.get(pid, []):
            if child in seen:
                continue
            seen.add(child)
            visit(child)
            ordered.append(child)

    visit(root)
    return ordered


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel = getattr(_kernel32, "api", None)
    if kernel is not None:
        return kernel
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.ExitProcess.argtypes = [wintypes.UINT]
    kernel.ExitProcess.restype = None
    _kernel32.api = kernel
    return kernel


def _force_kill(pid: int) -> None:
    if os.name == "nt":
        kernel = _kernel32()
        handle = kernel.OpenProcess(0x0001, False, pid)
        if not handle:
            return
        try:
            kernel.TerminateProcess(handle, 1)
        finally:
            kernel.CloseHandle(handle)
        return
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _hard_exit(code: int) -> None:
    if os.name == "nt":
        _kernel32().ExitProcess(code)
    os._exit(code)


def terminate_descendants(root: int) -> None:
    # A child can spawn while its parent is being terminated. Scan twice.
    for _ in range(2):
        pids = descendant_pids(root)
        if not pids:
            return
        for pid in pids:
            _force_kill(pid)


_stopping = False
_console_handler = None


def stop_experiment_processes() -> None:
    """End this experiment process and every process it started."""
    global _stopping
    first = not _stopping
    _stopping = True
    if first and os.name != "nt":
        try:
            sys.stderr.write("\nExperiment interrupted: terminating case processes.\n")
            sys.stderr.flush()
        except Exception:
            pass
    try:
        terminate_descendants(os.getpid())
    except Exception:
        pass
    _hard_exit(130)


def install_experiment_interrupt() -> None:
    """Catch Ctrl+C on the console thread.

    The main thread blocks inside case waits. Windows runs the Python SIGINT
    handler only on that thread, so the keypress never reaches it.
    """
    if os.name != "nt":
        return
    global _console_handler
    if _console_handler is not None:
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def _on_console_control(code):
        if int(code) not in (0, 1, 2):  # CTRL_C, CTRL_BREAK, CTRL_CLOSE
            return False
        try:
            stop_experiment_processes()
        finally:
            _hard_exit(130)
        return True

    callback = handler_type(_on_console_control)
    kernel.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, wintypes.BOOL]
    kernel.SetConsoleCtrlHandler.restype = wintypes.BOOL
    kernel.SetConsoleCtrlHandler(None, False)
    kernel.SetConsoleCtrlHandler.argtypes = [handler_type, wintypes.BOOL]
    if not kernel.SetConsoleCtrlHandler(callback, True):
        return
    _console_handler = callback
