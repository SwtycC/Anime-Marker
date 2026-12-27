"""封面下载与缓存：按 id 缓存为 covers/<id>.<ext>，失败返回本地占位图。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from app.utils.paths import covers_dir, resource_path

if TYPE_CHECKING:
    import requests

log = logging.getLogger(__name__)

PLACEHOLDER = resource_path("icons/placeholder_cover.png")


def _ext_from_url(url: str) -> str:
    """从 URL 推断扩展名。"""
    url = url.split("?")[0].split("#")[0]
    name = url.rsplit("/", 1)[-1]
    if "." in name:
        return name.rsplit(".", 1)[-1].lower()[:4]
    return "jpg"


def cover_path_for(subject_id: int, url: str) -> Path:
    """按 subject_id 计算封面缓存路径（不实际下载）。"""
    # 调用方实际传的是 bangumi_id（scanner / match），恢复原版海报才传本地 subject_id。
    ext = _ext_from_url(url) or "jpg"
    return covers_dir() / f"{subject_id}.{ext}"


def first_existing(paths) -> Path | None:
    """按候选顺序返回第一个存在的路径，都不存在返回 None。"""
    for p in paths:
        if p is None:
            continue
        try:
            if Path(p).exists():
                return Path(p)
        except OSError:
            continue
    return None


def known_cover_files(*keys: int) -> list[Path]:
    """按 keys 顺序列出 covers/<key>.* 中实际存在的文件。

    Args:
        keys: 候选 id（如 subject_id、bangumi_id），按顺序优先。
    """
    out: list[Path] = []
    for key in keys:
        if not key:
            continue
        try:
            matches = sorted(covers_dir().glob(f"{int(key)}.*"))
        except OSError:
            continue
        for m in matches:
            if m.exists() and m not in out:
                out.append(m)
    return out


def download(
    subject_id: int,
    url: str,
    session: requests.Session | None = None,
    timeout: float = 15.0,
    label: str = "",
) -> Path:
    """下载封面到缓存目录并返回本地路径，失败返回占位图。

    Args:
        subject_id: 缓存文件名 id（调用方实际传 bangumi_id）。
        session: 复用的 requests.Session，None 时用 requests 模块级接口。
        timeout: 请求超时，秒。
        label: 仅用于日志的动漫名，不参与路径计算。
    """
    dst = cover_path_for(subject_id, url)
    if dst.exists():
        return dst

    # 日志前缀格式与 bangumi_api 的（名字 bgm=id）一致。
    tag = f"（{label} bgm={subject_id}）" if label else f"（bgm={subject_id}）"

    if session is None:
        import requests
        s = requests
    else:
        s = session
    try:
        resp = s.get(url, timeout=timeout, stream=True)
        resp.raise_for_status()
        dst.parent.mkdir(parents=True, exist_ok=True)
        with dst.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
        log.info("封面下载完成%s path=%s", tag, dst)
        return dst
    except Exception as e:
        log.warning("封面下载失败%s url=%s err=%s", tag, url, e)
        return PLACEHOLDER
