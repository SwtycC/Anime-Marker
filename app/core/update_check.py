"""检查 GitHub Releases 最新版本并解析安装包资产。

匿名 API 限流（403）时回退到 releases/latest 的 302 重定向取 tag，
再按发布命名约定拼下载地址；兜底路径无摘要，由 updater 校验版本资源。
限流时还会抓发布 tag 页 HTML 提取「更新内容」，API 恢复后由调用方替换。
所有失败都收敛到 UpdateInfo.state，不抛异常。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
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
    来源：ok（API 正文）/ html（限流时从发布页 HTML 提取，临时）/ empty /
    rate_limited（兜底拿不到正文）。notes_retry_after 是 API 限流解除还需
    等待的秒数（仅限流兜底时有值，0 表示未知）。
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
    notes_retry_after: float = 0.0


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


class _ReleaseBodyHTMLParser(HTMLParser):
    """提取 GitHub 发布页正文区域的 HTML 并转成近似 Markdown 文本。"""

    _HEADING_RE = re.compile(r"^h([1-6])$")
    _BLOCK_TAGS = frozenset({"p", "li", "blockquote", "div", "section"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._started = False
        self._done = False
        # 正文 div 的嵌套层数，归零即结束，避免把页面其余部分也吃进来
        self._depth = 0
        self._anchors: list[str] = []
        self._parts: list[str] = []

    @staticmethod
    def _is_body_div(tag: str, attrs: dict[str, str]) -> bool:
        """判断起始标签是否为渲染后的 Release 正文容器。"""
        if tag != "div":
            return False
        classes = attrs.get("class", "").split()
        return ("markdown-body" in classes
                or attrs.get("data-testid") == "markdown-body"
                or attrs.get("data-test-selector") == "body-content")

    def _line_break(self, count: int) -> None:
        """保证当前输出末尾至少已有 count 个换行。"""
        if not self._parts:
            return
        tail = "".join(self._parts[-4:])
        existing = len(tail) - len(tail.rstrip("\n"))
        if existing < count:
            self._parts.append("\n" * (count - existing))

    def handle_starttag(self, tag: str,
                        attrs: list[tuple[str, str | None]]) -> None:
        """识别正文容器并输出对应 Markdown 标记。"""
        if self._done:
            return
        attr_map = {k: (v or "") for k, v in attrs}
        if not self._started:
            if self._is_body_div(tag, attr_map):
                self._started = True
                self._depth = 1
            return
        if tag == "div":
            self._depth += 1
        heading = self._HEADING_RE.match(tag)
        if heading:
            self._line_break(2)
            self._parts.append("#" * int(heading.group(1)) + " ")
        elif tag == "li":
            self._line_break(1)
            self._parts.append("- ")
        elif tag in self._BLOCK_TAGS:
            self._line_break(1)
        elif tag == "br":
            self._parts.append("\n")
        elif tag in ("strong", "b"):
            self._parts.append("**")
        elif tag in ("code", "kbd"):
            self._parts.append("`")
        elif tag == "a":
            self._anchors.append(attr_map.get("href", ""))
            self._parts.append("[")
        elif tag == "img" and attr_map.get("alt", "").strip():
            self._line_break(1)
            self._parts.append(attr_map["alt"].strip())

    def handle_startendtag(self, tag: str,
                           attrs: list[tuple[str, str | None]]) -> None:
        """处理 `<br/>` 等自闭合标签。"""
        if not self._started or self._done:
            return
        if tag == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        """关闭正文容器或补齐块级 / 行内标记的收尾。"""
        if not self._started or self._done:
            return
        if tag == "div":
            self._depth -= 1
            if self._depth <= 0:
                self._done = True
                return
        if self._HEADING_RE.match(tag):
            self._line_break(2)
        elif tag in self._BLOCK_TAGS:
            self._line_break(2 if tag == "p" else 1)
        elif tag in ("strong", "b"):
            self._parts.append("**")
        elif tag in ("code", "kbd"):
            self._parts.append("`")
        elif tag == "a":
            href = self._anchors.pop() if self._anchors else ""
            self._parts.append(f"]({href})" if href else "]")

    def handle_data(self, data: str) -> None:
        """收集正文文本并折叠 HTML 排版空白。"""
        if not self._started or self._done:
            return
        data = data.replace("\u200b", "")
        if not data.strip():
            # 行内标签之间的单个空格是语义分隔，排版换行则直接丢弃
            if "\n" not in data and data and self._parts:
                last = self._parts[-1][-1:]
                if last and not last.isspace():
                    self._parts.append(" ")
            return
        self._parts.append(re.sub(r"[ \t\r\n]+", " ", data))

    def markdown(self) -> str:
        """返回整理后的 Markdown 文本。"""
        text = "".join(self._parts)
        text = re.sub(r"\n{3,}", "\n\n", text)
        lines = [line.strip() for line in text.split("\n")]
        return "\n".join(lines).strip()


def extract_release_notes_from_html(page_html: str) -> str:
    """从 GitHub 发布 tag 页 HTML 提取「更新内容」小节。

    Args:
        page_html: releases/tag/<tag> 页面 HTML。

    Returns:
        转成 Markdown 的小节正文；找不到正文区域或正文为空时返回空串。
    """
    parser = _ReleaseBodyHTMLParser()
    try:
        parser.feed(page_html or "")
        parser.close()
    except Exception as e:            # noqa: BLE001 —— 第三方页面结构不可控
        log.info("解析发布页 HTML 失败：%s", e)
        return ""
    markdown = parser.markdown()
    return extract_release_notes(markdown) if markdown else ""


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


def _rate_limit_delay(resp) -> float:
    """返回限流解除还需等待的秒数，响应里没有恢复时间时返回 0。"""
    try:
        reset = int(resp.headers.get("X-RateLimit-Reset") or 0)
    except (TypeError, ValueError):
        reset = 0
    if reset > 0:
        seconds = reset - time.time()
        if seconds > 0:
            return seconds
    try:
        retry_after = int(resp.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        retry_after = 0
    return float(retry_after) if retry_after > 0 else 0.0


def _rate_limit_error(resp) -> str:
    """把 403 限流响应转为带恢复时间的提示文案。"""
    detail = ""
    seconds = _rate_limit_delay(resp)
    if seconds > 0:
        minutes = max(1, int((seconds + 59) // 60))
        detail = f"，约 {minutes} 分钟后恢复"
    return f"请求过于频繁（GitHub 限流{detail}），稍后再试"


def _fetch_notes_from_release_page(url: str, timeout: float, proxy: str) -> str:
    """抓取发布 tag 页 HTML 并提取「更新内容」小节。

    Args:
        url: 发布 tag 页地址（与 302 的 Location 同源）。
        timeout: 请求超时，秒。
        proxy: 代理地址，空串走系统代理。

    Returns:
        提取到的 Markdown 正文；网络 / HTTP 失败或页面上没有正文时返回空串。
    """
    import requests
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            proxies=({"http": proxy, "https": proxy} if proxy else None),
            headers={"User-Agent": USER_AGENT,
                     "Accept": "text/html,application/xhtml+xml"},
        )
    except Exception as e:  # noqa: BLE001 —— 兜底失败按拿不到正文处理
        log.info("检查更新兜底：抓发布页失败（网络）：%s",
                 describe_connection_error(e) or e)
        return ""
    if resp.status_code != 200:
        log.info("检查更新兜底：抓发布页失败：HTTP %s", resp.status_code)
        return ""
    notes = extract_release_notes_from_html(resp.text)
    if not notes:
        log.info("检查更新兜底：发布页里没有找到更新内容")
    return notes


def _fetch_latest_via_redirect(timeout: float, proxy: str) -> UpdateInfo | None:
    """通过 releases/latest 重定向取 tag 与发布页正文，绕过 API 限流。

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
    notes = _fetch_notes_from_release_page(url, timeout, proxy)
    log.info("检查更新（重定向兜底）：发布页正文%s", "已获取" if notes else "未获取")
    return UpdateInfo(state, tag=tag, url=url,
                      asset_url=asset_url, asset_name=name,
                      notes=notes,
                      notes_state="html" if notes else "rate_limited")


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
        delay = _rate_limit_delay(resp)
        fallback = _fetch_latest_via_redirect(timeout, proxy)
        if fallback is not None:
            fallback.notes_retry_after = delay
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
