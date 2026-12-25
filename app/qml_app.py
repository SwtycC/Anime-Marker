"""QML 应用外壳（QmlApp）：装配服务与桥接层、加载 Main.qml、管理退出顺序。

入口：`python main.py`。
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
# 季数展示已写死（界面已移除该选项）
from app.bridges.scanner import SEASON_DISPLAY
from app.core.bangumi_api import BangumiClient
from app.core.changelog import get_entries, get_history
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
    """主题桥接：把配置里的主题设置交给 QML，并把 QML 的改动写回配置。

    QML 的 Theme 单例在 Python 侧拿不到句柄，因此用 Slot 暴露读写。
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
        # 集标题补全用独立客户端：快速失败，保证退出时 7 秒内收尾
        self.refill_api = self._build_api(timeout=3.0, fast_batch=True)

        # ---- 桥接层 ----
        self.library_bridge = LibraryBridge(self.db, self.api)
        self.scanner_bridge = ScannerBridge(self.db, self.config)
        # 集标题自动补全：扫描时没拿到官方集数表的条目事后回填
        self.refill_bridge = EpisodeRefillBridge(self.db)
        self.settings_bridge = SettingsBridge(self.config)
        # 构造时没有 QApplication，真正的字体注册在 run() 里 prepare()
        self.font_bridge = FontBridge(self.config)
        self.player_bridge = PlayerBridge(self.db, self.config, self.api)
        # 自动完结后刷媒体库（跨桥连线放这里，桥接层之间不互相认识）
        self.player_bridge.subjectCompleted.connect(
            lambda sid, name: self.library_bridge.reload())
        # 播放结束 → 刷「在看」列表；用 reloadInProgress（只失效列表缓存），
        # 不能用 reload（会发 subjectsChanged、重建海报墙全部卡片）
        self.player_bridge.playbackStopped.connect(self._on_playback_stopped)
        # 达到阈值且设置要求「退出播放器」时，把主窗口提到最前
        self.player_bridge.raiseRequested.connect(self._on_player_raise_requested)
        self.match_bridge = MatchBridge(self.db, self.api)
        self.inprogress_bridge = InProgressBridge(self.db, self.config, self.api)
        # 收藏列表拉取完成：须用 reloadAfterCollectSync 补发收藏状态通知，
        # 不能挂 reloadInProgress（它故意不发 collectTypeChanged）
        self.inprogress_bridge.set_done_hook(
            self.library_bridge.reloadAfterCollectSync)
        # 集级观看记录拉完后刷新动态页数据源
        self.inprogress_bridge.set_episode_done_hook(
            self.library_bridge.reloadWatchedEpisodes)
        # 补传成功是「自动完结」闸门的放行时刻，需回头重判一次
        self.inprogress_bridge.set_upload_done_hook(
            self.player_bridge.recheckAutoComplete)
        self.rss_bridge = RssBridge(self.db, self.config, self.api)
        # 状态栏「更多」菜单（自动检查更新的"一天一次"记账在配置里）
        self.app_menu_bridge = AppMenuBridge(self.config, self.db)

        # ---- RSS 轮询下载 ----
        self.qb_client = self._build_qb_client()
        self.rss_service = RssService(self.db, self.config, self.api,
                                      self.qb_client)
        # 桥接层也要一份（查下载进度用，见 RssBridge.refreshTorrents）
        self.rss_bridge.set_qb(self.qb_client)
        self.rss_service.progress.connect(self.rss_bridge.setProgress)
        self.rss_service.poll_finished.connect(self.rss_bridge.onPollFinished)
        # 新建条目只写了库，不置脏的话下载器弹窗读到的还是旧缓存列表
        self.rss_bridge.subjectCreated.connect(
            lambda sid, name: self.library_bridge.reload())
        self.library_bridge.subjectsChanged.connect(self.rss_bridge.reload)
        self.rss_bridge.pollRequested.connect(self._on_poll_requested)
        self.rss_bridge.pushRequested.connect(self._on_push_requested)
        # ---- 「下载完自动扫描该条目」----
        # 下载完不入库、qB 任务清理后查重两层全空会反复推送同一集，扫一次入库即可；
        # RssBridge 不认识 ScannerBridge，跨桥连线放这里
        self.rss_bridge.scanRequested.connect(self._on_scan_subject_requested)
        self.rss_bridge.set_scan_busy_hook(
            lambda: bool(self.scanner_bridge.running))
        # 扫描结束给「集标题补全」一次机会（扫描可能因网络/Token 失败没拿到标题）
        self.scanner_bridge.finished.connect(self.refill_bridge.kick_after_scan)
        self.refill_bridge.set_scan_busy_hook(
            lambda: bool(self.scanner_bridge.running))
        self.refill_bridge.set_finished_hook(
            self.library_bridge.reloadEpisodes)
        # 补全补到 bangumi_ep_id 才可能进待传清单，立刻补传一次
        self.refill_bridge.finished.connect(
            self.inprogress_bridge.kickAutoUpload)
        # 补上集号后在看页的「待上传 / 缺集号」计数会变，刷新它
        self.refill_bridge.finished.connect(
            self._on_refill_finished_refresh_inprogress)
        # 启动补偿结束：查集标题、补传上次没传上去的记录
        self.rss_bridge.set_compensation_hook(self._on_startup_compensation)

        # 配置保存后重建依赖配置的服务
        self.settings_bridge.saved.connect(self._rebuild_services)
        # 「扫描」按钮
        self.settings_bridge.scanRequested.connect(self._on_scan_requested)

    # ---------- RSS 下载 ----------
    def _build_qb_client(self) -> Optional[QbClient]:
        """按配置建 qBittorrent 客户端；没填地址返回 None。

        返回 None 是正常状态（新集入库为「待确认」）。
        只看地址是否为空、不看能否连通：否则先开本程序后开 qBittorrent
        会让下载功能永久不可用。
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
            # 按需启动 qBittorrent（路径留空时不生效）
            exe_path=self.config.get("qbittorrent", "exe_path", ""),
            auto_start=self.config.getbool("qbittorrent", "auto_start", False),
        )

    @Slot(int)
    def _on_poll_requested(self, source_id: int = 0) -> None:
        """触发一次轮询（异步）。

        `source_id`：0 = 全部启用订阅；>0 = 只检查该订阅（保存下载器后自动触发）。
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

        先补标题（没有 bangumi_ep_id 进不了待传清单），再补传。
        """
        self.refill_bridge.kick_after_startup()
        self.inprogress_bridge.kickAutoUpload()

    @Slot(int, int)
    def _on_refill_finished_refresh_inprogress(self, filled: int,
                                               subjects: int) -> None:
        """集标题补全补到行 → 刷新「在看」列表。

        成功仅指调用没抛异常（真正重算在 QML 下次读取 Property 时）。
        """
        log.info("集标题补全补到 %s 条（%s 部），刷新「在看」列表",
                 filled, subjects)
        try:
            self.library_bridge.reloadInProgress()
            log.info("「在看」列表刷新已执行：缓存已置脏并发出 inProgressChanged")
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("「在看」列表刷新失败：%s", e)

    @Slot(float)
    def _on_player_raise_requested(self, progress: float) -> None:
        """把主窗口提到最前（达到退出播放器进度、按设置退出播放器后调用）。

        播放器仍在前台时 SetForegroundWindow 会被拒，先 BringWindowToTop；
        窗口最小化时先还原。`progress` 是实际生效的退出播放器进度（0~1），用于日志。
        """
        pct = f"{float(progress) * 100:g}%"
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
            log.info("达到退出播放器进度（%s）：已将主窗口提到最前（hwnd=%s）",
                     pct, hwnd)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("把主窗口提到最前失败（退出进度 %s）：%s", pct, e)

    @Slot(int)
    def _on_playback_stopped(self, subject_id: int) -> None:
        """播放结束 → 让「在看」页重算进度，必要时回查 Bangumi，并补传一次。

        只失效在看列表（reloadInProgress），不碰海报墙；跨篇章编号的番本地
        算不出进度，满足 needsRemoteRefresh 时顺带拉一次（后台线程）。
        """
        log.info("播放结束，刷新「在看」列表（subject_id=%s）",
                 subject_id or "未知")
        try:
            self.library_bridge.reloadInProgress()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("播放结束后刷新在看列表失败：%s", e)
            return

        # 联网放在本地重算之后：本地免费、立刻生效
        try:
            if self.library_bridge.needsRemoteRefresh(subject_id):
                log.info("播放结束，自动回查 Bangumi 收藏数据"
                         "（缓存较旧，或该条目编号跨篇章、本地推不出进度）")
                self.inprogress_bridge.refreshAuto()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("播放结束后自动回查收藏数据失败：%s", e)

        # 顺手补一次上传（看完那一刻没开代理的情况）
        try:
            self.inprogress_bridge.kickAutoUpload()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("播放结束后自动补传失败：%s", e)

    @Slot(int)
    def _on_scan_subject_requested(self, subject_id: int) -> None:
        """下载完成后扫描该条目，把新集写进媒体库。

        扫描正在跑时直接放弃（不排队）：被拒的记录会在下次轮询重来。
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
        self.scanner_bridge.startSubjectAuto(int(subject_id))

    # ---------- 配置变更 ----------
    def _rebuild_services(self) -> None:
        """配置保存后重建依赖配置的对象。"""
        self.api = self._build_api()
        self.refill_api = self._build_api(timeout=3.0, fast_batch=True)
        self.scanner_bridge.set_api(self.api)
        self.player_bridge.set_api(self.api)
        self.match_bridge.set_api(self.api)
        self.inprogress_bridge.set_api(self.api)
        self.library_bridge.set_api(self.api)
        # 换 Token / 代理后立刻重试补全与补传（最可能的恢复时刻）
        self.refill_bridge.set_api(self.refill_api)
        self.refill_bridge.kick_after_config()
        self.inprogress_bridge.kickAutoUpload()
        self.rss_bridge.set_api(self.api)
        # 轮询间隔与 QbClient 都是构造时读入的，必须重新下发
        self.qb_client = self._build_qb_client()
        self.rss_service.set_qb(self.qb_client)
        self.rss_service.apply_config()
        self.rss_bridge.set_qb(self.qb_client)
        # 展示模式固定取常量（界面已移除该选项，配置里可能是旧值）
        self.library_bridge.set_display_mode(SEASON_DISPLAY)
        # 只下发间隔参数，不在保存设置时顺手触发网络刷新
        self.library_bridge.setRankRefreshDays(
            self.config.getint("library", "rank_refresh_days", 7))
        # 集级记录条数可能被改小，通知界面重算显示
        self.inprogress_bridge.applyEpisodeCount()
        # 监控参数在构造时读入，必须显式同步才立即生效
        self.player_bridge.apply_config()
        # 主题在切换当下已即时生效，这里主要保证海报宽度跟上
        self._apply_saved_theme()
        # 字体只有「保存」这一个生效时机
        self.font_bridge.apply_saved()
        log.info("配置已应用，服务已重建")

    def _on_scan_finished(self) -> None:
        """扫描完成的收尾：先刷新海报墙，再顺带同步「在看」与「动态」。

        单条目重扫、Bangumi 已关闭、未配置 Token 时跳过网络同步。
        """
        self.library_bridge.reload()

        if getattr(self.scanner_bridge, "_single_scan", False):
            log.info("单条目扫描完成，跳过「在看 / 动态」同步（与收藏列表无关）")
            return

        if not self.config.bangumi_enabled:
            log.info("Bangumi 已关闭，跳过「在看 / 动态」同步（海报墙已刷新）")
            return
        if not self.api.has_token:
            log.info("未配置 Bangumi Token，跳过「在看 / 动态」同步"
                     "（海报墙已刷新；如需同步请在设置里填 Token）")
            return
        try:
            self.inprogress_bridge.refreshAuto()
            log.info("扫描完成，已顺带发起「在看 / 动态」同步")
        except Exception as e:
            # 同步失败不影响扫描结果本身（海报墙已刷新），只记警告
            log.warning("扫描后自动同步「在看 / 动态」失败（可手动刷新）: %s", e)

    def _on_scan_requested(self) -> None:
        """设置页点「扫描」：按配置里已保存的路径与匹配参数触发扫描。"""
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
            # 用户 ID = username（不是昵称）；留空时客户端会用 Token 解析
            username=self.config.get("bangumi", "username", ""),
            enabled=self.config.bangumi_enabled,
        )

    # ---------- 启动 ----------
    def run(self, argv: list[str]) -> int:
        # 任务栏图标依赖 AUMID 与安装包注册的同名快捷方式（见 anime_marker.iss），
        # 开发态 exe 是 pythonw.exe、没有配套快捷方式，不设。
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

        # 缺失时不让启动失败：QIcon 为空即回退系统默认图标
        icon_path = resource_path("app.ico")
        if icon_path.exists():
            app.setWindowIcon(QIcon(str(icon_path)))
            log.info("应用图标：%s", icon_path)
        else:
            log.warning("应用图标缺失：%s", icon_path)

        # 必须在 engine.load() 之前准备好，否则首帧会闪一下系统默认字体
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
        # 「关于」小窗展示的当前版本更新内容；「更新日志」小窗展示全部版本（见 core/changelog.py）
        ctx.setContextProperty("appChangelog", get_entries(__version__))
        ctx.setContextProperty("appChangelogHistory", get_history())
        # 图标目录基地址：由 Python 注入（相对路径在开发态/打包态结构不同），
        # 末尾保留斜杠；转 file:// URL 是因为 QML 不认 Windows 反斜杠
        icons_base = QUrl.fromLocalFile(
            str(resource_path("icons")) + "/").toString()
        ctx.setContextProperty("iconsBaseUrl", icons_base)
        log.info("图标目录：%s", icons_base)

        # 海报圆角遮罩：QML 裁不了圆角，只能用预制遮罩图
        mask_url = QUrl.fromLocalFile(
            str(resource_path("poster_mask.png"))).toString()
        ctx.setContextProperty("posterMaskUrl", mask_url)
        log.info("海报遮罩：%s", mask_url)

        # 启动主题必须在 engine.load() 之前注入（Theme 单例创建时读取）
        is_dark, accent = self._saved_theme()
        ctx.setContextProperty("themeStartup", {
            "dark": is_dark, "accent": accent,
            # 海报宽度也一起注入，否则首帧先按默认 200 排好再跳
            "posterWidth": self._saved_poster_width(),
        })

        # 启动尺寸也要在 load 之前注入
        ctx.setContextProperty("windowStartup", self._compute_window_size())

        self.theme_bridge = ThemeBridge(self.config)
        ctx.setContextProperty("themeBridge", self.theme_bridge)

        # 桥接层：QML 侧直接用 library / scanner 这两个名字
        self.scanner_bridge.set_api(self.api)
        # 补全线程用独立快速失败客户端（保证退出时 7 秒内收尾）
        self.refill_bridge.set_api(self.refill_api)
        self.library_bridge.set_display_mode(SEASON_DISPLAY)
        # 排名自动刷新间隔（0 = 关闭）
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
        # 集标题补全暴露给 QML 只为了在界面提示网络/服务端故障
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

        # 先设图标、复核尺寸，最后显示（Main.qml 里 visible: false）
        if icon_path.exists():
            window.setIcon(QIcon(str(icon_path)))

        self._fit_window_to_columns(window)
        self.window = window
        self.theme_bridge.window = self.window
        window.setVisible(True)
        # QML Window 不是 QWidget，文件对话框父窗口只能传 None
        self.settings_bridge.set_dialog_parent(None)
        log.info("QML 界面加载完成：%s", main_qml)

        # 应用持久化主题（此时 Theme 单例已就绪）
        self._apply_saved_theme()

        # 以下后台任务都放在界面加载之后，避免启动瞬间拖慢窗口显示
        # 启动 RSS 轮询（poll_on_start 为真时内部立即跑一次）
        self.rss_service.start()

        # 「下载完自动扫描」后台轮询
        self.rss_bridge.startScanWatch()

        # 「集标题自动补全」（首次检查挂在启动补偿结束回调上，这里只挂兜底计时器）
        self.refill_bridge.start()

        # 检查更新：每天第一次延迟静默检查一次，只点亮菜单小红点
        self.app_menu_bridge.startInitialCheck()

        # 排名 / 评分自动刷新：按距上次刷新的天数决定是否真正刷新
        self.library_bridge.maybeAutoRefreshRank()

        return app.exec()

    # ---------- 窗口尺寸 ----------
    def _compute_window_size(self) -> dict:
        """算出启动尺寸与位置，返回 `{"width", "height", "x", "y", "cols"}`。

        计算口径必须与 PosterWallPage 的 Flow 保持一致：
        窗口宽 = pagePadding × 2 + N × 卡片宽 + (N-1) × 间距 + 滚动条宽。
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

        首帧注入依赖 QML 侧正确绑定 windowStartup，加载后复核一次更稳。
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
        """把配置里的主题与海报宽度注入 QML 的 Theme 单例。

        调用 Main.qml 暴露的 `applyTheme(dark, accent, posterWidth)`。
        首帧由 `themeStartup` 注入，这里负责加载后复核与设置保存后即时生效。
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
        # 收藏状态读/写线程：不等会掐掉正在写的请求，表现为"点了没反应"
        try:
            self.library_bridge.waitCollectWorkers()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待收藏状态写入结束失败：%s", e)
        # 排名刷新线程在写库，必须在 db.close() 之前收尾
        # （QThread 运行中被销毁会 qFatal）
        try:
            self.library_bridge.waitRankWorker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待排名刷新线程结束失败：%s", e)
        # 先停「下载完自动扫描」轮询，免得关闭过程中又发起扫描
        try:
            self.rss_bridge.stopScanWatch()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("停止「下载完自动扫描」失败：%s", e)
        # 集标题补全线程也在写 db，必须早于 db.close() 收尾
        try:
            self.refill_bridge.wait_worker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待集标题补全线程结束失败：%s", e)
        # 检查更新线程：停定时器并等它跑完，否则 QThread 运行中被销毁会崩
        try:
            self.app_menu_bridge.waitWorker()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待检查更新线程结束失败：%s", e)
        # 订阅相关线程（抓 RSS 推断名称 / 从订阅源新建条目）
        try:
            self.rss_bridge.waitWorkers()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待订阅线程结束失败：%s", e)
        # RSS 轮询线程会写 download_history / rss_sources，必须停掉再关数据库
        try:
            self.rss_service.stop()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("停止 RSS 轮询失败：%s", e)
        # 看完同步的收尾（写回 watched_episodes）在主线程，不等就永不执行
        try:
            self.player_bridge.wait_pending_sync()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待后台同步结束失败：%s", e)
        # 启动播放器线程的收尾会查库，不等就 close 会撞上"连接已关闭"
        try:
            self.player_bridge.wait_launch_workers()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("等待启动线程结束失败：%s", e)
        try:
            self.db.close()
        except Exception as e:  # pragma: no cover - 防御性
            log.warning("关闭数据库失败：%s", e)
        log.info("QML 应用关闭")

        # 最后一步：上面所有 wait 都可能超时，残留的 QThread 在 QmlApp 析构时
        # 会触发 qFatal；若有线程还在跑就记录线程名并直接结束进程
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
