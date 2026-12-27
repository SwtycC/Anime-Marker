"""检查 GitHub Releases 最新版本并解析安装包资产。

匿名 API 限流（403）时回退到 releases/latest 的 302 重定向取 tag，
再按发布命名约定拼下载地址；兜底路径无摘要，由 updater 校验版本资源。
所有失败都收敛到 UpdateInfo.state，不抛异常。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from urllib.parse import quote, unquote, urlparse

from app import USER_AGENT, __version__
from app.core.bangumi_api import describe_connection_error, is_server_side_error

log = logging.getLogger(__name__)

#: 与 app/__init__.py 的 USER_AGENT 主页保持一致，改仓库名时同步修改。
REPO = "SwtycC/Anime-Marker"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
RELEASES_LATEST = f"https://github.com/{REPO}/releases/latest"
REPO_PAGE = f"https://github.com/{REPO}"
ISSUES_NEW = f"https://github.com/{REPO}/issues/new"

#: 请求超时（秒）。
TIMEOUT = 8.0

#: 与 anime_marker.iss 的 OutputBaseFilename 一致。
SETUP_ASSET_PREFIX = "AnimeMarker-Setup-"
SETUP_ASSET_SUFFIX = ".exe"


@dataclass
class UpdateInfo:
    """一次检查更新的结果。

    state:
        "newer"      —— 有比本地新的版本，tag / url 有效
        "latest"     —— 已是最新
        "no_release" —— 仓库还没有发布过版本（与网络失败区分）
        "failed"     —— 网络 / 限流 / HTTP 错误，原因见 error

    asset_url 为空表示发布未附带安装包或状态不是 "newer"；
    asset_digest 形如 `sha256:<hex>`，重定向兜底路径下为空串。
    notes 是 Release 正文的「更新内容」小节（Markdown），notes_state 表示
    来源：ok / empty（发布未写正文）/ rate_limited（重定向兜底拿不到正文）。
    """

    state: str
    tag: str = ""
    url: str = RELEASES_PAGE
    error: str = ""
    asset_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    asset_digest: str = ""
    notes: str = ""
    notes_state: str = ""


#: Release 正文模板里的更新内容小节标题；找不到时退而展示整篇正文。
_NOTES_HEADING_RE = re.compile(r"^\s{0,3}##\s*更新内容\s*#*\s*$")
_SECTION_END_RE = re.compile(r"^\s{0,3}#{1,2}\s+\S")


def extract_release_notes(body: str) -> str:
    """截取 Release 正文的「更新内容」小节，无该标题时返回整篇正文。

    Args:
        body: GitHub Release 正文（Markdown）。

    Returns:
        小节内容（已去首尾空白）；正文为空时返回空串。
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    lines = text.split("\n")
    start = next(
        (i + 1 for i, line in enumerate(lines) if _NOTES_HEADING_RE.match(line)),
        -1,
    )
    if start < 0:
        return text
    end = next(
        (i for i in range(start, len(lines)) if _SECTION_END_RE.match(lines[i])),
        len(lines),
    )
    return "\n".join(lines[start:end]).strip()


def pick_setup_asset(assets: object, tag: str = "") -> dict | None:
    """从发布资产中挑出与版本匹配的 Inno 安装包。

    Args:
        assets: GitHub release JSON 的 assets 字段，非列表按空处理。
        tag: 远端版本号；文件名精确匹配 tag 时优先，否则取第一个匹配项。

    Returns:
        选中的资产字典；无匹配返回 None。
    """
    if not isinstance(assets, list):
        return None
    candidates: list[dict] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if (name.startswith(SETUP_ASSET_PREFIX)
                and name.lower().endswith(SETUP_ASSET_SUFFIX)
                and url):
            candidates.append(asset)
    if not candidates:
        return None
    version = tag.strip().lstrip("vV")
    want = f"{SETUP_ASSET_PREFIX}{version}{SETUP_ASSET_SUFFIX}".lower()
    for asset in candidates:
        if str(asset.get("name") or "").lower() == want:
            return asset
    return candidates[0]


