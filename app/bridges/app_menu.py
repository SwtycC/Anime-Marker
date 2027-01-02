"""状态栏「更多」菜单的桥接层。

负责落到 Python 或系统那头的动作（打开目录/链接、检查更新）；「关于」小窗纯 QML。
检查更新：自动那次只点小红点、不弹窗；手动先开更新小窗再查询，结果回填小窗
（updateCheckState），同一天不重复自动请求（见 update_check.auto_check_due）。
小红点跨进程亮着：版本号落盘、开软件直接还原（load_known_newer），否则「今天已查过」会弄丢红点。
应用内更新：查到新版后小窗下载 → SHA-256 校验 → Inno 静默安装并重启；无安装包资产时只提供「打开发布页」。
"""

from __future__ import annotations

import logging
import platform
from pathlib import Path
from threading import Event

from PySide6.QtCore import (
    Property, QCoreApplication, QObject, QTimer, QUrl, QUrlQuery, Signal, Slot,
)
from PySide6.QtGui import QDesktopServices

from app import __version__
from app.core.config import Config
from app.core.database import Database
from app.core.update_check import (
    ISSUES_NEW, RELEASES_PAGE, REPO_PAGE, UpdateInfo, auto_check_due,
    fetch_latest, load_known_newer, mark_auto_checked, remember_latest,
)
from app.core.updater import (
    DownloadResult, clear_update_dir, download_installer, launch_installer,
)
from app.utils.paths import (
    is_frozen, logs_dir, project_root, resource_path, third_party_licenses_path,
    update_temp_dir,
)
from app.utils.qt_thread import NamedThread, retire_worker

log = logging.getLogger(__name__)

#: 启动后隔多久做那次静默检查（毫秒）。启动瞬间界面、扫描、RSS 都要抢资源，
#: 8 秒后各项落地再发请求。
INITIAL_DELAY_MS = 8000


class _UpdateWorker(NamedThread):
    """后台问一次 GitHub（见 update_check.fetch_latest）。"""

    done = Signal(object)          # UpdateInfo

    def __init__(self, proxy: str = "", parent: QObject | None = None) -> None:
        super().__init__(parent)
        #: 代理在 _start 里现读配置（空串 = 走系统代理），设置页改完不用重启。
        self._proxy = proxy

    def run(self) -> None:
        # fetch_latest 自己吞掉所有异常（见模块说明），这里不必再兜
        self.done.emit(fetch_latest(proxy=self._proxy))


