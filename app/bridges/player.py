"""播放与进度监控桥接。

按 episode_id 异步启动本地播放（可选小黄鸭插帧），播放期间轮询 PotPlayer
进度，达到阈值时自动标记看过并通知 QML 刷新。

QML 不能直接持有 QTimer / win32gui 资源；启动链含多次等待（最坏十几秒），
故放在后台线程执行，结果经信号回到主线程。
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import (Q_ARG, QMetaObject, QObject, Property, QRunnable,
                            Qt, QThreadPool, Signal, Slot)

import win32con
import win32gui

from app.core.bangumi_api import BangumiClient
from app.core.config import Config
from app.core.database import Database, Episode
from app.core import player_profiles
from app.core.launcher import LauncherError, PlayerLauncher
from app.core.monitor import ProgressMonitor, find_potplayer_hwnd

log = logging.getLogger(__name__)


class _LaunchWorker(QRunnable):
    """在后台线程执行「起 LS → 起播放器 → 置前 → 全屏 → 发插帧键」的启动链。

    Launcher.play 内部含多次 sleep 与轮询，最坏十几秒；在 UI 线程执行会冻结窗口。
    worker 只做系统调用（不碰 Qt 对象与数据库），结果经 _on_launch_finished 回主线程。
    """

    def __init__(self, bridge: "PlayerBridge", episode_id: int,
                 file_path: str, launcher) -> None:
        """保存启动链所需参数。"""
        super().__init__()
        self._bridge = bridge
        self._episode_id = int(episode_id)
        self._file_path = file_path
        self._launcher = launcher

    @Slot()
    def run(self) -> None:
        """执行启动链，完成后把结果投递回主线程。"""
        err = ""
        try:
            self._launcher.play(self._file_path)
        except LauncherError as e:
            err = str(e)
        except Exception as e:          # pragma: no cover - 防御性
            log.exception("启动播放器异常 episode_id=%s", self._episode_id)
            err = str(e)
        # 回主线程收尾；启动链十几秒，期间程序可能已退出，bridge 已销毁会抛
        # RuntimeError，子线程里无人接会刷屏，静默忽略即可。
        try:
            QMetaObject.invokeMethod(
                self._bridge, "_on_launch_finished", Qt.QueuedConnection,
                Q_ARG(int, self._episode_id),
                Q_ARG(str, err))
        except RuntimeError:
            log.info("启动线程收尾时程序已退出，忽略（episode_id=%s）",
                     self._episode_id)


class PlayerBridge(QObject):
    """播放 + 监控控制器。"""

    # ---- 状态 ----
    playingChanged = Signal()
    progressChanged = Signal(int, float)      # episode_id, progress(0~1)
    watched = Signal(int)                     # episode_id（自动标记成功）
    message = Signal(str)                     # 状态栏文字
    failed = Signal(str)                      # 播放失败
    #: 整部看完自动标记「看过」（参数 subject_id, 名称），qml_app 接去刷新状态标签。
    subjectCompleted = Signal(int, str)
    #: 播放结束、监控已停止；参数为刚看过条目的本地 id（0 = 未知），界面据此重算该行进度。
    playbackStopped = Signal(int)
    #: 到达退出播放器进度并按设置退出后，请求把主窗口提到最前；参数为实际生效的退出进度（0~1）。
    raiseRequested = Signal(float)

    def __init__(
        self,
        db: Database,
        config: Config,
        api: BangumiClient,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化桥接并连接 ProgressMonitor 信号。"""
        super().__init__(parent)
        self._db = db
        self._config = config
        self._api = api

        self._playing_episode_id = 0
        # 集名，不是动漫名（动漫名见下一条）。
        self._playing_title = ""
        # 动漫名：播放时查一次缓存，状态栏每次进度变化都读它。
        self._playing_subject_name = ""
        # 集号显示文本（"第 3 集" / "SP01"），同样播放时算好。
        self._playing_episode_label = ""
        # 所属条目的本地 id（0 = 未知），监控停止时告诉界面刷哪一部。
        self._playing_subject_id = 0
        self._progress = 0.0

        # 启动链线程池；maxThreadCount=1 使播放串行：连点两集会让全屏键/插帧键互相打架。
        self._launch_pool = QThreadPool(self)
        self._launch_pool.setMaxThreadCount(1)

        self._monitor = ProgressMonitor(
            db=db,
            api=api,
            poll_interval=config.getint("monitor", "poll_interval", 3),
            mark_progress=config.getfloat(
                "monitor", "mark_progress", 0.9),
            exit_player_progress=config.getfloat(
                "monitor", "exit_player_progress", 0.94),
            title_regex=config.get("monitor", "title_regex", ""),
            auto_upload=config.getbool("bangumi", "auto_upload", True),
            auto_complete=config.getbool(
                "bangumi", "auto_complete_watched", True),
            parent=self,
        )
        self._monitor.progress_changed.connect(self._on_progress)
        self._monitor.watched.connect(self._on_watched)
        self._monitor.exit_reached.connect(self._on_exit_reached)
        self._monitor.error.connect(self.failed)
        # 自动完结结果 → 状态栏提示并转发给 qml_app。
        self._monitor.subject_completed.connect(self._on_subject_completed)
        # 播放结束 → 让在看页重算进度（见 playbackStopped）。
        self._monitor.stopped.connect(self._on_monitor_stopped)

    def set_api(self, api: BangumiClient) -> None:
        """设置保存后重建 API 时调用。"""
        self._api = api
        self._monitor.api = api

    def apply_config(self) -> None:
        """把监控参数同步给运行中的 monitor（无需重启）。

        ProgressMonitor 只在构造时读一次配置，不同步会出现勾了自动上传却仍只写本地；
        启动参数不用同步，playEpisode 每次播放都现读配置。
        """
        self._monitor.apply_config(
            poll_interval=self._config.getint("monitor", "poll_interval", 3),
            mark_progress=self._config.getfloat(
                "monitor", "mark_progress", 0.9),
            exit_player_progress=self._config.getfloat(
                "monitor", "exit_player_progress", 0.94),
            title_regex=self._config.get("monitor", "title_regex", ""),
            auto_upload=self._config.getbool("bangumi", "auto_upload", True),
            auto_complete=self._config.getbool(
                "bangumi", "auto_complete_watched", True),
        )

    # ---------- 状态属性 ----------
    @Property(int, notify=playingChanged)
    def playingEpisodeId(self) -> int:
        """当前播放的 episode_id（0 = 未播放）。"""
        return self._playing_episode_id

    @Property(str, notify=playingChanged)
    def playingTitle(self) -> str:
        """返回当前播放的集名（非动漫名）。"""
        return self._playing_title

    @Property(str, notify=playingChanged)
    def playingSubjectName(self) -> str:
        """返回当前播放所属的动漫名（中文名优先，播放时缓存）。"""
        return self._playing_subject_name

    @Property(str, notify=playingChanged)
    def playingEpisodeLabel(self) -> str:
        """返回集号显示文本：附加内容用 ep_label，正片为「第 N 集」。"""
        if not self._playing_episode_label:
            return ""
        return self._playing_episode_label

    @Property(bool, notify=playingChanged)
    def playing(self) -> bool:
        """是否正在播放。"""
        return self._playing_episode_id != 0

    @Property(float, notify=progressChanged)
    def progress(self) -> float:
        """当前播放进度 0~1。"""
        return self._progress

    # ---------- 动作 ----------
    @Slot(int, result=bool)
    def playEpisode(self, episode_id: int) -> bool:
        """异步开始播放指定集数，返回是否已受理。

        启动链在后台跑，False 仅表示立即失败（如找不到该集）；
        真正结果经 _on_launch_finished 回传，失败时发 failed。
        """
        ep = self._find_episode(episode_id)
        if ep is None:
            self.failed.emit("未找到该集")
            return False

        # 路径与全屏快捷键成对读取（见 core/player_profiles），配错会导致全屏键无效、插帧不开。
        player_path, fullscreen_shortcut = player_profiles.resolve(self._config)
        launcher = PlayerLauncher(
            player_path=player_path,
            ls_path=self._config.get("general", "ls_path", ""),
            enable_ls=self._config.getbool("launcher", "enable_ls", True),
            ls_shortcut=self._config.get("launcher", "ls_shortcut", "ctrl+alt+p"),
            fullscreen_shortcut=fullscreen_shortcut,
            fullscreen_settle=self._config.getfloat(
                "launcher", "fullscreen_settle", 3.0),
            ls_start_delay=self._config.getfloat("launcher", "ls_start_delay", 5.0),
            player_start_delay=self._config.getfloat(
                "launcher", "player_start_delay", 1.0),
        )
        # 启动链要十几秒，先给一次反馈，避免界面毫无动静被当成没点中。
        self.message.emit("正在启动播放器…")
        self._launch_pool.start(_LaunchWorker(self, ep.id, ep.file_path, launcher))
        return True

    @Slot(str, int, int, str)
    def logNextEpisodeClick(self, subject_title: str, subject_id: int,
                            episode_id: int, hint: str) -> None:
        """记录「在看」页点击「下一集」的日志。

        QML 的 console.log 不进日志文件；episode_id == 0 表示无可播放的下一集，
        hint 为状态栏给出的原因。
        """
        name = subject_title or "（未命名条目）"
        # subject_id 为 0（未入库）时不写「本地条目 0」。
        who = f"（本地条目 {subject_id}）" if subject_id > 0 else ""
        if episode_id > 0:
            log.info("点击「下一集」：%s%s → episode_id=%s",
                     name, who, episode_id)
        else:
            log.info("点击「下一集」：%s%s → 无可播放的下一集：%s",
                     name, who, hint or "未给出原因")

    @Slot(int, str)
    def _on_launch_finished(self, episode_id: int, error: str) -> None:
        """在主线程收尾启动链：更新状态并启动监控；启动失败时不显示为正在播放。"""
        if error:
            log.warning("播放失败 episode_id=%s: %s", episode_id, error)
            self.failed.emit(error)
            return
        ep = self._db.get_episode(int(episode_id))
        if ep is None:
            # 启动期间该集被删或重扫换了 id：播放器已起但无法跟踪进度。
            log.warning("播放已启动，但 episode_id=%s 已不存在，无法跟踪进度",
                        episode_id)
            self.message.emit("播放器已启动（该集记录已失效，无法跟踪进度）")
            return

        self._playing_episode_id = ep.id
        self._playing_subject_id = int(ep.subject_id or 0)
        self._playing_title = ep.title or ""
        # 动漫名与集号标签在播放时算好缓存，状态栏会频繁读取。
        self._playing_subject_name = self._resolve_subject_name(ep.subject_id)
        self._playing_episode_label = self._format_episode_label(ep)
        self._progress = 0.0
        self.playingChanged.emit()
        self._monitor.start(ep)
        self.message.emit(
            f"正在播放：{self._playing_subject_name} "
            f"{self._playing_episode_label} {self._playing_title}".strip())
        log.info("开始播放 episode_id=%s file=%s", ep.id, ep.file_path)

    @Slot()
    def stop(self) -> None:
        """停止监控并清空播放状态（不操作播放器）。"""
        self._monitor.stop()
        self._playing_episode_id = 0
        self._playing_subject_id = 0
        self._playing_title = ""
        self._playing_subject_name = ""
        self._playing_episode_label = ""
        self.playingChanged.emit()

    def wait_pending_sync(self, ms: int = 3000) -> None:
        """退出时等待后台的 Bangumi 同步线程（见 ProgressMonitor 同名方法）。"""
        self._monitor.wait_pending_sync(ms)

    def wait_launch_workers(self, ms: int = 3000) -> None:
        """退出时等待进行中的启动链线程（QmlApp.shutdown 调用）。

        不等就关库，_on_launch_finished 会拿已关闭的连接查集数；启动链最长十几秒，超时放弃。
        """
        try:
            if self._launch_pool is not None and \
                    self._launch_pool.activeThreadCount() > 0:
                log.info("等待 %s 个启动线程结束…",
                         self._launch_pool.activeThreadCount())
                self._launch_pool.waitForDone(ms)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("等待启动线程失败：%s", e)

    @Slot(int)
    def markWatched(self, episode_id: int) -> None:
        """手动标记某集为看过（仅本地，不推 Bangumi）。"""
        try:
            self._db.mark_watched(episode_id)
            self.watched.emit(episode_id)
            self.message.emit("已标记为看过")
        except Exception as e:
            log.exception("手动标记失败 episode_id=%s", episode_id)
            self.failed.emit(f"标记失败：{e}")
            return
        # 手动勾也可能是最后一集，与自动标记走同一入口；_find_episode 只在点击时跑一次。
        ep = self._find_episode(episode_id)
        if ep is not None:
            self._monitor.maybe_complete_subject(ep.subject_id)

    @Slot("QVariantList")
    def recheckAutoComplete(self, subject_ids: list) -> None:
        """对给定条目重跑「整部看完 → 看过」判定。

        Args:
            subject_ids: 本地条目 id 列表，仅「上传」补传成功后调用。
        """
        # maybe_complete_subject 要求集都已上传才完结，补传成功是第二次触发点。
        for sid in subject_ids or []:
            try:
                self._monitor.maybe_complete_subject(int(sid))
            except Exception as e:      # pragma: no cover - 防御性
                log.exception("回查「自动完结」失败 subject_id=%s: %s", sid, e)

    # ---------- 内部 ----------
    def _resolve_subject_name(self, subject_id: int) -> str:
        """查该集所属动漫的显示名（中文名优先，退回原名）；查不到返回空串。"""
        try:
            s = self._db.get_subject(int(subject_id))
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取条目名失败 subject_id=%s: %s", subject_id, e)
            return ""
        if s is None:
            return ""
        return (s.name_cn or s.name or "").strip()

    @staticmethod
    def _format_episode_label(ep: Episode) -> str:
        """返回集号显示文本：附加内容用 ep_label，正片为「第 N 集」。"""
        label = (getattr(ep, "ep_label", "") or "").strip()
        if label:
            return label
        idx = ep.ep_index
        if idx is None:
            return ""
        try:
            f = float(idx)
        except (TypeError, ValueError):
            return ""
        if f <= 0:
            return ""
        return "第 %s 集" % (int(f) if f == int(f) else f)

    def _find_episode(self, episode_id: int) -> Optional[Episode]:
        """按 episode_id 反查集数记录。

        Database 无按 id 取集的方法，只能遍历；条目上万时应改为按主键查询。
        """
        try:
            for s in self._db.list_subjects():
                for e in self._db.list_episodes(s.id):
                    if e.id == episode_id:
                        return e
        except Exception as e:
            log.exception("查找集数失败 episode_id=%s: %s", episode_id, e)
        return None

    def _on_progress(self, episode_id: int, progress: float) -> None:
        """更新进度缓存并发出 progressChanged。"""
        self._progress = float(progress)
        self.progressChanged.emit(episode_id, self._progress)

    def _on_watched(self, episode_id: int) -> None:
        """转发自动标记事件并在状态栏提示。"""
        self.watched.emit(episode_id)
        self.message.emit(f"已自动标记看过：{self._playing_title}")

    def _on_exit_reached(self, episode_id: int) -> None:
        """到达退出播放器进度后按设置退出播放器。

        不放在 _on_watched：重看已看过的集 watched 不发，但仍应退出；配置现读不缓存。
        """
        if self._config.getbool("monitor", "exit_player_enabled", False):
            self._exit_player_and_raise()

    def _exit_player_and_raise(self) -> None:
        """关闭 PotPlayer 并请求把主窗口提到最前；找不到播放器时仍提窗口。"""
        # 取 monitor 上实际生效的进度（apply_config 可能刚改过），保证日志与判定一致。
        progress = float(self._monitor.exit_progress)
        pct = f"{progress * 100:g}%"
        hwnd = find_potplayer_hwnd()
        if hwnd is None:
            log.info("达到退出播放器进度（%s），但未找到 PotPlayer 窗口，跳过关闭播放器",
                     pct)
        else:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                log.info("达到退出播放器进度（%s），已请求关闭 PotPlayer（hwnd=%s）",
                         pct, hwnd)
            except Exception as e:      # pragma: no cover - 防御性
                log.warning("关闭 PotPlayer 失败（退出进度 %s，hwnd=%s）：%s",
                            pct, hwnd, e)
        self.raiseRequested.emit(progress)

    def _on_monitor_stopped(self) -> None:
        """通知界面刷新刚看完条目的进度（subject_id=0 表示未知）。"""
        sid = int(self._playing_subject_id or 0)
        log.info("播放结束，通知界面刷新进度（subject_id=%s）", sid or "未知")
        self.playbackStopped.emit(sid)

    def _on_subject_completed(self, subject_id: int, name: str) -> None:
        """转发自动完结信号并在状态栏提示（自动动作需要告知用户）。"""
        self.subjectCompleted.emit(subject_id, name)
        self.message.emit("《%s》每集都已看过，已自动标记为「看过」" % name)
