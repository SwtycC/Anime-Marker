"""PotPlayer 进度监控器。

- QTimer 定时轮询 **PotPlayer 原生接口**（WM_USER 消息）拿播放位置
- 解析进度 → 落库 → 达阈值自动标记（**先写本地，再推 Bangumi**）
- 内存标志位 + 数据库 watched 字段双重防重复
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from PySide6.QtCore import (Q_ARG, QMetaObject, QObject, QRunnable, Qt,
                            QThreadPool, QTimer, Signal, Slot)

import win32con
import win32gui

from app.core.bangumi_api import BangumiAuthError, BangumiClient, BangumiError
from app.core.database import Database, Episode
from app.utils.title_parser import parse_progress

log = logging.getLogger(__name__)

# PotPlayer 的播放信息接口：`SendMessage(hwnd, WM_USER, <常量>, 0)`
#
# 参考：https://deepwiki.com/kavinthangavel/media-player-scrobbler-for-simkl/2.3-media-player-integrations
PPM_GET_TOTAL_TIME_MS = 0x5002
PPM_GET_PLAYBACK_TIME_MS = 0x5004


def find_potplayer_hwnd() -> Optional[int]:
    """枚举桌面窗口，找到 PotPlayer 主窗口句柄。"""
    result: list[int] = []

    def _enum(hwnd: int, _) -> bool:
        if win32gui.IsWindowVisible(hwnd):
            cls = win32gui.GetClassName(hwnd)
            title = win32gui.GetWindowText(hwnd)
            if "PotPlayer" in cls or "PotPlayer" in title:
                result.append(hwnd)
        return True

    win32gui.EnumWindows(_enum, None)
    return result[0] if result else None


def get_window_title(hwnd: int) -> str:
    try:
        return win32gui.GetWindowText(hwnd)
    except Exception:
        return ""


def query_playback(hwnd: int) -> Optional[tuple[int, int]]:
    """问 PotPlayer 要 (当前位置ms, 总时长ms)；接口不可用时返回 None。

    走 WM_USER 消息，不需要任何播放器设置；0 / 负数视为不支持，调用方回退标题解析。
    """
    try:
        total = win32gui.SendMessage(hwnd, win32con.WM_USER,
                                     PPM_GET_TOTAL_TIME_MS, 0)
        pos = win32gui.SendMessage(hwnd, win32con.WM_USER,
                                   PPM_GET_PLAYBACK_TIME_MS, 0)
    except Exception as e:      # pragma: no cover - 防御性
        log.debug("查询 PotPlayer 播放位置失败: %s", e)
        return None
    if total and pos is not None and int(total) > 0 and int(pos) >= 0:
        return int(pos), int(total)
    return None


class _SyncRunnable(QRunnable):
    """后台把「看完了一集」同步到 Bangumi，避免阻塞 UI 线程。

    **为什么必须独立成线程**（实测：程序"未响应"）：调它的地方在
    `_tick()` 的调用链上，而 `_tick` 由 QTimer 在 UI 线程驱动；
    `mark_episode_watched` 带 `Retry(total=3, connect=3)` + `timeout=10s`，
    网络不通时最坏阻塞 **30+ 秒**，期间界面完全冻结、连关播放器都卡住。

    **跨线程只做网络、不碰数据库**：`Database` 的所有访问都在主线程
    （见 database 的 `_cursor` 全局锁说明），worker 里调 SQL 会引入锁竞争。
    所以本类只负责 POST，结果（成功/失败）交回主线程由
    `ProgressMonitor._on_sync_finished` 处理落库。

    用 `QMetaObject.invokeMethod` 而不是直接调用回调：QRunnable 跑在池线程，
    直接改 Qt 对象属性/发信号可能跨线程访问，交给主线程的事件循环最稳。
    """

    def __init__(self, monitor: "ProgressMonitor", ep: Episode,
                 subject) -> None:
        super().__init__()
        self._monitor = monitor
        self._ep = ep
        self._subject = subject

    @Slot()
    def run(self) -> None:
        err = ""
        # Token 被拒与"网络抖了一下"要分开报（见 _on_sync_finished）：
        # 前者重试一万次也一样，得让用户去换 Token
        auth = False
        try:
            self._monitor.api.mark_episode_watched(
                self._subject.bangumi_id, self._ep.bangumi_ep_id)
        except BangumiAuthError as e:
            err = str(e)
            auth = True
        except BangumiError as e:
            err = str(e)
        except Exception as e:          # pragma: no cover - 防御性
            log.exception("同步到 Bangumi 异常 episode_id=%s", self._ep.id)
            err = str(e)
        # 回主线程收尾（写库 + 提示）
        QMetaObject.invokeMethod(
            self._monitor, "_on_sync_finished", Qt.QueuedConnection,
            Q_ARG(int, self._ep.id),
            Q_ARG(int, int(self._subject.bangumi_id)),
            Q_ARG(str, self._subject.name_cn or self._subject.name or ""),
            Q_ARG(str, err),
            Q_ARG(bool, auth))


class _CompleteRunnable(QRunnable):
    """后台把「整部看完」同步到 Bangumi 的条目收藏状态（type=2 看过）。

    线程与边界约定与 `_SyncRunnable` 完全一致（同一段踩坑史）：
    只做网络 POST、不碰数据库，结果经 `QMetaObject.invokeMethod`
    交回主线程的 `_on_complete_finished` 落日志/提示。
    """

    def __init__(self, monitor: "ProgressMonitor", subject_id: int,
                 bangumi_id: int, name: str) -> None:
        super().__init__()
        self._monitor = monitor
        self._subject_id = subject_id
        self._bangumi_id = bangumi_id
        self._name = name

    @Slot()
    def run(self) -> None:
        err = ""
        try:
            # type=2 =「看过」（1想看 2看过 3在看 4搁置 5抛弃，
            # 与 subjects.collect_type 同一套值）
            self._monitor.api.set_collection_type(self._bangumi_id, 2)
        except Exception as e:          # pragma: no cover - 防御性
            log.exception("同步「看过」到 Bangumi 异常 subject_id=%s",
                          self._subject_id)
            err = str(e)
        QMetaObject.invokeMethod(
            self._monitor, "_on_complete_finished", Qt.QueuedConnection,
            Q_ARG(int, self._subject_id),
            Q_ARG(str, self._name),
            Q_ARG(str, err))


class ProgressMonitor(QObject):
    """QTimer 驱动的进度监控器。"""

    progress_changed = Signal(int, float)   # episode_id, progress
    watched = Signal(int)                   # episode_id
    #: 进度到达阈值（**不论该集此前是否已标过看过**）。
    #: 「到达阈值后关播放器」这类动作挂这里，不能挂在 `watched` 上 ——
    #: 重看已看过的集时标记会去重，但到达阈值的事实仍成立。
    threshold_reached = Signal(int)         # episode_id
    error = Signal(str)
    #: 整部看完 → 自动标记「看过」成功（本地已改）。参数 (subject_id, 名称)。
    #: PlayerBridge 转发给 qml_app，用于刷新海报墙/在看页的状态标签。
    subject_completed = Signal(int, str)
    #: 监控停止（播放结束）。界面据此刷新"在看"进度等依赖本地观看记录的视图。
    stopped = Signal()

    # 连续多少次读不到进度才提示一次（按默认 3s 轮询 ≈ 15 秒）
    MISS_HINT_AFTER = 5

    def __init__(
        self,
        db: Database,
        api: BangumiClient,
        poll_interval: int = 3,
        trigger_threshold: float = 0.93,
        title_regex: str = "",
        auto_upload: bool = True,
        auto_complete: bool = True,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.api = api
        # 看完是否**立即**同步到 Bangumi（配置 `bangumi.auto_upload`）。
        # 关掉只影响"立刻传"这一步：本地记录照写，之后可用「动态 → 上传」补传。
        self.auto_upload = bool(auto_upload)
        # 「自动完结」（配置 `bangumi.auto_complete_watched`，默认开）：
        # 每集都看过 → 自动把条目标为「看过」（见 maybe_complete_subject）。
        self.auto_complete = bool(auto_complete)
        self.threshold = trigger_threshold
        self.title_regex = title_regex or None
        self._timer = QTimer(self)
        self._timer.setInterval(max(1, poll_interval) * 1000)
        self._timer.timeout.connect(self._tick)
        self._episode: Optional[Episode] = None
        self._triggered: set[int] = set()
        # 上一轮读到的播放位置（ms）—— 用来判断"位置有没有在推进"
        self._last_pos: Optional[int] = None
        # 连续读不到进度的次数（用于"静默失败"时给一次提示）
        self._misses = 0
        # 与 Bangumi 同步的**后台**线程池：每集一个请求，用池复用少量线程即可。
        # maxThreadCount=2 —— 低频动作，没必要并发太多去撞限流。
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)

    def apply_config(
        self,
        poll_interval: Optional[int] = None,
        trigger_threshold: Optional[float] = None,
        title_regex: Optional[str] = None,
        auto_upload: Optional[bool] = None,
        auto_complete: Optional[bool] = None,
    ) -> None:
        """在**运行中**更新监控参数（设置页保存后调用）。

        参数原先只在构造时读一次，改完设置不重启就不生效（"勾了自动上传却仍只
        写本地"）。都是可选的，只改传进来的那几个；`poll_interval` 会重设 QTimer。
        """
        if poll_interval is not None:
            self._timer.setInterval(max(1, int(poll_interval)) * 1000)
        if trigger_threshold is not None:
            self.threshold = float(trigger_threshold)
        if title_regex is not None:
            self.title_regex = title_regex or None
        if auto_upload is not None:
            changed = self.auto_upload != bool(auto_upload)
            self.auto_upload = bool(auto_upload)
            if changed:
                log.info("自动上传已%s（立即生效）",
                         "开启" if self.auto_upload else "关闭")
        if auto_complete is not None:
            changed = self.auto_complete != bool(auto_complete)
            self.auto_complete = bool(auto_complete)
            if changed:
                log.info("自动完结已%s（立即生效）",
                         "开启" if self.auto_complete else "关闭")

    def start(self, episode: Episode) -> None:
        self._episode = episode
        self._triggered.discard(episode.id)
        self._last_pos = None
        self._misses = 0
        self._timer.start()
        log.info("开始监控 episode_id=%s file=%s", episode.id, episode.file_path)

    def stop(self) -> None:
        """停止监控；**确实停止过才发 `stopped`**。

        播放结束才是"这集看完了"的确认点（阈值只是进度过线），界面据此刷新在看页。
        `stop()` 会被多处调用（窗口消失、启动失败、退出），只在真在监控时发，
        免得界面无谓刷新。
        """
        was_monitoring = self._episode is not None
        self._timer.stop()
        self._episode = None
        log.info("停止监控")
        if was_monitoring:
            self.stopped.emit()

    def wait_pending_sync(self, ms: int = 3000) -> None:
        """等待后台同步线程结束（退出时调用）。

        不等的话，正在进行的 POST 会被硬切断，而收尾回调（写库）在主线程，
        主线程一结束就永不执行 —— 表现为 Bangumi 标了、本地 `watched_episodes`
        却缺这一行。给上限而不是无限等，超时留待下次补。
        """
        try:
            if self._pool is not None and self._pool.activeThreadCount() > 0:
                log.info("等待 %s 个后台同步线程结束…",
                         self._pool.activeThreadCount())
                self._pool.waitForDone(ms)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("等待后台同步线程失败：%s", e)

    # ---------- 内部 ----------
    def _tick(self) -> None:
        ep = self._episode
        if ep is None:
            self.stop()
            return
        hwnd = find_potplayer_hwnd()
        if hwnd is None:
            log.info("PotPlayer 窗口消失，停止监控")
            self.stop()
            return

        progress, advancing = self._read_progress(hwnd)
        if progress is None:
            self._note_miss()
            return  # 两个来源都没拿到，等下次轮询
        self._misses = 0

        try:
            self.db.update_progress(ep.id, progress)
        except Exception as e:
            log.warning("进度落库失败: %s", e)

        self.progress_changed.emit(ep.id, progress)

        # 阈值判定：必须"位置在推进"（暂停在 98% 不算；拖到结尾算，跳变也是一次
        # 推进，目前不区分）。
        #
        # `watched` 现查库而不是用 `ep.watched`：`ep` 是 start() 时的快照，播放中
        # 可能已被手动标记/补传，超阈值会重复写 `watched_at` 并多 POST 一次。
        #
        # 「已看过」只挡标记，不挡 `threshold_reached` —— 重看时仍要按设置退播放器。
        if (progress >= self.threshold and advancing
                and ep.id not in self._triggered):
            self._triggered.add(ep.id)
            if not self._is_watched(ep.id):
                self._trigger_watched(ep)
            self.threshold_reached.emit(ep.id)

    def _is_watched(self, episode_id: int) -> bool:
        """现查库确认该集是否已标记看过（不用快照，见 _tick）。

        查不到时保守返回 True：宁可漏标一次，也不要对着不存在的记录反复写。
        """
        try:
            row = self.db.get_episode(episode_id)
        except Exception as e:      # pragma: no cover - 防御性
            log.warning("查询 episode_id=%s 观看状态失败: %s", episode_id, e)
            return True
        return bool(row.watched) if row is not None else True

    def _read_progress(self, hwnd: int) -> tuple[Optional[float], bool]:
        """读一次进度 → (progress 或 None, 位置是否在推进)。

        优先原生接口（能判断位置在推进：暂停不动、拖动只跳一次）；
        拿不到时退回窗口标题的时间对，此时不做推进判定。
        """
        got = query_playback(hwnd)
        if got is not None:
            pos, total = got
            advancing = self._last_pos is not None and pos > self._last_pos
            self._last_pos = pos
            return pos / total, advancing
        return parse_progress(get_window_title(hwnd), self.title_regex), True

    def _note_miss(self) -> None:
        """连续读不到进度时**提示一次**。

        两个来源失败时都不报错，不提示的话用户只能靠"数据库里 progress 恒为 0"
        倒推。提示一次即可，不刷屏。
        """
        self._misses += 1
        if self._misses == self.MISS_HINT_AFTER:
            log.warning("连续 %s 次读不到播放进度（原生接口与标题都失败）",
                        self._misses)
            self.error.emit(
                "读不到 PotPlayer 的播放进度，自动标记暂不可用"
                "（可在条目详情页手动标记看过）")

    def maybe_complete_subject(self, subject_id: int) -> None:
        """「每集都看过」→ 自动把条目标为「看过」；有 Token 则同步 Bangumi。

        触发点两个（都在"某集刚被标看过"之后）：`_trigger_watched` 与
        `PlayerBridge.markWatched`，保证怎么标都能在最后一集标完时完结。

        判定用 `db.subject_all_watched`（看过集数 ≥ 官方正片数），不按本地文件
        也不按最大集号（缺集、跨季连续编号都会误判）。

        **本地先写、远端异步**（与 `_CollectTypeWorker` 相反）：这里写的是既成
        事实的快照，远端失败不该把本地状态也卡住；并发最坏是互相覆盖一次，
        下次详情页回查即恢复。已经是「看过」时直接短路。
        """
        if not self.auto_complete:
            return
        try:
            if not self.db.subject_all_watched(subject_id):
                return
            subj = self.db.get_subject(subject_id)
        except Exception as e:          # pragma: no cover - 防御性
            log.exception("检查自动完结失败 subject_id=%s: %s", subject_id, e)
            return
        if subj is None or subj.collect_type == 2:
            return

        name = subj.name_cn or subj.name or ""

        # ---- 还有集没传到 Bangumi → 先不完结 ----
        # 判据复用 `pending_uploads()`（与小窗里的数字、补传的筛选是同一个查询）。
        # 补齐后 `_on_sync_finished` / `_on_upload_finished` 会回来重问一次。
        # 没 Token / 没匹配 Bangumi 时不设这道闸 —— 那时无处可传，拦住只会让
        # 离线用户永远完结不了。
        if self._can_upload(subj) and self._has_pending_upload(subject_id, name):
            return

        # 1) 本地快照先落（见上：顺序说明）
        try:
            self.db.set_subject_collect_type(subject_id, 2)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("写入本地「看过」状态失败 subject_id=%s: %s",
                        subject_id, e)
        log.info("整部看完，自动标记「看过」：%s（subject_id=%s）",
                 name, subject_id)
        self.subject_completed.emit(int(subject_id), name)

        # 2) 有 Token 且条目已匹配 Bangumi → 后台同步远端（不阻塞 UI）
        if not subj.bangumi_id:
            return
        if not getattr(self.api, "has_token", False):
            # 没 Token：连 GET 收藏列表都做不了，写远端必然 401 —— 静默跳过
            log.info("未配置 Token，跳过同步「看过」到 Bangumi：%s", name)
            return
        self._pool.start(_CompleteRunnable(
            self, int(subject_id), int(subj.bangumi_id), name))

    def _can_upload(self, subj) -> bool:
        """这一部此刻**有没有可能**把集级记录传上去（有 Token 且匹配了 Bangumi）。

        只看配置与匹配结果、不看网络：断网只是"晚一点传"，闸照样要拦住。
        """
        if subj is None or not getattr(subj, "bangumi_id", 0):
            return False
        return bool(getattr(self.api, "has_token", False))

    def _has_pending_upload(self, subject_id: int, name: str) -> bool:
        """这一部有没有「本地看过、Bangumi 未标」的集；**查询失败按"有"处理**。

        按有处理只会推迟一次自动动作；反过来会造成"Bangumi 还在看、本地已成看过"。
        """
        try:
            return bool(self.db.pending_uploads([int(subject_id)])
                        .get(int(subject_id)))
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("统计待上传集失败（按「还有」处理，暂不完结）"
                        " %s subject_id=%s: %s", name, subject_id, e)
            return True

    @Slot(int, str, str)
    def _on_complete_finished(self, subject_id: int, name: str,
                              error: str) -> None:
        """后台同步收藏状态的收尾（主线程）。失败只记日志 —— 本地已标记，
        用户可随时手动改；这是自动动作，弹窗反而打扰。"""
        if error:
            log.warning("同步「看过」到 Bangumi 失败（本地已标记）：%s", error)
            return
        log.info("已同步「看过」到 Bangumi：%s（subject_id=%s）",
                 name, subject_id)

    def _trigger_watched(self, ep: Episode) -> None:
        """看完一集：**先写本地，再推 Bangumi**（顺序不能反）。

        本地记录是「上传」功能的数据源，丢一次就得重看；所以两者解耦：
        本地 = "我看过"，Bangumi 标记 = "同步成功"，同步失败事后补传即可。
        """
        # ---- 1. 本地先落袋（不依赖网络，也不依赖有没有匹配到 Bangumi）----
        try:
            self.db.mark_watched(ep.id)
        except Exception as e:
            log.exception("写本地观看记录失败 episode_id=%s: %s", ep.id, e)
            return
        self.watched.emit(ep.id)
        log.info("已记录本地看过 episode_id=%s（第 %s 集）", ep.id, ep.ep_index)

        # ---- 「自动完结」检查 ----
        # 本地落袋后立刻查（放在这里而不是函数末尾：没有 bangumi_ep_id 或
        # 关了自动上传时走不到同步，但"看完最后一集"的事实已经成立）。
        self.maybe_complete_subject(ep.subject_id)

        # ---- 2. 再同步到 Bangumi（失败不影响本地记录）----
        if not ep.bangumi_ep_id:
            log.warning("episode_id=%s 无 bangumi_ep_id，跳过同步（本地已记录）", ep.id)
            return
        # **必须换成 Bangumi 条目 ID**：`ep.subject_id` 是本地外键，而
        # `mark_episode_watched` 要 Bangumi 的 subject_id —— 传错会 400/404，
        # 表现为自动标记从来没成功过。
        subject = self.db.get_subject(ep.subject_id)
        if subject is None or not subject.bangumi_id:
            log.warning("episode_id=%s 的条目未匹配 Bangumi（本地 id=%s），跳过同步",
                        ep.id, ep.subject_id)
            return
        if not self.auto_upload:
            # 关掉自动上传：只留本地记录，等用户在小窗里勾选上传
            log.info("自动上传已关闭，episode_id=%s 仅记录本地（可在动态页「上传」补传）", ep.id)
            return
        # ---- 3. 网络同步：**必须放到后台线程** ----
        # 这段在 `_tick`（UI 线程）的调用链上，而 POST 带重试 + 10s 超时，
        # 连不上 Bangumi 时最坏阻塞 30+ 秒、界面完全冻结（连关播放器都卡）。
        # 交给线程池，UI 立刻返回；结果仍回主线程处理（提示 + 写回本地）。
        self._pool.start(_SyncRunnable(self, ep, subject))

    @Slot(int, int, str, str, bool)
    def _on_sync_finished(self, episode_id: int, bangumi_id: int,
                          subject_name: str, error: str,
                          auth_failed: bool = False) -> None:
        """后台同步的收尾（**主线程**，见 _SyncRunnable）。

        失败时本地记录早已写好，只提示怎么补；但"Token 被拒"不能说「用『上传』
        补齐」—— 补传用同一个 Token，只会再吃一次 401。成功则写回
        `watched_episodes` 并清水位（都碰数据库，所以留在主线程）。
        """
        if error:
            if auth_failed:
                log.warning("同步到 Bangumi 失败（Token 已过期或无效，"
                            "本地记录已保留）: %s", error)
                self.error.emit("Bangumi 同步失败：Token 已过期或无效"
                                "（本地已记录，请到设置页重新填写）")
                return
            log.warning("同步到 Bangumi 失败（本地记录已保留，可用「上传」补齐）: %s",
                        error)
            self.error.emit(f"Bangumi 标记失败（本地已记录，可用「上传」补齐）：{error}")
            return

        log.info("已同步到 Bangumi：episode_id=%s（条目 %s）", episode_id, bangumi_id)

        # ---- 写回本地「已同步」表 ----
        # `watched_episodes` 本来只装"从 Bangumi 拉回来的"集，这里是"推过去"的
        # —— 不写回的话 `pending_uploads` 会把刚传成功的集一直算成待上传。
        # 与手动补传同一条路，动态页立刻出现 `bgm` 标记；`watched_at` 取上传时刻。
        ep = self.db.get_episode(episode_id)
        if ep is None:
            # 条目在同步期间被删了（重扫 / 手动删除）：无事可做
            log.info("episode_id=%s 已不存在，跳过写回（Bangumi 标记已生效）",
                     episode_id)
            return
        try:
            self.db.upsert_watched_episodes([{
                "bangumi_ep_id": int(ep.bangumi_ep_id),
                "subject_id": int(ep.subject_id),
                "bangumi_id": int(bangumi_id),
                "subject_name": subject_name,
                "ep_index": ep.ep_index or 0,
                "ep_name": ep.title or "",
                "watched_at": datetime.now().astimezone().isoformat(
                    timespec="seconds"),
            }])
        except Exception as e:
            # 只影响"待上传清单"与界面标记，下次集级同步会补上，不影响已提交的标记
            log.warning("写回本地集级记录失败（不影响 Bangumi 标记）: %s", e)
        # 让这条目的集级记录下次刷新时重新同步，否则刚标的这一集要等
        # 收藏行变化或 30 天超期兜底才会出现在动态页（见 sync_candidates）
        try:
            self.db.clear_ep_sync_state_for(int(bangumi_id))
        except Exception as e:
            log.warning("让条目 %s 的集级记录重新同步失败（不影响标记）: %s",
                        bangumi_id, e)

        # ---- 补一次「自动完结」判定 ----
        # 那道闸的放行时刻：看完最后一集时这集还是"本地看过、远端未标"被拦住，
        # 现在写回了 `watched_episodes`，条件成立。必须放在写回之后。
        self.maybe_complete_subject(int(ep.subject_id))
