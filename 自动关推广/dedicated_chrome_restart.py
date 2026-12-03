import ctypes
import json
import os
import socket
import subprocess
import time
from ctypes import wintypes
from pathlib import Path


PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0
ERROR_INVALID_PARAMETER = 87
CHROME_EXIT_TIMEOUT_MS = 5000
PORT_RELEASE_TIMEOUT_SECONDS = 5
CHROME_PROCESS_QUERY = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$processes = @(Get-CimInstance Win32_Process -Filter "Name = 'chrome.exe'" -OperationTimeoutSec 5 |
    Select-Object ProcessId, CommandLine)
ConvertTo-Json -InputObject $processes -Compress
"""


def _chrome_processes():
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / (
        "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", CHROME_PROCESS_QUERY],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return json.loads(result.stdout.decode("utf-8-sig"))
    except (subprocess.SubprocessError, OSError, ValueError):
        raise RuntimeError("无法读取 Chrome 进程信息") from None


def _windows_argv(command_line):
    split = ctypes.WinDLL("shell32").CommandLineToArgvW
    split.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = (wintypes.HLOCAL,)
    free.restype = wintypes.HLOCAL
    count = ctypes.c_int()
    argv = split(command_line, ctypes.byref(count))
    if not argv:
        raise RuntimeError("无法确认 Chrome 进程启动参数")
    try:
        return argv[:count.value]
    finally:
        free(ctypes.cast(argv, wintypes.HLOCAL))


def _profile_path(value):
    try:
        return os.path.normcase(str(Path(value).resolve()))
    except (OSError, RuntimeError, ValueError):
        raise RuntimeError("无法确认 Chrome 用户资料目录") from None


def _matching_browser_pid(port, profile):
    matches = []
    for process in _chrome_processes():
        command_line = process.get("CommandLine")
        if not command_line:
            continue
        switches = {}
        for argument in _windows_argv(command_line)[1:]:
            if argument == "--":
                break
            prefix = next((item for item in ("--", "-", "/") if argument.startswith(item)), "")
            if prefix:
                name, _, value = argument[len(prefix):].partition("=")
                switches.setdefault(name.lower(), []).append(value)
        if "type" in switches:
            continue
        ports = switches.get("remote-debugging-port", [])
        profile_arguments = switches.get("user-data-dir", [])
        profiles = [
            _profile_path(value) for value in profile_arguments
            if value and Path(value).is_absolute()
        ]
        if str(port) not in ports and profile not in profiles:
            continue
        if ports != [str(port)] or len(profile_arguments) != 1 or profiles != [profile]:
            raise RuntimeError("Chrome 进程的调试端口和用户资料目录未同时匹配")
        matches.append(process["ProcessId"])
    if len(matches) > 1:
        raise RuntimeError("有多个 Chrome 进程匹配该专用浏览器")
    return matches[0] if matches else None


def _stop_verified_process(pid, port, profile):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL

    handle = kernel.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
    if not handle:
        if ctypes.get_last_error() == ERROR_INVALID_PARAMETER:
            return
        raise RuntimeError("无法打开专用 Chrome 进程")
    try:
        # Recheck ownership with the handle held so a recycled PID cannot be terminated.
        current_pid = _matching_browser_pid(port, profile)
        if current_pid is None:
            return
        if current_pid != pid:
            raise RuntimeError("专用 Chrome 进程已更换")
        if not kernel.TerminateProcess(handle, 1):
            if kernel.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0:
                raise RuntimeError("无法结束专用 Chrome 进程")
        if kernel.WaitForSingleObject(handle, CHROME_EXIT_TIMEOUT_MS) != WAIT_OBJECT_0:
            raise RuntimeError("等待专用 Chrome 退出超时")
    finally:
        kernel.CloseHandle(handle)


def stop_dedicated_chrome(port: int, profile: Path) -> None:
    """Stop one matching browser and wait for its local debug port to be free."""
    if os.name != "nt":
        raise RuntimeError("自动重开专用 Chrome 当前适用于 Windows")
    profile = _profile_path(profile)
    pid = _matching_browser_pid(port, profile)
    if pid is not None:
        _stop_verified_process(pid, port, profile)

    deadline = time.monotonic() + PORT_RELEASE_TIMEOUT_SECONDS
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            # Winsock can take about two seconds to report a local refusal.
            with socket.create_connection(("127.0.0.1", port), timeout=min(3, remaining)):
                pass
        except ConnectionRefusedError:
            return
        except TimeoutError:
            continue
        except OSError:
            raise RuntimeError("无法确认专用 Chrome 调试端口已释放") from None
        time.sleep(0.2)
    raise RuntimeError("未能确认专用 Chrome 调试端口已释放")
