"""PotPlayer 进度监控器。

QTimer 轮询 PotPlayer 原生接口拿播放位置，落库并在达阈值时标记看过
（先写本地，再后台推 Bangumi）。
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

# PotPlayer 播放信息接口：`SendMessage(hwnd, WM_USER, <常量>, 0)`
# 参考：https://deepwiki.com/kavinthangavel/media-player-scrobbler-for-simkl/2.3-media-player-integrations
PPM_GET_TOTAL_TIME_MS = 0x5002
PPM_GET_PLAYBACK_TIME_MS = 0x5004


def find_potplayer_hwnd() -> Optional[int]:
    """枚举桌面窗口，找到 PotPlayer 主窗口句柄。"""
    result: list[int] = []

    def _enum(hwnd: int, _) -> bool:
        """收集可见的 PotPlayer 窗口句柄。"""
        if win32gui.IsWindowVisible(hwnd):
            cls = win32gui.GetClassName(hwnd)
            title = win32gui.GetWindowText(hwnd)
            if "PotPlayer" in cls or "PotPlayer" in title:
                result.append(hwnd)
        return True

    win32gui.EnumWindows(_enum, None)
    return result[0] if result else None


def get_window_title(hwnd: int) -> str:
    """取窗口标题；失败返回空串。"""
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

    只做网络不碰数据库（Database 访问都在主线程）；结果经
    `QMetaObject.invokeMethod` 交回主线程 `_on_sync_finished` 落库。
    """

    def __init__(self, monitor: "ProgressMonitor", ep: Episode,
                 subject) -> None:
        """初始化同步任务。"""
        super().__init__()
        self._monitor = monitor
        self._ep = ep
        self._subject = subject

    @Slot()
    def run(self) -> None:
        """发送单集观看标记并回主线程收尾。"""
        err = ""
        # Token 被拒与网络抖动要分开报（见 _on_sync_finished）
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
    """后台把「整部看完」同步为 Bangumi 收藏状态 type=2（看过）。

    线程与边界约定同 `_SyncRunnable`：只做网络，结果交回主线程。
    """

    def __init__(self, monitor: "ProgressMonitor", subject_id: int,
                 bangumi_id: int, name: str) -> None:
        """初始化同步任务。"""
        super().__init__()
        self._monitor = monitor
        self._subject_id = subject_id
        self._bangumi_id = bangumi_id
        self._name = name

    @Slot()
    def run(self) -> None:
        """发送「看过」收藏状态并回主线程收尾。"""
        err = ""
        try:
            # type=2 =「看过」（1想看 2看过 3在看 4搁置 5抛弃）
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
    # 进度到达「退出播放器进度」（不论该集此前是否已标过看过），退出播放器挂这里
    exit_reached = Signal(int)              # episode_id
    error = Signal(str)
    # 整部看完 → 自动标记「看过」成功（本地已改）：(subject_id, 名称)
    subject_completed = Signal(int, str)
    # 监控停止（播放结束），界面据此刷新"在看"进度等视图
    stopped = Signal()

    # 连续多少次读不到进度才提示一次（按默认 3s 轮询 ≈ 15 秒）
    MISS_HINT_AFTER = 5

    def __init__(
        self,
        db: Database,
        api: BangumiClient,
        poll_interval: int = 3,
        mark_progress: float = 0.9,
        exit_player_progress: float = 0.94,
        title_regex: str = "",
        auto_upload: bool = True,
        auto_complete: bool = True,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化监控器。"""
        super().__init__(parent)
        self.db = db
        self.api = api
        # 看完是否立即同步到 Bangumi（关掉只影响立刻传，本地记录照写）
        self.auto_upload = bool(auto_upload)
        # 每集都看过 → 自动把条目标为「看过」（见 maybe_complete_subject）
        self.auto_complete = bool(auto_complete)
        self.mark_progress = mark_progress
        self.exit_progress = exit_player_progress
        self.title_regex = title_regex or None
        self._timer = QTimer(self)
        self._timer.setInterval(max(1, poll_interval) * 1000)
        self._timer.timeout.connect(self._tick)
        self._episode: Optional[Episode] = None
        self._triggered: set[int] = set()
        self._exit_triggered: set[int] = set()
        # 上一轮读到的播放位置（ms），用来判断位置是否在推进
        self._last_pos: Optional[int] = None
        # 连续读不到进度的次数
        self._misses = 0
        # 后台同步线程池：低频动作，最多 2 线程，避免撞限流
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)

    def apply_config(
        self,
        poll_interval: Optional[int] = None,
        mark_progress: Optional[float] = None,
        exit_player_progress: Optional[float] = None,
        title_regex: Optional[str] = None,
        auto_upload: Optional[bool] = None,
        auto_complete: Optional[bool] = None,
    ) -> None:
        """运行中更新监控参数（设置页保存后调用）；只改传入的项。"""
        if poll_interval is not None:
            self._timer.setInterval(max(1, int(poll_interval)) * 1000)
        if mark_progress is not None:
            self.mark_progress = float(mark_progress)
        if exit_player_progress is not None:
            self.exit_progress = float(exit_player_progress)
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
        """开始监控某集。"""
        self._episode = episode
        self._triggered.discard(episode.id)
        self._exit_triggered.discard(episode.id)
        self._last_pos = None
        self._misses = 0
        self._timer.start()
        log.info("开始监控 episode_id=%s file=%s", episode.id, episode.file_path)

    def stop(self) -> None:
        """停止监控；确实停止过才发 `stopped`（避免界面无谓刷新）。"""
        was_monitoring = self._episode is not None
        self._timer.stop()
        self._episode = None
        log.info("停止监控")
        if was_monitoring:
            self.stopped.emit()

    def wait_pending_sync(self, ms: int = 3000) -> None:
        """等待后台同步线程结束（退出时调用）；超时留待下次补。

        不等的话收尾回调（写库）在主线程不会执行，Bangumi 标了而本地缺行。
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
        """轮询一次：读进度、落库、标记与退出进度判定。"""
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

        # 标记与退出进度判定：必须位置在推进（暂停在 98% 不算；拖动跳变也算推进）。
        # watched 现查库而非用 ep.watched 快照（播放中可能被手动标记/补传）；
        # 「已看过」只挡标记，不挡退出播放器判定（重看仍要退出）。
        # 标记判定必须排在退出判定之前：拖进度直达两者时，先落库再发退出信号。
        if (progress >= self.mark_progress and advancing
                and ep.id not in self._triggered):
            self._triggered.add(ep.id)
            if not self._is_watched(ep.id):
                self._trigger_watched(ep)
        if (progress >= self.exit_progress and advancing
                and ep.id not in self._exit_triggered):
            self._exit_triggered.add(ep.id)
            self.exit_reached.emit(ep.id)

    def _is_watched(self, episode_id: int) -> bool:
        """现查库确认该集是否已标记看过；查不到时保守返回 True。"""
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
        """连续读不到进度时提示一次（不刷屏）。"""
        self._misses += 1
        if self._misses == self.MISS_HINT_AFTER:
            log.warning("连续 %s 次读不到播放进度（原生接口与标题都失败）",
                        self._misses)
            self.error.emit(
                "读不到 PotPlayer 的播放进度，自动标记暂不可用"
                "（可在条目详情页手动标记看过）")

    def maybe_complete_subject(self, subject_id: int) -> None:
        """「每集都看过」→ 自动把条目标为「看过」；有 Token 则后台同步 Bangumi。

        判定用 `db.subject_all_watched`（看过集数 ≥ 官方正片数）。
        本地先写、远端异步：远端失败不该卡住本地状态。已是「看过」则短路。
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

        # 还有集没传到 Bangumi → 先不完结（补齐后由同步收尾回调重问）；
        # 无 Token / 未匹配时不拦，否则离线用户永远完结不了
        if self._can_upload(subj) and self._has_pending_upload(subject_id, name):
            return

        # 1) 本地快照先落
        try:
            self.db.set_subject_collect_type(subject_id, 2)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("写入本地「看过」状态失败 subject_id=%s: %s",
                        subject_id, e)
        log.info("整部看完，自动标记「看过」：%s（subject_id=%s）",
                 name, subject_id)
        self.subject_completed.emit(int(subject_id), name)

        # 2) 有 Token 且条目已匹配 Bangumi → 后台同步远端
        if not subj.bangumi_id:
            return
        if not getattr(self.api, "enabled", True):
            log.info("Bangumi 已关闭，跳过同步「看过」到 Bangumi：%s", name)
            return
        if not getattr(self.api, "has_token", False):
            # 没 Token 写远端必然 401，静默跳过
            log.info("未配置 Token，跳过同步「看过」到 Bangumi：%s", name)
            return
        self._pool.start(_CompleteRunnable(
            self, int(subject_id), int(subj.bangumi_id), name))

    def _can_upload(self, subj) -> bool:
        """这一部此刻有没有可能把集级记录传上去（开启、有 Token 且匹配了 Bangumi）。"""
        if subj is None or not getattr(subj, "bangumi_id", 0):
            return False
        if not getattr(self.api, "enabled", True):
            return False
        return bool(getattr(self.api, "has_token", False))

    def _has_pending_upload(self, subject_id: int, name: str) -> bool:
        """这一部有没有「本地看过、Bangumi 未标」的集；查询失败按"有"处理。"""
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
        """后台同步收藏状态的收尾（主线程）；失败只记日志，不弹窗打扰。"""
        if error:
            log.warning("同步「看过」到 Bangumi 失败（本地已标记）：%s", error)
            return
        log.info("已同步「看过」到 Bangumi：%s（subject_id=%s）",
                 name, subject_id)

    def _trigger_watched(self, ep: Episode) -> None:
        """看完一集：先写本地，再推 Bangumi（顺序不能反）。

        本地记录是「上传」的数据源，两者解耦；同步失败事后补传即可。
        """
        # 1. 本地先落袋（不依赖网络与匹配）
        try:
            self.db.mark_watched(ep.id)
        except Exception as e:
            log.exception("写本地观看记录失败 episode_id=%s: %s", ep.id, e)
            return
        self.watched.emit(ep.id)
        log.info("已记录本地看过 episode_id=%s（第 %s 集）", ep.id, ep.ep_index)

        # 「自动完结」检查：本地落袋后立刻查（无 bangumi_ep_id 或关了自动上传时走不到同步）
        self.maybe_complete_subject(ep.subject_id)

        # 2. 再同步到 Bangumi（失败不影响本地记录）
        if not getattr(self.api, "enabled", True):
            log.info("Bangumi 已关闭，episode_id=%s 仅记录本地", ep.id)
            return
        if not ep.bangumi_ep_id:
            log.warning("episode_id=%s 无 bangumi_ep_id，跳过同步（本地已记录）", ep.id)
            return
        # 必须换成 Bangumi 条目 ID：ep.subject_id 是本地外键，传错会 400/404
        subject = self.db.get_subject(ep.subject_id)
        if subject is None or not subject.bangumi_id:
            log.warning("episode_id=%s 的条目未匹配 Bangumi（本地 id=%s），跳过同步",
                        ep.id, ep.subject_id)
            return
        if not self.auto_upload:
            # 关掉自动上传：只留本地记录，等用户在小窗里勾选上传
            log.info("自动上传已关闭，episode_id=%s 仅记录本地（可在动态页「上传」补传）", ep.id)
            return
        if not getattr(self.api, "has_token", False):
            log.info("未配置 Bangumi Token，episode_id=%s 仅记录本地", ep.id)
            return
        # 3. 网络同步放到后台线程：POST 带重试与 10s 超时，阻塞会冻结界面
        self._pool.start(_SyncRunnable(self, ep, subject))

    @Slot(int, int, str, str, bool)
    def _on_sync_finished(self, episode_id: int, bangumi_id: int,
                          subject_name: str, error: str,
                          auth_failed: bool = False) -> None:
        """后台同步的收尾（主线程）；Token 被拒要单独提示。

        成功则写回 watched_episodes 并清水位（都碰数据库，所以留在主线程）。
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

        # 写回本地「已同步」表：否则 pending_uploads 会把刚传成功的集算成待上传
        ep = self.db.get_episode(episode_id)
        if ep is None:
            # 条目在同步期间被删了：无事可做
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
            # 只影响待上传清单与界面标记，下次集级同步会补上
            log.warning("写回本地集级记录失败（不影响 Bangumi 标记）: %s", e)
        # 让该条目的集级记录下次刷新时重新同步
        try:
            self.db.clear_ep_sync_state_for(int(bangumi_id))
        except Exception as e:
            log.warning("让条目 %s 的集级记录重新同步失败（不影响标记）: %s",
                        bangumi_id, e)

        # 补一次「自动完结」判定：必须在写回 watched_episodes 之后
        self.maybe_complete_subject(int(ep.subject_id))
