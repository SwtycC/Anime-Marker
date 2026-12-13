"""播放与进度监控桥接。

职责：
1. 按 episode_id 播放本地视频（含可选的小黄鸭插帧，走 `core/launcher.py`）
2. 播放期间用 `core/monitor.py` 轮询 PotPlayer 窗口标题，解析进度
3. 进度达阈值时自动标记 Bangumi「看过」，并通知 QML 刷新

**QML 不能直接持有 QTimer / win32gui 资源**，因此这里做一层包装：
- `playEpisode()` 是**异步** Slot（真正的启动链在后台线程，见 `_LaunchWorker`）
- 进度通过 `progressChanged` 信号回传，QML 绑定进度条
- `watchedChanged` 通知详情页重绘集数列表


与旧版 `main_window._play_episode` 的行为保持一致：
找不到集数 → 发 failed；启动器失败 → 发 failed；成功则启动 monitor。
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
    """后台跑「起 LS → 起播放器 → 置前 → 全屏 → 发插帧键」这条启动链。

    **为什么必须放到后台线程**：

    `PlayerLauncher.play()` 看着只是 `Popen`（很快），但它**内部串了一串
    等待**，累计最坏十几秒：

        _start_ls           → time.sleep(ls_start_delay)      默认 5.0s
        play                → time.sleep(player_start_delay)  默认 1.0s
        _ensure_fullscreen  → 轮询等全屏                      最多 3.0s
        fullscreen_settle   → time.sleep(...)                 默认 3.0s

    而 `playEpisode` 是 QML 直接调的 Slot，**跑在 UI 线程上** —— 这段时间
    窗口完全冻结。用户此时去关掉小黄鸭），点击落在冻结的
    界面上，Windows 立刻判"未响应"。

    原注释写的"启动进程很快，不阻塞"只对第一个 `Popen` 成立，忽略了后面
    那串等待 —— 现按实际行为改正。

    **跨线程边界**：worker 里**只做启动与发键**（都是系统调用，不碰 Qt 对象、
    不碰数据库）；结果经 `QMetaObject.invokeMethod` 交回主线程的
    `_on_launch_finished` 处理（与 monitor 的 `_SyncRunnable` 同一套约定）。
    """

    def __init__(self, bridge: "PlayerBridge", episode_id: int,
                 file_path: str, launcher) -> None:
        super().__init__()
        self._bridge = bridge
        self._episode_id = int(episode_id)
        self._file_path = file_path
        self._launcher = launcher

    @Slot()
    def run(self) -> None:
        err = ""
        try:
            self._launcher.play(self._file_path)
        except LauncherError as e:
            err = str(e)
        except Exception as e:          # pragma: no cover - 防御性
            log.exception("启动播放器异常 episode_id=%s", self._episode_id)
            err = str(e)
        # 回主线程收尾。启动链要十几秒，期间用户可能已退出程序 —— 那时
        # bridge 的 C++ 对象已销毁，invokeMethod 会抛 RuntimeError，而子线程
        # 里没人接、直接刷屏。程序都要退了，静默返回即可。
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
    #: 整部看完 → 自动标记「看过」（参数 subject_id, 名称）。
    #: 转发自 ProgressMonitor.subject_completed，qml_app 连到
    #: LibraryBridge.reload() 刷新海报墙/在看页的状态标签。
    subjectCompleted = Signal(int, str)
    #: 播放结束、监控已停止（参数：**刚看过的条目的本地 id**，0 = 未知）。
    #:
    #: **为什么要带上 subject_id**：在看页的"已看 N / 共 M 集"
    #: 读的是 `max_watched_ep_index` 与 Bangumi 缓存 —— 本地观看记录变了，
    #: 那一行就该重算。只发一个无参信号，QML 侧也能整体重取，但带上 id
    #: 便于日志说明"刷的是哪一部"，也方便将来做"只刷这一行"的优化。
    playbackStopped = Signal(int)
    #: 达到阈值、按设置退出播放器后，请求把**主窗口**提到最前。
    #:
    #: 由 `QmlApp` 接住并操作真实窗口 —— `PlayerBridge` 不该认识 QML 窗口，
    #: 这样它也能被单独测试（发信号即可验证）。
    #:
    #: 参数是**触发时实际生效的阈值**（0~1，来自 `ProgressMonitor.threshold`
    #: 而不是现读配置）：两处日志（关播放器 / 提窗口）必须写同一个数，
    #: 否则用户改完阈值再看日志，会对不上到底按哪个值触发的。
    raiseRequested = Signal(float)

    def __init__(
        self,
        db: Database,
        config: Config,
        api: BangumiClient,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._api = api

        self._playing_episode_id = 0
        # 集名（episodes.title），**不是动漫名**（动漫名见下一条）。
        self._playing_title = ""
        # 动漫名：播放时查一次缓存（状态栏每次进度变化都读它，不能查库）。
        self._playing_subject_name = ""
        # 集号显示文本（"第 3 集" / "SP01"），同样播放时算好。
        self._playing_episode_label = ""
        # 所属条目的**本地 id**（0 = 未知），监控停止时告诉界面刷哪一部。
        self._playing_subject_id = 0
        self._progress = 0.0

        #: 启动链的后台线程池。`maxThreadCount=1`：播放是**互斥**动作 ——
        #: 连点两集会各发一次全屏键/插帧键互相打架（窗口乱切），串行执行
        #: 让第二次排队等第一次跑完。
        self._launch_pool = QThreadPool(self)
        self._launch_pool.setMaxThreadCount(1)

        self._monitor = ProgressMonitor(
            db=db,
            api=api,
            poll_interval=config.getint("monitor", "poll_interval", 3),
            trigger_threshold=config.getfloat("monitor", "trigger_threshold", 0.93),
            title_regex=config.get("monitor", "title_regex", ""),
            auto_upload=config.getbool("bangumi", "auto_upload", True),
            auto_complete=config.getbool(
                "bangumi", "auto_complete_watched", True),
            parent=self,
        )
        self._monitor.progress_changed.connect(self._on_progress)
        self._monitor.watched.connect(self._on_watched)
        self._monitor.threshold_reached.connect(self._on_threshold_reached)
        self._monitor.error.connect(self.failed)
        # 「自动完结」结果 → 状态栏提示 + 转发给 qml_app（刷状态标签）
        self._monitor.subject_completed.connect(self._on_subject_completed)
        # 播放结束（监控停止）→ 让在看页重算进度（见 playbackStopped 的说明）
        self._monitor.stopped.connect(self._on_monitor_stopped)

    def set_api(self, api: BangumiClient) -> None:
        """设置保存后重建 API 时调用。"""
        self._api = api
        self._monitor.api = api

    def apply_config(self) -> None:
        """设置保存后把监控参数同步给运行中的 monitor（无需重启）。

        `ProgressMonitor` 只在构造时读一次配置，不同步就会出现"勾了自动上传
        却仍只写本地"。`player.*` / `ls_path` 等启动参数不用同步 ——
        `playEpisode()` 每次播放都现读配置。
        """
        self._monitor.apply_config(
            poll_interval=self._config.getint("monitor", "poll_interval", 3),
            trigger_threshold=self._config.getfloat(
                "monitor", "trigger_threshold", 0.93),
            title_regex=self._config.get("monitor", "title_regex", ""),
            auto_upload=self._config.getbool("bangumi", "auto_upload", True),
            auto_complete=self._config.getbool(
                "bangumi", "auto_complete_watched", True),
        )

    # ---------- 状态属性 ----------
    @Property(int, notify=playingChanged)
    def playingEpisodeId(self) -> int:
        return self._playing_episode_id

    @Property(str, notify=playingChanged)
    def playingTitle(self) -> str:
        """当前播放的**集名**（不是动漫名，动漫名见 `playingSubjectName`）。"""
        return self._playing_title

    @Property(str, notify=playingChanged)
    def playingSubjectName(self) -> str:
        """当前播放所属的**动漫名**（中文名优先）。

        状态栏只有「播放中 93%」时看不出是哪部；名字在播放时查一次缓存，
        供每次进度变化读取（不能查库）。
        """
        return self._playing_subject_name

    @Property(str, notify=playingChanged)
    def playingEpisodeLabel(self) -> str:
        """集号显示文本：正片「第 N 集」，附加内容用 `ep_label`（SP01/OVA02…）。

        与详情页左列同规则（见 library._episode_to_dict 的 `label`），
        `3.0` → `第 3 集`，`12.5` 原样保留。
        """
        if not self._playing_episode_label:
            return ""
        return self._playing_episode_label

    @Property(bool, notify=playingChanged)
    def playing(self) -> bool:
        return self._playing_episode_id != 0

    @Property(float, notify=progressChanged)
    def progress(self) -> float:
        """当前播放进度 0~1。"""
        return self._progress

    # ---------- 动作 ----------
    @Slot(int, result=bool)
    def playEpisode(self, episode_id: int) -> bool:
        """开始播放指定集数（**异步**）。返回是否**已受理**，不是"已播上"。

        启动链在后台跑，无法同步给出结论：False 只表示"这一集找不到"这类
        立即失败，真正的结果由 `_on_launch_finished` 回传（失败发 `failed`）。
        异步的原因见 `_LaunchWorker`。
        """
        ep = self._find_episode(episode_id)
        if ep is None:
            self.failed.emit("未找到该集")
            return False

        # 路径与全屏快捷键**成对**读（见 core/player_profiles）：全屏键由
        # 播放器自己定义，配错的表现是"按了没反应、插帧一直不开"。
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
        # 立即给一次反馈：启动链要十几秒，界面上"什么都没发生"会被当成没点中
        self.message.emit("正在启动播放器…")
        self._launch_pool.start(_LaunchWorker(self, ep.id, ep.file_path, launcher))
        return True

    @Slot(str, int, int, str)
    def logNextEpisodeClick(self, subject_title: str, subject_id: int,
                            episode_id: int, hint: str) -> None:
        """记录「在看」页点的是哪一部的「下一集」，以及那一集播不播得了。

        绕到 Python 来记：QML 的 `console.log` 只进 stderr、不进日志文件，
        而排查"下一集播错集"需要和 `LibraryBridge._next_episode` 的记录对上。
        `episode_id == 0` 表示算不出可播的下一集，`hint` 是状态栏那句原因。
        """
        name = subject_title or "（未命名条目）"
        # 没入库的行 subject_id 是 0，这时不写「本地条目 0」（没意义，
        # 而且后面那句原因本来就写着「未入库」）
        who = f"（本地条目 {subject_id}）" if subject_id > 0 else ""
        if episode_id > 0:
            log.info("点击「下一集」：%s%s → episode_id=%s",
                     name, who, episode_id)
        else:
            log.info("点击「下一集」：%s%s → 无可播放的下一集：%s",
                     name, who, hint or "未给出原因")

    @Slot(int, str)
    def _on_launch_finished(self, episode_id: int, error: str) -> None:
        """启动链收尾（**主线程**执行，见 _LaunchWorker）。

        状态更新与开监控都放这里，启动失败时界面才不会显示成"正在播放"。
        """
        if error:
            log.warning("播放失败 episode_id=%s: %s", episode_id, error)
            self.failed.emit(error)
            return
        ep = self._db.get_episode(int(episode_id))
        if ep is None:
            # 启动期间该条被删/重扫换了 id：机器已经起来了，但没记录可跟
            log.warning("播放已启动，但 episode_id=%s 已不存在，无法跟踪进度",
                        episode_id)
            self.message.emit("播放器已启动（该集记录已失效，无法跟踪进度）")
            return

        self._playing_episode_id = ep.id
        self._playing_subject_id = int(ep.subject_id or 0)
        self._playing_title = ep.title or ""
        # 动漫名与集号标签在这里**算好缓存**（状态栏要不断读它们，
        # 不能每次都查库 / 走格式化）。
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
        """停止监控（不改播放器状态，仅停止轮询）。"""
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
        """退出时等待进行中的**启动链**线程（QmlApp.shutdown 调用）。

        不等就关库，随后 `_on_launch_finished` 会拿已关闭的连接查集数、刷异常。
        启动链最长十几秒，所以给上限、超时放弃。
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
        """手动标记某集为看过（仅本地，不推 Bangumi）。

        自动标记走 monitor；这里用于用户手动点勾的场景。
        """
        try:
            self._db.mark_watched(episode_id)
            self.watched.emit(episode_id)
            self.message.emit("已标记为看过")
        except Exception as e:
            log.exception("手动标记失败 episode_id=%s", episode_id)
            self.failed.emit(f"标记失败：{e}")
            return
        # ---- 「自动完结」检查 ----
        # 手动勾也可能是最后一集，与播放自动标记走同一入口；
        # `_find_episode` 是遍历，但只在手动点击时跑一次，可接受。
        ep = self._find_episode(episode_id)
        if ep is not None:
            self._monitor.maybe_complete_subject(ep.subject_id)

    @Slot("QVariantList")
    def recheckAutoComplete(self, subject_ids: list) -> None:
        """对这些条目重跑一次「整部看完 → 看过」的判定（本地条目 id 列表）。

        调用方只有「上传」补传成功后的钩子：`maybe_complete_subject` 要求
        "集都传上去了"才完结，补传成功正是放行时刻；没有这个第二次触发点，
        条目会一直卡在「在看」。判定口径只在 monitor 里，这里只转交。
        """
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
        """集号显示文本：附加内容用 `ep_label`，正片用「第 N 集」。

        与详情页左列同规则，`3.0` → `第 3 集`，`12.5` 原样保留。
        """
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

        Database 没有按 id 取集的方法，只能遍历；条目与集数都在几十量级，
        成本可接受，条目上万时应补一个主键查询。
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
        self._progress = float(progress)
        self.progressChanged.emit(episode_id, self._progress)

    def _on_watched(self, episode_id: int) -> None:
        self.watched.emit(episode_id)
        self.message.emit(f"已自动标记看过：{self._playing_title}")

    def _on_threshold_reached(self, episode_id: int) -> None:
        """到达阈值后的可选动作（设置页「达到阈值后：退出播放器」）。

        不放在 `_on_watched` 里：重看已看过的集时标记会去重、`watched`
        不发，但按设置仍应退出播放器。配置现读不缓存，改完立即生效。
        """
        if self._config.getbool("monitor", "exit_player_on_trigger", False):
            self._exit_player_and_raise()

    def _exit_player_and_raise(self) -> None:
        """关掉 PotPlayer，并请求把主窗口提到最前（达到阈值时调用）。

        找不到播放器窗口时仍然提窗口 —— 多半是用户已手动关掉，本就该回到前面。
        """
        # 阈值取 monitor 上**实际生效**的那个（`apply_config` 可能刚改过），
        # 不是现读配置 —— 否则日志里的数与判定用的数可能不是同一个。
        threshold = float(self._monitor.threshold)
        pct = f"{threshold * 100:g}%"
        hwnd = find_potplayer_hwnd()
        if hwnd is None:
            log.info("达到阈值（%s），但未找到 PotPlayer 窗口，跳过关闭播放器",
                     pct)
        else:
            try:
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
                log.info("达到阈值（%s），已请求关闭 PotPlayer（hwnd=%s）",
                         pct, hwnd)
            except Exception as e:      # pragma: no cover - 防御性
                log.warning("关闭 PotPlayer 失败（阈值 %s，hwnd=%s）：%s",
                            pct, hwnd, e)
        self.raiseRequested.emit(threshold)

    def _on_monitor_stopped(self) -> None:
        """播放结束（监控停止）→ 通知界面刷新该条目的进度。

        subject_id 用播放开始时缓存的 `_playing_subject_id`；0 表示拿不到，
        界面收到 0 时整体重取即可。
        """
        sid = int(self._playing_subject_id or 0)
        log.info("播放结束，通知界面刷新进度（subject_id=%s）", sid or "未知")
        self.playbackStopped.emit(sid)

    def _on_subject_completed(self, subject_id: int, name: str) -> None:
        """整部看完已自动标记「看过」→ 状态栏提示 + 转发信号。

        提示是必要的：自动动作不说一声，用户会以为"状态自己变了"。
        信号由 qml_app 接到 `LibraryBridge.reload()` 刷新状态标签。
        """
        self.subjectCompleted.emit(subject_id, name)
        self.message.emit("《%s》每集都已看过，已自动标记为「看过」" % name)
