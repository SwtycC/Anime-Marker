"""配置桥接：把 config.ini 的读写与文件选择暴露给 QML。

配置按批读写（getAll / saveAll），避免为几十个字段逐个写 Slot；
saveAll 只写白名单内的键。QML 无原生选择器，pickDirectory / pickFile
为模态阻塞调用，QML 侧同步取返回值即可。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtWidgets import QFileDialog, QWidget

from app.core.config import Config
from app.utils import hotkey

log = logging.getLogger(__name__)

# 允许 QML 读写的键（点号分隔：section.key）—— 白名单，防止误写
ALLOWED_KEYS = {
    # Bangumi
    "bangumi.enabled", "bangumi.token", "bangumi.username", "bangumi.api_base",
    "bangumi.proxy",
    "bangumi.ep_timeline_count", "bangumi.auto_upload",
    "bangumi.auto_complete_watched",
    # 路径
    "general.library_path", "general.ls_path",
    # 播放器（路径 + 该播放器自己的全屏快捷键，见 core/player_profiles）
    "player.path", "player.fullscreen",
    # 启动器
    "launcher.enable_ls", "launcher.ls_shortcut", "launcher.ls_start_delay",
    "launcher.player_start_delay", "launcher.fullscreen_settle",
    # 监控
    "monitor.poll_interval", "monitor.mark_progress", "monitor.title_regex",
    "monitor.exit_player_enabled", "monitor.exit_player_progress",
    # 扫描与匹配
    "scanner.accept_score", "scanner.accept_gap", "scanner.ep_align_order",
    "scanner.extra_show", "scanner.extra_numbering",
    # qBittorrent
    "qbittorrent.host", "qbittorrent.port", "qbittorrent.username",
    "qbittorrent.password", "qbittorrent.category", "qbittorrent.save_path",
    "qbittorrent.webui_url", "qbittorrent.exe_path", "qbittorrent.auto_start",
    # RSS
    "rss.poll_interval", "rss.auto_download", "rss.poll_on_start",
    # 界面
    "ui.theme_mode", "ui.accent_color", "ui.poster_width", "ui.font_family",
    "ui.relaunch_behavior",
    # 媒体库（排名自动刷新间隔）
    "library.rank_refresh_days",
}

# 读取时的默认值（config.ini 缺项时兜底，与 config.DEFAULTS 保持一致）。
#
# **路径类一律不在这里兜底**，缺项就是空串：
#
#   `player.path` / `general.ls_path`
FALLBACKS: dict[str, str] = {
    "bangumi.enabled": "true",
    "bangumi.token": "",
    "bangumi.username": "",
    "bangumi.api_base": "https://api.bgm.tv",
    "bangumi.proxy": "",
    "bangumi.ep_timeline_count": "30",
    "bangumi.auto_upload": "true",
    "bangumi.auto_complete_watched": "true",
    "general.library_path": "",
    # 路径：不兜底，缺项 = 空串
    "general.ls_path": "",
    "player.path": "",
    "player.fullscreen": "",
    "launcher.enable_ls": "true",
    "launcher.ls_shortcut": "",
    "launcher.fullscreen_settle": "3.0",
    "monitor.poll_interval": "3",
    "monitor.mark_progress": "0.9",
    "monitor.exit_player_enabled": "false",
    "monitor.exit_player_progress": "0.94",
    # （季数识别 / 多季展示已移除，见 ALLOWED_KEYS 处的说明）
    "scanner.accept_score": "60",
    "scanner.accept_gap": "30",
    "scanner.ep_align_order": "true",
    "scanner.extra_show": "true",
    "scanner.extra_numbering": "true",
    "qbittorrent.host": "127.0.0.1",
    "qbittorrent.port": "8080",
    "qbittorrent.username": "admin",
    "qbittorrent.password": "",
    "qbittorrent.category": "Bangumi",
    "qbittorrent.save_path": "",
    "qbittorrent.webui_url": "",
    "qbittorrent.exe_path": "",
    "qbittorrent.auto_start": "false",
    "rss.poll_interval": "30",
    "rss.auto_download": "false",
    "rss.poll_on_start": "true",
    "ui.theme_mode": "light",
    "ui.accent_color": "#2F6FEB",
    "ui.poster_width": "200",
    "ui.font_family": "",
    "ui.relaunch_behavior": "focus",
    "library.rank_refresh_days": "7",
}


def _to_ini_text(value: Any) -> str:
    """把 QML 传来的值转成 ini 文本。

    QML 的 number 到 Python 侧是 float，直接 str(9.0) 会写成 "9.0"，
    之后 ConfigParser.getint() 解析 "9.0" 会抛 ValueError，故整数值的浮点归一为整数文本。

    Args:
        value: QML 传入的 str / bool / int / float / None。

    Returns:
        写入 ini 的文本；bool 为 "true"/"false"，float 去掉尾部多余的 0，None 为空串。
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        # 整数值的浮点（含 9.000000001 这类误差）按整数写
        if abs(value - round(value)) < 1e-9:
            return str(int(round(value)))
        # 去掉尾部多余的 0：0.9500 → 0.95
        return f"{value:g}"
    return str(value)