def _asset_int(asset: dict | None, key: str) -> int:
    """读取资产整数字段，缺失或非法时返回 0。"""
    if not asset:
        return 0
    try:
        return int(asset.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _build_asset_url(tag: str) -> tuple[str, str]:
    """按发布命名约定返回 (安装包文件名, 下载地址)。"""
    version = tag.strip().lstrip("vV")
    name = f"{SETUP_ASSET_PREFIX}{version}{SETUP_ASSET_SUFFIX}"
    url = (f"{REPO_PAGE}/releases/download/{quote(tag, safe='')}/"
           f"{quote(name, safe='')}")
    return name, url


def _rate_limit_error(resp) -> str:
    """把 403 限流响应转为带恢复时间的提示文案。"""
    detail = ""
    try:
        reset = int(resp.headers.get("X-RateLimit-Reset") or 0)
    except (TypeError, ValueError):
        reset = 0
    if reset > 0:
        seconds = reset - int(time.time())
        if seconds > 0:
            minutes = max(1, (seconds + 59) // 60)
            detail = f"，约 {minutes} 分钟后恢复"
    return f"请求过于频繁（GitHub 限流{detail}），稍后再试"


def _fetch_latest_via_redirect(timeout: float, proxy: str) -> UpdateInfo | None:
    """通过 releases/latest 重定向取 tag，绕过 API 限流。

    Args:
        timeout: 请求超时，秒。
        proxy: 代理地址，空串走系统代理。

    Returns:
        按命名约定构造资产信息的 UpdateInfo；失败返回 None。
    """
    import requests
    try:
        resp = requests.get(
            RELEASES_LATEST,
            timeout=timeout,
            proxies=({"http": proxy, "https": proxy} if proxy else None),
            headers={"User-Agent": USER_AGENT},
            allow_redirects=False,
        )
    except Exception as e:  # noqa: BLE001 —— 兜底失败交给调用方报错
        log.info("检查更新兜底失败（网络）：%s",
                 describe_connection_error(e) or e)
        return None
    if resp.status_code not in (301, 302, 303, 307, 308):
        log.info("检查更新兜底失败：HTTP %s", resp.status_code)
        return None
    location = str(resp.headers.get("Location") or "").strip()
    marker = "/releases/tag/"
    path = urlparse(location).path
    if marker not in path:
        log.info("检查更新兜底失败：重定向地址里没有 tag（%s）", location)
        return None
    tag = unquote(path.split(marker, 1)[1].strip("/"))
    if not tag:
        return None
    url = (location if location.startswith("https://")
           else f"{REPO_PAGE}/releases/tag/{quote(tag, safe='')}")
    state = "newer" if is_newer(tag) else "latest"
    log.info("检查更新（重定向兜底）：远端 %s / 本地 %s → %s",
             tag, __version__, state)
    if state != "newer":
        return UpdateInfo(state, tag=tag, url=url)
    name, asset_url = _build_asset_url(tag)
    return UpdateInfo(state, tag=tag, url=url,
                      asset_url=asset_url, asset_name=name,
                      notes_state="rate_limited")


def parse_version(text: str) -> tuple[int, ...]:
    """把版本号解析为数字元组，忽略预发布后缀以免 rc 版被判成更新。

    Args:
        text: 版本号字符串，可带 v 前缀与 -/+ 后缀。

    Returns:
        最多 4 段的整数元组；取不到数字时返回 (0,)。
    """
    core = re.split(r"[-+]", (text or "").strip(), maxsplit=1)[0]
    nums = re.findall(r"\d+", core.lstrip("vV"))
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(remote: str, local: str = __version__) -> bool:
    """判断远端版本是否高于本地版本。

    Args:
        remote: 远端 tag。
        local: 本地版本号，默认当前 __version__。

    Returns:
        补零对齐后再比较，远端更大时为 True。
    """
    a, b = parse_version(remote), parse_version(local)
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return a > b


def _proxy_hint(exc: Exception, proxy: str) -> str:
    """给网络错误补充实际使用的代理信息。

    Args:
        exc: 抓取过程中的异常。
        proxy: 用户填写的代理，空串表示走系统代理。

    Returns:
        以“ —— 已走代理/系统代理 …”开头的后缀；服务端 5xx 或无代理时为空串。
    """
    if is_server_side_error(exc):
        return ""
    if proxy:
        return f" —— 已走代理 {proxy.split('://')[-1]}"
    import requests
    try:
        env = requests.utils.get_environ_proxies(API_LATEST) or {}
    except Exception:                  # pragma: no cover - 防御性
        env = {}
    addr = env.get("https") or env.get("http") or ""
    return f" —— 已走系统代理 {addr.split('://')[-1]}" if addr else ""


def fetch_latest(timeout: float = TIMEOUT, proxy: str = "") -> UpdateInfo:
    """查询 GitHub 最新发布并返回版本比对结果，不抛异常。

    Args:
        timeout: 请求超时，秒。
        proxy: 设置页代理，空串走系统代理。

    Returns:
        UpdateInfo；API 限流时自动走重定向兜底。
    """
    import requests
    try:
        resp = requests.get(
            API_LATEST,
            timeout=timeout,
            # 显式 proxies 优先级高于环境代理；留空传 None 才交给系统代理。
            proxies=({"http": proxy, "https": proxy} if proxy else None),
            # 缺少 User-Agent 会被 GitHub 403；复用项目统一 UA。
            headers={"User-Agent": USER_AGENT,
                     "Accept": "application/vnd.github+json"},
        )
    except Exception as e:
        hint = describe_connection_error(e)
        # 仅已归类为网络问题时追加代理提示，未知错误原样返回。
        msg = (hint + _proxy_hint(e, proxy)) if hint else str(e)
        log.info("检查更新失败（网络）：%s", msg)
        return UpdateInfo("failed", error=msg)

    if resp.status_code == 404:
        # 未发布过版本；仓库改名/删除同样返回 404，不区分。
        log.info("检查更新：仓库还没有发布过版本")
        return UpdateInfo("no_release")
    if resp.status_code == 403:
        # 匿名 API 每 IP 每小时 60 次，共享出口很容易打满。
        log.info("检查更新：GitHub API 限流（403），改走 releases/latest 重定向兜底")
        fallback = _fetch_latest_via_redirect(timeout, proxy)
        if fallback is not None:
            return fallback
        log.info("检查更新失败：GitHub API 限流")
        return UpdateInfo("failed", error=_rate_limit_error(resp))
    if resp.status_code != 200:
        log.info("检查更新失败：HTTP %s", resp.status_code)
        return UpdateInfo("failed", error=f"HTTP {resp.status_code}")

    try:
        data = resp.json()
    except ValueError as e:
        log.info("检查更新失败：响应不是 JSON（%s）", e)
        return UpdateInfo("failed", error="响应格式异常")

    tag = str(data.get("tag_name") or "").strip()
    url = str(data.get("html_url") or "").strip() or RELEASES_PAGE
    if not tag:
        return UpdateInfo("failed", error="发布信息里没有版本号")
    state = "newer" if is_newer(tag) else "latest"
    log.info("检查更新：远端 %s / 本地 %s → %s", tag, __version__, state)
    asset = pick_setup_asset(data.get("assets"), tag) if state == "newer" else None
    if asset is None and state == "newer":
        log.info("检查更新：发布 %s 里没有找到安装包资产", tag)
    notes = ""
    notes_state = ""
    if state == "newer":
        notes = extract_release_notes(str(data.get("body") or ""))
        notes_state = "ok" if notes else "empty"
    return UpdateInfo(
        state, tag=tag, url=url,
        asset_url=str(asset.get("browser_download_url") or "") if asset else "",
        asset_name=str(asset.get("name") or "") if asset else "",
        asset_size=_asset_int(asset, "size"),
        asset_digest=str(asset.get("digest") or "") if asset else "",
        notes=notes,
        notes_state=notes_state,
    )


# ---------- 跨进程记账（config.ini 的 [update]）----------
# last_auto_check 按请求发出记账而非成功；latest_tag 仅在结果确定时覆盖。


def _save_quietly(config, what: str) -> None:
    """保存配置，失败只记日志不抛异常。

    Args:
        config: Config 实例。
        what: 保存内容的描述，用于日志。
    """
    try:
        config.save()
    except Exception as e:            # noqa: BLE001 —— 见 docstring
        log.info("保存%s失败：%s", what, e)


def today_str() -> str:
    """返回本地日期字符串 YYYY-MM-DD。"""
    return date.today().isoformat()


def auto_check_due(config, today: str | None = None) -> bool:
    """判断今天是否尚未执行自动检查。

    Args:
        config: Config 实例。
        today: 指定日期，默认取本地今天。

    Returns:
        今天还没查过时返回 True。
    """
    return config.get("update", "last_auto_check", "") != (today or today_str())


def mark_auto_checked(config, today: str | None = None) -> None:
    """记录今天已发起自动检查，失败不重试。

    Args:
        config: Config 实例。
        today: 指定日期，默认取本地今天。
    """
    config.set("update", "last_auto_check", today or today_str())
    _save_quietly(config, "自动检查日期")


def load_known_newer(config) -> str:
    """读取上次记录的更新 tag，已不比本地新时返回空串。

    Args:
        config: Config 实例。

    Returns:
        仍比本地新的 tag；无记录或已过期时返回空串。
    """
    tag = config.get("update", "latest_tag", "").strip()
    return tag if is_newer(tag) else ""


def remember_latest(config, tag: str = "") -> None:
    """记录远端最新版本号，空串表示确认无更新。

    Args:
        config: Config 实例。
        tag: 最新版本号；仅在结果确定时调用。
    """
    config.set("update", "latest_tag", (tag or "").strip())
    _save_quietly(config, "最新版本号")
