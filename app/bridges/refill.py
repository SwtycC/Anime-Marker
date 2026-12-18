"""集标题自动补全的调度器。

补全逻辑在 `core/ep_refill.py`，这里只决定何时运行：
- 启动补偿结束后（`kick_after_startup`），兜底 `STARTUP_FALLBACK_MS`；
- 每次扫描结束后 `AFTER_SCAN_DELAY_MS`；
- 配置保存后 `AFTER_CONFIG_DELAY_MS`（可能刚换 Token / 代理）；
- 网络失败后按 `RETRY_DELAYS_MS` 退避；鉴权失败不自动重试。
扫描进行中跳过，`BUSY_RETRY_MS` 后再看。
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from app.core.bangumi_api import BangumiClient
from app.core.database import Database
from app.core.ep_refill import (
    ERR_AUTH,
    ERR_NETWORK,
    EpisodeRefillWorker,
)
from app.utils.qt_thread import retire_worker

log = logging.getLogger(__name__)


class EpisodeRefillBridge(QObject):
    """自动补全的定时与线程管理（不暴露给 QML，由 QmlApp 驱动）。"""

    runningChanged = Signal()
    # 一批补全结束：(回填条数, 涉及条目数)
    finished = Signal(int, int)
    # 后台补全遇到网络故障，参数为可展示原因；每次连续故障只发一次，成功一批后重置。
    networkFailed = Signal(str)

    # 启动补偿回调的兜底延迟，防止回调未注入时补全永不运行；与正常触发取较早者。
    STARTUP_FALLBACK_MS = 60_000
    # 扫描结束后再等一会儿：扫描自身的请求可能刚失败
    AFTER_SCAN_DELAY_MS = 2 * 60_000
    # 配置保存（换 Token / 代理）后尽快重试
    AFTER_CONFIG_DELAY_MS = 1_000
    # 扫描器正忙时的复查间隔
    BUSY_RETRY_MS = 15_000
    # 网络失败后的退避序列（最后一档封顶）
    RETRY_DELAYS_MS = (2 * 60_000, 5 * 60_000, 10 * 60_000,
                       20 * 60_000, 30 * 60_000)

    def __init__(
        self,
        db: Database,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化调度器。"""
        super().__init__(parent)
        self._db = db
        self._api: Optional[BangumiClient] = None
        self._worker: Optional[EpisodeRefillWorker] = None
        self._running = False
        # 连续网络失败次数，决定退避档位；成功一批归零
        self._retry_index = 0
        # 本轮连续故障是否已弹过提示
        self._network_announced = False
        # 「扫描是否正在进行」查询回调（QmlApp 注入）
        self._scan_busy = None
        # 补完后的通知回调（QmlApp 注入，让详情页重取集数）
        self._on_finished_hook = None

        # 单次触发：由 _on_done 决定是否再排下一次
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._run)

    # ---------- 注入 ----------
    def set_api(self, api: BangumiClient) -> None:
        """注入 Bangumi 客户端。"""
        self._api = api

    def set_scan_busy_hook(self, hook) -> None:
        """注入"扫描是否在跑"的查询回调。"""
        self._scan_busy = hook

    def set_finished_hook(self, hook) -> None:
        """一批补全结束（且确实补到了行）时回调。"""
        self._on_finished_hook = hook

    # ---------- 状态 ----------
    @Property(bool, notify=runningChanged)
    def running(self) -> bool:
        """是否正在补全。"""
        return self._running

    def _set_running(self, value: bool) -> None:
        """更新运行状态并通知。"""
        if self._running != value:
            self._running = value
            self.runningChanged.emit()

    # ---------- 调度 ----------
    def start(self) -> None:
        """挂上兜底计时器（QmlApp 在界面加载完成后调用）。

        首次检查由 `kick_after_startup` 触发，这里只防回调未生效。
        """
        if self._api is not None and not getattr(self._api, "enabled", True):
            log.info("Bangumi 已关闭，不启用集标题自动补全")
            return
        self._schedule(self.STARTUP_FALLBACK_MS)
        log.info("集标题自动补全已就绪（随启动补偿触发；兜底 %s 秒）",
                 self.STARTUP_FALLBACK_MS // 1000)

    @Slot()
    def kick_after_startup(self) -> None:
        """启动补偿结束后调用：立即排一次检查。

        若补偿刚发起扫描，`_run` 会因扫描器忙碌让路。
        """
        self._schedule(0)

    @Slot()
    def kick_after_scan(self) -> None:
        """扫描结束后调用；声明为无参槽以丢弃 `scanner.finished` 的多余参数。"""
        self._schedule(self.AFTER_SCAN_DELAY_MS)

    @Slot()
    def kick_after_config(self) -> None:
        """配置保存后调用：Token / 代理可能刚改，立刻重试。"""
        if self._api is not None and not getattr(self._api, "enabled", True):
            self._timer.stop()
            return
        # replace=True：覆盖「网络失败退避 30 分钟」的计时器
        self._schedule(self.AFTER_CONFIG_DELAY_MS, replace=True)

    def _schedule(self, delay_ms: int, *, replace: bool = False) -> None:
        """排一次检查；已有更早的计时器时不往后推（取较早者）。"""
        delay = max(0, int(delay_ms))
        if not replace and self._timer.isActive():
            left = self._timer.remainingTime()
            if 0 <= left <= delay:
                return
        self._timer.start(delay)

    def _run(self) -> None:
        """按当前条件决定是否启动一轮补全。"""
        if self._api is None:
            return
        if not getattr(self._api, "enabled", True):
            log.info("Bangumi 已关闭，跳过集标题补全")
            return
        if self._worker is not None and self._worker.isRunning():
            # 上一批尚未收尾：必须重新排，不能直接 return，否则这次触发丢失
            self._schedule(self.BUSY_RETRY_MS, replace=True)
            return
        if self._scan_busy is not None:
            try:
                busy = bool(self._scan_busy())
            except Exception:       # pragma: no cover - 防御性
                busy = False
            if busy:
                # 扫描结束时会再 kick 一次，这里只是兜底
                self._schedule(self.BUSY_RETRY_MS, replace=True)
                return

        try:
            subject_ids = self._db.list_subjects_missing_ep_meta()
        except Exception as e:
            log.warning("读取「待补集标题」条目失败：%s", e)
            return
        if not subject_ids:
            self._retry_index = 0
            # 用 info：启动后紧跟这行，"什么都没做"也要可见
            log.info("集标题补全：没有需要补的条目")
            return

        worker = EpisodeRefillWorker(self._db, self._api, subject_ids)
        worker.progress.connect(self._on_progress)
        worker.done.connect(self._on_done)
        # 引用必须留到 finished（见 utils/qt_thread.py）
        worker.finished.connect(
            lambda: retire_worker(self, "_worker", worker))
        self._worker = worker
        self._set_running(True)
        log.info("集标题补全开始：%s 部待检查", len(subject_ids))
        worker.start()

    # ---------- 回调 ----------
    def _on_progress(self, done: int, total: int) -> None:
        """记录补全进度。"""
        log.debug("集标题补全进度：%s/%s", done, total)

    def _on_done(self, filled: int, subjects: int, error: str,
                 detail: str = "") -> None:
        """处理补全结果：通知、退避与状态重置。"""
        self._set_running(False)
        if filled:
            log.info("集标题补全完成：回填 %s 条（涉及 %s 部）", filled, subjects)
            self.finished.emit(filled, subjects)
            if self._on_finished_hook is not None:
                try:
                    self._on_finished_hook()
                except Exception as e:      # pragma: no cover - 防御性
                    log.warning("集标题补全后的刷新回调失败：%s", e)
        else:
            log.info("集标题补全：本次没有可回填的集标题")

        if error == ERR_NETWORK:
            delay = self.RETRY_DELAYS_MS[
                min(self._retry_index, len(self.RETRY_DELAYS_MS) - 1)]
            self._retry_index += 1
            log.info("集标题补全遇到网络错误，%s 秒后重试",
                     delay // 1000)
            if not self._network_announced:
                self._network_announced = True
                self.networkFailed.emit(
                    (detail or "网络请求失败")
                    + " —— 集标题补全将自动重试")
            self._schedule(delay, replace=True)
        elif error == ERR_AUTH:
            # Token 失效：自动重试没有意义，等「配置保存」来唤醒
            log.warning("集标题补全暂停：Bangumi Token 过期或无效"
                        "（改好 Token 后会自动重试）")
        else:
            self._retry_index = 0
            # 成功一批后解除"已提醒"，下次故障重新弹
            self._network_announced = False

    # ---------- 退出 ----------
    def wait_worker(self, ms: int = 7000) -> None:
        """退出时停掉计时器并等待补全线程（QmlApp.shutdown 调用）。

        补全用独立客户端（timeout=3.0，最多重试 1 次），最坏约 6.5 秒，7 秒足够。
        超时不强杀（worker 可能持有数据库锁），交给 shutdown 兜底结束进程。
        """
        self._timer.stop()
        w = self._worker
        if w is not None and w.isRunning():
            log.info("等待集标题补全线程结束…")
            w.requestInterruption()
            if not w.wait(ms):
                log.warning("集标题补全线程未在 %s 秒内结束，"
                            "将走退出兜底（强制结束进程）", ms // 1000)
