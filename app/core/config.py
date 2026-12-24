"""配置读取/写入（config.ini）。

文件不存在时按 DEFAULTS 生成；否则先跑版本迁移（config_migrations），再补齐缺失项。
顺序不能反：先补默认值会让迁移分不清「用户没填」与「填了默认值」。
"""

from __future__ import annotations

import configparser
import logging
from pathlib import Path
from typing import Any

from app import USER_AGENT
from app.core import config_migrations
from app.utils.paths import config_path
from app.utils.secret import is_encrypted, protect, unprotect

log = logging.getLogger(__name__)

DEFAULTS: dict[str, dict[str, str]] = {
    # 配置元信息（不由设置页读写）。config_version 是结构最后迁移到的版本，
    # 不等于软件版本；放在首位便于打开文件即见，save() 按此顺序重排节。
    "meta": {
        "config_version": "",
    },
    "general": {
        "library_path": "",
        "ls_path": "",
    },
    "bangumi": {
        # 总开关：关闭后不再发起任何 Bangumi 请求，本地记录与已有缓存照常可用。
        "enabled": "true",
        "token": "",
        "username": "",
        "api_base": "https://api.bgm.tv",
        "proxy": "",
        "user_agent": USER_AGENT,   # 合规 UA，见 app/__init__.py
        "inprogress_cache_ttl": "300",
        # 「动态」页首屏条数，仅影响显示，与同步范围无关；0 = 关闭显示（数据保留）。
        "ep_timeline_count": "30",
        # 看完一集立即同步到 Bangumi；关掉只写本地，两种情况下本地记录都先落盘。
        "auto_upload": "true",
        # 每集都看过后自动把整部标记为「看过」；有 Token 时同步到 Bangumi。
        "auto_complete_watched": "true",
    },
    "library": {
        # 海报墙「按排名」排序的自动刷新间隔（天）；0 = 关闭自动刷新。
        "rank_refresh_days": "7",
    },
    "qbittorrent": {
        "host": "127.0.0.1",
        "port": "8080",
        "username": "admin",
        "password": "",
        "category": "Bangumi",
        "save_path": "",
        "webui_url": "",
        # qBittorrent 的 GUI 与 Web UI 是同一进程，用户退出后 Web UI 也消失；
        # 填了路径可在下发前按需拉起（QbClient.ensure_running），留空则不自动启动。
        "exe_path": "",
        # 连不上时是否自动启动 qBittorrent；默认关，启动外部程序有副作用。
        "auto_start": "false",
    },
    "rss": {
        "poll_interval": "30",
        "auto_download": "false",
        # 自动轮询总开关：开 = 启动时查一次后按 poll_interval 轮询；关 = 仅手动检查。
        "poll_on_start": "true",
    },
    "scanner": {
        # 自动匹配的最低分与最小差距（调高更保守）。
        "accept_score": "60",
        "accept_gap": "20",
        # 官方序号与本地编号完全对不上、但集数一致时按顺序配对并改用官方序号；
        # 本质是猜测，命中时详情页会提示，介意误配可关。
        "ep_align_order": "true",
        # 附加内容（SP / OVA / NCOP / 特典 / 予告…）是否入库并显示；
        # 关闭后整条附加内容流程短路，extra_numbering 也随之失效。
        "extra_show": "true",
        # 开：用文件名原文编号（SP01 / OVA01 / NCOP3…，保留前导零）；
        # 关：在正片之后顺延编号（13.5 / 14…）。
        "extra_numbering": "true",
    },
    # 目前只支持 PotPlayer（进度读取绑死其接口），故只有一组值；
    # 全屏快捷键由播放器定义，配错表现为全屏后插帧不生效。
    "player": {
        "path": "",
        "fullscreen": "",
    },
    "launcher": {
        "enable_ls": "true",
        # 必须与小黄鸭「设置 → 缩放快捷键」一致；空串 = 不向系统发任何热键。
        "ls_shortcut": "",
        # 全屏后、发插帧键前的额外等待（秒）：太早发会让小黄鸭捕获失效。
        "fullscreen_settle": "3.0",
        "ls_start_delay": "5",
        "player_start_delay": "1",
    },
    "monitor": {
        "poll_interval": "3",
        # 自动标记看过的进度（播放进度 0~1）。
        "mark_progress": "0.9",
        # 达到「退出播放器进度」后是否关闭播放器（WM_CLOSE）并把本软件提到最前；默认关。
        "exit_player_enabled": "false",
        # 关闭播放器所用的独立进度（播放进度 0~1），与 mark_progress 互不影响。
        "exit_player_progress": "0.94",
        "title_regex": "",
    },
    "update": {
        # 以下两项由程序自动记账。last_auto_check 为「今天」自动检查的日期
        # （YYYY-MM-DD，本地时区），仅当它不等于今天时才发起启动静默检查。
        "last_auto_check": "",
        # 上次查到的新版本号（v1.2.3）：当天已查过或断网失败时靠它还原红点
        # （见 update_check.load_known_newer）。
        "latest_tag": "",
    },
    "ui": {
        "poster_width": "200",
        # 初始窗口恰好容纳的列数（QmlApp._fit_window_to_columns 据此反推宽度）。
        "poster_columns": "5",
        # theme_mode = light / dark；accent_color = 主题色（#RRGGBB）。
        "theme_mode": "light",
        "accent_color": "#2F6FEB",
        # 界面字体族名；空串 = 系统默认。存族名而非文件路径（Qt font.family 只认族名），
        # 内置字体族名由 FontBridge 运行时查出，不在此写死。
        "font_family": "",
        # 重复启动时的处理：focus = 前置已有窗口；second = 允许再启动一份。
        # 由第二个实例读盘决定，改后立即生效。
        "relaunch_behavior": "focus",
    },
}


