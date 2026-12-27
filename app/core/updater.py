"""自动更新：下载 Inno 安装包、校验 SHA-256、启动静默安装。

下载源是 GitHub Releases 的资产地址（`browser_download_url`），代理口径与
`update_check` 一致：填了就用填的，留空走系统代理。

安装依赖 `AnimeMarker.iss` 里的约定：
- `/DIR=` 强制装回当前 exe 所在目录（便携版与安装版都能原地升级，
  `[Files]` 不碰 `data\\`，配置与媒体库不受影响）；
- `/RELAUNCHAPP=1` 让安装器在 `ssPostInstall` 重新拉起新版本
  （`[Run]` 那行带 `skipifsilent`，静默安装不会自动启动）；
- `/CLOSEAPPLICATIONS` 配合 `CloseApplications=yes` 用 Restart Manager
  关闭仍占用文件的旧进程。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable

from app import USER_AGENT
from app.core.bangumi_api import describe_connection_error
from app.core.update_check import parse_version
from app.utils.paths import update_temp_dir

log = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024
CONNECT_TIMEOUT = 8.0
READ_TIMEOUT = 30.0


@dataclass
class DownloadResult:
    """一次安装包下载的结果；`ok` 为假时看 `error` / `cancelled`。"""

    ok: bool = False
    path: str = ""
    error: str = ""
    cancelled: bool = False


def _proxy_map(proxy: str) -> dict | None:
    """把设置页的代理串转成 requests 的 proxies 参数（空串 = 系统代理）。"""
    return {"http": proxy, "https": proxy} if proxy else None


def _digest_hex(digest: str) -> str:
    """从 `sha256:<64位hex>` 取出小写摘要；缺失或非 sha256 返回空串。"""
    value = (digest or "").strip().lower()
    if not value.startswith("sha256:"):
        return ""
    hex_part = value[len("sha256:"):]
    if len(hex_part) != 64 or any(c not in "0123456789abcdef" for c in hex_part):
        return ""
    return hex_part


def _file_product_version(path: Path) -> tuple[int, ...]:
    """读 exe 的 ProductVersion 版本资源；读不到返回空元组。"""
    try:
        import win32api
        info = win32api.GetFileVersionInfo(str(path), "\\")
        ms = int(info.get("ProductVersionMS") or 0)
        ls = int(info.get("ProductVersionLS") or 0)
    except Exception:  # noqa: BLE001 —— 非 Windows / 无版本资源都按“读不到”
        return ()
    if ms == 0 and ls == 0:
        return ()
    return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)


def _versions_equal(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
    """补零对齐后比较两个版本元组。"""
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) == b + (0,) * (width - len(b))


def download_installer(
    url: str,
    dest: Path,
    *,
    expected_size: int = 0,
    expected_digest: str = "",
    expected_version: str = "",
    proxy: str = "",
    progress: Callable[[int, int], None] | None = None,
    cancel: Event | None = None,
) -> DownloadResult:
    """下载安装包到 `dest` 并校验，不抛异常。

    Args:
        url: 资产下载地址（https）。
        dest: 最终文件路径；先写同目录 `.part`，校验通过后才改名。
        expected_size: 发布信息里的大小（字节）；仅在没有摘要/版本号时兜底校验。
        expected_digest: GitHub 资产 `digest` 字段，形如 `sha256:...`。
        expected_version: 远端 tag；没有摘要时用它校验安装包版本资源。
        proxy: 设置页填的代理，空串走系统代理。
        progress: 回调 `(已下载字节, 总字节)`，总字节未知时为 0。
        cancel: 置位后尽快中止并删除半成品。

    Returns:
        DownloadResult；取消时 `cancelled=True`，校验失败时 `ok=False`。
    """
    if cancel is not None and cancel.is_set():
        return DownloadResult(cancelled=True, error="已取消下载")

    import requests
    part = dest.with_name(dest.name + ".part")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if part.exists():
            part.unlink()
        with requests.get(
            url,
            stream=True,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            proxies=_proxy_map(proxy),
            headers={"User-Agent": USER_AGENT},
        ) as resp:
            if resp.status_code != 200:
                return DownloadResult(error=f"下载失败：HTTP {resp.status_code}")
            total = int(resp.headers.get("Content-Length") or 0) or expected_size
            hasher = hashlib.sha256()
            done = 0
            last_pct = -1
            with open(part, "wb") as fh:
                for chunk in resp.iter_content(CHUNK_SIZE):
                    if cancel is not None and cancel.is_set():
                        return DownloadResult(cancelled=True, error="已取消下载")
                    if not chunk:
                        continue
                    fh.write(chunk)
                    hasher.update(chunk)
                    done += len(chunk)
                    if progress is not None:
                        pct = int(done * 100 / total) if total > 0 else -1
                        if pct != last_pct:
                            last_pct = pct
                            progress(done, total)

        expected_hex = _digest_hex(expected_digest)
        if expected_hex:
            actual = hasher.hexdigest()
            if actual != expected_hex:
                log.warning("安装包 SHA-256 不匹配：期望 %s，实际 %s",
                            expected_hex, actual)
                return DownloadResult(error="安装包校验失败（SHA-256 不匹配），已放弃安装")
        elif expected_version:
            actual_ver = _file_product_version(part)
            if not actual_ver or not _versions_equal(
                    actual_ver, parse_version(expected_version)):
                shown = ".".join(map(str, actual_ver)) if actual_ver else "读不到"
                log.warning("安装包版本不符：期望 %s，实际 %s",
                            expected_version, shown)
                return DownloadResult(
                    error=f"安装包版本与发布信息不符（期望 {expected_version}），已放弃安装")
            log.info("发布资产无摘要，已按安装包版本资源校验通过：%s",
                     expected_version)
        elif expected_size > 0 and done != expected_size:
            return DownloadResult(error="安装包大小与发布信息不符，已放弃安装")
        else:
            log.info("发布资产未提供摘要/版本校验信息，仅按 HTTPS 传输校验")

        os.replace(part, dest)
        if progress is not None and last_pct != 100:
            progress(done, total or done)
        return DownloadResult(ok=True, path=str(dest))
    except Exception as e:  # noqa: BLE001 —— 网络/磁盘失败都收敛成结果
        msg = describe_connection_error(e) or str(e)
        log.info("下载安装包失败：%s", msg)
        return DownloadResult(error=f"下载失败：{msg}")
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass


def clear_update_dir(keep: Path | None = None) -> None:
    """清空更新临时目录里的旧文件（`keep` 指定的文件保留）。"""
    try:
        for p in update_temp_dir().iterdir():
            if keep is not None and p.name == keep.name:
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
    except OSError as e:
        log.info("清理更新临时目录失败：%s", e)


def build_install_command(setup_path: Path, target_dir: Path) -> str:
    """拼 Inno Setup 静默升级命令行（路径按 Windows 规则加引号）。"""
    return (
        f'"{setup_path}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- '
        f'/CLOSEAPPLICATIONS /RELAUNCHAPP=1 /DIR="{target_dir}"'
    )


def launch_installer(setup_path: Path, target_dir: Path) -> None:
    """启动安装程序后立即返回（安装器会在本进程退出后替换文件）。

    Raises:
        OSError: 安装程序无法启动（文件缺失 / 无执行权限等）。
    """
    cmd = build_install_command(setup_path, target_dir)
    log.info("启动安装程序：%s", cmd)
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(cmd, close_fds=True, creationflags=flags)
