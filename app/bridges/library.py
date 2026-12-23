"""媒体库桥接层：把 Database 的只读查询以基本类型暴露给 QML。

只返回 dict/list 等 QML 可理解的基本类型，不暴露 ORM 对象；耗时操作走 QThread + Signal，
本地 SQLite 查询直接同步返回。封面路径统一经 `as_file_url()` 转成 `file:///` URL。
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QImage
from PySide6.QtWidgets import QFileDialog

from app.core.bangumi_api import (
    COLLECT_TYPE_DOING, COLLECT_TYPE_NAMES, BangumiClient, BangumiNotFound,
    extract_rank, extract_score, is_studio_name,
)
from app.core.database import Database, Episode, Subject
# 同系列排序用：解析季数（见 series_siblings）
from app.core.matcher import extract_season
from app.utils.cover_cache import cover_path_for, known_cover_files
from app.utils.cover_cache import download as download_cover
from app.utils.paths import covers_dir
from app.utils.sort_key import display_name, pinyin_key
from app.utils.qt_thread import NamedThread, retire_worker

log = logging.getLogger(__name__)

# 多季展示模式
DISPLAY_FLAT = "flat"
DISPLAY_GROUPED = "grouped"

# 海报墙排序方式。名称是默认值：不依赖网络数据，存量条目也能立刻排序。
SORT_BY_NAME = "name"
# 值沿用 `score`（旧配置/日志里已存在），语义已改为按 Bangumi 排名。
SORT_BY_SCORE = "score"
SORT_BY_DATE = "date"
SORT_MODES = (SORT_BY_NAME, SORT_BY_SCORE, SORT_BY_DATE)
# 排序胶囊文案（QML 侧按同一 key 取）。
SORT_MODE_LABELS = {
    SORT_BY_NAME: "名称",
    SORT_BY_SCORE: "排名",
    SORT_BY_DATE: "日期",
}

# 收藏缓存超过此年龄即视为"数据较旧"；`inProgressMeta` 与 `needsRemoteRefresh` 必须共用同一值。
STALE_CACHE_SECONDS = 3600


# Bangumi 放送日期 tag 的形状：`2015年7月` / `2015年7月番` / `2015-07` / `2015/07`
_AIR_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})\s*[年\-/]\s*(\d{1,2})\s*月?")


def _air_date_key(tags: list[str]) -> Optional[int]:
    """从 tag 列表提取放送日期，返回可比较的 `YYYYMM`；无日期返回 None。

    只取最早的一个：个别条目同时带「2022年7月」与「2022年」，取最小月份组合最稳。
    """
    best: Optional[int] = None
    for t in tags or []:
        m = _AIR_DATE_RE.search(str(t))
        if not m:
            continue
        year, month = int(m.group(1)), int(m.group(2))
        if not (1900 <= year <= 2200 and 1 <= month <= 12):
            continue
        key = year * 100 + month
        if best is None or key < best:
            best = key
    return best


def as_file_url(path: str) -> str:
    """本地路径 → QML 可用的 file:/// URL；路径不存在返回空串。

    QML 的 Image.source 不认反斜杠，中文/空格需按 URL 规则转义，否则封面加载不出来。
    """
    if not path:
        return ""
    try:
        p = Path(path)
        if not p.exists():
            return ""
        return "file:///" + quote(p.as_posix(), safe="/:")
    except OSError:
        return ""


class _RankRefreshWorker(NamedThread):
    """后台串行刷新全部条目的 Bangumi 排名与评分。

    只发 `GET /v0/subjects/{id}` 更新 rank/score 两列，不走扫描；
    Bangumi 限速约每秒 1 次，故串行执行。单条失败不中断整轮。
    """

    progress = Signal(int, int)          # (已处理, 总数)
    done = Signal(int, int, int, str)    # (成功, 总数, 失败, error)
    # 连续网络失败提前收工：(已处理, 总数, 失败, 原因)；与 done 分开，避免写刷新水位。
    aborted = Signal(int, int, int, str)

    # Bangumi 建议的请求间隔（秒）。
    REQUEST_INTERVAL = 1.0

    # 连续多少条网络类失败即判定网不通、提前中止本轮。
    MAX_CONSECUTIVE_FAILURES = 3

    def __init__(
        self,
        db: Database,
        api: BangumiClient,
        pairs: list[tuple[int, int]],
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化刷新任务。"""
        super().__init__(parent)
        self._db = db
        self._api = api
        # [(本地 subject_id, bangumi_id), ...]
        self._pairs = pairs
        # 退出时由 `waitRankWorker` 置位，只在条目之间检查。
        self._stop = False

    def requestStop(self) -> None:
        """请求在本条请求结束后停止。"""
        self._stop = True

    def _sleep(self, seconds: float) -> None:
        """可被 `requestStop()` 打断的等待。

        拆成 100ms 一片，停止请求最迟 100ms 后被看到；最坏延迟是正在飞的 HTTP 请求（6 秒超时）。
        """
        end = time.monotonic() + seconds
        while not self._stop and time.monotonic() < end:
            time.sleep(min(0.1, end - time.monotonic()))

    def run(self) -> None:
        """逐条刷新排名与评分并发出进度信号。"""
        ok = fail = 0
        total = len(self._pairs)
        error = ""
        # 连续的网络类失败数（成功一次归零；404 不计）
        consecutive = 0
        # 串行执行：requests.Session 非线程安全，且限速要求串行。
        for i, (sid, bid) in enumerate(self._pairs, start=1):
            if self._stop:
                # 刻意不发 done：_on_rank_done 会写刷新水位，而本轮只跑了一部分。
                log.info("排名刷新收到停止请求（已完成 %s/%s），本轮不记水位",
                         i - 1, total)
                return
            try:
                subj = self._api.get_subject(bid)
                self._db.update_rank_score(
                    sid, extract_rank(subj), extract_score(subj))
                ok += 1
                consecutive = 0
            except BangumiNotFound as e:
                # 条目被删/合并：业务失败，不计入连续网络失败数
                fail += 1
                consecutive = 0
                if fail <= 3:
                    log.warning("刷新排名跳过 subject_id=%s（bgm=%s）: %s",
                                sid, bid, e)
                if not error:
                    error = str(e)
            except Exception as e:
                fail += 1
                consecutive += 1
                # 只记前几条，避免坏网络刷满日志
                if fail <= 3:
                    log.warning("刷新排名失败 subject_id=%s（bgm=%s）: %s",
                                sid, bid, e)
                if not error:
                    error = str(e)
                if consecutive >= self.MAX_CONSECUTIVE_FAILURES:
                    # 断网时每条要等 ~13 秒，继续跑只会刷日志，直接收工。
                    log.warning(
                        "排名刷新中止：连续 %s 条网络失败（已达 %s 条上限），"
                        "本轮不记水位，下次启动再试", consecutive,
                        self.MAX_CONSECUTIVE_FAILURES)
                    self.aborted.emit(ok, total, fail, str(e))
                    return
            self.progress.emit(i, total)
            if i < total:
                self._sleep(self.REQUEST_INTERVAL)
        log.info("排名刷新完成：成功 %s / %s 条，失败 %s 条", ok, total, fail)
        self.done.emit(ok, total, fail, error)