class _DownloadWorker(NamedThread):
    """后台下载更新安装包并校验（见 updater.download_installer）。"""

    progress = Signal(int, int)    # 已下载字节, 总字节（未知为 0）
    done = Signal(object)          # DownloadResult

    def __init__(
        self,
        url: str,
        dest: Path,
        *,
        expected_size: int = 0,
        expected_digest: str = "",
        expected_version: str = "",
        proxy: str = "",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._url = url
        self._dest = dest
        self._expected_size = expected_size
        self._expected_digest = expected_digest
        self._expected_version = expected_version
        self._proxy = proxy
        self._cancel = Event()

    def cancel(self) -> None:
        """请求中止下载；worker 在下一个分块处退出并清理半成品。"""
        self._cancel.set()

    def run(self) -> None:
        result = download_installer(
            self._url,
            self._dest,
            expected_size=self._expected_size,
            expected_digest=self._expected_digest,
            expected_version=self._expected_version,
            proxy=self._proxy,
            progress=lambda done, total: self.progress.emit(done, total),
            cancel=self._cancel,
        )
        self.done.emit(result)


class AppMenuBridge(QObject):
    """状态栏「更多」菜单的动作端。"""

    hasUpdateChanged = Signal()
    latestTagChanged = Signal()
    checkingChanged = Signal()
    #: 手动检查到有新版 → 打开更新小窗并带上远端版本号
    updatePrompt = Signal(str)
    #: 手动检查的阶段（checking / latest / available / available_external /
    #: no_release / failed）或错误信息变了
    updateCheckChanged = Signal()
    updateStateChanged = Signal()
    updateProgressChanged = Signal()
    #: 给状态栏的一句话（检查更新的手动结果）
    statusMessage = Signal(str)
    #: 需要用户立刻注意的错误（顶部提示条）
    alertMessage = Signal(str)

    def __init__(self, config: Config, db: Database,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        # 两件事都要读它：自动检查"今天的份"的记账、以及红点的还原/落盘
        # （见 update_check 里那段说明）。
        self._config = config
        # 更新内容正文按版本号缓存在 meta 表，限流兜底与重启后仍可展示。
        self._db = db
        self._worker: _UpdateWorker | None = None
        self._download_worker: _DownloadWorker | None = None
        # 限流兜底拿到 HTML 正文后，按配额重置时间补查一次 API
        self._notes_worker: _UpdateWorker | None = None
        self._notes_timer: QTimer | None = None
        # 上次运行查到的新版本号 → **开软件就先把红点还原出来**，
        # 不等今天的检查（今天多半不查了，见 startInitialCheck）。
        # 直接赋值、不发信号：这会儿 QML 还没绑上来，发也没人听。
        stored = load_known_newer(config)
        self._has_update = bool(stored)
        self._latest_tag = stored
        self._checking = False
        # 这一次请求回来时该按"手动"处理吗（见 _start 的并发说明）
        self._pending_manual = False
        # 启动时那次静默检查的定时器（只在界面加载后由 startInitialCheck 启动）
        self._initial_timer: QTimer | None = None
        # ---- 手动检查更新的阶段（更新小窗在查询前就打开，靠它展示结果）----
        #: "idle" | "checking" | "latest" | "available" | "available_external"
        #: | "no_release" | "failed"
        self._check_state = "idle"
        self._check_error = ""
        #: 新版 Release 的「更新内容」小节（Markdown）及其来源状态
        self._update_notes = ""
        self._update_notes_state = ""
        # ---- 应用内更新状态（QML 更新小窗绑定）----
        self._pending_info: UpdateInfo | None = None
        self._installer_path: Path | None = None
        #: "idle" | "downloading" | "ready" | "installing" | "failed"
        self._update_state = "idle"
        #: 0.0 ~ 1.0；总量未知时为 -1
        self._update_progress = -1.0
        self._update_error = ""
        # 上次更新留下的安装包（可能已装完没用）——启动时清掉，别占着上百 MB
        clear_update_dir()

    # ---------- 状态（QML 绑定用）----------
    @Property(bool, notify=hasUpdateChanged)
    def hasUpdate(self) -> bool:
        """是否有比本地新的版本（菜单项小红点）；值落盘，重开软件由 __init__ 还原。"""
        return self._has_update

    @Property(str, notify=latestTagChanged)
    def latestTag(self) -> str:
        """远端最新版本号（没有 / 未知时为空串）—— 菜单项右侧显示它。"""
        return self._latest_tag

    @Property(bool, notify=checkingChanged)
    def checking(self) -> bool:
        """是否正在检查（菜单项据此显示"检查更新…"并禁用点击）。"""
        return self._checking

    @Property(str, constant=True)
    def version(self) -> str:
        """本地版本号（「关于」小窗用；与状态栏那份同源）。"""
        return __version__

    @Property(str, notify=updateStateChanged)
    def updateState(self) -> str:
        """应用内更新状态：idle / downloading / ready / installing / failed。"""
        return self._update_state

    @Property(float, notify=updateProgressChanged)
    def updateProgress(self) -> float:
        """安装包下载进度（0.0 ~ 1.0；总量未知时为 -1）。"""
        return self._update_progress

    @Property(str, notify=updateStateChanged)
    def updateError(self) -> str:
        """下载或启动安装失败的原因（空串 = 没有错误）。"""
        return self._update_error

    @Property(str, notify=updateCheckChanged)
    def updateCheckState(self) -> str:
        """手动检查更新所处的阶段（见 __init__ 的取值说明）。"""
        return self._check_state

    @Property(str, notify=updateCheckChanged)
    def updateCheckError(self) -> str:
        """检查更新失败的原因（空串 = 没有错误）。"""
        return self._check_error

    @Property(str, notify=updateCheckChanged)
    def updateNotes(self) -> str:
        """新版本 Release 的「更新内容」小节（Markdown；拿不到时为空串）。"""
        return self._update_notes

    @Property(str, notify=updateCheckChanged)
    def updateNotesState(self) -> str:
        """更新内容来源：ok / html / cached / empty / rate_limited（无新版时为空串）。"""
        return self._update_notes_state

    @Property(bool, constant=True)
    def installSupported(self) -> bool:
        """当前是否打包运行（开发态可下载校验，但不允许原地安装）。"""
        return is_frozen()

    # ---------- 打开动作 ----------
    @Slot(result=bool)
    def openLogsDir(self) -> bool:
        """打开日志目录。

        日志在 data/logs/，普通用户找不到；出问题时一键打开省掉一轮来回。
        """
        path = logs_dir()
        ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        log.info("打开日志目录：%s（%s）", path, "成功" if ok else "失败")
        if not ok:
            self.statusMessage.emit(f"打不开目录：{path}")
        return bool(ok)

    @Slot(result=bool)
    def openHelp(self) -> bool:
        """用系统默认程序打开随包的帮助文档。

        走浏览器而非应用内渲染：帮助是手写 HTML，Qt 的 MarkdownText 不支持表格。
        链接是随包的 file:// 本地文件，不联网，旧版软件也不会看到新版说明。
        """
        path = resource_path("help.html")
        if not path.exists():
            log.warning("帮助文档不存在：%s", path)
            self.statusMessage.emit("帮助文档缺失（打包时漏了 resources/help.html？）")
            return False
        ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        log.info("打开帮助文档：%s（%s）", path, "成功" if ok else "失败")
        return bool(ok)

    @Slot(result=bool)
    def openRepo(self) -> bool:
        """打开项目主页（「关于」小窗里的仓库链接）。"""
        return bool(QDesktopServices.openUrl(QUrl(REPO_PAGE)))

    @Slot(result=bool)
    def openThirdPartyLicenses(self) -> bool:
        """用系统默认程序打开第三方组件许可证说明（「关于」小窗里的链接）。"""
        path = third_party_licenses_path()
        if not path.exists():
            log.warning("第三方许可证文件不存在：%s", path)
            self.statusMessage.emit(
                "第三方许可证文件缺失（打包时漏了 THIRD_PARTY_LICENSES.md？）")
            return False
        ok = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        log.info("打开第三方许可证说明：%s（%s）", path, "成功" if ok else "失败")
        if not ok:
            self.statusMessage.emit(f"打不开文件：{path}")
        return bool(ok)

    @Slot(result=bool)
    def openIssues(self) -> bool:
        """打开「新建 issue」页面，并预填版本号与运行环境。

        反馈里最常见的就是版本与系统，预填省得用户漏填，他只要写现象。
        """
        body = (
            "### 问题描述\n\n（请描述遇到了什么）\n\n"
            "### 复现步骤\n\n1. \n2. \n\n"
            "### 期望行为\n\n\n\n"
            "### 运行环境\n\n"
            f"- Anime Marker v{__version__}\n"
            f"- {platform.system()} {platform.release()}（{platform.version()}）\n"
        )
        url = QUrl(ISSUES_NEW)
        # 用 QUrlQuery 而非手拼 ?body=：正文含换行、中文、#/&，手拼会得到非法 URL。
        query = QUrlQuery()
        query.addQueryItem("body", body)
        url.setQuery(query)
        ok = QDesktopServices.openUrl(url)
        log.info("打开反馈页（%s）", "成功" if ok else "失败")
        return bool(ok)

    # ---------- 检查更新 ----------
    @Slot()
    def startInitialCheck(self) -> None:
        """启动后延迟一次静默检查（由 QmlApp 在界面加载完成后调用）。

        今天已查过就不挂定时器，连 8 秒等待与日志痕迹都省掉。
        """
        if not auto_check_due(self._config):
            log.info("今天已自动检查过更新，跳过（可手动「检查更新」）")
            return
        if self._initial_timer is None:
            self._initial_timer = QTimer(self)
            self._initial_timer.setSingleShot(True)
            self._initial_timer.timeout.connect(self._check_silently)
        self._initial_timer.start(INITIAL_DELAY_MS)

    @Slot()
    def checkUpdate(self) -> None:
        """用户点了「检查更新」：先把阶段置为 checking（小窗随即打开），再查询。"""
        self._set_check_state("checking")
        self._start(manual=True)

    # ---------- 应用内更新 ----------
    @Slot()
    def startUpdateDownload(self) -> None:
        """开始下载新版本安装包（由更新小窗的「下载并安装」触发）。"""
        info = self._pending_info
        if info is None or not self._can_self_update(info):
            self.statusMessage.emit("当前状态不支持应用内更新，请打开发布页下载")
            return
        if self._download_worker is not None and self._download_worker.isRunning():
            return

        name = Path(info.asset_name or f"AnimeMarker-Setup-{info.tag}.exe").name
        if not name.lower().endswith(".exe"):
            name = f"AnimeMarker-Setup-{info.tag}.exe"
        dest = update_temp_dir() / name
        clear_update_dir(keep=dest)
        self._installer_path = None
        self._set_update_state("downloading", progress=-1.0, error="")

        # 代理现读，与检查更新同一口径（设置页改完不必重启）
        worker = _DownloadWorker(
            info.asset_url,
            dest,
            expected_size=info.asset_size,
            expected_digest=info.asset_digest,
            expected_version=info.tag,
            proxy=self._config.get("bangumi", "proxy", ""),
        )
        worker.progress.connect(self._on_download_progress)
        worker.done.connect(self._on_download_done)
        worker.finished.connect(lambda: self._retire_download_worker(worker))
        self._download_worker = worker
        worker.start()

    @Slot()
    def cancelUpdateDownload(self) -> None:
        """取消进行中的下载（已下好的安装包状态不受影响）。"""
        w = self._download_worker
        if w is not None and w.isRunning():
            w.cancel()
        if self._update_state == "downloading":
            self._set_update_state("idle", progress=-1.0, error="")

    @Slot(result=bool)
    def installUpdate(self) -> bool:
        """启动已下载的安装程序并退出本进程（装完由安装器自动重启）。"""
        path = self._installer_path
        if self._update_state != "ready" or path is None or not path.exists():
            return False
        if not is_frozen():
            self._set_update_state(
                "failed", progress=-1.0,
                error="开发环境不支持一键安装，请打开发布页下载")
            return False
        try:
            launch_installer(path, project_root())
        except OSError as e:
            log.warning("启动安装程序失败：%s", e)
            self._set_update_state(
                "failed", progress=-1.0, error=f"启动安装程序失败：{e}")
            return False
        self._set_update_state("installing")
        self.statusMessage.emit("正在安装更新，程序将自动重启…")
        # 留一点时间让小窗画出「正在安装」，再走正常退出流程（main.py 的 finally）
        QTimer.singleShot(250, self._quit_for_install)
        return True

    def _quit_for_install(self) -> None:
        """退出 Qt 事件循环，让 main.py 的 finally 执行正常 shutdown。"""
        app = QCoreApplication.instance()
        if app is not None:
            app.quit()

    @Slot(result=bool)
    def openReleasePage(self) -> bool:
        """在浏览器打开发布页（更新小窗里的兜底入口）。"""
        url = self._pending_info.url if self._pending_info else RELEASES_PAGE
        return bool(QDesktopServices.openUrl(QUrl(url)))

    def _can_self_update(self, info: UpdateInfo) -> bool:
        """是否可走应用内更新：发布资产里有 https 安装包地址。

        不要求打包运行：开发态也能进小窗下载/校验新包，只有原地安装
        那一步需要打包态（见 installUpdate）。
        """
        return info.asset_url.startswith("https://")

    def _set_check_state(self, state: str, error: str = "") -> None:
        """设置手动检查阶段 / 错误并按需通知小窗。"""
        if self._check_state == state and self._check_error == error:
            return
        self._check_state = state
        self._check_error = error
        self.updateCheckChanged.emit()

    def _set_update_notes(self, notes: str, state: str) -> None:
        """设置新版本更新内容及其来源状态，变化时通知小窗。"""
        if self._update_notes == notes and self._update_notes_state == state:
            return
        self._update_notes = notes
        self._update_notes_state = state
        self.updateCheckChanged.emit()

    def _save_cached_notes(self, tag: str, notes: str) -> None:
        """写入/清除更新内容缓存，失败只记日志不打断检查流程。"""
        try:
            self._db.save_update_notes(tag, notes)
        except Exception as e:            # noqa: BLE001 —— 缓存只是锦上添花
            log.info("保存更新内容缓存失败：%s", e)

    def _cached_notes(self, tag: str) -> str:
        """读取与 tag 匹配的缓存正文，失败按无缓存处理。"""
        try:
            return self._db.load_update_notes(tag)
        except Exception as e:            # noqa: BLE001 —— 缓存只是锦上添花
            log.info("读取更新内容缓存失败：%s", e)
            return ""

    def _schedule_notes_refresh(self, info: UpdateInfo) -> None:
        """限流兜底后按配额重置时间补查一次 API，用于替换临时文案。

        只补一次：仍失败就等用户下次手动检查，避免长期驻留时反复请求。
        """
        if self._notes_timer is None:
            self._notes_timer = QTimer(self)
            self._notes_timer.setSingleShot(True)
            self._notes_timer.timeout.connect(self._refresh_notes)
        delay = info.notes_retry_after if info.notes_retry_after > 0 else 60.0
        # 多等 1.5 秒，避免刚好卡在重置瞬间又吃一次 403
        ms = int(min(delay + 1.5, 24 * 3600) * 1000)
        self._notes_timer.start(ms)
        log.info("检查更新：约 %.0f 秒后补查 API 以替换更新内容", ms / 1000)

    @Slot()
    def _refresh_notes(self) -> None:
        """后台重查一次 GitHub API，成功后替换 HTML 兜底文案。"""
        if self._check_state not in ("available", "available_external"):
            return
        if self._notes_worker is not None and self._notes_worker.isRunning():
            return
        w = _UpdateWorker(self._config.get("bangumi", "proxy", ""))
        w.done.connect(self._on_notes_refreshed)
        w.finished.connect(lambda: self._retire_notes_worker(w))
        self._notes_worker = w
        w.start()

    def _retire_notes_worker(self, w: _UpdateWorker) -> None:
        """补查线程真正结束后摘引用。"""
        if self._notes_worker is not w:
            return
        retire_worker(self, "_notes_worker", w)

    def _on_notes_refreshed(self, info: UpdateInfo) -> None:
        """把补查到的 API 正文替换掉当前临时文案（版本一致且仍在展示时才换）。"""
        if info.state != "newer" or not info.notes or info.notes_state != "ok":
            return
        if self._check_state not in ("available", "available_external"):
            return
        if self._update_notes_state not in ("html", "rate_limited"):
            return
        if self._pending_info is None or self._pending_info.tag != info.tag:
            return
        log.info("检查更新：限流解除，更新内容已替换为 API 正文")
        self._save_cached_notes(info.tag, info.notes)
        self._set_update_notes(info.notes, "ok")

    def _set_update_state(
        self,
        state: str,
        *,
        progress: float | None = None,
        error: str | None = None,
    ) -> None:
        """更新状态 / 错误 / 进度并按需发通知信号。"""
        state_changed = False
        if self._update_state != state:
            self._update_state = state
            state_changed = True
        if error is not None and self._update_error != error:
            self._update_error = error
            state_changed = True
        if state_changed:
            self.updateStateChanged.emit()
        if progress is not None and self._update_progress != progress:
            self._update_progress = progress
            self.updateProgressChanged.emit()

    def _on_download_progress(self, done: int, total: int) -> None:
        if self._update_state != "downloading":
            return
        progress = (done / total) if total > 0 else -1.0
        if progress != self._update_progress:
            self._update_progress = progress
            self.updateProgressChanged.emit()

    def _on_download_done(self, result: DownloadResult) -> None:
        # 这里不摘 _download_worker：done 时线程还在跑，见 _retire_download_worker
        if result.cancelled:
            if self._update_state == "downloading":
                self._set_update_state("idle", progress=-1.0, error="")
            return
        if result.ok:
            self._installer_path = Path(result.path)
            self._set_update_state("ready", progress=1.0, error="")
            log.info("更新安装包下载并校验完成：%s", result.path)
            return
        log.info("更新安装包下载失败：%s", result.error)
        self._set_update_state("failed", progress=-1.0, error=result.error)

    def _retire_download_worker(self, w: _DownloadWorker) -> None:
        """下载线程真正结束后摘引用（不能挂在 done 上，见 utils/qt_thread.py）。"""
        if self._download_worker is not w:
            return
        retire_worker(self, "_download_worker", w)

    def _check_silently(self) -> None:
        # 先记账、再发请求：请求发出就算今天的份（失败不重试，见 update_check）。
        # 放在这里而非 _on_checked：用户中途关软件也算查过，否则反复开关会反复发请求。
        mark_auto_checked(self._config)
        self._start(manual=False)

    def _start(self, manual: bool) -> None:
        if self._worker is not None and self._worker.isRunning():
            # 自动那次还没回来、用户又点了手动：不叠第二个请求，
            # 但「手动一定要有回应」不能破，记下来等回来一并处理。
            if manual:
                self._pending_manual = True
            return
        self._pending_manual = bool(manual)
        if self._notes_timer is not None:
            self._notes_timer.stop()
        self._set_checking(True)
        # 代理每次现读（与 Bangumi 同一键）：设置页改完不必重启，空串则走系统代理。
        w = _UpdateWorker(self._config.get("bangumi", "proxy", ""))
        w.done.connect(self._on_checked)
        # 引用留到 `finished` 才摘（不能挂在 `done` 上，见 utils/qt_thread.py）
        w.finished.connect(lambda: self._retire_worker(w))
        self._worker = w
        w.start()

    def _retire_worker(self, w: _UpdateWorker) -> None:
        """线程真正结束后摘引用；期间攒下的手动请求在这里补做。

        done 与 finished 都是排队投递，两者之间用户可能又点一次「检查更新」，
        那时 _start 只记下 _pending_manual，而 _on_checked 已消费过该标志；
        不在这里补做，这次点击就丢了。
        """
        if self._worker is not w:
            return                  # 已被后来者顶替：别动别人的引用
        retire_worker(self, "_worker", w)
        if self._pending_manual:
            self._pending_manual = False
            self._start(manual=True)

    def _on_checked(self, info: UpdateInfo) -> None:
        # **这里不摘 `_worker`**：`done` 时线程还在跑，见 _retire_worker
        manual, self._pending_manual = self._pending_manual, False
        self._set_checking(False)

        # 小红点 / 版本号：两种路径都要更新（自动那次的全部意义就在这里）
        # 两种「确定」结果都落盘，让红点跨进程亮着；failed / no_release 不动记账，
        # 否则断网一次红点就没了。
        if info.state == "newer":
            remember_latest(self._config, info.tag)
            # 只缓存 API 正文：HTML 兜底是临时文案，不能顶掉可信缓存
            if info.notes and info.notes_state == "ok":
                self._save_cached_notes(info.tag, info.notes)
            if self._latest_tag != info.tag:
                self._latest_tag = info.tag
                self.latestTagChanged.emit()
            if not self._has_update:
                self._has_update = True
                self.hasUpdateChanged.emit()
        elif info.state == "latest":
            remember_latest(self._config)
            self._save_cached_notes("", "")
            if self._has_update:
                self._has_update = False
                self.hasUpdateChanged.emit()
            if self._latest_tag:
                self._latest_tag = ""
                self.latestTagChanged.emit()

        if not manual:
            return                       # 自动那次：有新版也只点红点，不出声

        log.info("手动检查更新：%s", info)
        if info.state == "newer":
            # 有新版：小窗展示版本信息与更新内容并下载；无安装包资产时提供打开发布页入口
            notes, notes_state = info.notes, info.notes_state
            if not notes and notes_state == "rate_limited":
                cached = self._cached_notes(info.tag)
                if cached:
                    notes, notes_state = cached, "cached"
            self._set_update_notes(notes, notes_state)
            if notes_state in ("html", "rate_limited"):
                self._schedule_notes_refresh(info)
            self._set_check_state(
                "available" if self._can_self_update(info)
                else "available_external")
            self._prepare_update_prompt(info)
        elif info.state == "latest":
            self._set_update_notes("", "")
            self._set_check_state("latest")
        elif info.state == "no_release":
            self._set_update_notes("", "")
            self._set_check_state("no_release")
        else:
            self._set_update_notes("", "")
            msg = info.error or "未知原因"
            log.info("检查更新失败：%s", msg)
            self._set_check_state("failed", error=msg)
            # 小窗关掉时也要有反馈，顶部提示条兜一层
            self.alertMessage.emit(f"检查更新失败：{msg}")

    def _prepare_update_prompt(self, info: UpdateInfo) -> None:
        """记录待更新的发布信息并通知 QML 打开更新小窗。

        同一版本且已在下载/就绪/失败时保留现有状态，用户关掉小窗再点
        「检查更新」仍能看到进度或「立即安装」，不会被打回重下。
        """
        same = (
            self._pending_info is not None
            and self._pending_info.tag == info.tag
            and self._pending_info.asset_url == info.asset_url
        )
        if not same:
            old = self._installer_path
            if old is not None:
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
            self._pending_info = info
            self._installer_path = None
            self._set_update_state("idle", progress=-1.0, error="")
        self.updatePrompt.emit(info.tag)

    def _set_checking(self, value: bool) -> None:
        if self._checking != value:
            self._checking = value
            self.checkingChanged.emit()

    # ---------- 收尾 ----------
    def waitWorker(self, ms: int = 3000) -> None:
        """退出时取消下载并等待更新相关线程（QmlApp.shutdown 调用）。"""
        if self._initial_timer is not None:
            self._initial_timer.stop()
        if self._notes_timer is not None:
            self._notes_timer.stop()
        w = self._worker
        if w is not None and w.isRunning():
            log.info("等待检查更新线程结束…")
            w.wait(ms)
        nw = self._notes_worker
        if nw is not None and nw.isRunning():
            log.info("等待更新内容补查线程结束…")
            nw.wait(ms)
        dw = self._download_worker
        if dw is not None and dw.isRunning():
            dw.cancel()
            log.info("等待更新下载线程结束…")
            dw.wait(ms)
