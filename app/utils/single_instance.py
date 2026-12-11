"""单实例锁：第二次启动时按设置聚焦或放行，而不是无条件再开一份。

检查放在 main() 导入 PySide6 / 业务模块之前：第二个实例只需 ctypes +
读配置即可决定去留，否则要白付一次完整冷启动。互斥体随进程退出自动
释放。

`[ui] relaunch_behavior`（设置页「重复打开」）：
- `focus`（默认）：把已有主窗口提到最上方；第一份尚未可见时最多等
  `FOCUS_WAIT_SECONDS` 秒。
- `second`：放行，再启动一份完整实例（共用 data/ 与 SQLite，RSS /
  监控会各跑一份，非必要不建议常用）。
"""

from __future__ import annotations

import configparser
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time
from pathlib import Path
from typing import Optional

from app.utils.paths import config_path, is_frozen

#: 互斥体名（`Local\` = 当前登录会话）。
#:
#: **开发态加 `.Dev` 后缀**：否则源码运行与安装版共用同一个互斥体 ——
#: 开着安装版时再启动开发版，会被判成"重复打开"，把安装版窗口提到最前
#: 后自己直接退出，开发时根本没法两个一起跑。
#:
#: 打包态必须保持原值（不带后缀），否则已安装的旧版本认不出新实例，
#: 会出现两份同时运行。
_BASE_MUTEX_NAME = "Local\\AnimeMarker.SingleInstance"
MUTEX_NAME = _BASE_MUTEX_NAME if is_frozen() else _BASE_MUTEX_NAME + ".Dev"

#: 主窗口标题（Main.qml 的 `title`；改标题时这里必须同步）
WINDOW_TITLE = "Anime Marker"

#: `[ui] relaunch_behavior` 的合法值（旧的 `notify` / `silent` 已移除，
#: 按非法值回退到 focus）
BEHAVIOR_FOCUS = "focus"
BEHAVIOR_SECOND = "second"
DEFAULT_BEHAVIOR = BEHAVIOR_FOCUS
VALID_BEHAVIORS = {BEHAVIOR_FOCUS, BEHAVIOR_SECOND}

#: focus 模式下等待第一份实例主窗口出现的上限（冷启动约 3~6 秒）
FOCUS_WAIT_SECONDS = 10.0

#: 探针/开发用：设为 1 时跳过单实例检查（见模块说明）
ENV_ALLOW_MULTI = "ANIME_MARKER_ALLOW_MULTI"

_ERROR_ALREADY_EXISTS = 183
_SW_RESTORE = 9
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_FLASHW_ALL = 0x00000003
_FLASHW_TIMERNOFG = 0x0000000C

_IS_WINDOWS = sys.platform == "win32"

# 进程生命周期内一直持有：句柄一关，互斥体就没了
_mutex_handle = None

if _IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    # LPSECURITY_ATTRIBUTES 在 ctypes.wintypes 里没有定义；传 NULL 即可
    _kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    _kernel32.CreateMutexW.restype = wt.HANDLE

    # 用于判断"那个窗口是不是同一个 exe 开的"（见 _same_exe）
    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    _kernel32.CloseHandle.restype = wt.BOOL

    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [
        wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wt.BOOL
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetForegroundWindow.restype = wt.BOOL
    # 先提到 z 序最上方，再抢前台；SetForegroundWindow 被拒绝时至少窗口已置顶
    _user32.BringWindowToTop.argtypes = [wt.HWND]
    _user32.BringWindowToTop.restype = wt.BOOL

    class _FLASHWINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("hwnd", wt.HWND),
            ("dwFlags", wt.DWORD),
            ("uCount", wt.UINT),
            ("dwTimeout", wt.DWORD),
        ]

    _user32.FlashWindowEx.argtypes = [ctypes.POINTER(_FLASHWINFO)]
    _user32.FlashWindowEx.restype = wt.BOOL

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
    _user32.EnumWindows.restype = wt.BOOL