class _TagFetchWorker(NamedThread):
    """后台拉取单个条目的前 10 个 tag 与动画制作公司（详情页自动补录）。

    每个条目只需成功一次，之后走本地库，用完即弃。
    公司随 `get_subject` 的 infobox 一起返回，顺带补上存量条目。
    """

    done = Signal(int, bool, str, bool)

    def __init__(
        self,
        db: Database,
        api: BangumiClient,
        subject_id: int,
        bangumi_id: int,
        need_tags: bool = True,
        need_studio: bool = True,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化拉取任务。"""
        super().__init__(parent)
        self._db = db
        self._api = api
        self._subject_id = subject_id
        self._bangumi_id = bangumi_id
        # 各取所需：只有缺的部分才写库、才通知
        self._need_tags = need_tags
        self._need_studio = need_studio

    def run(self) -> None:
        """拉取并写库，完成后发出 done。"""
        try:
            subj = self._api.get_subject(self._bangumi_id)
        except Exception as e:
            log.warning("拉取条目标签失败 subject_id=%s: %s", self._subject_id, e)
            self.done.emit(self._subject_id, False,
                           "获取标签失败，请检查网络后重试", False)
            return

        tags = Database.tags_from_subject(subj or {}) if self._need_tags else []
        # 公司与 tag 同源：infobox 有就白拿，没有才多查一次 /persons
        studio = (self._api.studio_for(subj or {}, self._bangumi_id)
                  if self._need_studio else "")
        if not tags and not studio:
            # 请求成功但没有可取数据：不写行、下次进入再试（数据极廉价，不建水位表）。
            msg = ("该条目在 Bangumi 上没有标签" if self._need_tags
                   else "该条目的 infobox 里没有「动画制作」")
            self.done.emit(self._subject_id, False, msg, False)
            return
        try:
            if tags:
                self._db.replace_subject_tags(self._subject_id, tags)
            if studio:
                self._db.set_subject_studio(self._subject_id, studio)
        except Exception as e:
            log.exception("写入条目标签失败 subject_id=%s: %s", self._subject_id, e)
            self.done.emit(self._subject_id, False, "写入标签失败：%s" % e, False)
            return

        log.info("已拉取条目标签：subject_id=%s（bgm=%s）tag %s 个 / 公司 %s",
                 self._subject_id, self._bangumi_id, len(tags), studio or "无")
        if tags:
            msg = "已获取 %d 个标签" % len(tags)
        else:
            msg = "已获取制作公司：%s" % studio
        self.done.emit(self._subject_id, True, msg, bool(studio))


class _CollectTypeWorker(NamedThread):
    """读写单个条目的 Bangumi 收藏状态（详情页状态选择器）。

    回查（GET）与点击写入（POST）都要发网络请求，故放后台线程。
    写入顺序固定：远端成功后才回写本地快照，否则界面显示会与 Bangumi 不一致。
    `ok=False` 时 QML 侧应把选中项弹回原值。
    """

    done = Signal(int, bool, str, int)

    def __init__(
        self,
        db: Database,
        api: BangumiClient,
        subject_id: int,
        bangumi_id: int,
        write_type: int = 0,
        subject_name: str = "",
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化读写任务。"""
        super().__init__(parent)
        self._db = db
        self._api = api
        self._subject_id = subject_id
        self._bangumi_id = bangumi_id
        # 条目显示名，只用于日志；构造时定下来，避免 run() 里再查库。
        self._subject_name = subject_name
        # 0 = 只读回查；1~5 = 写入该状态
        self._write_type = int(write_type or 0)

    def run(self) -> None:
        """按 `_write_type` 写入远端或回查远端收藏状态。"""
        if self._write_type:
            try:
                self._api.set_collection_type(self._bangumi_id, self._write_type,
                                              subject_name=self._subject_name)
            except Exception as e:
                log.warning("设置收藏状态失败《%s》subject_id=%s（bgm=%s）→ %s: %s",
                            self._subject_name or "?", self._subject_id,
                            self._bangumi_id, self._write_type, e)
                self.done.emit(self._subject_id, False,
                               "设置失败：%s" % e, 0)
                return
            name = COLLECT_TYPE_NAMES.get(self._write_type, "")
            # 远端成功后才落本地快照
            try:
                self._db.set_subject_collect_type(self._subject_id,
                                                  self._write_type)
            except Exception as e:
                # 远端已改成功，本地写失败仍算成功（权威在远端）
                log.warning("写入收藏状态快照失败 subject_id=%s: %s",
                            self._subject_id, e)
            self.done.emit(self._subject_id, True, "已标记为「%s」" % name,
                           self._write_type)
            return

        # 只读回查分三种结果：未收藏（404）写 0；查到了写真实值；查询失败不写快照。
        # 查询失败若也写 0，会把一次断网永久记成"未收藏"，且本地有值后不再回查。
        try:
            data = self._api.get_collection(self._bangumi_id)
        except BangumiNotFound:
            data = None
        except Exception as e:
            log.warning("回查收藏状态失败 subject_id=%s: %s",
                        self._subject_id, e)
            self.done.emit(self._subject_id, False, "", 0)
            return
        if not isinstance(data, dict):
            try:
                # local_change=False：来自远端的值，非用户修改
                self._db.set_subject_collect_type(self._subject_id, 0,
                                                  local_change=False)
            except Exception:
                pass
            self.done.emit(self._subject_id, False, "", 0)
            return
        ctype = int(data.get("type") or 0)
        if ctype not in COLLECT_TYPE_NAMES:
            ctype = 0
        try:
            # local_change=False：同上，回查结果只是抄回本地
            self._db.set_subject_collect_type(self._subject_id, ctype,
                                              local_change=False)
        except Exception as e:
            log.warning("写入收藏状态快照失败 subject_id=%s: %s",
                        self._subject_id, e)
        self.done.emit(self._subject_id, ctype > 0, "", ctype)


class LibraryBridge(QObject):
    """媒体库数据源。"""

    subjectsChanged = Signal()
    # 某条目收藏状态变化（subject_id）；0 = 批量变化/来源未知，QML 收到 0 时刷新当前详情页。
    collectTypeChanged = Signal(int)
    episodesChanged = Signal()
    inProgressChanged = Signal()
    watchedEpsChanged = Signal()
    # 海报变更（subject_id）
    coverChanged = Signal(int)
    # 条目标签变更（subject_id）
    tagsChanged = Signal(int)
    # 全库 tag 映射变更
    tagsBySubjectChanged = Signal()
    # 状态栏提示
    statusMessage = Signal(str)
    # 手动排名刷新的提示：先发「排名刷新中…」常驻，结束后发结论替换
    rankNotice = Signal(str)
    sortModeChanged = Signal()
    # 排名刷新进度/状态变化
    rankStateChanged = Signal()

    def __init__(
        self,
        db: Database,
        api: Optional[BangumiClient] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化桥接层与查询缓存。"""
        super().__init__(parent)
        self._db = db
        self._api = api
        self._display_mode = DISPLAY_FLAT
        # 海报墙排序方式（见 SORT_BY_*）；不持久化，重启回默认。
        self._sort_mode = SORT_BY_NAME
        # 查询缓存：Property 会被 QML 频繁读取，改为变更时失效。
        self._subjects_cache: list[dict] = []
        self._dirty = True
        # 全库 tag 映射：{subject_id(str): [tag 名, ...]}
        self._tags_map: dict[str, list[str]] = {}
        self._tags_dirty = True
        self._inprogress_cache: list[dict] = []
        self._inprogress_dirty = True
        self._eps_cache: list[dict] = []
        self._eps_dirty = True
        # 海报版本号：换海报后路径可能不变，QML 按 URL 缓存解码结果，故用 `?v=N` 强制刷新。
        self._cover_revs: dict[int, int] = {}
        # 标签自动补拉：同一时刻最多一个 worker，期间新请求只记最后一个。
        self._tag_worker: Optional[_TagFetchWorker] = None
        self._tag_fetch_pending: Optional[int] = None
        # 收藏状态 worker：每个条目各自独立、不排队，避免回查阻塞用户点击写入。
        self._collect_workers: list[_CollectTypeWorker] = []
        # 本次运行已回查过收藏状态的条目，防止 0 结果自激成无限请求循环。
        self._collect_queried: set[int] = set()
        # 排名 / 评分刷新
        self._rank_refresh_days = 7
        self._rank_worker: Optional[_RankRefreshWorker] = None
        # 进度文案（状态栏用），空闲为空串
        self._rank_progress = ""
        # 本轮排名刷新是否手动触发：启动后的自动刷新静默，只写日志
        self._rank_manual = True
        # 启动后的延迟计时器，避开启动瞬间的请求高峰
        self._rank_startup_timer: Optional[QTimer] = None

    def set_api(self, api: BangumiClient) -> None:
        """注入 Bangumi 客户端（QmlApp 在配置重建时调用）。"""
        self._api = api

    def _bangumi_enabled(self) -> bool:
        """Bangumi 客户端存在且未被关闭时返回 True。"""
        return bool(self._api is not None
                    and getattr(self._api, "enabled", True))

    # ---------- 排名 / 评分刷新 ----------
    @Slot(int)
    def setRankRefreshDays(self, days: int) -> None:
        """设置自动刷新间隔（天）；0 = 关闭自动刷新。

        由 QmlApp 在启动与设置保存后调用；间隔变小不会立刻触发刷新。
        """
        self._rank_refresh_days = max(0, int(days))

    @Slot()
    def maybeAutoRefreshRank(self) -> None:
        """启动时调用：距上次刷新超过阈值就延迟 60 秒后自动跑一轮。

        延迟 60 秒避开启动时的请求高峰与 Bangumi 限流。
        """
        if not self._bangumi_enabled():
            log.info("Bangumi 已关闭，跳过排名自动刷新")
            return
        days = self._rank_refresh_days
        if days <= 0:
            log.info("自动刷新排名已关闭（间隔=0）")
            return
        try:
            age = self._db.rank_refresh_age()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取排名刷新时间失败（跳过自动刷新）：%s", e)
            return
        threshold = days * 86400
        if age is not None and age < threshold:
            log.info("排名 %.1f 天前刚刷新过（阈值 %s 天），跳过", 
                     age / 86400, days)
            return
        log.info("排名已 %s，%s 秒后自动刷新",
                 "从未刷新" if age is None else f"{age / 86400:.1f} 天未刷新",
                 60)
        if self._rank_startup_timer is None:
            self._rank_startup_timer = QTimer(self)
            self._rank_startup_timer.setSingleShot(True)
            self._rank_startup_timer.timeout.connect(self._auto_refresh_rank)
        self._rank_startup_timer.start(60 * 1000)

    def _auto_refresh_rank(self) -> None:
        """启动后排队的自动刷新；触发时若 Bangumi 已关闭则跳过。"""
        if not self._bangumi_enabled():
            log.info("Bangumi 已关闭，跳过自动排名刷新")
            return
        self._refresh_rank(manual=False)

    def waitRankWorker(self, ms: int = 7000) -> None:
        """退出时先停止、再等待排名刷新线程（须在 `db.close()` 之前调用）。

        超时不强杀：worker 可能持有 `Database._lock`，terminate 会让锁留死；
        7 秒可能不够（请求会重试），超时后由 shutdown 的兜底逻辑结束进程。
        """
        # 先停掉延迟计时器，免得关闭过程中再起一轮
        if self._rank_startup_timer is not None:
            self._rank_startup_timer.stop()
        w = self._rank_worker
        try:
            if w is not None and w.isRunning():
                log.info("请求停止排名刷新线程…")
                w.requestStop()
                if not w.wait(ms):
                    log.warning("排名刷新线程 %s 秒内未结束（网络可能卡在超时）",
                                ms // 1000)
        except RuntimeError:            # C++ 对象已被回收
            pass

    def _notify_rank(self, text: str) -> None:
        """按触发来源决定是否发出排名刷新提示，自动刷新静默。

        Args:
            text: 提示文案。
        """
        if self._rank_manual:
            self.rankNotice.emit(text)

    @Slot()
    def refreshRank(self) -> None:
        """手动刷新排名与评分（异步）。"""
        self._refresh_rank(manual=True)

    def _refresh_rank(self, manual: bool) -> None:
        """一轮排名与评分刷新（异步）：手动触发才提示，自动触发只写日志。

        Args:
            manual: 是否用户手动触发。
        """
        if self._api is None:
            if manual:
                self.statusMessage.emit("未配置 Bangumi")
            return
        if not self._bangumi_enabled():
            log.info("Bangumi 已关闭，忽略排名刷新请求")
            if manual:
                self.statusMessage.emit("Bangumi 已关闭")
            return
        try:
            if self._rank_worker is not None and self._rank_worker.isRunning():
                if manual:
                    # 手动点刷新时自动刷新可能正占着线程：沿用本轮结果并向用户播报
                    self._rank_manual = True
                    self.rankNotice.emit("排名刷新中…")
                return
        except RuntimeError:            # C++ 对象已被 deleteLater 回收
            pass
        try:
            pairs = self._db.subjects_needing_rank()
        except Exception as e:
            log.exception("读取待刷新条目失败：%s", e)
            if manual:
                self.statusMessage.emit(f"刷新排名失败：{e}")
            return
        if not pairs:
            if manual:
                self.statusMessage.emit("没有可刷新的条目")
            return

        self._rank_manual = manual
        log.info("开始刷新排名/评分：共 %s 条", len(pairs))
        w = _RankRefreshWorker(self._db, self._api, pairs)
        w.progress.connect(self._on_rank_progress)
        w.done.connect(self._on_rank_done)
        w.aborted.connect(self._on_rank_aborted)
        w.finished.connect(lambda: retire_worker(self, "_rank_worker", w))
        self._rank_worker = w
        self._rank_progress = f"刷新排名… 0/{len(pairs)}"
        self.rankStateChanged.emit()
        if manual:
            self.rankNotice.emit("排名刷新中…")
        w.start()

    def _on_rank_progress(self, done: int, total: int) -> None:
        """按约 10% 步长更新进度文案。"""
        # 每 10% 报一次，避免状态栏刷屏
        step = max(1, total // 10)
        if done == total or done % step == 0:
            self._rank_progress = f"刷新排名… {done}/{total}"
            self.rankStateChanged.emit()

    def _on_rank_done(self, ok: int, total: int, fail: int,
                      error: str) -> None:
        """刷新完成：记刷新时间并通知界面。"""
        self._rank_progress = ""
        # 无论成败都记时间，避免网络长期不通时每次启动都重试一轮。
        # 必须先写库、再发信号：rankLastRefreshedText 是 getter，每次读取才查库。
        try:
            self._db.mark_rank_refreshed()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("记录排名刷新时间失败：%s", e)
        self.rankStateChanged.emit()
        # 排名变了，海报墙排序结果可能变
        self._dirty = True
        self.subjectsChanged.emit()

        if fail and not ok:
            log.warning("排名刷新失败：%s", error or "网络错误")
            self._notify_rank(f"刷新排名失败：{error or '网络错误'}")
        elif fail:
            log.info("排名刷新部分完成：更新 %s 条，失败 %s 条", ok, fail)
            self._notify_rank(f"排名更新 {ok} 条，失败 {fail} 条")
        else:
            log.info("排名刷新完成：共 %s 条", total)
            self._notify_rank(f"排名已更新（{total} 条）")

    def _on_rank_aborted(self, ok: int, total: int, fail: int,
                         error: str) -> None:
        """连续网络失败提前中止：清进度、给提示，但不写刷新水位。"""
        self._rank_progress = ""
        log.warning("排名刷新提前结束：成功 %s / %s 条，失败 %s 条（%s）",
                    ok, total, fail, error or "网络错误")
        self.rankStateChanged.emit()
        if ok:
            # 已刷到的条目已落库，海报墙可能需按新排名重排
            self._dirty = True
            self.subjectsChanged.emit()
        self._notify_rank(
            f"排名刷新中止：网络不通（已完成 {ok} 条）")

    @Property(bool, notify=rankStateChanged)
    def rankRefreshing(self) -> bool:
        """是否正在刷新排名。"""
        try:
            return (self._rank_worker is not None
                    and self._rank_worker.isRunning())
        except RuntimeError:
            return False

    @Property(str, notify=rankStateChanged)
    def rankProgressText(self) -> str:
        """进度文案（如"刷新排名… 23/106"），空闲为空串。"""
        return self._rank_progress

    @Property(str, notify=rankStateChanged)
    def rankLastRefreshedText(self) -> str:
        """上次刷新时间的人话描述：「从未刷新」/「刚刚刷新」/「3 天前」。"""
        try:
            age = self._db.rank_refresh_age()
        except Exception:               # pragma: no cover - 防御性
            return ""
        if age is None:
            return "从未刷新"
        if age < 3600:
            return "刚刚刷新"
        if age < 86400:
            return f"{int(age / 3600)} 小时前"
        days = int(age / 86400)
        return "昨天" if days == 1 else f"{days} 天前"


    # ---------- 配置 ----------
    @Slot(str)
    def setSortMode(self, mode: str) -> None:
        """切换海报墙排序方式（名称 / 排名 / 日期）。"""
        if mode not in SORT_MODES:
            log.warning("未知的排序方式：%r（忽略）", mode)
            return
        if mode == self._sort_mode:
            return
        self._sort_mode = mode
        log.info("海报墙排序方式：%s", SORT_MODE_LABELS.get(mode, mode))
        self._dirty = True
        # 两个信号都要发：subjectsChanged 重排列表，sortModeChanged 更新排序胶囊选中态。
        self.sortModeChanged.emit()
        self.subjectsChanged.emit()

    @Property(str, notify=sortModeChanged)
    def sortMode(self) -> str:
        """当前排序方式。"""
        return self._sort_mode

    @Property("QVariantList", constant=True)
    def sortOptions(self) -> list[dict]:
        """排序选项（QML 渲染胶囊菜单用）。"""
        return [{"value": k, "label": SORT_MODE_LABELS[k]} for k in SORT_MODES]

    def set_display_mode(self, mode: str) -> None:
        """由 QmlApp 在启动或设置保存后调用。"""
        mode = mode if mode in (DISPLAY_FLAT, DISPLAY_GROUPED) else DISPLAY_FLAT
        if mode != self._display_mode:
            self._display_mode = mode
            self.reload()

    # ---------- 刷新 ----------
    @Slot()
    def reload(self) -> None:
        """标记缓存失效并通知 QML 重新取数。"""
        self._dirty = True
        self._inprogress_dirty = True
        self._eps_dirty = True
        self._tags_dirty = True
        self.subjectsChanged.emit()
        self.inProgressChanged.emit()
        self.watchedEpsChanged.emit()
        # 扫描/手动匹配会写 tag，海报墙筛选目录要跟着变。
        self.tagsBySubjectChanged.emit()
        # episodes() 是普通 Slot 无依赖追踪，必须显式通知已打开的详情页。
        self.episodesChanged.emit()

    @Slot()
    def reloadEpisodes(self) -> None:
        """只通知集数列表重取（不重建海报墙）。"""
        self.episodesChanged.emit()

    @Slot()
    def reloadInProgress(self) -> None:
        """只让「在看」列表重取数据，不发收藏状态通知。"""
        self._inprogress_dirty = True
        self.inProgressChanged.emit()

    @Slot()
    def reloadAfterCollectSync(self) -> None:
        """整批收藏同步完成后调用：刷新在看列表与收藏状态映射，不重建海报墙。

        同步会回填 `subjects.collect_type`，不补发 `collectTypeChanged` 的话
        海报墙筛选不会更新。参数传 0 表示批量变化，避免冒充单个条目。
        """
        self.reloadInProgress()
        self.collectTypeChanged.emit(0)

    # ---------- Bangumi 收藏列表 ----------
    @Property("QVariantList", notify=inProgressChanged)
    def inProgress(self) -> list[dict]:
        """Bangumi「在看」收藏与本地手动标成「在看」的条目。

        服务端部分来自 `inprogress_cache`，本地部分来自 `subjects.collect_type`；
        没配 Token 或未匹配 Bangumi 的用户也能在这一页看到手动标记的条目。
        额外字段：`localSubjectId`（本地条目主键）、`coverUrl`（仅本地缓存 URL）；
        `updatedAt` 取 `collection_updated_at`（收藏修改时间），为空时回落缓存写入时间。
        """
        return self._inprogress_items()

    def _inprogress_items(self) -> list[dict]:
        """在看列表（带缓存，与 `inProgressMeta` 共用）。"""
        if self._inprogress_dirty:
            self._inprogress_cache = self._load_inprogress()
            self._inprogress_dirty = False
        return self._inprogress_cache

    def _load_inprogress(self) -> list[dict]:
        """组装在看列表（仅 type=3）。"""
        try:
            # 缓存表里两类都有，本页只取「在看」
            items = self._db.load_inprogress_cache(collect_type=COLLECT_TYPE_DOING)
        except Exception as e:
            log.exception("读取在看缓存失败: %s", e)
            return []

        # 本地快照比缓存新：已改成其他状态的条目立刻去掉（0 = 未知，不过滤）
        try:
            local_types = self._db.subject_collect_types()
        except Exception as e:
            log.exception("读取本地收藏状态失败: %s", e)
            local_types = {}
        items = [
            it for it in items
            if local_types.get(int(it.bangumi_id or 0), COLLECT_TYPE_DOING)
            in (0, COLLECT_TYPE_DOING)
        ]

        # 上传统计一次查全量，避免逐条查询
        try:
            pend_map = self._db.pending_uploads()
            block_map = self._db.blocked_upload_counts()
        except Exception as e:
            log.exception("统计待补传失败: %s", e)
            pend_map, block_map = {}, {}

        out: list[dict] = []
        for it in items:
            # 本地关联：有同 bangumi_id 的条目就能跳详情
            local_id = 0
            try:
                local_id = self._db.find_subject_by_bangumi_id(it.bangumi_id) or 0
            except Exception:
                pass

            local_cover = ""
            # 本地条目的总集数，缓存缺集数时当兜底分母
            local_total = 0
            if local_id:
                try:
                    s = self._db.get_subject(local_id)
                    if s:
                        local_cover = self._cover_file_url(s.cover_path or "", s.id)
                        local_total = int(s.total_eps or 0)
                except Exception:
                    pass

            # 缓存缺失时不回落在 online URL，交给 QML 显示占位底色。
            # 进度取 max(缓存, 本地最大集号)：两边都可能落后，且只前进不回退；
            # 但本地 ep_index 是全系列累计编号，仅 ≤ total 时才与本季口径一致。
            # 只修正返回值不改库，且须在 _next_episode 之前算好（两处口径要一致）。
            # 分母：缓存缺集数时回落到本地 total_eps。
            cache_total = int(it.total_eps or 0)
            total = cache_total or local_total
            if cache_total <= 0 and local_total > 0:
                log.debug("缓存缺总集数（bgm=%s），改用本地条目 %s 的 %s 集",
                          it.bangumi_id, local_id, local_total)

            ep_status = int(it.ep_status or 0)
            if local_id:
                try:
                    local_max = self._db.max_watched_ep_index(local_id)
                    if total <= 0 or local_max <= total:
                        ep_status = max(ep_status, local_max)
                    elif local_max > ep_status:
                        log.debug(
                            "本地最大集号 %s 超出本季集数 %s，判为另一套编号，"
                            "进度仍用 Bangumi 的 %s（bgm=%s）",
                            local_max, total, ep_status, it.bangumi_id)
                except Exception as e:
                    log.warning("读取本地已看最大集号失败 subject_id=%s: %s",
                                local_id, e)

            next_ep_id, next_ep_hint = self._next_episode(local_id, ep_status)
            # 本地看过但 Bangumi 未标的集数，以及无 bangumi_ep_id 无法上传的集数
            pending_up = len(pend_map.get(local_id, []))
            blocked_up = int(block_map.get(local_id, 0))

            out.append({
                "bangumiId": int(it.bangumi_id or 0),
                "name": it.name or "",
                "nameCn": it.name_cn or "",
                "title": it.name_cn or it.name or "",
                # 只用本地缓存 URL，不让 QML 引擎联网取图
                "coverUrl": local_cover,
                "epStatus": ep_status,
                "totalEps": total,
                "collectType": int(it.collect_type or 2),
                "updatedAt": it.collection_updated_at or it.updated_at or "",
                "localSubjectId": local_id,
                "inLibrary": local_id > 0,
                "nextEpisodeId": next_ep_id,
                "nextEpisodeHint": next_ep_hint,
                "pendingUpload": pending_up,
                "blockedUpload": blocked_up,
            })

        # 本地标记的「在看」（未连 Bangumi）：追加在末尾并按名称排，
        # 不与服务端条目混排（两边 updatedAt 语义不同）。
        listed = {int(it.get("bangumiId") or 0) for it in out}
        try:
            locals_ = self._db.subjects_by_collect_type(COLLECT_TYPE_DOING)
        except Exception as e:
            log.exception("读取本地「在看」条目失败: %s", e)
            locals_ = []
        locals_.sort(key=lambda s: (s.name_cn or s.name or ""))
        for s in locals_:
            if int(s.bangumi_id or 0) and int(s.bangumi_id) in listed:
                continue                 # 缓存里已有这一部
            local_id = int(s.id)
            # 进度用本地已看集数，与详情页/订阅页同口径
            try:
                ep_status = self._db.count_locally_watched_eps(local_id)
            except Exception:
                ep_status = 0
            next_ep_id, next_ep_hint = self._next_episode(local_id, ep_status)
            out.append({
                "bangumiId": int(s.bangumi_id or 0),
                "name": s.name or "",
                "nameCn": s.name_cn or "",
                "title": s.name_cn or s.name or "",
                "coverUrl": self._cover_file_url(s.cover_path or "", local_id),
                "epStatus": int(ep_status),
                "totalEps": int(s.total_eps or 0),
                "collectType": COLLECT_TYPE_DOING,
                "updatedAt": s.updated_at or "",
                "localSubjectId": local_id,
                "inLibrary": True,
                "nextEpisodeId": next_ep_id,
                "nextEpisodeHint": next_ep_hint,
                "pendingUpload": len(pend_map.get(local_id, [])),
                "blockedUpload": int(block_map.get(local_id, 0)),
            })
        return out

    @Slot(result="QVariantList")
    def pendingUploads(self) -> list[dict]:
        """本地看过、Bangumi 未标的逐集清单（动态页「上传」小窗数据源）。

        一行 = 一集：{episodeId, bangumiEpId, subjectId, title, epIndex, epTitle}；
        title 为动漫名。判据与实际上传统一由 `Database.pending_uploads()` 给出。
        """
        try:
            pend_map = self._db.pending_uploads()
        except Exception as e:
            log.exception("统计待补传失败: %s", e)
            return []
        out: list[dict] = []
        for sid, eps in pend_map.items():
            try:
                subj = self._db.get_subject(int(sid))
            except Exception:
                subj = None
            if subj is None or not subj.bangumi_id:
                continue            # 没匹配到 Bangumi 的传不了
            title = subj.name_cn or subj.name or "（未命名条目）"
            for e in eps:
                out.append({
                    "episodeId": int(e["episode_id"]),
                    "bangumiEpId": int(e["bangumi_ep_id"]),
                    "subjectId": int(sid),
                    "title": title,
                    "epIndex": float(e["ep_index"] or 0),
                    "epTitle": e.get("ep_title") or "",
                })
        # 按动漫名 + 集号排，同一部的待传集挨在一起
        out.sort(key=lambda x: (x["title"], x["epIndex"]))
        return out

    @Slot(result=int)
    def blockedUploadCount(self) -> int:
        """本地看过但没有 Bangumi 集号、无法补传的集数。"""
        try:
            return sum(self._db.blocked_upload_counts().values())
        except Exception as e:
            log.exception("统计无法补传的集数失败: %s", e)
            return 0

    def _next_episode(self, subject_id: int, ep_status: int) -> tuple[int, str]:
        """返回下一集的本地集 ID 与播不了的原因；可播时原因为空串。

        ep_status 是本季第几集，而 watched_episodes.ep_index 是全系列累计序号，
        两者口径不同：优先用逐集记录取已看最大集号，没有记录时才退回 ep_status。
        规则：取 ep_index == 已看 + 1 的集；否则取第一个更靠后的集；都没有返回 0 与原因。
        """
        if subject_id <= 0:
            return 0, "未入库，无法播放"
        try:
            # 只考虑有本地文件的集
            eps = [e for e in self._db.list_episodes(subject_id)
                   if (e.file_path or "").strip()]
        except Exception as e:
            log.exception("查找下一集失败: %s", e)
            return 0, "读取本地集数失败（详见日志）"
        if not eps:
            return 0, "本地没有可播放的剧集文件"

        # 已看集号（与本地 ep_index 同口径）；无逐集记录时退回 ep_status
        seen = self._watched_max_index(subject_id)
        source = "watched_episodes"
        if seen <= 0:
            seen = int(ep_status or 0)
            source = "ep_status"

        want = float(seen) + 1
        for e in eps:                       # list_episodes 已按 ep_index 升序
            if abs(float(e.ep_index or 0) - want) < 1e-6:
                return int(e.id), ""
        later = [e for e in eps if float(e.ep_index or 0) > want]
        if later:
            nxt = float(later[0].ep_index or 0)
            # 起点不为 1（续篇连续编号）属正常，只记 debug；缺中间集才记 info
            first = float(eps[0].ep_index or 0)
            if want < first:
                log.debug("「下一集」按连续编号取第一集：本地从第 %g 集起编"
                          "（进度 %g 不在本地编号内，subject_id=%s，"
                          "进度取自 %s）", first, want, subject_id, source)
            else:
                log.info("「下一集」本地缺第 %g 集，跳过后取第 %g 集"
                         "（subject_id=%s，进度取自 %s）",
                         want, nxt, subject_id, source)
            return int(later[0].id), ""
        # 本地没有任何"第 want 集及以后"的集，区分两种成因
        if len({float(e.ep_index or 0) for e in eps}) == 1:
            # 所有集号相同 → 扫描时标题没解析出来
            return 0, ("本地集号异常（%d 集全是第 %g 集，扫描解析可能失败），"
                       "无法判断下一集" % (len(eps), float(eps[0].ep_index or 0)))
        return 0, ("本地没有更靠后的集了（已看到第 %d 集，本地共 %d 集）"
                   % (int(seen), len(eps)))

    def _watched_max_index(self, subject_id: int) -> int:
        """已看过的最大集号（sort 口径，仅逐集记录，无记录返回 0）。"""
        try:
            return int(self._db.max_ep_index_from_watched(subject_id))
        except Exception as e:
            log.warning("读取已看最大集号失败 subject_id=%s: %s", subject_id, e)
            return 0

    # ---------- 集级观看记录（动态页时间线）----------
    @Property("QVariantList", notify=watchedEpsChanged)
    def watchedEpisodes(self) -> list[dict]:
        """集级观看记录，按标记时间倒序（动态页 merged 模式数据源）。"""
        if self._eps_dirty:
            self._eps_cache = self._load_watched_eps()
            self._eps_dirty = False
        return self._eps_cache

    def _load_watched_eps(self) -> list[dict]:
        """组装集级观看记录列表。"""
        try:
            # 上限 5000：全量同步后约 1000+ 条，QML 侧做「加载更多」切片
            rows = self._db.list_watched_episodes(limit=5000)
        except Exception as e:
            log.exception("读取集级观看记录失败: %s", e)
            return []
        out: list[dict] = []
        for r in rows:
            # 本地关联：优先用表里的 subject_id，否则按 bangumi_id 现查
            local_id = int(r.get("subject_id") or 0)
            if not local_id:
                try:
                    local_id = self._db.find_subject_by_bangumi_id(
                        int(r.get("bangumi_id") or 0)) or 0
                except Exception:
                    pass
            out.append({
                "episodeId": int(r.get("bangumi_ep_id") or 0),
                "subjectId": local_id,
                "subjectName": r.get("subject_name") or "",
                "epIndex": float(r.get("ep_index") or 0),
                "epTitle": r.get("ep_name") or "",
                "watchedAt": r.get("watched_at") or "",
                "bangumiId": int(r.get("bangumi_id") or 0),
                "inLibrary": local_id > 0,
                "isInProgress": False,
                "isBangumi": True,        # 标记来源是 Bangumi（非本地播放记录）
            })
        return out

    @Slot()
    def reloadWatchedEpisodes(self) -> None:
        """标记集级记录缓存失效并通知 QML。"""
        self._eps_dirty = True
        self.watchedEpsChanged.emit()

    @Slot(result="QVariantMap")
    def watchedEpisodesMeta(self) -> dict:
        """集级记录的元信息（条数）。"""
        try:
            count = self._db.count_watched_episodes()
        except Exception:
            return {"count": 0, "ageSeconds": -1}
        return {"count": count, "ageSeconds": -1}

    @Property("QVariantMap", notify=inProgressChanged)
    def inProgressMeta(self) -> dict:
        """收藏页元信息（缓存年龄、条数、是否较旧）。

        条数取 `_inprogress_items()` 与列表保持一致；必须是有 notify 的 Property，
        否则 QML 绑定只在页面创建时算一次。
        """
        try:
            age = self._db.inprogress_cache_age()
            count = len(self._inprogress_items())
        except Exception as e:
            log.exception("读取在看缓存元信息失败: %s", e)
            return {"count": 0, "ageSeconds": -1, "stale": True}
        stale = age is None or age > STALE_CACHE_SECONDS
        return {
            "count": count,
            "ageSeconds": -1 if age is None else int(age),
            "stale": stale,
        }

    @Slot(int, result=bool)
    def needsRemoteRefresh(self, local_subject_id: int) -> bool:
        """播放结束后是否需要联网重拉收藏数据。

        条件（满足其一）：缓存超过 `STALE_CACHE_SECONDS`；或本地最大集号超出本季集数
        （跨篇章编号，本地推不出进度）。
        """
        # 未配置 Token 或 Bangumi 关闭时不自动拉取（必然 401）
        if not self._bangumi_enabled():
            return False
        if not getattr(self._api, "has_token", False):
            return False

        try:
            age = self._db.inprogress_cache_age()
        except Exception as e:                 # pragma: no cover - 防御性
            log.warning("读取收藏缓存年龄失败: %s", e)
            age = None
        if age is None or age > STALE_CACHE_SECONDS:
            return True

        if local_subject_id <= 0:
            return False
        try:
            s = self._db.get_subject(int(local_subject_id))
            if s is None:
                return False
            total = int(s.total_eps or 0)
            if total <= 0:
                return False        # 集数未知 → 与 _load_inprogress 同口径：用本地值
            return self._db.max_watched_ep_index(int(local_subject_id)) > total
        except Exception as e:                 # pragma: no cover - 防御性
            log.warning("判断是否需回查收藏数据失败 subject_id=%s: %s",
                        local_subject_id, e)
            return False

    # ---------- 条目列表 ----------
    @Property("QVariantList", notify=collectTypeChanged)
    def collectOptions(self) -> list[dict]:
        """收藏状态可选项 `[{value, text}]`（唯一来源，顺序与 Bangumi 官网一致）。"""
        # 静态选项，notify 实际不会触发；Property 需要挂一个信号才能正常绑定
        return [{"value": int(v), "text": t}
                for v, t in sorted(COLLECT_TYPE_NAMES.items())]

    @Property("QVariantMap", notify=collectTypeChanged)
    def collectTypes(self) -> dict:
        """本地主键 → 收藏状态（海报墙筛选用，随 `collectTypeChanged` 更新）。"""
        try:
            data = self._db.collect_types_by_subject_id()
        except Exception as e:
            log.exception("读取收藏状态映射失败: %s", e)
            return {}
        return {str(k): int(v) for k, v in data.items()}

    @Property("QVariantList", notify=subjectsChanged)
    def subjects(self) -> list[dict]:
        """全部条目（海报墙用）；grouped 模式按系列聚合为卡片。"""
        if self._dirty:
            self._subjects_cache = self._load_subjects()
            self._dirty = False
        return self._subjects_cache

    def _load_subjects(self) -> list[dict]:
        """加载并排序全部条目。"""
        try:
            rows = self._db.list_subjects()
        except Exception as e:
            log.exception("读取条目失败: %s", e)
            return []
        if self._display_mode == DISPLAY_GROUPED:
            out = self._build_groups(rows)
        else:
            out = [self._subject_to_dict(s) for s in rows]
        return self._apply_sort(out)

    def _apply_sort(self, items: list[dict]) -> list[dict]:
        """按 `self._sort_mode` 排序（缺值排最后）。"""
        if not items:
            return items
        mode = self._sort_mode
        if mode == SORT_BY_SCORE:
            # 按 Bangumi 排名升序：有 rank → rank；否则 score 降序；都缺 → 按名称
            def _key(d: dict) -> tuple:
                """生成排名排序键。"""
                rank = d.get("rank") or 0
                score = d.get("score") or 0.0
                if rank > 0:
                    return (0, rank, 0.0, "")
                if score > 0:
                    return (1, 0, -score, "")
                return (2, 0, 0.0, pinyin_key(
                    d.get("sortName") or d.get("title") or ""))

            return sorted(items, key=_key)
        if mode == SORT_BY_DATE:
            # 降序（新番在前），缺值排最后
            dated = [d for d in items if (d.get("airDate") or "") != ""]
            undated = [d for d in items if (d.get("airDate") or "") == ""]
            dated.sort(key=lambda d: d.get("airDate") or "", reverse=True)
            return dated + undated
        # 默认按名称（拼音）
        return sorted(
            items,
            key=lambda d: pinyin_key(d.get("sortName")
                                     or display_name(d.get("nameCn") or "",
                                                     d.get("title") or "")),
        )

    @Property("QVariantMap", notify=tagsBySubjectChanged)
    def tagsBySubject(self) -> dict:
        """条目 id → tag 名列表（海报墙 tag 筛选数据源，键为字符串）。"""
        if self._tags_dirty:
            self._tags_map = self._load_tags_map()
            self._tags_dirty = False
        return self._tags_map

    def _load_tags_map(self) -> dict:
        """全库 tag 映射，已剔除制作公司 tag（公司由 `studio` 字段单独展示）。"""
        try:
            raw = self._db.all_subject_tags()
        except Exception as e:
            log.exception("读取条目 tag 映射失败: %s", e)
            return {}
        return {str(sid): [n for n in names if not is_studio_name(n)]
                for sid, names in raw.items()}

    # ---------- 单条 ----------
    @Slot(int, result="QVariantMap")
    def subject(self, subject_id: int) -> dict:
        """按本地主键取单条详情。"""
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return {}
        return self._subject_to_dict(s) if s else {}

    @Slot(int, result=bool)
    def openSubjectPage(self, subject_id: int) -> bool:
        """在系统默认浏览器打开该条目的 Bangumi 页面。

        传本地主键而非 URL：站点地址只在此处定义，且不向 QML 开放任意链接。
        未关联 Bangumi 的条目返回 False。
        """
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return False
        bangumi_id = int(s.bangumi_id or 0) if s else 0
        if bangumi_id <= 0:
            log.info("条目 %s 未关联 Bangumi，无法打开网页", subject_id)
            return False
        url = f"https://bangumi.tv/subject/{bangumi_id}"
        ok = QDesktopServices.openUrl(QUrl(url))
        log.info("打开 Bangumi 页面：%s（%s）", url, "成功" if ok else "失败")
        return bool(ok)

    @Slot(int, result=bool)
    def openSubjectFolder(self, subject_id: int) -> bool:
        """在文件资源管理器打开该条目的媒体库目录；目录不存在返回 False。"""
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return False
        folder = (s.folder_path or "").strip() if s else ""
        if not folder:
            log.info("条目 %s 没有媒体库目录，无法打开", subject_id)
            return False
        p = Path(folder)
        if not p.exists():
            log.warning("条目 %s 的目录已不存在：%s", subject_id, folder)
            return False
        ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        log.info("打开媒体库目录：%s（%s）", folder, "成功" if ok else "失败")
        return bool(ok)

    @Slot(str)
    def copyText(self, text: str) -> None:
        """把文本写入系统剪贴板。"""
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(text or "")

    @Slot(int, result="QVariantList")
    def episodes(self, subject_id: int) -> list[dict]:
        """条目的集数列表（详情页用），按 ep_index 升序。"""
        try:
            eps = self._db.list_episodes(subject_id)
        except Exception as e:
            log.exception("读取集数 %s 失败: %s", subject_id, e)
            return []
        return [self._episode_to_dict(e) for e in eps]

    @Slot(int, result="QVariantList")
    def series_siblings(self, subject_id: int) -> list[dict]:
        """同系列的其他季（详情页「同系列」切换用），按放送时间升序。

        排序键：(有无日期, 日期, 有无季数, 季数, 标题)；放送日期取自 tag。
        """
        try:
            cur = self._db.get_subject(subject_id)
            if cur is None or not (cur.series_name or "").strip():
                return []
            series = cur.series_name.strip()
            siblings = [
                s for s in self._db.list_subjects()
                if (s.series_name or "").strip() == series and s.id != subject_id
            ]
            # 一次取全量 tag，避免逐条查库
            tags_map = self._db.all_subject_tags()

            def sort_key(s) -> tuple:
                """生成系列排序键。"""
                title = s.name_cn or s.name or ""
                tags = tags_map.get(s.id) or []
                date_key = _air_date_key(tags)
                season = extract_season(title, "all")
                return (
                    0 if date_key is not None else 1,
                    date_key if date_key is not None else 0,
                    0 if season is not None else 1,
                    float(season) if season is not None else 0.0,
                    title,
                )

            siblings.sort(key=sort_key)
            return [self._subject_to_dict(s) for s in siblings]
        except Exception as e:
            log.exception("读取同系列失败: %s", e)
            return []

    @Slot(int, result="QVariantList")
    def timeline(self, limit: int = 200) -> list[dict]:
        """观看动态时间线（动态页用）。"""
        try:
            entries = self._db.list_watched_timeline(limit=limit)
        except Exception as e:
            log.exception("读取时间线失败: %s", e)
            return []
        return [
            {
                "episodeId": e.episode_id,
                "subjectId": e.subject_id,
                "subjectName": e.subject_name or "",
                "epIndex": float(e.ep_index or 0),
                "epTitle": e.ep_title or "",
                "watchedAt": e.watched_at or "",
            }
            for e in entries
        ]

    @Slot(int, result="QVariantMap")
    def stats(self, subject_id: int) -> dict:
        """条目统计：已看 / 总数。海报卡片副标题用。"""
        try:
            eps = self._db.list_episodes(subject_id)
        except Exception as e:
            log.exception("统计条目 %s 失败: %s", subject_id, e)
            return {"watched": 0, "total": 0}
        return {
            "watched": sum(1 for e in eps if e.watched),
            "total": len(eps),
        }

    # ---------- 海报管理（更换 / 恢复原版）----------
    #
    # 原版海报是 `covers/<sid>.<ext>`，自定义海报另存为 `covers/<sid>_custom.<ext>`；
    # 恢复原版只是把 cover_path 指回原路径（零下载）。

    @Slot(int, result="QVariantMap")
    def coverInfo(self, subject_id: int) -> dict:
        """当前海报状态（更换海报小窗数据源）。

        返回 coverUrl / isCustom / hasOriginal / missing；
        isCustom 仅在路径存在且与原版缓存文件不同时为 True。
        """
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return {}
        if s is None:
            return {}

        original = self._original_cover_path(s)
        has_original = bool(s.cover_url)
        cur_str = (s.cover_path or "").strip()

        cur_exists = False
        if cur_str:
            try:
                cur_exists = Path(cur_str).exists()
            except OSError:
                cur_exists = False
        if not cur_str or not cur_exists:
            # 文件没了但原版还在 → 显示指向原版，避免留白（幂等）
            fallback_url = ""
            if has_original and original.exists():
                fallback_url = self._cover_file_url(str(original), s.id)
            return {
                "coverUrl": fallback_url,
                "isCustom": False,
                "hasOriginal": has_original,
                "missing": True,        # 供小窗提示"原海报文件已丢失"
            }

        # 与原版比对
        cur = Path(cur_str)
        try:
            is_custom = cur.resolve() != original.resolve()
        except OSError:
            is_custom = str(cur) != str(original)

        return {
            "coverUrl": self._cover_file_url(cur_str, s.id),
            "isCustom": is_custom,
            "hasOriginal": has_original,
            "missing": False,
        }

    @Slot(result=str)
    def pickImage(self) -> str:
        """选择本地图片（自定义海报）。取消返回空串。"""
        path, _ = QFileDialog.getOpenFileName(
            None, "选择海报图片", "",
            "图片文件 (*.jpg *.jpeg *.png *.webp *.bmp *.gif);;所有文件 (*)",
        )
        return path or ""

    @Slot(int, str, result="QVariantMap")
    def setCustomCover(self, subject_id: int, image_path: str) -> dict:
        """把用户选的图片设为该条目的海报。"""
        src = Path(image_path or "")
        if not src.exists():
            return {"ok": False, "message": "图片文件不存在"}
        # 后缀不可信，实际解码一次再收
        if QImage(str(src)).isNull():
            return {"ok": False, "message": "无法读取该图片文件"}

        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return {"ok": False, "message": "读取条目失败（详见日志）"}
        if s is None:
            return {"ok": False, "message": "条目不存在"}

        ext = src.suffix.lower() or ".jpg"
        dst = covers_dir() / f"{subject_id}_custom{ext}"
        try:
            if src.resolve() != dst.resolve():      # 重复选同一张时跳过自拷贝
                shutil.copyfile(src, dst)
            # 换了扩展名后旧的自定义文件会残留，顺手清掉
            self._remove_custom_files(subject_id, keep=dst)
        except Exception as e:
            log.exception("复制自定义海报失败：《%s》（subject_id=%s）",
                          self._subject_label(s), subject_id)
            return {"ok": False, "message": "复制图片失败：%s" % e}

        try:
            self._db.set_cover_path(subject_id, str(dst))
        except Exception as e:
            log.exception("写入自定义海报失败：《%s》（subject_id=%s）",
                          self._subject_label(s), subject_id)
            return {"ok": False, "message": "写入失败：%s" % e}

        log.info("自定义海报已设置：《%s》（subject_id=%s）→ %s",
                 self._subject_label(s), subject_id, dst)
        self._notify_cover_changed(subject_id)
        return {"ok": True, "message": "海报已更换"}

    @Slot(int, result="QVariantMap")
    def restoreCover(self, subject_id: int) -> dict:
        """恢复 Bangumi 原版海报。

        正常只把 cover_path 指回原版缓存；缓存被清理过才重新下载。
        """
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return {"ok": False, "message": "读取条目失败（详见日志）"}
        if s is None:
            return {"ok": False, "message": "条目不存在"}
        if not s.cover_url:
            return {"ok": False, "message": "没有原版海报可恢复（条目未匹配 Bangumi）"}

        label = self._subject_label(s)
        original = self._original_cover_path(s)
        if not original.exists():
            if not self._bangumi_enabled():
                log.info("Bangumi 已关闭，无法重新下载原版海报：《%s》（subject_id=%s）",
                         label, subject_id)
                return {"ok": False,
                        "message": "Bangumi 已关闭，无法重新下载原版海报"}
            # 按 bangumi_id 重新下载，与 scanner/match 的命名一致
            log.info("原版海报缓存不存在，重新下载：《%s》（subject_id=%s）← %s",
                     label, subject_id, s.cover_url)
            try:
                original = download_cover(
                    s.bangumi_id or s.id, s.cover_url, timeout=10.0,
                    label=label)
            except Exception as e:
                log.warning("原版海报重新下载失败：《%s》（subject_id=%s）: %s",
                            label, subject_id, e)
            # download 失败时返回占位图路径，这里再查一次落盘结果
            if not original.exists():
                return {"ok": False, "message": "原版海报下载失败，请检查网络后重试"}

        try:
            self._db.set_cover_path(subject_id, str(original))
        except Exception as e:
            log.exception("恢复原版海报失败：《%s》（subject_id=%s）",
                          label, subject_id)
            return {"ok": False, "message": "写入失败：%s" % e}

        # 放在写库之后：删除失败最多留个孤儿文件，不会出现库指向已删文件
        self._remove_custom_files(subject_id)

        log.info("已恢复原版海报：《%s》（subject_id=%s）→ %s",
                 label, subject_id, original)
        self._notify_cover_changed(subject_id)
        return {"ok": True, "message": "已恢复原版海报"}

    @Slot(int, result="QVariantMap")
    def deleteSubject(self, subject_id: int) -> dict:
        """从库中删除该条目（只删记录，不动磁盘上的视频文件）。

        Returns:
            {ok, message}。
        """
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return {"ok": False, "message": "读取条目失败（详见日志）"}
        if s is None:
            return {"ok": False, "message": "条目不存在（可能已被删除）"}

        label = self._subject_label(s)
        try:
            self._db.delete_subject(subject_id)
        except Exception as e:
            log.exception("删除条目失败：《%s》（subject_id=%s）", label, subject_id)
            return {"ok": False, "message": "删除失败：%s" % e}

        # 自定义海报随条目清理；放在写库之后，失败只留孤儿文件
        self._remove_custom_files(subject_id)

        log.info("已删除条目：《%s》（subject_id=%s，media files kept on disk）",
                 label, subject_id)

        self.reload()
        return {"ok": True,
                "message": "已删除「%s」（磁盘文件保留）" % label}

    @staticmethod
    def _remove_custom_files(subject_id: int, keep: Optional[Path] = None) -> None:
        """删除该条目的自定义海报文件；`keep` 指定保留的新文件。"""
        try:
            for old in covers_dir().glob(f"{subject_id}_custom.*"):
                if keep is not None and old == keep:
                    continue
                old.unlink(missing_ok=True)
                log.debug("已删除旧的自定义海报文件：%s", old)
        except OSError as e:
            log.warning("清理自定义海报文件失败 subject_id=%s: %s", subject_id, e)

    @staticmethod
    def _subject_label(s: Subject) -> str:
        """日志用的条目名：中文名优先，退回原名，最后占位。"""
        return (s.name_cn or s.name or "").strip() or "（未命名条目）"

    # ---------- 条目标签（详情页展示 + 编辑）----------
    @Slot(int, result="QVariantList")
    def subjectTags(self, subject_id: int) -> list[dict]:
        """该条目的 tag 列表（详情页展示与编辑数据源）。

        返回项 {name, isApi, deleted}；deleted=True 的项只在编辑模式置灰可见。
        """
        try:
            return self._db.list_subject_tags(subject_id)
        except Exception as e:
            log.exception("读取条目标签失败 subject_id=%s: %s", subject_id, e)
            return []

    @Slot(int, "QVariantList", "QVariantList", result="QVariantMap")
    def saveSubjectTags(
        self,
        subject_id: int,
        api_states: list,
        user_names: list,
    ) -> dict:
        """保存详情页的 tag 编辑结果。

        Args:
            subject_id: 本地条目主键。
            api_states: 接口 tag 最终状态 `[{name, deleted}]`，只更新删除标记。
            user_names: 用户 tag 最终名单（顺序即展示顺序），整体替换。

        Returns:
            {ok, message}。
        """
        try:
            # 清洗：去空白、大小写不敏感去重
            states: list[dict] = []
            seen: set[str] = set()
            for st in api_states or []:
                if not isinstance(st, dict):
                    continue
                name = str(st.get("name") or "").strip()
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                states.append({"name": name, "deleted": bool(st.get("deleted"))})

            names: list[str] = []
            for n in user_names or []:
                name = str(n or "").strip()
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                names.append(name)

            self._db.save_edited_tags(subject_id, states, names)
        except Exception as e:
            log.exception("保存条目标签失败 subject_id=%s: %s", subject_id, e)
            return {"ok": False, "message": "保存失败：%s" % e}

        log.info("条目标签已保存：subject_id=%s（api %s 项，user %s 项）",
                 subject_id, len(states), len(names))
        self.tagsChanged.emit(subject_id)
        return {"ok": True, "message": "标签已保存"}

    @Slot(int)
    def requestTagFetch(self, subject_id: int) -> None:
        """进入详情页时异步补拉前 10 个 tag 与制作公司；静默，只写日志。

        幂等：tag 与制作公司都齐了才跳过；同一时刻只跑一个 worker，
        期间请求只记最后一个 subject_id，当前完成后接续。
        """
        if not self._bangumi_enabled():
            return
        if self._tag_worker is not None and self._tag_worker.isRunning():
            self._tag_fetch_pending = int(subject_id)
            log.info("标签拉取进行中，%s 排队等待", subject_id)
            return
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return
        if s is None or not s.bangumi_id:
            return                      # 未匹配 Bangumi：无可拉取
        need_tags = not self._db.has_subject_tags(subject_id)
        # 公司只有部分条目有，取不到时每次进入都会多试一次（极廉价）
        need_studio = not (s.studio or "").strip()
        if not need_tags and not need_studio:
            return                      # 都齐了（幂等）
        if self._api is None:
            log.warning("Bangumi 客户端未就绪，跳过标签拉取 subject_id=%s",
                        subject_id)
            return

        log.info("开始拉取条目标签：subject_id=%s", subject_id)
        self._start_tag_worker(int(subject_id), int(s.bangumi_id),
                               need_tags, need_studio)

    def _start_tag_worker(self, subject_id: int, bangumi_id: int,
                          need_tags: bool = True,
                          need_studio: bool = True) -> None:
        """启动标签拉取 worker。"""
        w = _TagFetchWorker(self._db, self._api,
                            subject_id, bangumi_id, need_tags, need_studio)
        w.done.connect(self._on_tag_fetch_done)
        # 引用留到 finished 才摘（不能挂在 done 上）
        w.finished.connect(lambda: self._retire_tag_worker(w))
        self._tag_worker = w
        w.start()

    def _retire_tag_worker(self, w: _TagFetchWorker) -> None:
        """线程真正结束后摘引用并接续排队的那一条。

        不能在 `_on_tag_fetch_done` 里接续：那时旧线程还在跑，
        覆盖 `_tag_worker` 会触发 Qt6 的 qFatal（进程直接退出）。
        """
        if self._tag_worker is not w:
            return                  # 已被后来者顶替：别动别人的引用
        retire_worker(self, "_tag_worker", w)
        pending = self._tag_fetch_pending
        self._tag_fetch_pending = None
        if pending:
            self.requestTagFetch(pending)

    def _on_tag_fetch_done(self, subject_id: int, ok: bool, message: str,
                           studio_written: bool = False) -> None:
        """处理标签拉取结果并通知界面；结果只写日志。"""
        # 这里不摘 _tag_worker：done 时线程还在跑，见 _retire_tag_worker
        if ok:
            self.tagsChanged.emit(subject_id)
            # 新 tag 要进海报墙筛选目录
            self._tags_dirty = True
            self.tagsBySubjectChanged.emit()
        if studio_written:
            # 公司写在 subjects 里，需要海报墙重取
            self._dirty = True
            self.subjectsChanged.emit()
        if message:
            log.log(logging.INFO if ok else logging.WARNING,
                    "标签拉取%s subject_id=%s：%s",
                    "完成" if ok else "未成功", subject_id, message)

    def waitTagWorker(self, ms: int = 3000) -> None:
        """退出时等待进行中的标签拉取线程（QmlApp.shutdown 调用）。"""
        w = self._tag_worker
        if w is not None and w.isRunning():
            log.info("等待标签拉取线程结束…")
            w.wait(ms)

    # ---------- 收藏状态（想看 / 看过 / 在看 / 搁置 / 抛弃）----------
    @Slot(int)
    def requestCollectType(self, subject_id: int) -> None:
        """进入详情页时补齐该条目的收藏状态。

        两段式：① 收藏同步缓存有答案就同步落库并通知（秒显）；
        ② 有 Token 时再回查网络（每条目每会话最多一次），以网络为准。
        本地快照不参与判断；`_collect_queried` 防止 0 结果自激成无限回查。
        """
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            return
        if s is None or not s.bangumi_id:
            return
        if int(subject_id) in self._collect_queried:
            return                       # 本次运行已查过（含"未收藏"）
        # 先登记再动手：连续两次 load() 可能在回写前都走到这里
        self._collect_queried.add(int(subject_id))

        # ① 缓存有答案：同步落库并通知，让选中态与海报同帧出现。
        # 以缓存为准、不看本地快照；值没变则什么都不做。
        cached = 0
        try:
            cached = self._db.cached_collect_type(int(s.bangumi_id))
        except Exception as e:
            log.warning("读取收藏缓存失败 subject_id=%s: %s", subject_id, e)
        if cached:
            if cached != int(s.collect_type or 0):
                try:
                    # local_change=False：值来自同步缓存，非用户修改
                    self._db.set_subject_collect_type(int(subject_id), cached,
                                                      local_change=False)
                except Exception as e:
                    log.warning("写入收藏状态快照失败 subject_id=%s: %s",
                                subject_id, e)
                self._dirty = True
                self.collectTypeChanged.emit(int(subject_id))
            return

        # ② 有 Token 则回查网络为准（缓存只是秒显加速）；
        # 无 Token 时 GET 必然 401，直接返回，本地值即唯一事实来源。
        if not self._can_write_remote():
            return
        self._start_collect_worker(int(subject_id), int(s.bangumi_id), 0)

    @Slot(int, int)
    def setCollectType(self, subject_id: int, collect_type: int) -> None:
        """把该条目设为某个收藏状态（详情页点击状态按钮时调用）。

        两种模式：① 有 bangumi_id 且可写远端 → 先写远端，成功才落本地；
        ② 否则只写本地并在状态栏说明不会同步。
        任何提前返回都必须发 `collectTypeChanged`，否则 QML 侧按钮永久禁用。
        """
        if collect_type not in COLLECT_TYPE_NAMES:
            log.warning("非法的收藏状态：%s（subject_id=%s）",
                        collect_type, subject_id)
            self.collectTypeChanged.emit(int(subject_id))
            return
        try:
            s = self._db.get_subject(subject_id)
        except Exception as e:
            log.exception("读取条目 %s 失败: %s", subject_id, e)
            self.collectTypeChanged.emit(int(subject_id))
            return
        if s is None:
            self.collectTypeChanged.emit(int(subject_id))
            return
        if int(s.collect_type or 0) == int(collect_type):
            # 状态无变化，但仍要发通知解锁界面
            self.collectTypeChanged.emit(int(subject_id))
            return
        # 名字只给日志用
        name = s.name_cn or s.name or ""
        if not s.bangumi_id or not self._can_write_remote():
            if not self._bangumi_enabled():
                why = "Bangumi 已关闭"
            elif not s.bangumi_id:
                why = "该条目未关联 Bangumi"
            else:
                why = "未配置 Bangumi Token"
            self._set_collect_type_local(
                int(subject_id), int(collect_type),
                why, subject_name=name)
            return
        self._start_collect_worker(
            int(subject_id), int(s.bangumi_id), int(collect_type),
            subject_name=name)

    def _can_write_remote(self) -> bool:
        """能否写入远端（总开关开启、客户端存在且配置了 Token）。"""
        return self._bangumi_enabled() and bool(
            getattr(self._api, "has_token", True))

    def _set_collect_type_local(self, subject_id: int, collect_type: int,
                                why: str, subject_name: str = "") -> None:
        """只写本地快照（setCollectType 模式 ②）。

        Args:
            subject_id: 本地条目 id。
            collect_type: 目标收藏状态。
            why: 无法写远端的原因，仅用于日志。
            subject_name: 条目显示名，仅用于日志。
        """
        try:
            self._db.set_subject_collect_type(subject_id, collect_type)
        except Exception as e:
            log.exception("写入收藏状态失败《%s》subject_id=%s: %s",
                          subject_name or "?", subject_id, e)
            self.statusMessage.emit("保存失败（详见日志）")
            self.collectTypeChanged.emit(int(subject_id))
            return
        log.info("收藏状态仅写本地：《%s》（subject_id=%s）→ %s（%s · %s）",
                 subject_name or "?", subject_id, collect_type,
                 COLLECT_TYPE_NAMES.get(collect_type, "?"), why)
        self._dirty = True
        # 「在看」页要立刻反映变化
        self._inprogress_dirty = True
        self.inProgressChanged.emit()
        self.collectTypeChanged.emit(int(subject_id))
        self.statusMessage.emit(
            "已标记「%s」（仅本地）"
            % COLLECT_TYPE_NAMES.get(collect_type, ""))

    def _start_collect_worker(self, subject_id: int, bangumi_id: int,
                              write_type: int,
                              subject_name: str = "") -> None:
        """启动收藏状态 worker。"""
        w = _CollectTypeWorker(self._db, self._api, subject_id, bangumi_id,
                               write_type, subject_name=subject_name)
        self._collect_workers.append(w)
        w.done.connect(self._on_collect_type_done)
        w.finished.connect(lambda: self._drop_collect_worker(w))
        w.start()

    def _drop_collect_worker(self, w: "_CollectTypeWorker") -> None:
        """线程结束后移除引用并回收。"""
        try:
            self._collect_workers.remove(w)
        except ValueError:
            pass
        w.deleteLater()

    def _on_collect_type_done(self, subject_id: int, ok: bool, message: str,
                              new_type: int) -> None:
        """处理收藏状态读写结果并通知界面。"""
        # 无论 new_type 是否为 0 都要通知 QML，否则界面无法解锁 collectBusy。
        # 不能改成 subjectsChanged：那会重建全部海报卡片。
        self._dirty = True
        # 「在看」列表也要失效
        self._inprogress_dirty = True
        self.inProgressChanged.emit()
        self.collectTypeChanged.emit(subject_id)
        if message:
            self.statusMessage.emit(message)

    def waitCollectWorkers(self, ms: int = 3000) -> None:
        """退出时等待进行中的收藏状态线程（QmlApp.shutdown 调用）。"""
        for w in list(self._collect_workers):
            if w.isRunning():
                log.info("等待收藏状态线程结束…")
                w.wait(ms)

    def _original_cover_path(self, s: Subject) -> Path:
        """原版海报的本地缓存路径（按实际情况探测）。

        按 bangumi_id → subject_id 探测真实文件；未匹配 Bangumi 时只用 subject_id，
        且不兜底造路径，避免误命中其他条目的文件。
        """
        keys = [k for k in (s.bangumi_id, s.id) if k]
        found = known_cover_files(*keys)
        if found:
            return found[0]
        if not s.bangumi_id:
            # 没有 Bangumi 来源就没有原版，给一个必定不存在的路径
            return covers_dir() / f"{s.id}_no_original"
        return cover_path_for(s.bangumi_id, s.cover_url or "")

    def _notify_cover_changed(self, subject_id: int) -> None:
        """海报写库后的统一收尾：版本号 +1、失效缓存、通知 QML。"""
        self._cover_revs[subject_id] = self._cover_revs.get(subject_id, 0) + 1
        self._dirty = True
        self.subjectsChanged.emit()
        self.coverChanged.emit(subject_id)

    def _cover_file_url(self, path: str, subject_id: int) -> str:
        """封面路径 → file:// URL，附 `?v=` 版本号防 QML 图片缓存。"""
        url = as_file_url(path)
        if not url:
            return ""
        rev = self._cover_revs.get(subject_id, 0)
        return url + "?v=%d" % rev if rev > 0 else url

    # ---------- 转换 ----------
    def _subject_to_dict(self, s: Subject) -> dict:
        """条目转为 QML 可用的 dict。"""
        return {
            "id": s.id,
            "bangumiId": s.bangumi_id or 0,
            "name": s.name or "",
            "nameCn": s.name_cn or "",
            "title": s.name_cn or s.name or "",
            # 评分 0~10；0 = 还没拉到
            "score": float(s.score) if s.score else 0.0,
            "airDate": s.air_date or "",
            # Bangumi 站内排名，0 = 未排名；「按排名」排序的主依据
            "rank": int(s.rank or 0),
            # 排序键用的名字（中文名优先）
            "sortName": display_name(s.name_cn or "", s.name or ""),
            "seriesName": s.series_name or "",
            # 别名以空格拼接：QML 侧做子串搜索，空格分隔避免跨别名误命中
            "aliases": " ".join(
                Database.aliases_from_text(s.aliases)),
            # 动画制作公司；合作署名以 " / " 分隔
            "studio": s.studio or "",
            # 集数按顺序与官方配对（猜的，详情页据此提示）
            "epAlignOrder": (s.ep_align or "") == "order",
            # 收藏状态 0~5，0 时由 requestCollectType 异步回查
            "collectType": int(s.collect_type or 0),
            "matchState": s.match_state or "auto",
            # 0 = 纯本地条目；海报墙角标/筛选看它而非 matchState
            "bangumiId": int(s.bangumi_id or 0),
            "totalEps": int(s.total_eps or 0),
            "folderPath": s.folder_path or "",
            # 带 ?v= 版本号，换海报后同路径也能刷新
            "coverUrl": self._cover_file_url(s.cover_path or "", s.id),
            "isGroup": False,
            "childCount": 1,
            "childIds": [s.id],
        }

    @staticmethod
    def _episode_to_dict(e: Episode) -> dict:
        """集数转为 QML 可用的 dict。"""
        return {
            "id": e.id,
            "subjectId": e.subject_id,
            "epIndex": float(e.ep_index or 0),
            # 非正片标签（SP01 等），非空时 QML 显示它而非 epIndex
            "epLabel": e.ep_label or "",
            "title": e.title or "",
            "filePath": e.file_path or "",
            "watched": bool(e.watched),
            "progress": float(e.watch_progress or 0.0),
            "watchedAt": e.watched_at or "",
        }

    def _build_groups(self, rows: list[Subject]) -> list[dict]:
        """按 series_name 聚合为系列卡片。"""
        groups: "OrderedDict[str, list[Subject]]" = OrderedDict()
        for s in rows:
            groups.setdefault((s.series_name or "").strip(), []).append(s)

        out: list[dict] = []
        for series, items in groups.items():
            # 无系列名或只有一部 → 平铺展示
            if not series or len(items) == 1:
                out.append(self._subject_to_dict(items[0]))
                continue
            watched = total = 0
            for s in items:
                eps = self._db.list_episodes(s.id)
                total += len(eps) or (s.total_eps or 0)
                watched += sum(1 for e in eps if e.watched)
            cover_subj = next((s for s in items if s.cover_path), None)
            d = self._subject_to_dict(items[0])
            # 合并系列内所有正式名与别名作搜索文本：
            # 下面会把 title/name/nameCn 统一换成系列名，不并入就会搜不到成员名。
            merged: list[str] = []
            seen_alias: set[str] = set()
            for s in items:
                for a in (*Database.aliases_from_text(s.aliases),
                          s.name_cn or "", s.name or ""):
                    a = a.strip()
                    if a and a not in seen_alias and a != series:
                        seen_alias.add(a)
                        merged.append(a)
            # 制作公司合并整个系列，任一季的公司都能筛到
            studios: list[str] = []
            for s in items:
                for name in (s.studio or "").split("/"):
                    name = name.strip()
                    if name and name not in studios:
                        studios.append(name)
            # 分组卡片需重算排序字段：sortName 用系列名，score 取最高，
            # airDate 取最早，rank 取最好（数字最小）。
            scores = [s.score for s in items if s.score]
            dates = [s.air_date for s in items if s.air_date]
            ranks = [s.rank for s in items if s.rank]
            d.update({
                "title": series,
                "name": series,
                "nameCn": series,
                "sortName": series,
                "score": max(scores) if scores else 0.0,
                "airDate": min(dates) if dates else "",
                "rank": min(ranks) if ranks else 0,
                "aliases": " ".join(merged),
                "coverUrl": self._cover_file_url(cover_subj.cover_path, cover_subj.id)
                            if cover_subj else "",
                "studio": " / ".join(studios),
                "isGroup": True,
                "childCount": len(items),
                "childIds": [s.id for s in items],
                "watchedEps": watched,
                "totalEps": total,
            })
            out.append(d)
        return out