#: 需要加密存储的配置项（`(section, key)`）。只登记确实敏感的字段：
#: 加密后配置不能跨机器/用户复用，登记越多迁移与排障成本越高。
SECRET_OPTIONS: set[tuple[str, str]] = {("bangumi", "token")}


class Config:
    """读写 config.ini，敏感项透明加解密。"""

    def __init__(self, path: Path | None = None) -> None:
        """加载或初始化配置，并完成迁移与缺失项补齐。

        Args:
            path: 配置文件路径，None 时用默认路径。
        """
        self.path = path or config_path()
        self._parser = configparser.ConfigParser()
        if not self.path.exists():
            self._init_defaults()
        else:
            self._parser.read(self.path, encoding="utf-8")
            # 迁移必须先于补默认值，顺序不可反（见模块 docstring）。
            if config_migrations.run(self):
                self.save()
            self._ensure_sections()
            # 旧版本存的明文敏感项就地加密回写（幂等）。
            self._migrate_secrets()

    # ---------- 初始化 ----------
    def _init_defaults(self) -> None:
        """按 DEFAULTS 生成全新配置，记成当前版本并写盘。"""
        for section, kv in DEFAULTS.items():
            self._parser[section] = dict(kv)
        config_migrations.mark_current(self)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.save()

    def _ensure_sections(self) -> None:
        """补齐缺失的 section 与 option，有变更才写盘。"""
        changed = False
        for section, kv in DEFAULTS.items():
            if not self._parser.has_section(section):
                self._parser.add_section(section)
                changed = True
            for k, v in kv.items():
                if not self._parser.has_option(section, k):
                    self._parser.set(section, k, v)
                    changed = True
        if changed:
            self.save()

    def _migrate_secrets(self) -> None:
        """把历史遗留的明文敏感项就地加密（幂等）。

        加密不可用（非 Windows / DPAPI 异常）时 protect() 返回原文，
        此时不写盘，避免每次启动都无意义地保存。
        """
        changed = False
        for section, key in SECRET_OPTIONS:
            if not self._parser.has_option(section, key):
                continue
            raw = self._parser.get(section, key, fallback="")
            if not raw or is_encrypted(raw):
                continue
            protected = protect(raw)
            if not is_encrypted(protected):
                continue
            self._parser.set(section, key, protected)
            changed = True
            log.info("敏感配置已加密存储：%s.%s", section, key)
        if changed:
            self.save()

    # ---------- 通用读写 ----------
    def get(self, section: str, key: str, fallback: str = "") -> str:
        """读取字符串配置项，敏感项返回明文。

        Args:
            fallback: 项不存在或敏感项解密失败时的返回值。
        """
        value = self._parser.get(section, key, fallback=fallback)
        if (section, key) in SECRET_OPTIONS:
            plain, ok = unprotect(value)
            # 解不开（换机器/换用户/文件被改）按未配置处理，绝不把密文当 Token 发出去。
            return plain if ok else fallback
        return value

    def getint(self, section: str, key: str, fallback: int = 0) -> int:
        """读取整数配置项。"""
        return self._parser.getint(section, key, fallback=fallback)

    def getfloat(self, section: str, key: str, fallback: float = 0.0) -> float:
        """读取浮点配置项。"""
        return self._parser.getfloat(section, key, fallback=fallback)

    def getbool(self, section: str, key: str, fallback: bool = False) -> bool:
        """读取布尔配置项。"""
        return self._parser.getboolean(section, key, fallback=fallback)

    def set(self, section: str, key: str, value: Any) -> None:
        """设置配置项；敏感值加密后存入内存，调用方须 save() 才落盘。"""
        if not self._parser.has_section(section):
            self._parser.add_section(section)
        text = str(value)
        # 已是密文的（如迁移时复制）不重复加密。
        if (section, key) in SECRET_OPTIONS and not is_encrypted(text):
            text = protect(text)
        self._parser.set(section, key, text)

    # 以下三个方法供 config_migrations 使用，避免迁移函数直接碰 _parser。
    def has_option(self, section: str, key: str) -> bool:
        """是否存在指定配置项。"""
        return self._parser.has_option(section, key)

    def has_section(self, section: str) -> bool:
        """是否存在指定 section。"""
        return self._parser.has_section(section)

    def remove_option(self, section: str, key: str) -> bool:
        """删除配置项，不存在返回 False 而不抛异常。"""
        if not self._parser.has_option(section, key):
            return False
        return self._parser.remove_option(section, key)

    def save(self) -> None:
        """按 DEFAULTS 顺序重排节后写盘。"""
        self._reorder_sections()
        with self.path.open("w", encoding="utf-8") as f:
            self._parser.write(f)

    def _reorder_sections(self) -> None:
        """按 DEFAULTS 的键顺序重排节，未知节保持相对顺序排在后面。

        configparser 把节存在 dict 里，新增节一律追加到末尾，且没有移动节的接口，
        因此只能按目标顺序重建；未知节不能丢，否则等于吃掉用户的配置。
        """
        known = [s for s in DEFAULTS if self._parser.has_section(s)]
        extra = [s for s in self._parser.sections() if s not in DEFAULTS]
        order = known + extra
        if order == self._parser.sections():
            return

        old = self._parser
        new = configparser.ConfigParser()
        new.optionxform = old.optionxform
        new.defaults().clear()
        for section in order:
            new.add_section(section)
            for key, value in old.items(section, raw=True):
                new.set(section, key, value)
        self._parser = new

    # ---------- 便捷访问 ----------
    @property
    def library_paths(self) -> list[Path]:
        """媒体库路径列表（分号分隔，忽略空项）。"""
        raw = self.get("general", "library_path", "")
        return [Path(p.strip()) for p in raw.split(";") if p.strip()]

    @property
    def bangumi_enabled(self) -> bool:
        """Bangumi 总开关是否开启。"""
        return self.getbool("bangumi", "enabled", True)

    @property
    def bangumi_token(self) -> str:
        """Bangumi 访问令牌（明文）。"""
        return self.get("bangumi", "token", "")

    @property
    def poll_interval(self) -> int:
        """监控轮询间隔（秒）。"""
        return self.getint("monitor", "poll_interval", 3)

    @property
    def mark_progress(self) -> float:
        """自动标记看过的进度（0~1）。"""
        return self.getfloat("monitor", "mark_progress", 0.9)

    @property
    def exit_player_progress(self) -> float:
        """自动关闭播放器的进度（0~1）。"""
        return self.getfloat("monitor", "exit_player_progress", 0.94)
