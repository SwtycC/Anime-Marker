"""QML 应用外壳（QmlApp）。

启动顺序：
1. 配置日志（main.py）
2. QApplication（QML 也需要 QApplication，不是 QGuiApplication）
3. 加载配置
4. 创建核心服务（Database / BangumiClient）与桥接层
5. 读取主题配置并注入 Theme 单例
6. 创建 QQmlApplicationEngine，注册导入路径与上下文对象
7. 加载 Main.qml，并按「恰好 N 列海报」反推初始窗口尺寸

入口：`python main.py`（`run_qml.py` 为兼容转发）。
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Optional

from PySide6.QtCore import QObject, QUrl, Slot
from PySide6.QtGui import QIcon
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtWidgets import QApplication

import win32con
import win32gui

from app import USER_AGENT, __version__
from app.bridges import (
    AppMenuBridge, EpisodeRefillBridge, FontBridge, InProgressBridge,
    LibraryBridge, MatchBridge, PlayerBridge, RssBridge, ScannerBridge,
    SettingsBridge,
)
# 季数识别 / 多季展示已写死（界面移除，见 scanner 里常量的说明）
from app.bridges.scanner import SEASON_DISPLAY
from app.core.bangumi_api import BangumiClient
from app.core.config import Config
from app.core.database import Database
from app.core.qbittorrent_api import QbClient
from app.core.rss_service import RssService
from app.utils.logger import setup_logging
from app.utils.paths import app_data_dir, is_frozen, qml_dir, resource_path
from app.utils.qt_thread import force_exit_if_threads_running

log = logging.getLogger(__name__)

# 配置文件里的节/键（§5.12）
CFG_SECTION = "ui"
CFG_THEME_MODE = "theme_mode"
CFG_ACCENT = "accent_color"

DEFAULT_THEME_MODE = "light"
DEFAULT_ACCENT = "#2F6FEB"


class ThemeBridge(QObject):
    """主题桥接：把配置里的主题设置注入 QML，并把 QML 的改动写回配置。

    为什么需要它：QML 侧 `Theme` 是单例，Python 拿不到实例句柄，
    但可以通过 `engine.rootObjects()` 拿到主窗口，再访问其 Theme 上下文 —— 
    这样做很绕；更稳的方式是把「读写主题」封装成 Slot/Property 交给 QML 调用。
    """

    def __init__(self, config: Config, window: Any = None) -> None:
        super().__init__()
        self.config = config
        self.window = window

    @Slot(result=str)
    def themeMode(self) -> str:
        return self.config.get(CFG_SECTION, CFG_THEME_MODE, DEFAULT_THEME_MODE)

    @Slot(result=str)
    def accentColor(self) -> str:
        return self.config.get(CFG_SECTION, CFG_ACCENT, DEFAULT_ACCENT)

    @Slot(str)
    def saveThemeMode(self, mode: str) -> None:
        """QML 切换模式时调用（立即写盘，主题是低频操作，无需批量保存）。"""
        mode = (mode or "").strip() or DEFAULT_THEME_MODE
        self.config.set(CFG_SECTION, CFG_THEME_MODE, mode)
        self.config.save()
        log.info("主题模式已保存：%s", mode)

    @Slot(str)
    def saveAccent(self, color_value: str) -> None:
        """QML 切换主题色时调用。"""
        color_value = (color_value or "").strip() or DEFAULT_ACCENT
        if not _is_hex_color(color_value):
            log.warning("忽略非法主题色：%r", color_value)
            return
        self.config.set(CFG_SECTION, CFG_ACCENT, color_value.upper())
        self.config.save()
        log.info("主题色已保存：%s", color_value)


def _is_hex_color(text: str) -> bool:
    """校验 #RRGGBB / #AARRGGBB，避免把脏值写进配置。"""
    if not text.startswith("#"):
        return False
    body = text[1:]
    if len(body) not in (6, 8):
        return False
    try:
        int(body, 16)
    except ValueError:
        return False
    return True


