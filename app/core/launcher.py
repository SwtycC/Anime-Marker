"""播放器 + Lossless Scaling 启动器。

一次 play() 完成：起 LS（可选）→ 起 PotPlayer → **等播放器窗口就位并置前**
→ **全屏** → 发插帧快捷键。

小黄鸭的插帧快捷键只对**当前前台窗口**生效，所以必须"播放器已经在前台"之后再发。

小黄鸭的 `WGC` 捕获 API 抓的是
"这个窗口"，输出尺寸跟随**捕获那一刻的窗口尺寸**。PotPlayer 启动时窗口
尺寸会跳变（先以小窗口出现，之后才应用记住的尺寸），若在跳变过程中被
捕获，LS 就锁在错误的尺寸上 —— 表现为**画面缩小、四周一圈黑边**，
手动切一次屏幕（触发窗口尺寸变化）才会恢复正常。
"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Optional

import win32api
import win32con
import win32gui
import win32process

log = logging.getLogger(__name__)


class LauncherError(RuntimeError):
    pass


def _check_exists(path: str, label: str) -> None:
    if not path:
        raise LauncherError(f"{label} 路径未配置")
    if not Path(path).exists():
        raise LauncherError(f"{label} 不存在：{path}")


def _window_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """窗口矩形 (left, top, right, bottom)；失败返回 None。"""
    try:
        return win32gui.GetWindowRect(hwnd)
    except Exception:
        return None


def _window_desc(hwnd: int) -> str:
    """窗口的"类名 + 标题"描述，专供排查"键发给了谁"。

    排查焦点问题时，光看 hwnd 数字毫无意义 —— 必须知道那是哪个程序。
    """
    if not hwnd:
        return "<无>"
    try:
        cls = win32gui.GetClassName(hwnd)
        title = win32gui.GetWindowText(hwnd) or ""
        return f"{cls!r}({title[:40]!r})"
    except Exception:
        return f"<hwnd {hwnd}>"


def _hwnd_at_cursor() -> int:
    """鼠标指针下的窗口（`WindowFromPoint`）。

    比 `GetForegroundWindow()` 更能说明"用户看到的是谁在最上层"——
    全屏失败时打印它，能立刻区分"窗口没变"与"被别的窗口挡着"。
    """
    try:
        x, y = win32api.GetCursorPos()
        return win32gui.WindowFromPoint((x, y))
    except Exception:
        return 0


def _is_fullscreen(hwnd: int, tol: int = 2) -> bool:
    """窗口是否已铺满**它所在的那块显示器**。

    为什么不跟主屏比：多显示器下 PotPlayer 可能开在副屏上，跟主屏比会
    永远判为"没全屏"（然后反复发 Alt+Enter，反而在窗口/全屏之间来回切 ✗）。
    这里用 `MonitorFromWindow` 取窗口所在显示器的尺寸（含 work area 之外的
    任务栏区域 —— 全屏状态是覆盖任务栏的，所以不能拿 work area 比）。
    """
    rect = _window_rect(hwnd)
    if rect is None:
        return False
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    try:
        monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        info = win32api.GetMonitorInfo(monitor)
        mon_w = info["Monitor"][2] - info["Monitor"][0]
        mon_h = info["Monitor"][3] - info["Monitor"][1]
    except Exception:
        return False
    return w >= mon_w - tol and h >= mon_h - tol


class PlayerLauncher:
    def __init__(
        self,
        player_path: str,
        ls_path: str = "",
        enable_ls: bool = True,
        # 须与小黄鸭一致；别用 ctrl+alt+l（QQ 锁定键）。
        # **默认空串**：调用方没给就不发任何热键，不替用户按下他没设过的组合。
        ls_shortcut: str = "",
        # 该播放器自己的全屏键（见 core/player_profiles）。同样默认空串 ——
        # 空串时 `_ensure_fullscreen` 记一条 warning 并跳过全屏。
        fullscreen_shortcut: str = "",
        ls_start_delay: float = 5.0,
        player_start_delay: float = 1.0,
        fullscreen_settle: float = 3.0,
    ) -> None:
        self.player_path = player_path
        self.ls_path = ls_path
        self.enable_ls = enable_ls
        self.ls_shortcut = ls_shortcut
        self.fullscreen_shortcut = fullscreen_shortcut
        self.ls_start_delay = ls_start_delay
        self.player_start_delay = player_start_delay
        # 全屏成功后、发插帧键之前的**额外稳定等待**（秒）。
        #
        # `_ensure_fullscreen()` 的判据是"窗口
        # 矩形铺满显示器"，但 PotPlayer 达到这个尺寸后**可能还在切换渲染
        # 模式**（窗口模式 → 全屏模式）。此时紧接着发插帧键，小黄鸭虽然在
        # 那一刻抓到了窗口，但随后的渲染模式切换会让捕获失效"。
        self.fullscreen_settle = fullscreen_settle

    def play(self, video_path: str) -> subprocess.Popen:
        """启动 LS（可选） + PotPlayer，返回 PotPlayer 进程句柄。"""
        _check_exists(self.player_path, "PotPlayer")
        if not Path(video_path).exists():
            raise LauncherError(f"视频文件不存在：{video_path}")

        # 小黄鸭先起（它启动慢，且起来后不抢前台），但**快捷键留到最后发**
        if self.enable_ls and self.ls_path:
            self._start_ls()

        time.sleep(max(0.0, self.player_start_delay))
        proc = subprocess.Popen([self.player_path, video_path])
        log.info("PotPlayer 已启动 pid=%s file=%s", proc.pid, video_path)

        if self.enable_ls and self.ls_path:
            self._activate_ls(proc)

        return proc

    def _start_ls(self) -> None:
        """只启动小黄鸭并等它就绪 —— **不发快捷键**（此时还没有前台播放窗口）。"""
        _check_exists(self.ls_path, "Lossless Scaling")
        subprocess.Popen([self.ls_path])
        log.info("Lossless Scaling 已启动，等待 %ss 就绪", self.ls_start_delay)
        time.sleep(max(0.0, self.ls_start_delay))

    def _activate_ls(self, proc) -> None:
        """等播放器窗口就位 → 置前 → **全屏** → 发插帧快捷键。

        "全屏"这一步不可省：小黄鸭的 WGC 捕获按"捕获那一刻的窗口尺寸"锁定
        输出尺寸，窗口化时捕获到的就是那块小窗口，表现为画面缩小 + 四周黑边
        （详见模块 docstring）。
        """
        hwnd = self._wait_player_window(proc)
        if hwnd:
            self._focus_window(hwnd)
            if self._ensure_fullscreen(hwnd) and self.fullscreen_settle > 0:
                # 见 __init__ 里 fullscreen_settle 的说明：窗口矩形一到屏幕
                # 尺寸就返回还不够，PotPlayer 此时可能仍在切换渲染模式，
                # 紧接着发插帧键会让 LS 抓不住 -> 表现为"全屏后没有帧数"。
                time.sleep(self.fullscreen_settle)
                log.info("全屏后等待 %.2fs（等渲染模式切换完成）",
                         self.fullscreen_settle)
            elif win32gui.GetForegroundWindow() != hwnd:
                # 全屏失败且前台已经不在 PotPlayer 上（典型：小黄鸭弹出的
                # 浏览器抢了焦点）。这时再发插帧键只会落到别的窗口里，
                # 比如浏览器里触发全屏/搜索，干脆跳过。
                log.warning(
                    "PotPlayer 不在前台（当前=%s），跳过插帧快捷键，"
                    "避免误发给其它窗口",
                    _window_desc(win32gui.GetForegroundWindow()))
                return
        else:
            log.warning("未等到 PotPlayer 窗口，仍尝试发送插帧快捷键")
        self._send_shortcut()

    def _focus_window(self, hwnd: int) -> None:
        """把播放器置前**并确保它有键盘焦点**。

        Windows 限制"非前台进程不得抢焦点"，`SetForegroundWindow` 在被限制时
        **不报错、静默失败** —— 窗口可能被提到前面，但键盘焦点仍在别处。
        此时后续发的`Alt+Enter` / 插帧键全部打到别的窗口上。

        解法是标准的 `AttachThreadInput` 组合拳：把自己的输入线程附加到
        目标窗口所在线程，两者的输入队列合并后，`SetForegroundWindow`
        的限制就被绕过；设置完**必须立刻 detach**，否则会把自己的输入
        和对方绑死。
        """
        try:
            # 已在前台就不用折腾（重复 attach 无谓且有副作用）
            if win32gui.GetForegroundWindow() != hwnd:
                # 目标窗口若被最小化，先还原 —— 最小化的窗口拿不到焦点
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                self._force_foreground(hwnd)
            if win32gui.GetForegroundWindow() == hwnd:
                log.info("已将 PotPlayer 置前并取得焦点（hwnd=%s）", hwnd)
            else:
                # 拿不到也不阻断流程：后续按键可能落空，但至少插帧键仍会发
                log.warning("PotPlayer 未能取得前台焦点（hwnd=%s），"
                            "随后的全屏/插帧按键可能落空", hwnd)
        except Exception as e:
            log.warning("置前 PotPlayer 失败（快捷键可能落空）：%s", e)

    @staticmethod
    def _force_foreground(hwnd: int) -> None:
        """用 `AttachThreadInput` 绕过 Windows 的前台窗口限制。

        步骤（缺一不可）：
        1. 取**当前线程**与**目标窗口所属线程**的 id
        2. `AttachThreadInput(True)` 把两者输入队列合并 —— 合并后系统认为
           "是同一个线程在请求置前"，于是不再拦截
        3. `SetForegroundWindow` + `SetFocus`
        4. **务必** `AttachThreadInput(False)` 解除，否则两个线程的输入
           状态会一直纠缠（表现：输入法/快捷键行为诡异）

        任一步失败都尽量往下走，最终由调用方用 `GetForegroundWindow()`
        复核是否真的成功 —— 这里不抛异常，因为"置前失败"不该中断播放。
        """
        try:
            target_thread = win32process.GetWindowThreadProcessId(hwnd)[0]
            cur_thread = win32api.GetCurrentThreadId()
            attached = False
            if target_thread and target_thread != cur_thread:
                try:
                    win32process.AttachThreadInput(cur_thread, target_thread, True)
                    attached = True
                except Exception as e:
                    log.debug("附加输入线程失败（继续尝试直接置前）：%s", e)
            try:
                # Windows 只允许"最近一次输入"的进程调用 SetForegroundWindow，
                # 否则静默拒绝（不抛异常，只是没效果）。先敲一下 Alt 让本进程
                # 取得这个资格 —— 这是绕过前台锁定的通用做法。
                win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
                win32api.keybd_event(
                    win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            except Exception as e:
                log.debug("发送 Alt 以解除前台锁定失败：%s", e)
            try:
                win32gui.SetForegroundWindow(hwnd)
                win32gui.SetFocus(hwnd)
            finally:
                # 无论置前是否成功都要解除附加
                if attached:
                    try:
                        win32process.AttachThreadInput(
                            cur_thread, target_thread, False)
                    except Exception as e:
                        log.debug("解除输入线程附加失败：%s", e)
        except Exception as e:
            log.debug("强制置前失败：%s", e)

    #: 夺回前台的重试次数 / 每次间隔（秒）。
    #: 小黄鸭弹出的浏览器通常只在一瞬间抢到前台，多试几次基本能夺回来；
    #: 5 × 0.15s ≈ 0.75 秒，对播放启动几乎无感。
    FOCUS_RETRIES = 5
    FOCUS_RETRY_DELAY = 0.15

    def _ensure_foreground(self, hwnd: int) -> bool:
        """反复尝试把 `hwnd` 置前，直到它**真的**成为前台窗口。

        返回 True 才允许发按键 —— 单纯调用 `SetForegroundWindow` 不保证
        生效（系统可能拒绝），必须以 `GetForegroundWindow` 复核。
        """
        for i in range(self.FOCUS_RETRIES):
            if win32gui.GetForegroundWindow() == hwnd:
                return True
            log.info("前台不是 PotPlayer（当前=%s），第 %s/%s 次夺回焦点",
                     _window_desc(win32gui.GetForegroundWindow()),
                     i + 1, self.FOCUS_RETRIES)
            self._force_foreground(hwnd)
            time.sleep(self.FOCUS_RETRY_DELAY)
        return win32gui.GetForegroundWindow() == hwnd

    def _ensure_fullscreen(self, hwnd: int, wait: float = 3.0) -> bool:
        """按配置的全屏快捷键切换全屏，并**等窗口真的铺满屏幕**。

        小黄鸭的 WGC 捕获按"捕获那一刻的窗口尺寸"锁定输出尺寸 ——
          - 窗口化：画面缩小 + 四周黑边
          - 最大化：帧数极不稳定，甚至只有几帧
          - **真全屏（覆盖任务栏）**：帧数正常 ✓
        因此这一步不是"锦上添花"，而是 LS 出画的前提。

        返回值：是否确认进入全屏。调用方据此决定要不要提示用户 ——
        失败时**仍继续**发插帧键（半好过完全没有），但要让用户知道。
        """
        keys = [k.strip() for k in (self.fullscreen_shortcut or "").split("+")
                if k.strip()]
        if not keys:
            log.warning("未配置全屏快捷键，跳过全屏（WGC 下帧数可能异常）")
            return _is_fullscreen(hwnd)
        # 发键前**必须确认前台真的是 PotPlayer**。
        if not self._ensure_foreground(hwnd):
            log.warning(
                "发全屏键前前台被 %s 抢占，重试 %s 次仍未夺回，本次跳过"
                "全屏（避免按键落到错误窗口）——建议在设置页调大"
                "「小黄鸭启动延迟」，或在播放时不操作其它窗口",
                _window_desc(win32gui.GetForegroundWindow()),
                self.FOCUS_RETRIES)
            return False
        log.info("发送全屏键时的前台窗口：%s（目标 hwnd=%s）",
                 _window_desc(win32gui.GetForegroundWindow()), hwnd)
        self._send_keys(*keys)
        deadline = time.time() + max(0.0, wait)
        while time.time() < deadline:
            if _is_fullscreen(hwnd):
                log.info("PotPlayer 已全屏（hwnd=%s），准备发插帧快捷键", hwnd)
                return True
            time.sleep(0.1)
        # 没等到：可能是全屏动画慢 / 焦点没拿到（按键落空）/ 快捷键与
        # PotPlayer 不一致。不阻断流程，但必须让上层能提示用户。
        log.warning("等 PotPlayer 全屏超时（%.1fs）—— 当前窗口矩形=%s，"
                    "鼠标所在窗口=%s。请确认设置页「全屏快捷键」与 "
                    "PotPlayer 自身绑定的那一组一致",
                    wait, _window_rect(hwnd),
                    _window_desc(_hwnd_at_cursor()))
        return False

    def _send_shortcut(self) -> None:
        """发送配置里的插帧快捷键（须与小黄鸭中绑定的那组一致）。"""
        keys = [k.strip() for k in self.ls_shortcut.split("+") if k.strip()]
        if not keys:
            return
        self._send_keys(*keys)

    def _send_keys(self, *keys: str) -> None:
        """keyboard 优先，pyautogui 兜底。"""
        if not keys:
            return
        try:
            import keyboard
        except ImportError:
            pass                      # 没装 → 走 pyautogui
        else:
            try:
                keyboard.press_and_release("+".join(keys))
                log.info("已发送按键：%s", "+".join(keys))
                return
            except Exception as e:
                log.warning("keyboard 发送失败：%s，改用 pyautogui", e)
        try:
            import pyautogui
        except ImportError:
            log.error("未安装 pyautogui / keyboard，无法发送按键 —— "
                      "请执行：pip install pyautogui keyboard")
            return
        try:
            pyautogui.hotkey(*keys)
            log.info("已发送按键（pyautogui）：%s", "+".join(keys))
        except Exception as e:
            log.error("pyautogui 发送失败：%s", e)

    def _wait_player_window(self, proc, timeout: float = 8.0) -> Optional[int]:
        """轮询等待 PotPlayer 主窗口出现（最多 timeout 秒）。

        PotPlayer 从 Popen 到窗口可见通常要 1~3 秒，直接发快捷键会打空。
        播放器自己退出（poll() 非 None）时立即放弃等待。
        """
        from app.core.monitor import find_potplayer_hwnd   # 复用同一套窗口枚举
        deadline = time.time() + max(0.0, timeout)
        while time.time() < deadline:
            if proc is not None and proc.poll() is not None:
                return None
            hwnd = find_potplayer_hwnd()
            if hwnd:
                return hwnd
            time.sleep(0.3)
        return None
