"""RSS 订阅轮询编排：抓取 → 解析 → 判新 → 下发 qBittorrent → 落库（后台线程）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal

from app.core.bangumi_api import BangumiClient
from app.core.config import Config
from app.core.database import Database, RssSource
from app.core.qbittorrent_api import QbClient, QbError
from app.core.rss_feed import RssError, fetch_and_parse
from app.core.rss_matcher import RssMatcher
from app.utils.qt_thread import NamedThread

log = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_PUSHED = "pushed"
STATUS_DOWNLOADING = "downloading"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"


@dataclass
class PollSummary:
    """单次轮询汇总（UI 展示用）。"""

    total_entries: int = 0
    new_entries: int = 0
    pushed: int = 0
    pending: int = 0
    skipped: int = 0
    failed: int = 0
    # 被标题过滤规则筛掉的数量，与 skipped 分开统计（用户明确不想要，并非判新跳过）。
    filtered: int = 0
    errors: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        """初始化错误列表。"""
        if self.errors is None:
            self.errors = []


class PollWorker(NamedThread):
    """后台轮询所有启用的订阅源。"""

    progress = Signal(str)                    # 文本进度
    source_done = Signal(int, str)            # source_id, 摘要文本
    finished_summary = Signal(object)         # PollSummary

    def __init__(
        self,
        db: Database,
        config: Config,
        api: BangumiClient,
        qb: Optional[QbClient],
        only_source_id: Optional[int] = None,
    ) -> None:
        """初始化轮询线程。"""
        super().__init__()
        self.db = db
        self.config = config
        self.api = api
        self.qb = qb
        self.only_source_id = only_source_id
        # 一轮里只为第一个要下发的条目探测/启动 qBittorrent 一次。
        self._qb_ready = False

    def run(self) -> None:
        """轮询所有启用的订阅源并发出汇总。"""
        summary = PollSummary()
        sources = self.db.list_rss_sources(only_enabled=True)
        if self.only_source_id is not None:
            sources = [s for s in sources if s.id == self.only_source_id]

        matcher = RssMatcher(self.db, self.qb, self.config)
        proxy = self.config.get("bangumi", "proxy", "")
        ua = self.config.get("bangumi", "user_agent", "AnimeMarker/1.0")
        auto = self.config.getbool("rss", "auto_download", False)

        if not sources:
            log.info("RSS 轮询：没有启用的订阅源，跳过")
        for src in sources:
            # 本轮开始后用户可能已停用该订阅：逐条查库，停用了不再抓取。
            if not self._source_enabled(src.id):
                log.info("RSS 轮询跳过已停用的订阅：#%s %s",
                         src.id, src.name or src.url)
                continue
            self.progress.emit(f"轮询：{src.name or src.url}")
            # 每条订阅单独打一行日志，多订阅时能定位到具体订阅。
            log.info("RSS 轮询开始：#%s %s（%s）rule=%s qb=%s",
                     src.id, src.name or "(无名)", src.url, src.rule,
                     "已配置" if self.qb is not None else "未配置")
            try:
                if not self._poll_one(src, matcher, proxy, ua, auto, summary):
                    log.info("RSS 轮询：订阅 #%s 已停用，未写结果", src.id)
                    continue
                self.db.update_rss_source(src.id, last_poll_at=_now_iso(), last_error="")
                self.source_done.emit(src.id, "完成")
            except (RssError, QbError) as e:
                msg = str(e)
                if not self._source_enabled(src.id):
                    log.info("RSS 轮询：订阅 #%s 已停用，忽略失败：%s",
                             src.id, msg)
                    continue
                summary.errors.append(f"{src.name or src.url}：{msg}")
                self.db.update_rss_source(src.id, last_poll_at=_now_iso(), last_error=msg)
                self.source_done.emit(src.id, f"失败：{msg}")
                log.warning("订阅源轮询失败 %s: %s", src.url, e)
            except Exception as e:
                if not self._source_enabled(src.id):
                    log.info("RSS 轮询：订阅 #%s 已停用，忽略异常：%s",
                             src.id, e)
                    continue
                summary.errors.append(f"{src.name or src.url}：{e}")
                self.db.update_rss_source(src.id, last_error=str(e))
                self.source_done.emit(src.id, f"异常：{e}")
                log.exception("订阅源轮询异常 %s", src.url)

        self.finished_summary.emit(summary)

    def _source_enabled(self, source_id: int) -> bool:
        """查库判断订阅当前是否启用。"""
        try:
            return any(s.id == source_id
                       for s in self.db.list_rss_sources(only_enabled=True))
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("查询订阅启用状态失败 #%s: %s", source_id, e)
            return False

    # ---------- 单源 ----------
    def _poll_one(
        self,
        src: RssSource,
        matcher: RssMatcher,
        proxy: str,
        ua: str,
        auto: bool,
        summary: PollSummary,
    ) -> bool:
        """抓取单个启用订阅并判新下发；期间被停用则丢弃结果返回 False。"""
        entries = fetch_and_parse(src.url, proxy=proxy, user_agent=ua)
        # 抓取期间用户可能停用了订阅：结果丢弃，不判新也不下发。
        if not self._source_enabled(src.id):
            log.info("RSS 抓取期间订阅已停用，丢弃结果：#%s %s",
                     src.id, src.name or src.url)
            return False
        summary.total_entries += len(entries)

        # 新条目在前（RSS 通常倒序），逐条判定
        for entry in entries:
            # 标题过滤放在判新之前，省去被筛掉条目的查重开销，统计也更干净。
            filtered = matcher.title_filtered(entry.title or "", src)
            if filtered:
                summary.filtered += 1
                # 只记前几条明细：一个订阅被过滤 200 条时刷 200 行日志没意义
                if summary.filtered <= 5:
                    log.info("按规则过滤：《%s》—— %s",
                             _short_title(entry.title or ""), filtered)
                continue

            result = matcher.judge(entry, src)

            if not result.is_new:
                summary.skipped += 1
                # 查重命中时顺带清理该集残留的旧失败记录。
                if result.dedup_hit:
                    self._clear_stale_failure(src.id, result.ep_index,
                                              result.dedup_hit)
                continue
            summary.new_entries += 1

            tags = [src.name or "AnimeMarker"]
            if result.subject_id:
                tags.append(f"bgm:{result.subject_id}")

            # 下载链接只能从 entry 取：JudgeResult 没有 download_url，取错会让整轮轮询异常。
            download_url = entry.download_url

            # 算不出保存路径（空串）时不干预，用 qBittorrent 全局保存路径。
            save_path = matcher.resolve_save_path(src) or None

            if not result.should_download:
                self.db.add_download_record(
                    source_id=src.id,
                    ep_index=result.ep_index,
                    torrent_title=entry.title,
                    magnet=download_url,
                    subject_id=result.subject_id,
                    status=STATUS_PENDING,
                )
                summary.pending += 1
                continue

            # 允许下载但 qBittorrent 不可用 → 降级为待确认
            if self.qb is None:
                self.db.add_download_record(
                    source_id=src.id,
                    ep_index=result.ep_index,
                    torrent_title=entry.title,
                    magnet=download_url,
                    subject_id=result.subject_id,
                    status=STATUS_PENDING,
                )
                summary.pending += 1
                summary.errors.append("未配置 qBittorrent，新集已入库为待确认")
                continue

            # 仅在确实要下发时按需拉起 qBittorrent；一轮只探测一次，不白等超时。
            note = ""
            if not self._qb_ready:
                try:
                    note = self.qb.ensure_running()
                except Exception as e:      # pragma: no cover - 防御性
                    log.warning("按需启动 qBittorrent 异常：%s", e)
                self._qb_ready = True       # 一轮只探测/启动一次
                if note:
                    log.info("qBittorrent 状态：%s", note)

            record_id = self.db.add_download_record(
                source_id=src.id,
                ep_index=result.ep_index,
                torrent_title=entry.title,
                magnet=download_url,
                subject_id=result.subject_id,
                status=STATUS_PENDING,
            )
            try:
                self.qb.add_entry(
                    magnet=entry.magnet,
                    torrent_url=entry.torrent_url,
                    tags=tags,
                    save_path=save_path,
                )
                self.db.update_download_status(record_id, STATUS_PUSHED)
                summary.pushed += 1
            except QbError as e:
                # 失败原因落库，供界面直接显示原因而非只有失败计数。
                reason = _explain_qb_error(e, magnet=entry.magnet,
                                           torrent_url=entry.torrent_url)
                self.db.update_download_status(record_id, STATUS_FAILED,
                                               last_error=reason)
                summary.failed += 1
                # 日志写完整标题，避免多部同季截断后撞名。
                log.warning("下发失败 ep=%s 《%s》：%s",
                            result.ep_index, entry.title, reason)
                summary.errors.append(f"下发失败：{entry.title[:40]}（{reason}）")
        return True

    def _clear_stale_failure(self, source_id: int, ep_index: float,
                             where: str) -> None:
        """把该 (订阅, 集号) 残留的失败记录收尾为已完成/已下发。

        只在查重命中时调用；被"集数解析失败"跳过的条目不能清。
        """
        try:
            rec = next((r for r in self.db.list_downloads(source_id)
                        if float(r.ep_index) == float(ep_index)), None)
        except Exception as e:      # pragma: no cover - 防御性
            log.warning("清理下载记录时读取失败：%s", e)
            return
        if rec is None or rec.status == STATUS_DONE:
            return

        # 本地层命中说明文件已在硬盘上（完成），qB 层命中只说明已交给 qB（已下发）。
        status = STATUS_DONE if where == "local" else STATUS_PUSHED
        if rec.status == status and not (rec.last_error or ""):
            return                  # 状态与错误都已是目标值，无需写库
        self.db.update_download_status(rec.id, status, last_error="")
        log.info("下载记录 #%s（订阅 #%s 第 %sg 集）已确认无需下载，"
                 "状态收尾为 %s 并清空旧错误",
                 rec.id, source_id, f"{ep_index:g}", status)

    # ---------- 手动确认下发（「待确认」条目） ----------
    def push_pending(self, record_id: int) -> tuple[bool, str]:
        """把一条 pending 记录推送到 qBittorrent（由 UI 线程调用）。"""
        if self.qb is None:
            return False, "未配置 qBittorrent"
        # 手动点「下发」时用户可能刚开机、qB 未启动；force_probe 绕过「已知连不上」冷却窗。
        try:
            self.qb.ensure_running(force_probe=True)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("按需启动 qBittorrent 异常：%s", e)
        records = {r.id: r for r in self.db.list_downloads()}
        rec = records.get(record_id)
        if rec is None:
            return False, "记录不存在"
        if not rec.magnet:
            return False, "该记录没有可用的下载链接"
        try:
            tags = ["AnimeMarker"]
            if rec.subject_id:
                tags.append(f"bgm:{rec.subject_id}")
            if rec.magnet.startswith("magnet:"):
                self.qb.add(rec.magnet, tags=tags)
            else:
                self.qb.add_torrent_file(rec.magnet, tags=tags)
            self.db.update_download_status(record_id, STATUS_PUSHED)
            return True, "已推送"
        except QbError as e:
            self.db.update_download_status(record_id, STATUS_FAILED)
            return False, str(e)


class RssService(QObject):
    """定时轮询调度器：QTimer 每 poll_interval 分钟触发一次。"""

    progress = Signal(str)
    poll_finished = Signal(object)   # PollSummary

    def __init__(
        self,
        db: Database,
        config: Config,
        api: BangumiClient,
        qb: Optional[QbClient],
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化轮询调度器与定时器。"""
        super().__init__(parent)
        self.db = db
        self.config = config
        self.api = api
        self.qb = qb
        self._worker: Optional[PollWorker] = None
        # 所有已 start() 但线程尚未真正结束的 worker：finished 早于对象销毁，
        # 只靠 _worker 会在 stop() 时漏掉仍在收尾的线程。
        self._live_workers: list["PollWorker"] = []
        self._timer = QTimer(self)
        self._timer.timeout.connect(lambda: self.poll())

    def start(self) -> None:
        """按配置启动定时轮询；开关同时控制启动时检查与定时器，关闭时仅手动检查会抓取。"""
        enabled = self.config.getbool("rss", "poll_on_start", True)
        minutes = max(1, self.config.getint("rss", "poll_interval", 30))
        if not enabled:
            self._timer.stop()
            log.info("自动轮询已关闭（仅手动「立即检查」会抓取）")
            return
        self._timer.setInterval(minutes * 60 * 1000)
        self._timer.start()
        log.info("RSS 轮询已启动，间隔 %s 分钟", minutes)
        self.poll()

    def set_qb(self, qb: Optional[QbClient]) -> None:
        """替换 qBittorrent 客户端（设置页改完地址/密码后由 QmlApp 调用）。"""
        self.qb = qb

    def apply_config(self) -> None:
        """设置保存后重算定时器开关与间隔（立即生效）。"""
        enabled = self.config.getbool("rss", "poll_on_start", True)
        minutes = max(1, self.config.getint("rss", "poll_interval", 30))
        if not enabled:
            if self._timer.isActive():
                self._timer.stop()
            log.info("自动轮询已关闭（立即生效）")
            return
        self._timer.setInterval(minutes * 60 * 1000)
        if not self._timer.isActive():
            self._timer.start()
            log.info("自动轮询已开启（立即生效），间隔 %s 分钟", minutes)
        else:
            log.info("RSS 轮询间隔已更新为 %s 分钟", minutes)

    def stop(self) -> None:
        """停止定时器并等待所有在跑的轮询线程结束（最多 2 秒，超时强制终止）。"""
        self._timer.stop()
        for w in list(self._live_workers):
            try:
                if w.isRunning():
                    if not w.wait(2000):
                        log.warning("轮询线程未在 2 秒内结束，强制终止")
                        w.terminate()
                        w.wait(500)
            except RuntimeError:
                pass                    # C++ 对象已被回收，无需再等
        self._live_workers.clear()
        self._worker = None

    def is_running(self) -> bool:
        """是否有轮询在跑；C++ 对象已销毁时按未运行处理。"""
        w = self._worker
        if w is None:
            return False
        try:
            return bool(w.isRunning())
        except RuntimeError:
            # C++ 对象已销毁，视为未运行
            self._worker = None
            return False

    def poll(self, only_source_id: Optional[int] = None) -> None:
        """触发一次轮询（异步）；已有轮询在跑时跳过。

        Args:
            only_source_id: 仅轮询该订阅，None 表示全部启用订阅。
        """
        # worker 由线程真正结束后的 finished 信号收尾，期间由 _live_workers 持有引用；
        # 不要同步 wait()，会卡住 UI 线程。
        if self.is_running():
            log.info("上一次轮询尚未结束，跳过本次触发")
            return

        w = PollWorker(self.db, self.config, self.api, self.qb,
                       only_source_id)
        self._worker = w
        self._live_workers.append(w)
        w.progress.connect(self.progress.emit)
        w.finished_summary.connect(self._on_finished)
        # 收尾挂在 QThread.finished 而非 finished_summary：后者 emit 时 run() 未返回，
        # 清空 _worker 会让后续 poll() 误判空闲；finished 也在 run() 异常时触发。
        w.finished.connect(lambda: self._clear_worker(w))
        w.start()

    def _clear_worker(self, w: "PollWorker") -> None:
        """worker 收尾：移出集合、置空引用并交给 Qt 回收。"""
        try:
            self._live_workers.remove(w)
        except ValueError:
            pass                        # 已被 stop() 清空，属正常
        if self._worker is not w:
            return
        self._worker = None
        try:
            w.deleteLater()
        except RuntimeError:            # pragma: no cover - 已被回收
            pass

    def _on_finished(self, summary: PollSummary) -> None:
        """记录轮询汇总并发出 poll_finished。"""
        # 不清理 worker：finished_summary 发出时线程仍在运行，清空会让 poll() 误判空闲。
        log.info(
            "轮询完成：条目 %s / 新 %s / 已推送 %s / 待确认 %s / 跳过 %s / "
            "过滤 %s / 失败 %s",
            summary.total_entries, summary.new_entries, summary.pushed,
            summary.pending, summary.skipped, summary.filtered,
            summary.failed,
        )
        # 逐条失败已由 _poll_one 打过 WARNING，这里给一句总览便于检索。
        if summary.errors:
            log.warning("轮询失败原因汇总：%s",
                        _summarize_errors(summary.errors, limit=5))
        self.poll_finished.emit(summary)

    def push_pending(self, record_id: int) -> tuple[bool, str]:
        """手动下发「待确认」条目（同步，用于 UI 按钮）。"""
        worker = PollWorker(self.db, self.config, self.api, self.qb)
        return worker.push_pending(record_id)


