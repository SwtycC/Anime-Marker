"""扫描桥接：把 ScanWorker（QThread）的进度与结果转给 QML。

QML 不能直接持有 QThread；这里用一层 QObject 包装，把信号原样转发并追加
QML 友好的聚合字段（百分比、结论文案）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Property, Signal, Slot

from app.core.bangumi_api import BangumiClient
from app.core.config import Config
from app.core.database import Database
from app.core.scanner import ScanWorker

log = logging.getLogger(__name__)

# 季数识别与多季展示的固定方案（界面已移除，写死在此；qml_app 也用同一值）。
SEASON_MODE = "cn"        # 识别「第X季 / S1 / Season 1」，不含罗马数字
SEASON_DISPLAY = "flat"   # 多季平铺（不聚合为系列卡片）


class ScannerBridge(QObject):
    """扫描控制器。"""

    # ---- 状态（QML 绑定用）----
    runningChanged = Signal()
    progressChanged = Signal(int, int)      # current, total
    logMessage = Signal(str)
    finished = Signal(int, int)             # matched, pending
    failed = Signal(str)
    # 本次扫描的结论文案变了（见 resultSummary）
    resultSummaryChanged = Signal()
    # 「添加动漫」完成：携带新入库条目的 subject_id（0 = 未入库，如待确认）
    subjectAdded = Signal(int)
    # 某条目因网络/接口失败而未匹配上：(名称, 原因摘要)
    matchFailed = Signal(str, str)

    def __init__(
        self,
        db: Database,
        config: Config,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化扫描控制器。"""
        super().__init__(parent)
        self._db = db
        self._config = config
        self._api: Optional[BangumiClient] = None
        self._worker: Optional[ScanWorker] = None
        self._running = False
        self._current = 0
        self._total = 0
        # 本次扫描的统计
        self._matched = 0
        self._pending = 0
        # 扫描完成后由 QmlApp 注入的回调（用于刷新 LibraryBridge）
        self._on_finished_hook = None
        # 本次扫描是否为单条目重扫（决定完成后要不要发起在看/动态同步）
        self._single_scan = False
        # 本次扫描是否由用户手动触发（False 时 QML 不弹提示条）
        self._manual = True
        # 本次是否为「添加动漫」（弹窗选目录发起），完成后经 subjectAdded 回传新条目 id
        self._adding = False
        # 本次「添加动漫」新入库的 subject_id（0 = 未入库）
        self._added_subject_id = 0
        # 本次「添加动漫」是否勾选了匹配（决定播报要不要提"未匹配"）
        self._last_match_requested = True
        # 详情页重扫的目标条目本来就关联 Bangumi 吗（决定"没重新匹配"是否报未匹配）
        self._target_linked = False
        # 本轮是否有条目匹配失败但保留了原有 Bangumi 匹配（结论据此改写）
        self._kept_match = False
        # 本次扫描的结论文案（空串 = 还没扫过）
        self._result_summary = ""

    def set_api(self, api: BangumiClient) -> None:
        """注入 Bangumi 客户端。"""
        self._api = api

    def _bangumi_enabled(self) -> bool:
        """Bangumi 客户端存在且未被关闭时返回 True。"""
        return bool(self._api is not None
                    and getattr(self._api, "enabled", True))

    def set_finished_hook(self, hook) -> None:
        """扫描结束时调用（QmlApp 用来让 LibraryBridge 刷新）。"""
        self._on_finished_hook = hook

    # ---------- 状态属性 ----------
    @Property(bool, notify=runningChanged)
    def running(self) -> bool:
        """是否正在扫描。"""
        return self._running

    @Property(int, notify=progressChanged)
    def current(self) -> int:
        """已完成条数。"""
        return self._current

    @Property(int, notify=progressChanged)
    def total(self) -> int:
        """总条数。"""
        return self._total

    @Property(float, notify=progressChanged)
    def percent(self) -> float:
        """进度百分比 0~100，QML 进度条直接绑这个。"""
        if self._total <= 0:
            return 0.0
        return min(100.0, self._current * 100.0 / self._total)

    @Property(bool, notify=runningChanged)
    def singleScan(self) -> bool:
        """本次扫描是否为单个目录（「添加动漫」或详情页重扫）。"""
        return self._single_scan

    @Property(bool, notify=runningChanged)
    def manual(self) -> bool:
        """本次扫描是否由用户手动触发。"""
        return self._manual

    @Property(bool, notify=runningChanged)
    def lastMatchRequested(self) -> bool:
        """本次「添加动漫」是否勾选了"匹配 Bangumi"（决定播报要不要提"未匹配"）。"""
        return self._last_match_requested

    @Property(str, notify=resultSummaryChanged)
    def resultSummary(self) -> str:
        """本次扫描的结论文案（顶部提示条显示的那一句）。

        由后端给出：详情页重扫已关联条目时 matched 恒为 0，QML 按数量推不出结论。
        """
        return self._result_summary

    def _make_summary(self, was_adding: bool) -> str:
        """算出结论文案；`was_adding` 由调用方传入（`_adding` 随后会被复位）。"""
        if not self._single_scan:
            return ("扫描完成：匹配 %d 个，待确认 %d 个"
                    % (self._matched, self._pending))
        if was_adding:
            if self._matched:
                return "扫描完成：已匹配"
            if not self._added_subject_id:
                # 空目录 / 没有视频：说"未匹配"会让人以为匹配坏了
                return "扫描完成：没有找到可入库的视频"
            if not self._last_match_requested:
                # 用户主动没勾「匹配 Bangumi」：只报"加上了"
                return "扫描完成：已加入"
            return "扫描完成：未匹配"
        # 详情页重扫：目标条目本来就关联 Bangumi 时，没重新匹配也算"已匹配"
        if self._kept_match:
            return "扫描完成：匹配失败，保留原匹配"
        return ("扫描完成：已匹配"
                if (self._matched or self._target_linked)
                else "扫描完成：未匹配")

    # ---------- 动作 ----------
    @Slot(result=str)
    def validate(self) -> str:
        """启动前校验，返回错误文本（空串 = 可开始）。"""
        if self._running:
            return "扫描正在进行中"
        if self._api is None:
            return "Bangumi API 未初始化"
        paths = self._config.library_paths
        if not paths:
            return "请先配置媒体库根目录"
        missing = [str(p) for p in paths if not p.exists()]
        if missing:
            return "以下路径不存在：\n" + "\n".join(missing)
        return ""

    @Slot()
    def start(self) -> None:
        """开始扫描（异步）。调用前请先用 validate() 检查。"""
        if self._running:
            log.info("扫描已在运行，忽略本次请求")
            return
        self._manual = True
        err = self.validate()
        if err:
            self.failed.emit(err)
            return

        self._api = self._api or BangumiClient()
        self._matched = 0
        self._pending = 0
        self._current = 0
        self._total = 0
        self._kept_match = False

        worker = ScanWorker(
            self._config.library_paths,
            self._api,
            self._db,
            # season_mode / season_display 已从界面移除、固定写死（见模块常量）
            season_mode=SEASON_MODE,
            season_display=SEASON_DISPLAY,
            accept_score=self._config.getint("scanner", "accept_score", 60),
            accept_gap=self._config.getint("scanner", "accept_gap", 20),
            # 以下开关每次启动扫描时现读配置，设置页保存后下次扫描即生效
            align_by_order=self._config.getbool(
                "scanner", "ep_align_order", True),
            extra_show=self._config.getbool(
                "scanner", "extra_show", True),
            extra_numbering=self._config.getbool(
                "scanner", "extra_numbering", True),
            no_match=not self._bangumi_enabled(),
        )
        worker.progress_changed.connect(self._on_progress)
        worker.item_matched.connect(self._on_matched)
        worker.log_message.connect(self._on_log)
        worker.finished_ok.connect(self._on_ok)
        worker.failed.connect(self._on_failed)
        worker.aborted.connect(self._on_scan_aborted)
        worker.match_failed.connect(self._on_match_failed)
        worker.match_kept.connect(self._on_match_kept)
        worker.item_pending.connect(self._on_pending)

        self._worker = worker
        # 全量扫描：允许完成回调发起「在看/动态」同步（见 _on_ok）
        self._single_scan = False
        self._target_linked = False     # 全量用不到，清掉免残留
        self._set_running(True)
        worker.start()
        log.info("扫描已启动，媒体库：%s", self._config.library_paths)

    @Slot(int)
    def startSubject(self, subject_id: int) -> None:
        """手动重扫单个条目（详情页 / 下载器弹窗）。"""
        if self._running:
            log.info("扫描进行中，忽略单条目扫描请求")
            self.logMessage.emit("扫描正在进行中，请稍候")
            return
        self._manual = True
        self._start_subject(subject_id)

    @Slot(int)
    def startSubjectAuto(self, subject_id: int) -> None:
        """下载完成后自动重扫单个条目；静默，只写日志。"""
        if self._running:
            log.info("扫描进行中，跳过自动重扫 subject_id=%s", subject_id)
            return
        self._manual = False
        self._start_subject(subject_id)

    def _start_subject(self, subject_id: int) -> None:
        """启动单条目重扫（异步）。

        媒体库路径照常传下去（只用于复算祖先上下文，候选来源由 only_folder 决定），
        这样单扫与全扫算出的关键词与 series_name 一致。

        Args:
            subject_id: 本地条目 id。
        """
        if self._api is None:
            self.failed.emit("Bangumi API 未初始化")
            return

        subj = self._db.get_subject(subject_id)
        if subj is None:
            self.failed.emit("条目不存在")
            return
        folder = (subj.folder_path or "").strip()
        if not folder:
            # 没有记录目录：按 RSS 规则推算一次，真实存在才继续扫
            folder = self._guess_folder(subj) or ""
        if not folder or not Path(folder).is_dir():
            self.failed.emit("该条目还没有目录（先下载一次，或手动指定目录）")
            return

        self._api = self._api or BangumiClient()
        self._matched = 0
        self._pending = 0
        self._current = 0
        self._total = 0
        self._kept_match = False

        worker = ScanWorker(
            # 媒体库路径只用于复算祖先上下文，不参与挑选候选
            self._config.library_paths,
            self._api,
            self._db,
            season_mode=SEASON_MODE,
            season_display=SEASON_DISPLAY,
            accept_score=self._config.getint("scanner", "accept_score", 60),
            accept_gap=self._config.getint("scanner", "accept_gap", 20),
            align_by_order=self._config.getbool(
                "scanner", "ep_align_order", True),
            only_folder=Path(folder),
            extra_show=self._config.getbool(
                "scanner", "extra_show", True),
            extra_numbering=self._config.getbool(
                "scanner", "extra_numbering", True),
            no_match=not self._bangumi_enabled(),
        )
        worker.progress_changed.connect(self._on_progress)
        worker.item_matched.connect(self._on_matched)
        worker.log_message.connect(self._on_log)
        worker.finished_ok.connect(self._on_ok)
        worker.failed.connect(self._on_failed)
        worker.aborted.connect(self._on_scan_aborted)
        worker.match_failed.connect(self._on_match_failed)
        worker.match_kept.connect(self._on_match_kept)
        worker.item_pending.connect(self._on_pending)

        self._worker = worker
        # 单条目扫描：完成回调据此不发起「在看/动态」同步
        self._single_scan = True
        # 目标条目本来就关联 Bangumi 吗：manual 记录会跳过重新匹配，结论不能报"未匹配"
        self._target_linked = bool(subj.bangumi_id)
        self._set_running(True)
        worker.start()
        log.info("单条目扫描已启动：subject_id=%s（%s）", subject_id, folder)

    def _guess_folder(self, subj) -> str:
        """该条目没记目录时，按 RSS 的同一套规则推算它"应该在哪"。

        纯计算不建目录，调用方须再判 `is_dir()`。
        """
        try:
            from app.core.database import RssSource
            from app.core.rss_matcher import RssMatcher

            # 造一个临时订阅只为借用推算入口
            fake = RssSource(id=0, name="", url="",
                             save_subject_id=int(subj.id),
                             local_subject_id=int(subj.id))
            matcher = RssMatcher(self._db, None, self._config)
            path, _note, _exists = matcher.plan_save_path(fake)
            log.info("条目 #%s 没有目录记录，按规则推算为：%s", subj.id, path)
            return path or ""
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("推算条目 #%s 的目录失败：%s", getattr(subj, "id", "?"), e)
            return ""

    @Slot(str, bool, result="QVariantMap")
    def addFolder(self, folder: str, match: bool = True) -> dict:
        """「添加动漫」：把一个单个动漫目录（或单个视频文件）加入库。

        Args:
            folder: 用户选择的目录或文件。
            match: 是否做 Bangumi 匹配；没填 Token 时 QML 传 False。

        Returns:
            {ok: True}；{ok: False, exists: True, subjectId, name}（已在库中）；
            {ok: False, message}（其它失败）。
        """
        if self._running:
            return {"ok": False, "message": "扫描正在进行中，请稍候"}

        raw = (folder or "").strip()
        if not raw:
            return {"ok": False, "message": "请先选择动漫文件夹"}
        # 先剥掉首尾引号，再交给 Path 规整
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1].strip()
        target = Path(raw)
        if not target.exists():
            return {"ok": False, "message": f"目录不存在：{target}"}
        # 允许直接选单个视频文件（剧场版单文件的情形）
        if not target.is_dir() and not target.is_file():
            return {"ok": False, "message": f"不是有效的目录或文件：{target}"}

        # 已在库中检查：按 folder_path 精确匹配；单文件按父目录查（与入库口径一致）
        lookup = target.parent if target.is_file() else target
        try:
            existing = self._db.find_subject_by_folder(str(lookup))
        except Exception as e:                      # pragma: no cover - 防御性
            log.warning("查重失败 %s: %s", lookup, e)
            existing = None
        if existing is not None:
            name = existing.name_cn or existing.name or str(lookup)
            log.info("该目录已在库中：%s（subject_id=%s）", name, existing.id)
            return {
                "ok": False,
                "exists": True,
                "subjectId": int(existing.id),
                "name": name,
            }

        if not self._bangumi_enabled():
            match = False
        if match and self._api is None:
            return {"ok": False, "message": "Bangumi API 未初始化"}

        # 拒绝"一选就是整个媒体库"：目录本身无视频、直接子目录里有多个含视频目录，
        # 说明选的是父级容器，提示往下选一层而非自动展开
        if target.is_dir():
            from app.core.scanner import _videos_in
            if not _videos_in(target, recursive=False):
                subs = []
                try:
                    for sub in sorted(target.iterdir()):
                        if sub.is_dir() and _videos_in(sub, recursive=True):
                            subs.append(sub)
                except OSError as e:
                    return {"ok": False, "message": f"读取目录失败：{e}"}
                if len(subs) > 1:
                    return {"ok": False,
                            "message": f"这个目录下有 {len(subs)} 个动漫文件夹，"
                                       f"请选择其中一个再添加"}

        self._api = self._api or BangumiClient()
        self._matched = 0
        self._pending = 0
        self._current = 0
        self._total = 0
        self._kept_match = False

        worker = ScanWorker(
            # 媒体库路径只用于复算祖先上下文，不参与挑候选
            self._config.library_paths,
            self._api,
            self._db,
            season_mode=SEASON_MODE,
            season_display=SEASON_DISPLAY,
            accept_score=self._config.getint("scanner", "accept_score", 60),
            accept_gap=self._config.getint("scanner", "accept_gap", 20),
            align_by_order=self._config.getbool(
                "scanner", "ep_align_order", True),
            only_folder=target,
            extra_show=self._config.getbool(
                "scanner", "extra_show", True),
            extra_numbering=self._config.getbool(
                "scanner", "extra_numbering", True),
            # 不做匹配时直接跳过网络搜索
            no_match=not match,
        )
        worker.progress_changed.connect(self._on_progress)
        worker.item_matched.connect(self._on_matched)
        worker.log_message.connect(self._on_log)
        worker.finished_ok.connect(self._on_ok)
        worker.failed.connect(self._on_failed)
        worker.aborted.connect(self._on_scan_aborted)
        worker.match_failed.connect(self._on_match_failed)
        worker.match_kept.connect(self._on_match_kept)
        worker.item_pending.connect(self._on_pending)

        self._worker = worker
        self._single_scan = True          # 单条添加不触发「在看/动态」同步
        self._manual = True
        self._adding = True
        self._added_subject_id = 0
        # 记下用户有没有勾选匹配，播报"未匹配"的前提取决于它（见 _make_summary）
        self._last_match_requested = bool(match)
        # 「添加动漫」不是重扫，无所谓"本来就关联"
        self._target_linked = False
        self._set_running(True)
        worker.start()
        log.info("添加动漫已启动：%s（匹配=%s）", target, match)
        return {"ok": True}

    @Slot()
    def cancel(self) -> None:
        """中止扫描（用户主动）。"""
        w = self._worker
        if w is not None and w.isRunning():
            w.terminate()
            w.wait(2000)
            log.warning("扫描已被用户中止")
            self.logMessage.emit("扫描已中止")
        self._set_running(False)
        # 换掉文案：resultSummary 是常驻属性，不设会留着上一次的结论
        self._result_summary = "扫描已中止"
        self.resultSummaryChanged.emit()
        self.finished.emit(self._matched, self._pending)

    # ---------- 内部 ----------
    def _set_running(self, value: bool) -> None:
        """更新运行状态并通知。"""
        if self._running != value:
            self._running = value
            self.runningChanged.emit()

    def _on_progress(self, current: int, total: int) -> None:
        """更新进度并通知。"""
        self._current, self._total = current, total
        self.progressChanged.emit(current, total)

    def _on_matched(self, subject_id: int, name: str) -> None:
        """记录一次匹配并转发日志。"""
        self._matched += 1
        log.debug("已匹配 subject_id=%s name=%s", subject_id, name)
        self.logMessage.emit(f"✓ 已匹配：{name}")

    def _on_log(self, msg: str) -> None:
        """转发过程日志（不要在这里靠文本匹配计数，由 `_on_pending` 计数）。"""
        self.logMessage.emit(msg)

    def _on_pending(self, name: str, reason: str) -> None:
        """条目被写成待确认（pending）→ 计数（与日志文案解耦）。"""
        self._pending += 1
        log.debug("待确认条目：%s（%s）", name, reason)

    def _on_ok(self) -> None:
        """扫描成功收尾：回调、subjectAdded、结论文案与 finished。"""
        self._set_running(False)
        log.info("扫描完成：匹配 %s，待确认 %s", self._matched, self._pending)
        # _adding 稍后会被复位，先留一份用于算结论文案
        was_adding = self._adding
        # 汇总文案不再走 logMessage，避免与 finished 重复播报
        if self._on_finished_hook is not None:
            try:
                self._on_finished_hook()
            except Exception as e:
                log.exception("扫描完成回调失败: %s", e)

        # 「添加动漫」：在 finished 之前回传新条目 id，避免"先刷新列表、后跳页"的闪烁；
        # 取最后一个（通常只有一个）
        if self._adding:
            ids = self._worker.created_subject_ids if self._worker else []
            self._added_subject_id = ids[-1] if ids else 0
            self._adding = False
            if self._added_subject_id:
                log.info("添加动漫完成：subject_id=%s", self._added_subject_id)
            else:
                log.warning("添加动漫未产生条目（可能是空目录）")
                self.logMessage.emit("该目录下没有找到可入库的视频")
            self.subjectAdded.emit(self._added_subject_id)

        # 结论文案须在 finished 之前算好，QML 的 onFinished 会直接读 resultSummary
        self._result_summary = self._make_summary(was_adding)
        self.resultSummaryChanged.emit()
        log.info("扫描结论：%s", self._result_summary)
        self.finished.emit(self._matched, self._pending)

    def _on_failed(self, msg: str) -> None:
        """处理扫描失败。"""
        self._set_running(False)
        log.error("扫描失败：%s", msg)
        self.failed.emit(msg)

    def _on_scan_aborted(self, done: int, total: int, reason: str) -> None:
        """连续网络失败提前收工：剩下的条目已按 pending 入库。

        不走 `_on_finished_hook`：断网时触发同步只会多几条失败日志。
        """
        self._set_running(False)
        self._result_summary = (
            f"扫描中止：{reason}；已按本地入库 {total} 个（联网后可重扫）")
        self.resultSummaryChanged.emit()
        log.warning("扫描提前结束（%s/%s）：%s", done, total, reason)
        self.finished.emit(self._matched, self._pending)

    def _on_match_failed(self, name: str, reason: str) -> None:
        """某条目因网络原因未匹配上 → 转发给 QML（仅手动触发时弹提示）。"""
        log.warning("条目联网匹配失败：%s（%s）", name, reason)
        self.matchFailed.emit(name, reason)

    def _on_match_kept(self, name: str, reason: str) -> None:
        """匹配失败但保留了原有 Bangumi 匹配 → 记录用于改写结论文案。"""
        log.info("条目 %s 匹配失败（%s），保留原有 Bangumi 匹配", name, reason)
        self._kept_match = True