class QmlApp:
    """QML 应用外壳：持有 engine 与窗口引用，暴露给桥接层使用。"""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.engine: Optional[QQmlApplicationEngine] = None
        self.window = None
        self.theme_bridge: Optional[ThemeBridge] = None

        # ---- 核心服务 ----
        self.db = Database()
        self.api = self._build_api()
        # 集标题补全用**独立的**客户端：它在退出时最可能正卡在请求上，
        # 必须快速失败（3 秒单次超时 + 最多 1 次重试），否则 7 秒等不到
        # 它结束（见 BangumiClient 的 fast_batch 参数与 refill.wait_worker）。
        self.refill_api = self._build_api(timeout=3.0, fast_batch=True)

        # ---- 桥接层 ----
        self.library_bridge = LibraryBridge(self.db, self.api)
        self.scanner_bridge = ScannerBridge(self.db, self.config)
        # 集标题自动补全：扫描时没拉到官方集数表的条目（代理没开 / Token
        # 过期），事后自动回填。
        self.refill_bridge = EpisodeRefillBridge(self.db)
        self.settings_bridge = SettingsBridge(self.config)
        # 字体：内置字体注册、上传、下拉列表，以及「保存后立即生效」。
        # 构造时没有 QApplication，真正的注册在 run() 里 prepare()。
        self.font_bridge = FontBridge(self.config)
        self.player_bridge = PlayerBridge(self.db, self.config, self.api)
        # 「自动完结」（每集都看过 → 条目自动标「看过」）成功后刷媒体库：
        # 海报墙/在看页上该条目的状态标签会立刻从「在看」变成「看过」。
        # 跨桥连线放这里（PlayerBridge 不该认识 LibraryBridge）。
        self.player_bridge.subjectCompleted.connect(
            lambda sid, name: self.library_bridge.reload())
        # 播放结束（监控停止）→ 刷「在看」列表。
        #
        # **为什么需要**：
        # 在看页那一行的"已看 N / 共 M 集"读的是 `max_watched_ep_index`
        # 与 Bangumi 缓存；播放结束后本地观看记录已经变了，但原先没有任何
        # 信号告诉这一页，用户只能切页（`onCurrentPageChanged` 里那次
        # `reloadInProgress()`）才看到更新。
        #
        # 用 `reloadInProgress()` 而不是 `reload()`：前者只失效在看列表
        # 那份缓存（一条 SQL 级别），后者还会发 `subjectsChanged` ——
        # 那会**重建海报墙的全部卡片**。
        # 播放结束是个高频动作，绝不能挂上那样的代价。
        self.player_bridge.playbackStopped.connect(self._on_playback_stopped)
        # 达到阈值且设置要求「退出播放器」时，把主窗口提到最前。
        self.player_bridge.raiseRequested.connect(self._on_player_raise_requested)
        self.match_bridge = MatchBridge(self.db, self.api)
        self.inprogress_bridge = InProgressBridge(self.db, self.config, self.api)
        # 收藏列表拉取完成后，让 QML 侧的 library.inProgress 重新取数，
        # 并补发收藏状态通知（同步会回填 subjects.collect_type，海报墙
        # 的筛选映射要跟着重算）。**不能挂 reloadInProgress**：那个槽
        # 故意不发 collectTypeChanged（播放结束的高频路径用它）。
        self.inprogress_bridge.set_done_hook(
            self.library_bridge.reloadAfterCollectSync)
        # 集级观看记录（第二阶段）拉完后，刷新动态页数据源
        self.inprogress_bridge.set_episode_done_hook(
            self.library_bridge.reloadWatchedEpisodes)
        # 补传成功后再问一次「整部看完 → 看过」：那道闸要求"集都传上去了"
        # 才肯完结（见 ProgressMonitor.maybe_complete_subject），补传正是它
        # 放行的时刻 —— 没有这条线，补完最后几集的番会一直卡在「在看」。
        self.inprogress_bridge.set_upload_done_hook(
            self.player_bridge.recheckAutoComplete)
        # 订阅桥接也需要 config（抓 RSS 的代理/UA）与 api（「从订阅源新建条目」
        # 时匹配 Bangumi）—— 早期只传 db，因为当时只做订阅源管理。
        self.rss_bridge = RssBridge(self.db, self.config, self.api)
        # 状态栏「更多」菜单（检查更新 / 打开日志目录 / 帮助 / 关于 / 反馈）
        # 需要 config：自动那次检查"一天只做一次"，日期记账写在配置里
        # （见 update_check.auto_check_due）。
        self.app_menu_bridge = AppMenuBridge(self.config)

        # ---- RSS 轮询下载（F19 的第二半）----
        #
        # **怎么确认在下载了**：`core/rss_service.py` 里
        # 整套下载链路（轮询 → 三层判新 → 推送 qBittorrent → 写下载记录）
        #
        # 现在在启动时建好并 start()：它内部按 `rss.poll_interval` 定时触发，
        # 且 `poll_on_start` 为真时立刻跑一次。
        self.qb_client = self._build_qb_client()
        self.rss_service = RssService(self.db, self.config, self.api,
                                      self.qb_client)
        # 桥接层也要一份（查下载进度用，见 RssBridge.refreshTorrents）
        self.rss_bridge.set_qb(self.qb_client)
        # 轮询结果交给桥接层，由它转成 QML 能读的属性（见 RssBridge）
        self.rss_service.progress.connect(self.rss_bridge.setProgress)
        self.rss_service.poll_finished.connect(self.rss_bridge.onPollFinished)
        # 「从订阅源新建条目」完成 → 刷新媒体库缓存。
        #
        # **为什么必须连**（新建完条目后下载器无法马上识别）：
        # `LibraryBridge.subjects` 是带 `_dirty` 的缓存，新建条目只写了
        # 数据库，不置脏的话「下载器」弹窗读到的还是旧列表 —— 刚建的条目
        # 搜不到，用户只能选错条目或选不上，`save_subject_id` 随之失效。
        self.rss_bridge.subjectCreated.connect(
            lambda sid, name: self.library_bridge.reload())
        # 条目变了 → 通知订阅页（反方向）。
        self.library_bridge.subjectsChanged.connect(self.rss_bridge.reload)
        # 桥接层的「立即检查」→ 服务层轮询
        self.rss_bridge.pollRequested.connect(self._on_poll_requested)
        # 桥接层的「下发」→ 服务层推送
        self.rss_bridge.pushRequested.connect(self._on_push_requested)
        # ---- 「下载完自动扫描该条目」----
        #
        # **为什么必须连**：
        # `new_only` 的两层查重是 ① 本地媒体库 ② qBittorrent 现役任务。
        # 下载完并不入库，而第②层会随着用户清理 qB 任务消失 —— 两层全空，
        # 同一集就被反复当成"新集"再推一遍。下完自动扫一次，数据真正进入
        # `episodes`，第①层从此稳定命中。
        #
        # 跨桥连线放这里：`RssBridge` 只负责"发现下完了"，它不该认识
        # `ScannerBridge`（两者职责不同，直接互相引用会让桥接层缠成一团）。
        self.rss_bridge.scanRequested.connect(self._on_scan_subject_requested)
        # 「现在能不能扫」的判据由 ScannerBridge 提供：RssBridge 不引用它，
        # 只拿一个回调（见 RssBridge.set_scan_busy_hook 的说明）。
        self.rss_bridge.set_scan_busy_hook(
            lambda: bool(self.scanner_bridge.running))
        # 每次扫描结束都给「集标题补全」一次机会：这次扫描可能正是因为
        # 网络/Token 失败才没拿到集标题（见 bridges/refill.py）。
        self.scanner_bridge.finished.connect(self.refill_bridge.kick_after_scan)
        self.refill_bridge.set_scan_busy_hook(
            lambda: bool(self.scanner_bridge.running))
        self.refill_bridge.set_finished_hook(
            self.library_bridge.reloadEpisodes)
        # 集标题补全真的补到行 → 立刻补传一次：没有 `bangumi_ep_id` 的集
        # 根本进不了待传清单（见 Database.pending_uploads），补完才可能上传。
        self.refill_bridge.finished.connect(
            self.inprogress_bridge.kickAutoUpload)
        # 补全补上 bangumi_ep_id 后，在看页的「待上传 / 缺集号」计数会变；
        # 没触发补传（关自动上传 / 无 Token）时没有别的信号通知这一页。
        self.refill_bridge.finished.connect(
            self._on_refill_finished_refresh_inprogress)
        # 启动补偿那趟（扫「下完未扫描」记录）结束后，立刻接着查一次
        # 集标题、再补一次上次没传上去的观看记录 —— 三件事都在回答
        # "上次退出时有没有留下没做完的活"，放在同一时机，日志里也前后相邻。
        self.rss_bridge.set_compensation_hook(self._on_startup_compensation)

        # 配置保存后重建依赖配置的服务
        self.settings_bridge.saved.connect(self._rebuild_services)
        # 「保存并扫描」按钮
        self.settings_bridge.scanRequested.connect(self._on_scan_requested)

    # ---------- RSS 下载 ----------
    def _build_qb_client(self) -> Optional[QbClient]:
        """按配置建 qBittorrent 客户端；**没填地址就返回 None**。

        返回 None 是**受支持的正常状态**（不是错误）：`PollWorker` 遇到
        `qb is None` 时会把新集入库为「待确认」而不是报错（见
        rss_service 里那段），用户仍然看得到"有新集"，只是没自动下发。

        判断依据用「地址是否为空」而不是"能不能连上"：连不上只是**当下**
        不通（qBittorrent 没开），此时仍应把客户端交出去 —— 否则用户
        先启动本程序、后开 qBittorrent 的话，整个下载功能就永久不可用了。
        真正的连接失败会在下发时以 QbError 形式落到那条记录的失败状态上。
        """
        host = (self.config.get("qbittorrent", "host", "") or "").strip()
        if not host:
            log.info("未配置 qBittorrent 地址，跳自动下发（新集入库为待确认）")
            return None
        return QbClient(
            host=host,
            port=self.config.getint("qbittorrent", "port", 8080),
            username=self.config.get("qbittorrent", "username", "admin"),
            password=self.config.get("qbittorrent", "password", ""),
            category=self.config.get("qbittorrent", "category", "Bangumi"),
            save_path=self.config.get("qbittorrent", "save_path", ""),
            webui_url=self.config.get("qbittorrent", "webui_url", ""),
            # 按需启动 qBittorrent。
            # 路径留空时不生效（保持旧行为）。
            exe_path=self.config.get("qbittorrent", "exe_path", ""),
            auto_start=self.config.getbool("qbittorrent", "auto_start", False),
        )

    @Slot(int)
    def _on_poll_requested(self, source_id: int = 0) -> None:
        """触发一次轮询（异步）。

        `source_id`：0 = 全部启用订阅（「立即检查」按钮）；>0 = 只检查
        该订阅（「下载器」保存后自动触发，见 RssBridge.setDownloader）。
        只查一个订阅是有意义的优化：用户刚改的就是它，没必要把所有
        订阅重新抓一遍（每条都是一次 HTTP 请求）。
        """
        self.rss_service.poll(only_source_id=(source_id or None))

    @Slot(int)
    def _on_push_requested(self, record_id: int) -> None:
        """界面点某条记录的「下发」→ 推送到 qBittorrent（同步，本机很快）。"""
        if record_id <= 0:
            return
        ok, msg = self.rss_service.push_pending(record_id)
        self.rss_bridge.onPushResult(record_id, ok, msg)

    @Slot()
    def _on_startup_compensation(self) -> None:
        """启动补偿那趟结束：补集标题，再补上次没传上去的观看记录。

        **先补标题**：没有 `bangumi_ep_id` 的集进不了待传清单，补完才可能
        上传（补全真补到行时还会再由 `refill_bridge.finished` 触发一次，
        所以这里不等待它跑完 —— 两边都只是"看一眼有没有活")。
        **再补传**：这是"上次退出时没开代理、自动上传失败"的那批集
        唯一会自动重来的时机之一（其余时机见 `kickAutoUpload`）。
        """
        self.refill_bridge.kick_after_startup()
        self.inprogress_bridge.kickAutoUpload()

    @Slot(int, int)
    def _on_refill_finished_refresh_inprogress(self, filled: int,
                                               subjects: int) -> None:
        """集标题补全补到行 → 刷新「在看」列表（见 finished 连线处）。

        `reloadInProgress()` 只置脏标记并发信号，界面重算发生在 QML
        下次读取 Property 时 —— 这里能确认的“成功”仅指调用本身没抛异常。
        """
        log.info("集标题补全补到 %s 条（%s 部），刷新「在看」列表",
                 filled, subjects)
        try:
            self.library_bridge.reloadInProgress()
            log.info("「在看」列表刷新已执行：缓存已置脏并发出 inProgressChanged")
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("「在看」列表刷新失败：%s", e)

    @Slot(float)
    def _on_player_raise_requested(self, threshold: float) -> None:
        """把主窗口提到最前（达到阈值、按设置退出播放器后调用）。

        达到阈值时播放器往往仍在前台，Windows 会拒绝非前台进程的
        `SetForegroundWindow`（静默失败）。先 `BringWindowToTop` 把本窗口
        放到 z 序最上方 —— 即使抢不到焦点，播放器一关，用户看到的就是
        本软件，与单实例「重复打开 → 聚焦」用的是同一套做法。

        窗口被最小化时先还原，否则置顶的仍是任务栏里那个缩略图。

        `threshold` 是触发时**实际生效**的阈值（0~1），由 `PlayerBridge`
        随信号送来 —— 日志里必须写清是按哪个值判定的，否则用户调完阈值
        再回看日志会分不清"这次到底是 90% 还是 95% 触发的"。
        """
        pct = f"{float(threshold) * 100:g}%"
        win = self.window
        if win is None:
            return
        hwnd = 0
        try:
            hwnd = int(win.winId())
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        except Exception as e:          # pragma: no cover - 防御性
            # win32 这一步失败（例如前台锁拒绝）不阻断后面的 Qt 激活
            log.debug("win32 置前失败（继续尝试 Qt 激活）：%s", e)
        try:
            # Qt 自己的激活再兜一层（也能处理最小化之外的窗口状态）
            win.requestActivate()
            log.info("达到阈值（%s）：已将主窗口提到最前（hwnd=%s）", pct, hwnd)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("把主窗口提到最前失败（阈值 %s）：%s", pct, e)

    @Slot(int)
    def _on_playback_stopped(self, subject_id: int) -> None:
        """播放结束 → 让「在看」页重算进度（见 player_bridge 连线处的说明）。

        **只失效在看列表，不碰海报墙**：`reloadInProgress()` 只标记
        `_inprogress_dirty` 并发 `inProgressChanged`（QML 侧只是重取
        Property，不重建 Repeater）—— 代价与"重排一行文字"相当。
        换成 `reload()` 会连带 `subjectsChanged`，把海报墙全部卡片销毁
        重建（每张都要重新解码封面），是播放结束这种高频动作不该有的开销。

        **只重算本地数据是不够的**：跨篇章编号的番
        （官方 `sort` 是 73~96、收藏进度却是 1~24）本地根本算不出进度，
        必须回查 Bangumi；缓存太旧时页头也一直在喊「建议刷新」。所以满足
        `needsRemoteRefresh` 时顺带拉一次 —— 那是个后台线程，不卡界面，
        拉完 `done_hook` 会自己让这一页重取数。
        """
        log.info("播放结束，刷新「在看」列表（subject_id=%s）",
                 subject_id or "未知")
        try:
            self.library_bridge.reloadInProgress()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("播放结束后刷新在看列表失败：%s", e)
            return

        # 联网那次要放在本地重算**之后**：本地是免费的、立刻生效；
        # 网络那次可能要几秒，不该拖着"进度条先动"这件事
        try:
            if self.library_bridge.needsRemoteRefresh(subject_id):
                log.info("播放结束，自动回查 Bangumi 收藏数据"
                         "（缓存较旧，或该条目编号跨篇章、本地推不出进度）")
                self.inprogress_bridge.refresh()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("播放结束后自动回查收藏数据失败：%s", e)

        # ---- 顺手补一次上传 ----
        # 这一集如果是"看完那一刻代理没开"没传上去的（B 类），用户现在
        # 很可能已经开好代理了；即使还没开，失败后也会按退避自己再来
        # （见 InProgressBridge.kickAutoUpload）。
        try:
            self.inprogress_bridge.kickAutoUpload()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("播放结束后自动补传失败：%s", e)

    @Slot(int)
    def _on_scan_subject_requested(self, subject_id: int) -> None:
        """下载完成后扫描该条目，把新集写进媒体库。

        **扫描正在跑时直接放弃**（不排队）：`ScannerBridge.startSubject`
        内部也有同样的拒绝逻辑，但这里提前判一次能留一条说得清的日志。
        放弃是安全的 —— `RssBridge` 只在**真正发起了扫描**之后才把那条
        记录标记为"已触发"，被拒的这一条会在 30 秒后的下一次轮询里重来。
        """
        if subject_id <= 0:
            return
        if self.scanner_bridge.running:
            log.info("扫描进行中，推迟「下载完自动扫描」subject_id=%s", subject_id)
            return
        subj = self.db.get_subject(int(subject_id))
        if subj is None:
            log.info("「下载完自动扫描」：条目 #%s 已不存在，跳过", subject_id)
            return
        log.info("开始「下载完自动扫描」：%s（subject_id=%s）",
                 subj.name_cn or subj.name or "", subject_id)
        self.scanner_bridge.startSubject(int(subject_id))

    # ---------- 配置变更 ----------
    def _rebuild_services(self) -> None:
        """配置保存后重建依赖配置的对象。"""
        self.api = self._build_api()
        # 补全用的独立客户端也要跟着换（Token / 代理同样要生效）。
        self.refill_api = self._build_api(timeout=3.0, fast_batch=True)
        self.scanner_bridge.set_api(self.api)
        self.player_bridge.set_api(self.api)
        self.match_bridge.set_api(self.api)
        self.inprogress_bridge.set_api(self.api)
        self.library_bridge.set_api(self.api)
        # 补全桥接：换 Token / 代理后立刻再试一次 —— 用户很可能正是
        # 为了让集标题补上才去改配置的（401 时它不会自动重试，见 refill.py）。
        self.refill_bridge.set_api(self.refill_api)
        self.refill_bridge.kick_after_config()
        # 换代理 / 换 Token 后立刻补传一次 —— 这正是"自动上传失败"
        # （没开代理）最常见的恢复时刻。开自动上传的开关由桥接层自己判。
        self.inprogress_bridge.kickAutoUpload()
        # 订阅桥接：换 API 后「从订阅源新建条目」才能用新的 Token 匹配
        self.rss_bridge.set_api(self.api)
        # RSS 轮询：**重建 qB 客户端与轮询间隔**。
        #
        # 用户在设置页改了 qBittorrent 地址/密码、或改了轮询间隔，
        # 必须重新下发才能生效 —— `RssService` 的定时器间隔与 `QbClient`
        # 都是构造时读入的。不重启程序就该生效。
        self.qb_client = self._build_qb_client()
        self.rss_service.set_qb(self.qb_client)
        self.rss_service.apply_config()
        # 桥接层那份引用（查进度用）也要同步，否则会"下发用新地址、
        # 查进度还在问旧地址"（见 RssBridge.set_qb 的说明）
        self.rss_bridge.set_qb(self.qb_client)
        # 海报墙展示模式：固定方案（见 SEASON_DISPLAY 的说明）。
        # 原先这里读 `scanner.season_display`，但界面已移除该选项，
        # 配置里可能是用户很久以前设过的旧值 —— 继续读会让"界面上
        # 已经没有了、行为却还跟着旧值走"，所以直接取常量。
        self.library_bridge.set_display_mode(SEASON_DISPLAY)
        # 排名自动刷新间隔：用户可能在设置页改过（0 = 关闭自动刷新）。
        # **只下发参数，不在这里触发刷新** —— 触发时机统一在启动时
        # （见 maybeAutoRefreshRank 的说明），保存设置不该顺手打一轮网络。
        self.library_bridge.setRankRefreshDays(
            self.config.getint("library", "rank_refresh_days", 7))
        # 「集级记录条数」可能被改小 —— 立即裁剪多余的旧记录，
        # 否则界面仍会显示上一次拉取的更多部内容（见 applyEpisodeCount）
        self.inprogress_bridge.applyEpisodeCount()
        # 监控参数（自动上传 / 轮询间隔 / 阈值）**必须显式同步**：
        # ProgressMonitor 是长生命周期对象、参数在构造时读入，
        # 不重新下发的话要重启程序才生效（见 PlayerBridge.apply_config）
        self.player_bridge.apply_config()
        # 界面设置（主题 + **海报宽度**）也走这里重新下发 —— 设置页那句
        # "点「保存」后立即重排"靠的就是这一次调用。主题其实在切换当下
        # 就已经即时生效（见 SettingsPage 的 themeModePicked/accentPicked），
        # 这里主要保证**海报宽度**跟上（它没有即时通道，只能靠保存）。
        self._apply_saved_theme()
        # 字体同理：只有「保存」这一个生效时机（下拉选择本身不立即应用）。
        # apply_saved() 会遍历已打开的窗口改 font.family。
        self.font_bridge.apply_saved()
        log.info("配置已应用，服务已重建")

    def _on_scan_finished(self) -> None:
        """扫描完成的收尾：刷新海报墙，并**顺带同步「在看」与「动态」**。

        **为什么要在这里带上后两者**：它们的数据源是 Bangumi 的收藏接口
        （见 InProgressBridge），与本地扫描没有直接关系 —— 但用户在"新装
        / 重扫"之后想要的是一份**完整可用**的界面，而不是"海报墙满了、
        在看页和动态页还是空的、得再手动点两次刷新"。

        扫描本来就是"批量联网"的重操作，把它俩挂上只多一个请求批次
        （收藏列表 1 次 + 集级记录增量几十次），不会让等待体感变长；
        反过来，用户少点两次、也少一次"为什么这里是空的"的困惑。

        顺序：**先刷新海报墙**（纯本地、瞬间完成），再发起网络同步 ——
        这样扫描一结束界面立刻有内容，在看页随后自行填充。

        **未配置 Token 时跳过网络同步**：在看/动态的数据全部来自 Bangumi
        的收藏接口，没有 Token 必然 401（`get_me` 拿不到 username 就报
        "无法确定 Bangumi 用户名"）。扫到那一步只是白跑一趟、并在状态栏
        留下一条看不懂的报错 —— 用户此时该看到的是"去设置里填 Token"，
        而不是一条网络失败。海报墙不受影响（纯本地）。

        **单条目重扫也跳过**：详情页「重新扫描」只刷新一个
        条目的元数据，与收藏列表毫无关系 —— 却要为此拉 收藏 + 
        集级记录、耗时数秒，纯属浪费（用户点"重新扫描这一部"，不该看到
        整个在看列表被重拉一遍）。单条目扫描的正确收尾只是重取该条目的
        集数，那由 QML 侧的 `onFinished` 处理。
        """
        self.library_bridge.reload()

        if getattr(self.scanner_bridge, "_single_scan", False):
            log.info("单条目扫描完成，跳过「在看 / 动态」同步（与收藏列表无关）")
            return

        token = (self.config.bangumi_token or "").strip()
        if not token:
            log.info("未配置 Bangumi Token，跳过「在看 / 动态」同步"
                     "（海报墙已刷新；如需同步请在设置里填 Token）")
            return
        try:
            self.inprogress_bridge.refresh()
            log.info("扫描完成，已顺带发起「在看 / 动态」同步")
        except Exception as e:
            # 同步失败不影响扫描结果本身（海报墙已刷新），只记警告
            log.warning("扫描后自动同步「在看 / 动态」失败（可手动刷新）: %s", e)

    def _on_scan_requested(self) -> None:
        """设置页点「保存并扫描」。"""
        if self.scanner_bridge.running:
            log.info("扫描进行中，忽略本次请求")
            return
        self.scanner_bridge.start()

    def _build_api(
        self,
        *,
        timeout: float = 6.0,
        fast_batch: bool = False,
    ) -> BangumiClient:
        return BangumiClient(
            token=self.config.get("bangumi", "token", ""),
            api_base=self.config.get("bangumi", "api_base", "https://api.bgm.tv"),
            proxy=self.config.get("bangumi", "proxy", ""),
            timeout=timeout,
            fast_batch=fast_batch,
            user_agent=self.config.get(
                "bangumi", "user_agent", USER_AGENT),
            # 配置里的「用户 ID」= username（不是昵称）。只有几个端点要它，
            # 且 `-` 占位符在那里不生效（详情页回查收藏状态就是其一，
            # 见 BangumiClient.get_collection）。留空时客户端会自己用
            # Token 调 /v0/me 解析，所以填错/没填都还能工作。
            username=self.config.get("bangumi", "username", ""),
        )

    # ---------- 启动 ----------
    def run(self, argv: list[str]) -> int:
        # 任务栏图标：Windows 只认「AppUserModelID → 开始菜单里注册的快捷方式」
        # 的图标，窗口图标（setWindowIcon / setIcon）在任务栏上会被忽略。
        #
        # 所以打包态做了两件事，缺一不可：
        #   · 这里设置 AUMID = AnimeMarker.AnimeMarker；
        #   · 安装包的 [Icons] 用 AppUserModelID 参数注册同名快捷方式
        #     （见 anime_marker.iss），图标指向 exe（即 logo）。
        # 两者对上，第一次打开任务栏就是 logo，不必等缓存刷新。
        #
        # 开发态不设：源码运行时 exe 是 pythonw.exe，没有配套快捷方式，
        # 设了只会拿到系统默认图标，不如不设（沿用 Python 图标）。
        if sys.platform == "win32" and is_frozen():
            try:
                import ctypes

                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    "AnimeMarker.AnimeMarker")
            except OSError:             # pragma: no cover - 防御性
                log.warning("AppUserModelID 设置失败，任务栏可能显示默认图标")

        app = QApplication(argv)
        app.setApplicationName("Anime Marker")
        app.setOrganizationName("AnimeMarker")
        app.setApplicationDisplayName("Anime Marker")

        # 窗口 / 任务栏图标：与「关于」页同一份 logo 渲染出的多尺寸 ICO。
        # 开发态读项目 resources/，打包态读 _MEIPASS/resources（见 spec 的 datas）。
        # 缺失时不让启动失败：QIcon 为空即回退系统默认图标，只记一条警告。
        icon_path = resource_path("app.ico")
        if icon_path.exists():
            app.setWindowIcon(QIcon(str(icon_path)))
            log.info("应用图标：%s", icon_path)
        else:
            log.warning("应用图标缺失：%s", icon_path)

        # 字体必须**在 engine.load() 之前**准备好：QML 项创建时读取
        # QGuiApplication.font()，晚一步首帧会先闪一下系统默认字体。
        # 这里同时会注册内置字体与用户上传过的字体。
        self.font_bridge.prepare()

        self.engine = QQmlApplicationEngine()

        # 注册 QML 模块目录：让 `import AnimeMarker` 与 Theme 单例生效
        qml_root = qml_dir()
        if not qml_root.exists():
            log.error("QML 目录不存在：%s", qml_root)
            raise FileNotFoundError(f"QML 目录不存在：{qml_root}")
        self.engine.addImportPath(str(qml_root.parent))
        log.info("QML 导入路径：%s", qml_root.parent)

        # ---- 上下文对象 ----
        ctx = self.engine.rootContext()
        ctx.setContextProperty("appVersion", __version__)
        # 图标目录的基地址（NavIcon 的 grid / rss / gear 用，拼上
        # `<name>.svg` 即为完整地址）。
        #
        # 为什么由 Python 注入：QML 的导入根是 app/，而图标在项目根的
        # resources/ 下；相对路径在开发态 / 打包态结构不同，不可靠。
        # 末尾保留斜杠便于 QML 侧直接拼接；转成 file:// URL 是因为
        # QML 的 Image.source 不认 Windows 反斜杠。
        icons_base = QUrl.fromLocalFile(
            str(resource_path("icons")) + "/").toString()
        ctx.setContextProperty("iconsBaseUrl", icons_base)
        log.info("图标目录：%s", icons_base)

        # 海报圆角遮罩（PosterCard 用它把封面裁成四角圆角）。
        #
        # 为什么需要它：纯 QML 裁不了圆角（`clip` 只支持轴对齐矩形），
        # MultiEffect 的 maskSource 又要求 source 真实渲染，几轮尝试后
        # 只有"预制遮罩图"这条路可靠 —— 这正是 Qt Quick Controls 内部
        # 也在用的做法（见 resources/poster_mask.png 的生成脚本说明）。
        # 同样由 Python 注入：相对路径在开发态/打包态结构不同。
        mask_url = QUrl.fromLocalFile(
            str(resource_path("poster_mask.png"))).toString()
        ctx.setContextProperty("posterMaskUrl", mask_url)
        log.info("海报遮罩：%s", mask_url)

        # 启动主题：**必须在 engine.load() 之前注入**。
        #
        # Theme 单例在创建时（Main.qml 实例化的那一瞬间，早于首帧渲染）就会
        # 读这个属性并初始化，因此首帧就是配置里的主题色。
        is_dark, accent = self._saved_theme()
        ctx.setContextProperty("themeStartup", {
            "dark": is_dark, "accent": accent,
            # 海报宽度也一起注入：卡片与窗口首帧尺寸都取决于它，
            # 晚一步就会"先按默认 200 排好再跳"（见 Theme.applyStartupTheme）
            "posterWidth": self._saved_poster_width(),
        })

        # **启动尺寸也要在 load 之前注入**。
        ctx.setContextProperty("windowStartup", self._compute_window_size())

        self.theme_bridge = ThemeBridge(self.config)
        ctx.setContextProperty("themeBridge", self.theme_bridge)

        # 桥接层：QML 侧直接用 library / scanner 这两个名字
        self.scanner_bridge.set_api(self.api)
        # 补全线程用**独立的快速失败客户端**（代理 / Token 配置与扫描
        # 一致，只是超时与重试更短，保证退出时能在 7 秒内收尾；
        self.refill_bridge.set_api(self.refill_api)
        # 海报墙展示模式：固定方案（同上）
        self.library_bridge.set_display_mode(SEASON_DISPLAY)
        # 排名自动刷新间隔（0 = 关闭）。启动时先下发，再排一次"是否该刷"。
        self.library_bridge.setRankRefreshDays(
            self.config.getint("library", "rank_refresh_days", 7))
        # 扫描完成后：刷新海报墙 + 顺带同步「在看」与「动态」
        self.scanner_bridge.set_finished_hook(self._on_scan_finished)
        ctx.setContextProperty("library", self.library_bridge)
        ctx.setContextProperty("scanner", self.scanner_bridge)
        ctx.setContextProperty("settingsBridge", self.settings_bridge)
        ctx.setContextProperty("fontBridge", self.font_bridge)
        ctx.setContextProperty("player", self.player_bridge)
        ctx.setContextProperty("matcher", self.match_bridge)
        ctx.setContextProperty("inprogress", self.inprogress_bridge)
        ctx.setContextProperty("rss", self.rss_bridge)
        # 集标题补全本来完全在后台（只在日志里退避重试），把桥暴露给
        # QML 只为一件事：网络/服务端故障时能在界面上告诉用户。
        ctx.setContextProperty("refill", self.refill_bridge)
        ctx.setContextProperty("appMenu", self.app_menu_bridge)

        # ---- 加载主界面 ----
        main_qml = qml_root / "Main.qml"
        self.engine.load(QUrl.fromLocalFile(str(main_qml)))

        roots = self.engine.rootObjects()
        if not roots:
            log.error("QML 加载失败（rootObjects 为空）：%s", main_qml)
            return 1
        window = roots[0]

        # 先设窗口图标、复核尺寸，最后才显示（Main.qml 里窗口是 visible: false，
        # 由这里放行）。
        if icon_path.exists():
            window.setIcon(QIcon(str(icon_path)))

        self._fit_window_to_columns(window)
        self.window = window
        self.theme_bridge.window = self.window
        window.setVisible(True)
        # 文件对话框需要 QWidget 作为父窗口；QML 的 Window 不是 QWidget，
        # 传 None 也能工作（对话框居中到屏幕），但指定父窗口体验更好。
        self.settings_bridge.set_dialog_parent(None)
        log.info("QML 界面加载完成：%s", main_qml)

        # ---- 应用持久化的主题（必须在界面加载后调用，此时 Theme 单例已就绪）----
        self._apply_saved_theme()

        # ---- 启动 RSS 轮询 ----
        # 放在界面加载**之后**：轮询是后台线程，但它的信号会更新桥接层的
        # 属性（订阅页读的那些），界面还没起来时发信号没有意义；
        # 而且启动瞬间要优先保证窗口尽快显示（轮询可能立刻发网络请求）。
        # `poll_on_start` 为真时 RssService.start() 内部会立即跑一次。
        self.rss_service.start()

        # ---- 「下载完自动扫描」后台轮询----
        # 同样放在界面加载之后：它的信号会触发一次扫描，而扫描要往
        # 详情页/海报墙写状态 —— 界面没起来时做这些没有意义，
        # 还可能和首帧渲染抢资源（用户会看到窗口"卡一下才出来"）。
        self.rss_bridge.startScanWatch()

        # ---- 「集标题自动补全」----
        # 放在「下载完自动扫描」之后：两者都要碰 `episodes`。首次检查
        # 不靠固定延迟，而是挂在上面那趟启动补偿的结束回调上（见
        # __init__ 里的 set_compensation_hook）；这里只是挂兜底计时器。
        self.refill_bridge.start()

        # ---- 检查更新（**每天第一次**开软件时延迟一次，静默）----
        # 同样要等界面起来：它启动的是定时器（不是立刻发请求，见
        # AppMenuBridge.INITIAL_DELAY_MS），这里只是把定时器挂上。
        # 结果只用来点亮状态栏「更多」菜单里的小红点，不弹窗、不动状态栏。
        # 小红点**跨进程亮着**：上次查到的版本号存在 config 里，桥接层建好时
        # 就还原了（见 AppMenuBridge.__init__），不需要这次检查来点。
        # **今天已经自动查过就什么都不挂**（记账在 config 里，见
        # update_check.auto_check_due）；手动「检查更新」不受此限。
        self.app_menu_bridge.startInitialCheck()

        # ---- 排名 / 评分自动刷新----
        # 只挂一个"60 秒后触发"的计时器，**真正是否刷新由桥接层按
        # 距上次刷新的天数判断**（见 maybeAutoRefreshRank）。
        # 放在这里（界面起来之后）而不是上面：它要读库、要发信号，
        # 而启动瞬间的请求已经够多了。
        self.library_bridge.maybeAutoRefreshRank()

        return app.exec()

    # ---------- 窗口尺寸 ----------
    def _compute_window_size(self) -> dict:
        """算出启动尺寸与位置（纯函数，不改任何界面状态）。

        返回 `{"width", "height", "x", "y"}`，供两处使用：
          ① `run()` 里注入给 QML 的 `windowStartup` —— **首帧就用正确尺寸**，
             避免"先按 QML 里写死的 720 高显示、再被改大"导致的下半截黑边；
          ② `_fit_window_to_columns()` —— QML 起来后复核一次（兜底：
             万一注入没生效，这里仍能把窗口纠正到算出来的尺寸）。

        计算口径必须与 PosterWallPage 的 Flow 保持一致：
            窗口宽 = 左右 pagePadding × 2
                   + N × 卡片宽 + (N-1) × 卡片间距
                   + 滚动条宽（预留，避免出现滚动条后挤掉一列）
        """
        try:
            cols = self.config.getint("ui", "poster_columns", 5)
            card_w = self.config.getint("ui", "poster_width", 200)
        except Exception:  # pragma: no cover - 配置异常时退回默认
            cols, card_w = 5, 200

        # 与 Theme.qml 的常量对齐
        page_padding = 24
        spacing = 16
        scrollbar_w = 14          # 竖向滚动条宽度（Qt 默认约 12~14）

        content_w = (
            page_padding * 2
            + cols * card_w
            + (cols - 1) * spacing
            + scrollbar_w
        )

        # 屏幕上放不下时，退回到屏幕可用宽度的 90%
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            target_w = min(content_w, int(avail.width() * 0.90))
            target_h = min(860, int(avail.height() * 0.85))
            width = max(900, target_w)
            height = max(560, target_h)
            return {
                "width": width,
                "height": height,
                "x": avail.x() + (avail.width() - width) // 2,
                "y": avail.y() + (avail.height() - height) // 2,
                "cols": cols,
            }
        # 拿不到屏幕信息（极罕见）：给一组安全值，居中留给窗口管理器
        return {
            "width": max(900, content_w),
            "height": 720,
            "x": -1,
            "y": -1,
            "cols": cols,
        }

    def _fit_window_to_columns(self, window) -> None:
        """把窗口纠正到 `_compute_window_size()` 算出的尺寸（兜底复核）。

        **为什么首帧注入之后还要做一次**：QML 侧读 `windowStartup` 属于
        "约定"，一旦那段绑定被改动或写错，窗口尺寸就会静默回到 QML 里
        写死的值。这里在加载完成后复核一次，代价是两个 setProperty。
        （与 `_apply_saved_theme()` 的关系同理：都是"启动注入 + 事后复核"。）
        """
        size = self._compute_window_size()
        window.setProperty("width", size["width"])
        window.setProperty("height", size["height"])
        if size["x"] >= 0 and size["y"] >= 0:
            window.setProperty("x", size["x"])
            window.setProperty("y", size["y"])
        log.info("窗口尺寸已适配 %s 列：%sx%s",
                 size["cols"], size["width"], size["height"])

    # ---------- 主题 ----------
    def _saved_theme(self) -> tuple[bool, str]:
        """读取配置里的主题（亮暗 + 主题色），非法值回退默认。"""
        mode = self.config.get(CFG_SECTION, CFG_THEME_MODE, DEFAULT_THEME_MODE)
        accent = self.config.get(CFG_SECTION, CFG_ACCENT, DEFAULT_ACCENT)
        if not _is_hex_color(accent):
            log.warning("配置中的主题色非法，回退默认：%r", accent)
            accent = DEFAULT_ACCENT
        return mode == "dark", accent

    def _saved_poster_width(self) -> int:
        """配置里的海报宽度；非法/越界时回退 200（与 QML 的 minimum/maximum 对齐）。"""
        try:
            w = self.config.getint("ui", "poster_width", 200)
        except Exception:  # pragma: no cover - 配置异常时退回默认
            return 200
        if not (120 <= w <= 400):
            log.warning("配置中的海报宽度越界，回退 200：%r", w)
            return 200
        return w

    def _apply_saved_theme(self) -> None:
        """把配置里的主题**与海报宽度**注入 QML 的 Theme 单例。

        实现方式：调用 Main.qml 暴露的 `applyTheme(dark, accent, posterWidth)`
        函数 —— 比在 Python 里反射访问 QML 单例更稳定，也便于以后扩展更多项。

        注意：**首帧不靠这里**（那时已经渲染完了），而是在 load 之前通过
        `themeStartup` 上下文属性注入，由 Theme 单例在创建时读取
        （见 `run()` 里的说明）。这里保留一次调用做复核，同时承担
        **设置页保存后的即时生效** —— `SettingsBridge.saved` 会走到这里。

        `poster_width` 以前只用于 `_compute_window_size()` 的窗口尺寸，
        **从未写进 Theme** —— 于是设置页改海报宽度完全没反应（卡片不变、
        窗口不变），而界面上的小字还写着"下次扫描或重启后生效"（其实永远
        不生效）。现在一并应用，那句提示才站得住。
        """
        if self.window is None:
            return
        is_dark, accent = self._saved_theme()
        poster_w = self._saved_poster_width()
        try:
            self.window.applyTheme(is_dark, accent, poster_w)  # type: ignore[attr-defined]
            log.info("已应用界面设置：mode=%s accent=%s poster_width=%s",
                     "dark" if is_dark else "light", accent, poster_w)
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("应用界面设置失败（将使用默认值）：%s", e)

    # ---------- 关闭 ----------
    def shutdown(self) -> None:
        """释放资源：停止扫描、关闭数据库。"""
        try:
            if self.scanner_bridge.running:
                self.scanner_bridge.cancel()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("停止扫描失败：%s", e)
        try:
            self.inprogress_bridge.cancel()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待收藏/集级拉取结束失败：%s", e)
        try:
            self.library_bridge.waitTagWorker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待标签拉取结束失败：%s", e)
        # 收藏状态（想看/看过/…）的读/写线程同理：不等的话，退出瞬间
        # 正好在写远端的那个请求会被连带掐掉，用户看到"点了没反应"
        try:
            self.library_bridge.waitCollectWorkers()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待收藏状态写入结束失败：%s", e)
        # 排名刷新线程：一轮要「条目数 × 1 秒」，关软件时很可能还在跑。
        # 不等的话 QThread 会在运行中被销毁 ——
        #   QThread: Destroyed while thread '_RankRefreshWorker' is still running
        # 它也在写库（update_rank_score），必须在 db.close() 之前收尾。
        try:
            self.library_bridge.waitRankWorker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待排名刷新线程结束失败：%s", e)
        # 「下载完自动扫描」的后台轮询：先停掉，免得关闭过程中又发起一次扫描
        try:
            self.rss_bridge.stopScanWatch()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("停止「下载完自动扫描」失败：%s", e)
        # 集标题补全：先停计时器、再等线程收尾（它也在写 db，必须早于
        # db.close()；不等的话还会撞上 QThread 运行中被销毁的 qFatal）
        try:
            self.refill_bridge.wait_worker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待集标题补全线程结束失败：%s", e)
        # 检查更新的线程：停掉定时器并等它跑完 —— QThread 还在跑时
        # 对象被销毁会直接崩（"Destroyed while thread is still running"）
        try:
            self.app_menu_bridge.waitWorker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待检查更新线程结束失败：%s", e)
        # 订阅相关线程（抓 RSS 推断名称 / 从订阅源新建条目）
        try:
            self.rss_bridge.waitWorkers()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待订阅线程结束失败：%s", e)
        # RSS 轮询线程：**必须停掉再关数据库**。轮询线程会写
        # `download_history` / `rss_sources`（见 PollWorker.run），
        # 不等它结束就 close()，轻则写失败刷一堆异常、重则残留半条记录。
        try:
            self.rss_service.stop()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("停止 RSS 轮询失败：%s", e)
        # 后台的「看完同步到 Bangumi」也要等：它的收尾（写回 watched_episodes）
        # 在主线程，不等就永远不会执行（见 ProgressMonitor.wait_pending_sync）
        try:
            self.player_bridge.wait_pending_sync()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待后台同步结束失败：%s", e)
        # 正在跑的「启动播放器」线程同理（见 PlayerBridge.wait_launch_workers）：
        # 它的收尾会查数据库，不等就 close 会撞上"连接已关闭"
        try:
            self.player_bridge.wait_launch_workers()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待启动线程结束失败：%s", e)
        try:
            self.db.close()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("关闭数据库失败：%s", e)
        log.info("QML 应用关闭")

        # **最后一步**：上面所有 wait 都可能超时（一次 HTTP 请求会重试，
        # 耗时比"单次超时"长；DNS 卡住更是没有上界）。超时时线程对象还
        # 活着，函数返回后 QmlApp 析构 → Qt 销毁运行中的 QThread → qFatal。
        # 这里若有线程还在跑，记录线程名并直接结束进程（见
        # utils/qt_thread.py 的约定③）。没有线程在跑时什么都不做。
        force_exit_if_threads_running()


def main() -> int:
    # 1. 日志（必须在任何 logging.getLogger() 之前）
    setup_logging(app_data_dir() / "logs")

    # 2. 配置（首次运行会按 DEFAULTS 生成 config.ini）
    config = Config()

    # 3. 启动 QML 应用
    app = QmlApp(config)
    try:
        return app.run(sys.argv)
    finally:
        app.shutdown()


if __name__ == "__main__":
    sys.exit(main())