def read_behavior(path: Optional[Path] = None) -> str:
    """读 `[ui] relaunch_behavior`；缺失/非法时回退 `focus`。

    用 `interpolation=None`：配置文件里其它节可能有 `%`（路径、URL），
    默认的插值解析会在读取时把它们当占位符。只取我们这一项也一样要防。

    第二个实例读的是**磁盘上的配置**，不是第一份进程的内存配置 ——
    所以设置页点「保存」之后，下一次重复打开立即生效，不需要重启。
    """
    target = Path(path) if path is not None else config_path()
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(target, encoding="utf-8")
        value = (parser.get("ui", "relaunch_behavior",
                            fallback=DEFAULT_BEHAVIOR) or "").strip().lower()
    except (OSError, configparser.Error):
        return DEFAULT_BEHAVIOR
    return value if value in VALID_BEHAVIORS else DEFAULT_BEHAVIOR


def _same_exe(pid: int) -> bool:
    """该 pid 的映像路径是否与本进程相同。
    """
    handle = _kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wt.DWORD(len(buf))
        if not _kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)):
            return False
        return os.path.normcase(buf.value) == os.path.normcase(sys.executable)
    except OSError:                 # pragma: no cover - 防御性
        return False
    finally:
        _kernel32.CloseHandle(handle)


def _find_visible_main_window() -> Optional[int]:
    """找另一进程里可见、标题为 `Anime Marker` 的顶层窗口。"""
    found: list[int] = []

    def _callback(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        if buf.value != WINDOW_TITLE:
            return True
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if (pid.value and pid.value != os.getpid()
                and _same_exe(pid.value)):
            found.append(int(hwnd))
            return False
        return True

    _user32.EnumWindows(_WNDENUMPROC(_callback), 0)
    return found[0] if found else None


def _flash_window(hwnd: int) -> None:
    info = _FLASHWINFO()
    info.cbSize = ctypes.sizeof(_FLASHWINFO)
    info.hwnd = hwnd
    info.dwFlags = _FLASHW_ALL | _FLASHW_TIMERNOFG
    info.uCount = 3
    info.dwTimeout = 0
    try:
        _user32.FlashWindowEx(ctypes.byref(info))
    except OSError:                 # pragma: no cover - 防御性
        pass


def focus_existing_window(
        timeout: float = FOCUS_WAIT_SECONDS) -> bool:
    """把已有主窗口恢复到前台。

    第一份实例可能还在 `engine.load()`（窗口 `visible: false`），这时
    `EnumWindows` 找不到它；最多等 `timeout` 秒，避免第二次启动反而把
    一个还没画好的空窗口提前显示出来。
    """
    if not _IS_WINDOWS:
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    hwnd = None
    while True:
        hwnd = _find_visible_main_window()
        if hwnd is not None:
            break
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)

    try:
        _user32.ShowWindow(hwnd, _SW_RESTORE)
        _user32.BringWindowToTop(hwnd)
        if not _user32.SetForegroundWindow(hwnd):
            # 前台权限被系统拒绝时（例如第一份不是最近获得输入的那个进程），
            # 退而闪任务栏图标，至少让用户看见它在哪。
            _flash_window(hwnd)
        return True
    except OSError:                 # pragma: no cover - 防御性
        return False


def acquire_single_instance() -> bool:
    """判断当前进程是否可以继续启动。

    返回 True：没有其它实例，或者配置为 `second`（允许再开一份）。
    返回 False：已有实例且配置为 `focus`，已把它恢复到最上方，调用方应退出。

    创建互斥体失败时**不阻止启动**：宁可多开一份，也不要因为系统限制
    让用户打不开软件。
    """
    global _mutex_handle

    if not _IS_WINDOWS:
        return True
    if os.environ.get(ENV_ALLOW_MULTI) == "1":
        return True

    handle = _kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return True
    _mutex_handle = handle

    if ctypes.get_last_error() != _ERROR_ALREADY_EXISTS:
        return True

    behavior = read_behavior()
    if behavior == BEHAVIOR_SECOND:
        # 用户明确要求再开一份：放行，继续正常启动
        return True
    # 默认 focus：已有实例 → 提到最上方，本进程退出
    focus_existing_window()
    return False