class SettingsBridge(QObject):
    """配置读写 + 文件选择。"""

    # 保存完成（QmlApp 监听后重建依赖配置的服务）
    saved = Signal()
    # 请求扫描（使用已保存的配置）
    scanRequested = Signal()

    def __init__(
        self,
        config: Config,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._dialog_parent: Optional[QWidget] = None

    def set_dialog_parent(self, widget: QWidget) -> None:
        """设置文件对话框的父窗口（由 QmlApp 注入主窗口）。"""
        self._dialog_parent = widget

    # ---------- 读 ----------
    @Slot(result="QVariantMap")
    def getAll(self) -> dict:
        """一次性返回所有可配置项（点号键）。"""
        out: dict[str, str] = {}
        for key in ALLOWED_KEYS:
            section, _, name = key.partition(".")
            fallback = FALLBACKS.get(key, "")
            try:
                out[key] = self._config.get(section, name, fallback)
            except Exception as e:  # pragma: no cover - 防御性
                log.warning("读取配置 %s 失败：%s", key, e)
                out[key] = fallback
        return out

    # ---------- 写 ----------
    @Slot("QVariantMap", result=bool)
    def saveAll(self, values: dict) -> bool:
        """批量写入白名单内的键。返回是否成功。"""
        if not isinstance(values, dict):
            log.warning("saveAll 收到非字典参数：%r", type(values))
            return False

        written = 0
        skipped: list[str] = []
        for key, value in values.items():
            if key not in ALLOWED_KEYS:
                skipped.append(key)
                continue
            section, _, name = key.partition(".")
            self._config.set(section, name, _to_ini_text(value))
            written += 1

        if skipped:
            log.warning("saveAll 忽略未授权键：%s", skipped)
        try:
            self._config.save()
        except Exception as e:
            log.exception("配置保存失败：%s", e)
            return False

        log.info("配置已保存（%s 项，忽略 %s 项）", written, len(skipped))
        self.saved.emit()
        return True

    @Slot(result=bool)
    def requestScan(self) -> bool:
        """QML 点「扫描」时调用，交由 QmlApp 按已保存的配置触发扫描。"""
        self.scanRequested.emit()
        return True

    @Slot(str, str, result=str)
    def getValue(self, key: str, fallback: str = "") -> str:
        """读取单个配置项，供 QML 调用。

        QML 只能调用 Slot：同功能的 value() 未加 @Slot，QML 调用会抛 TypeError，
        且在三元表达式中会被吞掉，表现为恒返回默认值；QML 读配置一律走本方法。

        Args:
            key: 点号形式的配置键（如 "bangumi.token"）。
            fallback: 键不存在或读取失败时的默认值。
        """
        return self.value(key, fallback)

    # ---------- 快捷键占用检测 ----------
    @Slot(str, result="QVariant")
    def hotkeyAvailable(self, shortcut: str) -> Any:
        """检测快捷键是否未被其他软件占用。

        返回三态（QML 侧对应 true / false / null）：
             true  —— 空闲
             false —— 已被占用（应提示换一个）
             null  —— 无法判断（非 Windows / 组合无法解析），此时**不提示**，
                      避免误报吓到用户
        见 app/utils/hotkey.py 的说明。
        """
        return hotkey.is_available(shortcut)

    # ---------- 文件选择 ----------
    @Slot(str, result=str)
    def pickDirectory(self, start_dir: str = "") -> str:
        """选择目录（媒体库根目录）。取消返回空串。"""
        path = QFileDialog.getExistingDirectory(
            self._dialog_parent, "选择目录", start_dir or ""
        )
        return path or ""

    @Slot(str, str, result=str)
    def pickFile(self, title: str = "", start_dir: str = "") -> str:
        """选择可执行文件（PotPlayer / 小黄鸭）。取消返回空串。"""
        path, _ = QFileDialog.getOpenFileName(
            self._dialog_parent,
            title or "选择文件",
            start_dir or "",
            "可执行文件 (*.exe);;所有文件 (*)",
        )
        return path or ""

    # ---------- 便捷访问（供 QmlApp 使用）----------
    def value(self, key: str, fallback: str = "") -> str:
        section, _, name = key.partition(".")
        return self._config.get(section, name, fallback or FALLBACKS.get(key, ""))

    def intValue(self, key: str, fallback: int = 0) -> int:
        section, _, name = key.partition(".")
        return self._config.getint(section, name, fallback)

    def boolValue(self, key: str, fallback: bool = False) -> bool:
        section, _, name = key.partition(".")
        return self._config.getbool(section, name, fallback)