def _now_iso() -> str:
    """返回带本地时区偏移的 ISO 时间字符串。"""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _short_title(title: str, head: int = 24, tail: int = 38) -> str:
    """返回标题首尾摘要，保证同名不同集在日志中可区分。

    Args:
        title: 原始标题。
        head, tail: 首尾保留字符数；tail=38 才能覆盖部分源放在标题后段的集号。
    """
    s = (title or "").strip()
    if len(s) <= head + tail + 3:
        return s
    return f"{s[:head]} … {s[-tail:]}"


def _explain_qb_error(exc: Exception, magnet: str = "",
                      torrent_url: str = "") -> str:
    """把 qBittorrent 异常翻译成可操作的中文提示。"""
    text = str(exc)
    low = text.lower()

    # 没有可下发的链接：数据问题，不是连接问题。
    if "没有可用的磁力链或种子链接" in text:
        return ("该条目既没有磁力链也没有种子链接（RSS 里只有网页链接），"
                "无法自动下载，请手动打开订阅页查看")
    if not magnet and not torrent_url:
        return "该条目没有可用的下载链接（RSS 未提供磁力链或 .torrent）"

    # 拉种子文件失败必须排在连接类之前：异常文本同样带 timed out，否则会被误报成连不上 qB。
    if "下载种子文件失败" in text:
        detail = text.split("下载种子文件失败：", 1)[-1]
        return f"下载种子文件失败（字幕站链接可能已失效，或网络不通）：{detail}"

    # 连接类：qB 没开 / 地址端口不对 / Web UI 未启用。
    if ("connection" in low or "refused" in low or "timed out" in low
            or "max retries" in low or "connect" in low):
        return ("连不上 qBittorrent —— 请确认它正在运行、"
                "且「选项 → Web UI」已启用，地址端口与设置页一致")

    # 认证类：用户名/密码错，或未授权。
    if any(k in low for k in ("login", "unauthor", "forbidden", "403", "401",
                              "credential", "password")):
        return "qBittorrent 登录失败 —— 请核对设置页的用户名与密码"

    # qB 拒绝种子（链接失效或无效）。
    if "torrent file" in low or "failed to add" in low or "invalid" in low:
        return f"qBittorrent 拒绝该种子（可能链接已失效）：{text}"

    # 其余原样返回，保证日志与界面有原文可查。
    return text


def _summarize_errors(errors: list[str], limit: int = 3) -> str:
    """去重后取前 limit 条错误合成一句摘要。"""
    seen: list[str] = []
    for e in errors:
        if e and e not in seen:
            seen.append(e)
        if len(seen) >= limit:
            break
    if not seen:
        return ""
    head = "；".join(seen)
    if len(errors) > len(seen):
        head += f"（共 {len(errors)} 条错误）"
    return head
