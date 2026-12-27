"""qBittorrent Web UI 客户端：推送任务、查询状态并统一转换异常。"""

from __future__ import annotations

import logging
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

#: 从外网拉 `.torrent` 文件的超时（秒）。
_TORRENT_DL_TIMEOUT = 20.0


class QbError(RuntimeError):
    """qBittorrent 交互异常。"""


@dataclass
class TorrentStatus:
    """任务状态（订阅页展示用）。"""

    name: str
    progress: float          # 0~1
    state: str
    dlspeed: int             # 字节/秒
    eta: int                 # 秒，8640000 表示未知
    hash: str
    category: str
    tags: str


class QbClient:
    """qBittorrent Web UI 封装。"""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8080,
        username: str = "admin",
        password: str = "",
        category: str = "Bangumi",
        save_path: str = "",
        webui_url: str = "",
        exe_path: str = "",
        auto_start: bool = False,
        timeout: float = 3.0,
        read_timeout: float = 10.0,
        unavailable_ttl: float = 30.0,
    ) -> None:
        """初始化客户端配置（尚未连接）。"""
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.category = category
        self.save_path = save_path
        self._webui_url = webui_url
        # qBittorrent 主程序路径（留空 = 不支持自动启动）。
        self.exe_path = (exe_path or "").strip()
        # 连不上时是否自动拉起 qBittorrent（用户显式开启才做）。
        self.auto_start = bool(auto_start)
        # 连接超时（秒）。
        self.timeout = timeout
        # 读取超时（秒）；任务列表较大或 qB 刚启动时应留足。
        self.read_timeout = read_timeout
        # 「已知连不上」的冷却窗口（秒），见 _ensure_client。
        self.unavailable_ttl = max(0.0, float(unavailable_ttl))
        # 冷却窗口截止时刻（time.monotonic 口径；0 = 不在窗口中）。
        self._unavailable_until = 0.0
        self._client = None
        # 最近一次失败原因，避免日志被 urllib3 重试刷屏。
        self.last_error = ""
        # 本次会话是否已尝试过自动启动（每次失败只拉起一次）。
        self._start_attempted = False

    # ---------- 连接 ----------
    @property
    def webui_url(self) -> str:
        """返回 Web UI 地址（配置了 webui_url 时优先）。"""
        if self._webui_url:
            return self._webui_url
        return f"http://{self.host}:{self.port}"

    @property
    def known_unavailable(self) -> bool:
        """当前是否处于「已知连不上」的冷却窗口内。"""
        return self._unavailable_until > time.monotonic()

    def _note_failure(self, message: str) -> QbError:
        """登记一次失败、开启冷却窗口并返回可抛的 QbError。"""
        # qbittorrentapi 内部重试会让单次失败等待十余秒，冷却窗口避免重复付这笔时间。
        self.last_error = message
        self._client = None
        self._unavailable_until = time.monotonic() + self.unavailable_ttl
        return QbError(message)

    def _ensure_client(self, force: bool = False):
        """惰性创建并登录 qBittorrent 客户端。

        Args:
            force: 为 True 时忽略「已知连不上」冷却窗口（手动操作路径）。
        """
        if self._client is not None:
            return self._client
        if not force and self.known_unavailable:
            raise QbError(
                f"qBittorrent 刚连过、没连上，{self.unavailable_ttl:.0f} 秒内"
                f"不再重试（上次：{self.last_error[:120]}）")
        try:
            import qbittorrentapi
        except ImportError as e:  # 依赖缺失（如未装 requirements）
            raise QbError(
                "缺少依赖 qbittorrent-api，请执行：pip install qbittorrent-api"
            ) from e
        try:
            client = qbittorrentapi.Client(
                host=self.host,
                port=self.port,
                username=self.username,
                password=self.password,
                REQUESTS_ARGS={"timeout": (self.timeout, self.read_timeout)},
                # 未连接时立即失败；参数名必须是 HTTPADAPTER_ARGS（adapter_kwargs 会报 TypeError）。
                HTTPADAPTER_ARGS={"max_retries": 0},
            )
            client.auth_log_in()
        except Exception as e:
            raise self._note_failure(f"连接失败（{self.webui_url}）：{e}") from e
        self._client = client
        self.last_error = ""
        self._unavailable_until = 0.0
        return client

    def test_connection(self, force: bool = False) -> str:
        """连通性自检，返回 qBittorrent 版本号。"""
        client = self._ensure_client(force=force)
        try:
            version = client.app.version
            log.info("qBittorrent 连接成功，版本 %s", version)
            return str(version)
        except Exception as e:
            raise self._note_failure(f"读取 qBittorrent 版本失败：{e}") from e

    # ---------- 按需启动 ----------
    def ensure_running(self, wait: float = 12.0, force_probe: bool = False) -> str:
        """连不上时按需启动 qBittorrent，返回结果说明。

        Args:
            wait: 启动后等待 Web UI 就绪的最长秒数。
            force_probe: 为 True 时忽略「已知连不上」冷却窗口（手动操作路径）。

        Returns:
            结果说明；未配置路径或未开启自动启动时返回空串。
        """
        if force_probe:
            self._unavailable_until = 0.0

        # 冷却窗口内 test_connection 会直接抛 QbError，无需额外判断。
        try:
            return f"qBittorrent 已在运行（{self.test_connection(force=force_probe)}）"
        except QbError:
            pass

        if not self.auto_start or not self.exe_path:
            return ""
        if self._start_attempted:
            return "qBittorrent 仍未就绪（本次已尝试启动过，不再重复启动）"

        if not Path(self.exe_path).exists():
            self._start_attempted = True
            return f"qBittorrent 路径不存在：{self.exe_path}"

        self._start_attempted = True
        try:
            subprocess.Popen([self.exe_path])
            log.info("已按需启动 qBittorrent：%s", self.exe_path)
        except Exception as e:
            log.warning("启动 qBittorrent 失败：%s", e)
            return f"启动 qBittorrent 失败：{e}"

        # 先探端口再发 HTTP：Web UI 未开始监听时避免每次请求都等满内部重试。
        deadline = time.time() + max(0.0, wait)
        while time.time() < deadline:
            time.sleep(0.5)
            if not self._port_open():
                continue
            try:
                version = self.test_connection(force=True)
            except QbError:
                continue
            log.info("qBittorrent 已就绪（版本 %s）", version)
            return f"已启动 qBittorrent（版本 {version}）"
        return f"已启动 qBittorrent，但 {wait:.0f} 秒内 Web UI 仍未就绪"

    def _port_open(self, timeout: float = 0.5) -> bool:
        """返回 Web UI 端口是否已在监听（不建 HTTP 会话、不登录）。

        Args:
            timeout: 建连超时，秒。
        """
        try:
            socket.create_connection(
                (self.host, int(self.port)), timeout=timeout).close()
            return True
        except OSError:
            return False

    def reset_start_flag(self) -> None:
        """允许下一次再尝试自动启动（用户改完设置后由设置页调用）。"""
        self._start_attempted = False
        self._unavailable_until = 0.0

    # ---------- 下发 ----------
    def add(
        self,
        url: str,
        tags: Optional[list[str]] = None,
        save_path: Optional[str] = None,
    ) -> None:
        """推送磁力链或 .torrent 链接。"""
        client = self._ensure_client()
        kwargs = {
            "urls": url,
            "category": self.category,
            "tags": tags or [],
            "save_path": save_path or self.save_path or None,
        }
        try:
            client.torrents_add(**kwargs)
            log.info("已推送任务到 qBittorrent：%s", url[:80])
        except Exception as e:
            raise self._note_failure(f"推送任务失败：{e}") from e

    def add_torrent_file(
        self,
        torrent_url: str,
        tags: Optional[list[str]] = None,
        save_path: Optional[str] = None,
    ) -> None:
        """下载 .torrent 到临时目录后以文件方式推送，推送后清理。"""
        import requests
        client = self._ensure_client()
        tmp_path: Optional[Path] = None
        try:
            try:
                resp = requests.get(torrent_url, timeout=_TORRENT_DL_TIMEOUT)
                resp.raise_for_status()
                with tempfile.NamedTemporaryFile(suffix=".torrent",
                                                 delete=False) as f:
                    f.write(resp.content)
                    tmp_path = Path(f.name)
            except Exception as e:
                # 下载种子失败与 qBittorrent 无关，不能记成 qB 连接失败而开启冷却窗口。
                raise QbError(f"下载种子文件失败：{e}") from e
            try:
                client.torrents_add(
                    torrent_files=str(tmp_path),
                    category=self.category,
                    tags=tags or [],
                    save_path=save_path or self.save_path or None,
                )
                log.info("已推送种子文件到 qBittorrent：%s", torrent_url[:80])
            except Exception as e:
                raise self._note_failure(f"推送种子失败：{e}") from e
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def add_entry(
        self,
        magnet: str = "",
        torrent_url: str = "",
        tags: Optional[list[str]] = None,
        save_path: Optional[str] = None,
    ) -> None:
        """按可用链接二选一下发。"""
        if magnet:
            self.add(magnet, tags=tags, save_path=save_path)
        elif torrent_url:
            self.add_torrent_file(torrent_url, tags=tags, save_path=save_path)
        else:
            raise QbError("该条目没有可用的磁力链或种子链接")

    # ---------- 查询 ----------
    def list_torrents(self, tag: str = "") -> list[TorrentStatus]:
        """列出任务；tag 非空时按标签过滤（订阅名）。"""
        client = self._ensure_client()
        try:
            infos = client.torrents_info(tag=tag) if tag else client.torrents_info()
        except Exception as e:
            raise self._note_failure(f"读取任务列表失败：{e}") from e

        out: list[TorrentStatus] = []
        for t in infos:
            out.append(
                TorrentStatus(
                    name=getattr(t, "name", ""),
                    progress=float(getattr(t, "progress", 0.0) or 0.0),
                    state=str(getattr(t, "state", "")),
                    dlspeed=int(getattr(t, "dlspeed", 0) or 0),
                    eta=int(getattr(t, "eta", 0) or 0),
                    hash=str(getattr(t, "hash", "")),
                    category=str(getattr(t, "category", "") or ""),
                    tags=str(getattr(t, "tags", "") or ""),
                )
            )
        return out

    def has_torrent_like(self, title: str) -> bool:
        """二层查重：是否存在名称高度相似的任务。"""
        if not title:
            return False
        key = self._norm(title)
        for t in self.list_torrents():
            n = self._norm(t.name)
            if not n:
                continue
            if n == key or n in key or key in n:
                return True
        return False

    def find_by_hash(self, torrent_hash: str) -> Optional[TorrentStatus]:
        """按 hash 查找任务，未找到返回 None。"""
        if not torrent_hash:
            return None
        for t in self.list_torrents():
            if t.hash == torrent_hash:
                return t
        return None

    @staticmethod
    def _norm(text: str) -> str:
        """归一化标题：去掉空白与常见分隔符并转小写。"""
        import re
        return re.sub(r"[\s\-_\.\[\]【】()（）]+", "", text).lower()
