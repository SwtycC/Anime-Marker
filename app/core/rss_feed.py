"""RSS 抓取与解析：兼容 RSS 2.0 / Atom，提取磁力链或 .torrent 链接。"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Optional
from xml.etree import ElementTree as ET

log = logging.getLogger(__name__)

MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[A-Za-z0-9]+[^\s\"'<>]*", re.I)
# 以 .torrent 结尾的直链
TORRENT_RE = re.compile(r"https?://[^\s\"'<>]+\.torrent", re.I)

# 种子文件的标准 MIME：部分源（如 comicat）的 enclosure 链接既非 magnet: 也无 .torrent 后缀，
# 只能以 type 声明为准识别。
TORRENT_MIME_TYPES = {
    "application/x-bittorrent",
    "application/x-bittorrent; charset=utf-8",
    "application/bittorrent",
}

NS_ATOM = "{http://www.w3.org/2005/Atom}"

# 单源最小请求间隔（秒）
MIN_REQUEST_INTERVAL = 2.0
_last_request_at = 0.0


@dataclass
class FeedEntry:
    """一条 RSS 条目。"""

    title: str
    link: str = ""
    magnet: str = ""
    torrent_url: str = ""
    published: str = ""

    @property
    def download_url(self) -> str:
        """优先磁力链，其次种子链接。"""
        return self.magnet or self.torrent_url


class RssError(RuntimeError):
    """RSS 抓取/解析失败。"""


def _throttle() -> None:
    """全局节流：保证相邻请求间隔 ≥ MIN_REQUEST_INTERVAL。"""
    global _last_request_at
    delta = time.monotonic() - _last_request_at
    if delta < MIN_REQUEST_INTERVAL:
        time.sleep(MIN_REQUEST_INTERVAL - delta)
    _last_request_at = time.monotonic()


def fetch(url: str, proxy: str = "", user_agent: str = "AnimeMarker/1.0",
          timeout: float = 15.0) -> str:
    """抓取 RSS 原文并执行全局请求节流。

    Args:
        proxy: 代理地址，空串走系统代理。
        timeout: 请求超时，秒。
    """
    import requests
    _throttle()
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": user_agent, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
            proxies=proxies,
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.text
    except requests.RequestException as e:
        raise RssError(f"抓取失败：{e}") from e


def _text(node: Optional[ET.Element]) -> str:
    """返回节点文本并去除首尾空白（节点为空返回空串）。"""
    if node is None:
        return ""
    return (node.text or "").strip()


def _extract_links(item: ET.Element) -> tuple[str, str]:
    """从条目中提取 (magnet, torrent_url)，依次尝试 enclosure 与链接/描述。"""
    magnet = ""
    torrent = ""

    # 先看 enclosure：type 声明最可信。
    for enc in item.findall("enclosure"):
        u = (enc.get("url") or "").strip()
        if not u:
            continue
        etype = (enc.get("type") or "").strip().lower()
        if not magnet and u.lower().startswith("magnet:"):
            m = MAGNET_RE.search(u)
            if m:
                magnet = m.group(0)
            continue
        # 以 type 声明为准，不依赖 URL 形状。
        if etype in TORRENT_MIME_TYPES and not torrent:
            torrent = u
            continue
        # 没有种子 type 时退回按 URL 形状匹配。
        if not magnet:
            m = MAGNET_RE.search(u)
            if m:
                magnet = m.group(0)
                continue
        if not torrent:
            t = TORRENT_RE.search(u)
            if t:
                torrent = t.group(0)

    # 其余候选位置兜底。
    candidates: list[str] = []
    for ln in item.findall(f"{NS_ATOM}link"):
        href = ln.get("href") or ""
        if href:
            candidates.append(href)
    candidates.append(_text(item.find("link")))
    candidates.append(_text(item.find(f"{NS_ATOM}id")))
    # description / content 常内嵌磁力链。
    for tag in ("description", f"{NS_ATOM}content", f"{NS_ATOM}summary"):
        candidates.append(_text(item.find(tag)))

    for c in candidates:
        if not c:
            continue
        if not magnet:
            m = MAGNET_RE.search(c)
            if m:
                magnet = m.group(0)
        if not torrent:
            t = TORRENT_RE.search(c)
            if t:
                torrent = t.group(0)
        if magnet and torrent:
            break
    return magnet, torrent


def parse(xml_text: str) -> list[FeedEntry]:
    """解析 RSS 2.0 / Atom 文本为 FeedEntry 列表。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise RssError(f"XML 解析失败：{e}") from e

    entries: list[FeedEntry] = []

    for item in root.iter("item"):
        title = _text(item.find("title"))
        magnet, torrent = _extract_links(item)
        link = _text(item.find("link"))
        pub = _text(item.find("pubDate"))
        if title:
            entries.append(
                FeedEntry(title=title, link=link, magnet=magnet,
                          torrent_url=torrent, published=pub)
            )

    for entry in root.iter(f"{NS_ATOM}entry"):
        title = _text(entry.find(f"{NS_ATOM}title"))
        magnet, torrent = _extract_links(entry)
        link = ""
        ln = entry.find(f"{NS_ATOM}link")
        if ln is not None:
            link = ln.get("href") or ""
        pub = _text(entry.find(f"{NS_ATOM}updated")) or _text(entry.find(f"{NS_ATOM}published"))
        if title:
            entries.append(
                FeedEntry(title=title, link=link, magnet=magnet,
                          torrent_url=torrent, published=pub)
            )

    if not entries:
        log.warning("RSS 未解析出任何条目（可能是 HTML 反爬页面而非订阅源）")
    return entries


def fetch_and_parse(
    url: str, proxy: str = "", user_agent: str = "AnimeMarker/1.0"
) -> list[FeedEntry]:
    """抓取并解析 RSS，返回条目列表。"""
    return parse(fetch(url, proxy=proxy, user_agent=user_agent))
