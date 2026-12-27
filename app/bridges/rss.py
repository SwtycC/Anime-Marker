"""RSS 订阅桥接：订阅源 CRUD、下载记录查询、绑定本地条目、下载器预览与下完自动扫描。

实际轮询与下发由 `RssService` 负责；数据表见 `database.py` 的
`rss_sources` / `download_history`。
"""

from __future__ import annotations

import copy
import difflib
import logging
import re
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from app.core.bangumi_api import extract_aliases
from app.core.config import Config
from app.core.database import Database, RssSource
from app.core.matcher import SubjectMatcher
from app.core.rss_feed import RssError, fetch_and_parse
from app.core.rss_matcher import RssMatcher
from app.utils.title_parser import guess_anime_names
from app.utils.qt_thread import NamedThread, retire_worker

log = logging.getLogger(__name__)


def _with_save_subject(src: RssSource, subject_id: int) -> RssSource:
    """返回把保存条目换成 `subject_id` 的副本（不落库），用于路径预览。"""
    try:
        clone = copy.copy(src)
        clone.save_subject_id = int(subject_id)
        return clone
    except Exception:               # pragma: no cover - dataclass 不可写时
        return src


# 判新规则：new_only = 本地已有这一集就跳过；all = 不看本地，没下载过就下。
RULE_NEW_ONLY = "new_only"
RULE_ALL = "all"
RULES = (RULE_NEW_ONLY, RULE_ALL)

# 界面文案（设置页、订阅卡片共用）
RULE_LABELS = {
    RULE_NEW_ONLY: "只下新集",
    RULE_ALL: "全部下载",
}

# 下载状态 → 中文；`done` 与 `completed` 都保留，兼容历史库。
STATUS_LABELS = {
    "pending": "待确认",
    "pushed": "已下发",
    "downloading": "下载中",
    "done": "已完成",
    "completed": "已完成",
    "failed": "失败",
    "skipped": "已跳过",
}

# qBittorrent 任务状态 → 中文（`torrents_info()` 的 state 字段）。
_QB_STATE_LABELS = {
    "downloading": "下载中",
    "forceddl": "下载中",
    "metadl": "获取元数据",
    "allocating": "分配空间",
    "stalleddl": "等待资源",
    "queueddl": "排队中",
    "pauseddl": "已暂停",
    "checkingdl": "校验中",
    "checkingup": "校验中",
    "uploading": "做种中",
    "forcedup": "做种中",
    "stalledup": "做种中",
    "queuedup": "排队中",
    "pausedup": "已完成（暂停）",
    "checkingresumedata": "校验中",
    "moving": "移动文件",
    "error": "出错",
    "missingfiles": "文件缺失",
    "unknown": "未知",
}


class _FeedTitleWorker(NamedThread):
    """抓取订阅源、从最近条目推断动漫名并预匹配 Bangumi。

    RSS 标题是资源标题（带字幕组/集数/画质），需先经 `guess_anime_names` 清洗；
    有 Token 时拿整组候选搜一次 Bangumi，预匹配结果供 `createSubjectFromSource` 复用。
    """

    # (来源 id, 推断出的名字, 错误信息, 请求地址, 多候选关键词, 预匹配结果 dict)
    # 地址原样带回：此时 source_id 恒为 0，日志与提示需要它定位订阅。
    # 用 object 而非 dict：避免 PySide 把 dict 当 QVariantMap 深拷贝。
    done = Signal(int, str, str, str, list, object)

    def __init__(self, source_id: int, url: str, proxy: str = "",
                 user_agent: str = "AnimeMarker/1.0",
                 api=None, accept_score: int = 60, accept_gap: int = 20,
                 match_skip_reason: str = "",
                 parent: Optional[QObject] = None) -> None:
        """初始化抓取任务。"""
        super().__init__(parent)
        self._source_id = source_id
        self._url = url
        self._proxy = proxy
        self._ua = user_agent
        self._api = api                      # None = 跳过预匹配
        self._accept_score = accept_score
        self._accept_gap = accept_gap
        self._match_skip_reason = match_skip_reason

    def run(self) -> None:
        """抓取订阅源、推断名称并预匹配，发出 done。"""
        # 先记下实际抓取的地址与代理，便于排查失败原因
        log.info("「获取名称」开始抓取订阅源：%s（代理=%s）",
                 self._url, self._proxy or "无")
        try:
            entries = fetch_and_parse(self._url, proxy=self._proxy,
                                      user_agent=self._ua)
        except RssError as e:
            log.warning("「获取名称」抓取订阅源失败：%s —— %s", self._url, e)
            self.done.emit(self._source_id, "", str(e), self._url, [], {})
            return
        except Exception as e:              # pragma: no cover - 防御性
            log.exception("「获取名称」抓取订阅源异常：%s", self._url)
            self.done.emit(self._source_id, "", f"抓取失败：{e}", self._url, [], {})
            return

        if not entries:
            log.warning("「获取名称」订阅源没有条目：%s", self._url)
            self.done.emit(self._source_id, "", "该订阅源没有条目", self._url, [], {})
            return

        # 取前 10 条里候选最全的一条；用 guess_anime_names 处理通篇括号的标题
        best: list[str] = []
        best_raw = ""
        for e in entries[:10]:
            raw = (e.title or "").strip()
            names = guess_anime_names(raw)
            if sum(len(n) for n in names) > sum(len(n) for n in best):
                best, best_raw = names, raw
        # 认不出时也记原样标题，便于判断是标题格式问题还是源无可用标题
        if best:
            log.info("「获取名称」抓取成功：%s（共 %d 条）；候选 %s（取自标题 %r）",
                     self._url, len(entries), best, best_raw[:80])
        else:
            log.warning("「获取名称」抓取成功：%s（共 %d 条）但推不出名字；"
                        "前几条标题原样：%s",
                        self._url, len(entries),
                        [e.title for e in entries[:3]])

        preview = self._match(best)
        self.done.emit(self._source_id, best[0] if best else "", "", self._url,
                       best, preview)

    def _match(self, names: list[str]) -> dict:
        """拿候选搜一次 Bangumi；失败只记日志，不影响获取名称。"""
        if not names:
            return {}
        if self._api is None or not getattr(self._api, "enabled", True):
            # 预匹配是加分项，失败不应让「获取」失效
            reason = self._match_skip_reason or "Bangumi 已关闭"
            log.info("「获取名称」跳过预匹配（%s）", reason)
            return {"matched": False, "subject": None, "skipped": True,
                    "skip_reason": reason}
        try:
            matcher = SubjectMatcher(
                self._api, season_mode="cn",
                accept_score=self._accept_score, accept_gap=self._accept_gap,
            )
            result = matcher.search_best(names, 0)
        except Exception as e:
            # 匹配失败不影响名字已拿到，界面照样预填
            log.warning("「获取名称」预匹配异常（名字仍会填入）：%s", e)
            return {"matched": False, "subject": None,
                    "network_failed": True, "network_error": str(e)}
        log.info("「获取名称」预匹配：候选 %s → %s（%s）",
                 names, (result.subject or {}).get("name_cn")
                 or (result.subject or {}).get("name") or "未匹配",
                 result.reason)
        return {
            "matched": result.subject is not None,
            "subject": result.subject,
            "reason": result.reason,
            "network_failed": result.network_failed,
            "network_error": result.network_error,
        }


class _CreateSubjectWorker(NamedThread):
    """从订阅源新建本地条目（有 Token 时带 Bangumi 匹配）。

    `keywords` 为整组候选；`pre_matched` 给出时不再重复搜索，保证弹窗显示与入库一致。
    未匹配条目走 `upsert_local_subject`（bangumi_id 写 NULL，避免 UNIQUE 冲突）。
    """

    # 条目行刚落库（封面/制作公司可能未拉）：(来源 id, 条目本地 id)
    # 与 done 分开，让调用方立刻绑定订阅，不必等封面下载等网络请求。
    inserted = Signal(int, int)

    done = Signal(int, int, str)

    def __init__(self, db: Database, api, source_id: int, name: str,
                 do_match: bool = True,
                 accept_score: int = 60, accept_gap: int = 20,
                 keywords: Optional[list] = None,
                 pre_matched: Optional[dict] = None,
                 parent: Optional[QObject] = None) -> None:
        """初始化新建任务。"""
        super().__init__(parent)
        self._db = db
        self._api = api
        self._source_id = source_id
        self._name = name
        self._do_match = do_match
        self._accept_score = accept_score
        self._accept_gap = accept_gap
        self._keywords = list(keywords or [])
        self._pre_matched = pre_matched

    def run(self) -> None:
        """按预匹配或关键词匹配后写入条目。"""
        name = (self._name or "").strip()
        if not name:
            self.done.emit(self._source_id, 0, "条目名不能为空")
            return

        subj = None
        if self._pre_matched is not None:
            # 沿用「获取」时的预匹配，保证看到的与建出来的一致
            subj = self._pre_matched
            log.info("从订阅源新建条目：沿用「获取」时的预匹配结果（%s）",
                     subj.get("name_cn") or subj.get("name") or name)
        elif (self._do_match and self._api is not None
              and getattr(self._api, "enabled", True)):
            try:
                matcher = SubjectMatcher(
                    self._api, season_mode="cn",
                    accept_score=self._accept_score,
                    accept_gap=self._accept_gap,
                )
                keywords = self._keywords or [name]
                if name not in keywords:
                    keywords = [name] + keywords
                result = matcher.search_best(keywords, 0)
                subj = result.subject
                if subj is None:
                    log.info("从订阅源新建条目：未匹配到 Bangumi（%s，候选=%s），"
                             "按本地条目入库", result.reason, keywords)
            except Exception as e:
                # 匹配失败不阻断入库，退化成本地条目
                log.warning("从订阅源匹配 Bangumi 失败（转本地条目）：%s", e)

        try:
            subject_id = self._insert(name, subj)
        except Exception as e:
            log.exception("从订阅源新建条目失败: %s", e)
            self.done.emit(self._source_id, 0, f"新建条目失败：{e}")
            return
        self.done.emit(self._source_id, subject_id, "")

    def _insert(self, name: str, subj: Optional[dict]) -> int:
        """写库并返回本地 subject id：先落库，再补封面/制作公司。"""
        if not subj:
            # 未匹配（或没 Token）：本地条目，bangumi_id 写 NULL
            subject_id = self._db.upsert_local_subject(
                folder_path="",            # 订阅条目还没有本地目录
                display_name=name,
                series_name="",
                total_eps=0,
            )
            self.inserted.emit(self._source_id, subject_id)
            return subject_id

        bangumi_id = int(subj.get("id") or 0)
        name_cn = subj.get("name_cn") or ""
        name_jp = subj.get("name") or ""
        cover_url = (subj.get("images") or {}).get("large", "")
        total_eps = int(subj.get("total_episodes")
                        or subj.get("eps_count") or 0)

        # 同 bangumi_id 可能已在库：先用旧值兜住封面与制作公司，避免被空串擦掉
        prev = None
        try:
            prev_id = self._db.find_subject_by_bangumi_id(bangumi_id)
            prev = self._db.get_subject(int(prev_id)) if prev_id else None
        except Exception:                   # pragma: no cover - 防御性
            prev = None

        subject_id = self._db.upsert_subject(
            bangumi_id=bangumi_id,
            name=name_jp or name,
            name_cn=name_cn or name,
            cover_url=cover_url,
            cover_path=(prev.cover_path or "") if prev else "",
            total_eps=total_eps,
            folder_path="",                # 暂无本地目录
            series_name="",
            aliases=self._db.aliases_from_subject(subj),
            studio=(prev.studio or "") if prev else "",
            # 用户手动确认的名字建的，用 manual 避免下次扫描覆盖
            match_state="manual",
        )
        # 行已落库 → 立刻通知绑定，不等下面两个网络请求
        self.inserted.emit(self._source_id, subject_id)

        # 以下都要联网，失败不算错误
        if (cover_url and self._api is not None
                and getattr(self._api, "enabled", True)):
            from app.utils.cover_cache import download as download_cover
            try:
                cover_path = str(download_cover(
                    bangumi_id, cover_url, self._api.session,
                    label=name_cn or name_jp or name))
                if cover_path:
                    self._db.set_cover_path(subject_id, cover_path)
            except Exception as e:
                log.warning("订阅条目封面下载失败 %s: %s", name, e)

        if self._api is not None:
            try:
                studio = self._api.studio_for(subj, bangumi_id)
                # set_subject_studio 忽略空串，不会覆盖库里已有的值
                self._db.set_subject_studio(subject_id, studio)
            except Exception as e:
                log.warning("订阅条目制作公司拉取失败 %s: %s", name, e)

        return subject_id


class _PreviewWorker(NamedThread):
    """「下载器」预览：抓一次订阅源跑完整判新，列出会下载哪些集。

    只读，不真正下发也不写 `download_history`；判新逻辑与轮询共用 `RssMatcher.judge`。
    """

    # (订阅 id, 条目列表, 错误信息)；条目字段 {ep, title, action, reason}，
    # action 为 download / skip / filtered。
    done = Signal(int, list, str)

    def __init__(self, db: Database, config: Config, source: RssSource,
                 must_include: str, must_exclude: str,
                 parent: Optional[QObject] = None) -> None:
        """初始化预览任务。"""
        super().__init__(parent)
        self._db = db
        self._config = config
        self._source = source
        self._include = must_include or ""
        self._exclude = must_exclude or ""

    def run(self) -> None:
        """抓取订阅源并逐条判新。"""
        # 用界面上正在编辑的过滤词预览（副本，不碰数据库）
        import copy
        src = copy.copy(self._source)
        try:
            src.must_include = self._include
            src.must_exclude = self._exclude
        except Exception:               # pragma: no cover - dataclass 不可写时
            pass

        proxy = self._config.get("bangumi", "proxy", "")
        ua = self._config.get("bangumi", "user_agent", "AnimeMarker/1.0")
        try:
            entries = fetch_and_parse(src.url, proxy=proxy, user_agent=ua)
        except Exception as e:
            log.warning("预览抓取订阅源失败 %s: %s", src.url, e)
            self.done.emit(int(src.id), [], str(e))
            return

        # assume_enabled=True：预览语义是保存后会下哪些；查重与过滤词照常生效
        matcher = RssMatcher(self._db, None, self._config,
                             assume_enabled=True)  # qb=None：不查 qB
        out: list[dict] = []
        for e in entries:
            filt = matcher.title_filtered(e.title or "", src)
            if filt:
                out.append({"ep": 0.0, "title": e.title or "",
                            "action": "filtered", "reason": filt})
                continue
            r = matcher.judge(e, src)
            out.append({
                "ep": float(r.ep_index),
                "title": e.title or "",
                "action": "download" if r.should_download else "skip",
                "reason": r.reason or "",
            })
        self.done.emit(int(src.id), out, "")


class _TorrentStatusWorker(NamedThread):
    """向 qBittorrent 查一次任务列表，供下载记录显示进度。

    失败不算错误：qB 未启动时只是拿不到进度，记录仍按数据库状态显示。
    """

    # (hash → {progress 0~1, state, dlspeed, name, tags}, 错误信息)
    done = Signal(dict, str)

    def __init__(self, qb, parent: Optional[QObject] = None) -> None:
        """初始化查询任务。"""
        super().__init__(parent)
        self._qb = qb

    def run(self) -> None:
        """拉取任务列表并发出 done。"""
        if self._qb is None:
            self.done.emit({}, "")
            return
        try:
            items = self._qb.list_torrents()
        except Exception as e:
            log.info("读取 qBittorrent 任务失败（按未运行处理）：%s", e)
            self.done.emit({}, "")
            return
        out: dict[str, dict] = {}
        for t in items:
            if not t.hash:
                continue
            out[str(t.hash).lower()] = {
                "progress": float(t.progress or 0.0),
                "state": str(t.state or ""),
                "dlspeed": int(t.dlspeed or 0),
                "name": t.name or "",
                # 下发时打的标签（含 bgm:<本地条目 id>），供 _match_torrent 区分同集号的不同番
                "tags": str(t.tags or ""),
            }
        self.done.emit(out, "")


def _norm_title(text: str) -> str:
    """标题归一：去空白/标点、转小写，与 `QbClient._norm` 同口径。"""
    import re
    return re.sub(r"[\s\-_\.\[\]【】()（）]+", "", text or "").lower()


# 集号上限：挡掉被正则误抓的十六进制哈希、年份、分辨率等。
_EP_MAX = 199

# 数字右侧紧跟这些字符时属于画质/编码参数（1080p / 10bit / x264 / 1920x1080）。
_EP_SUFFIX_BAD_RE = re.compile(r"(?i)^(?:[pP]\b|bit|fps|k\b|[xX]\d)")


def _ep_of(text: str) -> int:
    """从标题取集号（拿不到返回 0）。

    从右往左找第一个 1~_EP_MAX 且不紧邻字母数字、右侧非 p/bit/fps/x数字 的数字。
    """
    s = text or ""
    for m in reversed(list(re.finditer(
            r"(?<![A-Za-z0-9])(\d{1,4})(?![A-Za-z0-9])", s))):
        val = int(m.group(1))
        if not (0 < val <= _EP_MAX):
            continue
        if _EP_SUFFIX_BAD_RE.match(s[m.end():]):
            continue
        return val
    return 0


def _title_similar(a: str, b: str) -> float:
    """两个标题的字符重合度（0~1，按短串算）；用逐字包含而非编辑距离。"""
    if not a or not b:
        return 0.0
    sa, sb = _norm_title(a), _norm_title(b)
    if not sa or not sb:
        return 0.0
    short, long_ = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    hit = sum(1 for ch in short if ch in long_)
    return hit / len(short)


def _release_similar(a: str, b: str) -> float:
    """对称的发布名相似度（0~1），用于拿文件名认条目。"""
    if not a or not b:
        return 0.0
    sa, sb = _norm_title(a), _norm_title(b)
    if not sa or not sb:
        return 0.0
    return difflib.SequenceMatcher(None, sa, sb).ratio()


def _torrent_tags(tags) -> set[str]:
    """qBittorrent 任务的 tags 字符串 → 标签集合（逗号分隔）。"""
    if not tags:
        return set()
    return {t.strip() for t in str(tags).split(",") if t.strip()}


def _match_torrent(rec_title: str, torrents: dict,
                   subject_id: int = 0) -> Optional[dict]:
    """把下载记录匹配到 qBittorrent 任务（拿不到返回 None）。

    torrent_hash 拿不到，故按集号 + 标签圈定范围，再两级判定：
    标题重合度 ≥ 0.5 直接采纳；否则集号唯一时采纳；都不满足返回 None。
    """
    if not rec_title:
        return None
    want_ep = _ep_of(rec_title)
    if want_ep <= 0:
        return None

    # 集号相同的候选
    同集 = [c for c in torrents.values() if _ep_of(c.get("name", "")) == want_ep]
    if not 同集:
        return None

    sid = int(subject_id or 0)
    if sid:
        want_tag = f"bgm:{sid}"
        同集 = [c for c in 同集 if want_tag in _torrent_tags(c.get("tags", ""))]
        if not 同集:
            # 该条目名下没有这一集的任务，不借别的番的进度
            return None

    # 第一级：字符重合度
    best, best_score = None, 0.0
    for c in 同集:
        s = _title_similar(rec_title, c.get("name", ""))
        if s > best_score:
            best, best_score = c, s
    if best is not None and best_score >= 0.5:
        return best

    # 第二级：该集号唯一则采纳；否则取重合度最高者
    if len(同集) == 1:
        return 同集[0]
    return best if best is not None and best_score > 0 else None


# 按目录/已有集认条目时要求的最低标题重合度。
_FOLDER_MATCH_MIN = 0.5

# 启动补偿的延迟（毫秒）：等首帧渲染完再动扫描，避免抢资源导致窗口卡顿。
START_SCAN_DELAY_MS = 2000


def _ever_bound(rec, source) -> bool:
    """这条下载记录曾经绑定过本地条目吗（含已失效的绑定）。

    区分"从没绑过"（静默标记）与"绑过但条目已删"（需用户重新绑定并提示）。
    """
    if int(getattr(rec, "subject_id", 0) or 0):
        return True
    if source is None:
        return False
    return any(int(getattr(source, f, 0) or 0)
               for f in ("local_subject_id", "save_subject_id", "bangumi_id"))


# _scan_subject_ok 的三种结论：必须区分"暂时"与"永久"。
_SCAN_OK = "ok"        # 可以发
_SCAN_BUSY = "busy"    # 扫描器正忙 / 读库抖动，下一轮重试
_SCAN_GONE = "gone"    # 条目不存在，永久跳过


class RssBridge(QObject):
    """RSS 订阅源与下载记录。"""

    sourcesChanged = Signal()
    downloadsChanged = Signal()
    failed = Signal(str)
    message = Signal(str)
    # 推断出订阅源的动漫名：(来源 id, 名字)
    titleSuggested = Signal(int, str)
    # 「获取」的预匹配结果：(是否匹配成功, 回显文案)；文案含原名与别名。
    matchPreviewed = Signal(bool, str)
    # 「从订阅源新建条目」完成：(新条目本地 id, 名称)
    subjectCreated = Signal(int, str)
    # 界面请求「立即检查」：source_id 0 = 全部启用订阅，>0 = 只查该订阅。
    pollRequested = Signal(int)
    # 界面请求「下发」某条待确认记录：(download_history.id)
    pushRequested = Signal(int)
    # 轮询状态变化（进度文本 / 上次检查时间 / 结果）
    pollStateChanged = Signal()
    # 下载器预览结果变化
    previewChanged = Signal()
    # 某下载任务下完了，请求扫描对应条目：(本地 subjects.id)
    scanRequested = Signal(int)
    # 「有下载记录找不到对应本地条目」发生变化
    unresolvedChanged = Signal()

    def __init__(self, db: Database, config: Optional[Config] = None,
                 api=None, parent: Optional[QObject] = None) -> None:
        """初始化桥接层。"""
        super().__init__(parent)
        self._db = db
        # Config / api 用于「从订阅源新建条目」，都可选
        self._config = config
        self._api = api
        self._sources_cache: list[dict] = []
        self._sources_dirty = True
        # 推断标题的 worker（同一时刻只允许一个）
        self._title_worker: Optional[_FeedTitleWorker] = None
        # 上一次「获取」的结果：仅当用户没改输入框（name == _suggest_name）时复用
        self._suggest_name = ""
        # 「获取」拆出的整组候选（中文名 / 原名）
        self._suggest_keywords: list[str] = []
        # 预匹配到的 Bangumi 条目（None = 未匹配）
        self._suggest_subject: Optional[dict] = None
        # 新建条目的 worker 列表
        self._create_workers: list["_CreateSubjectWorker"] = []
        # 轮询状态（订阅页顶部展示）
        self._poll_running = False
        self._poll_progress = ""
        self._poll_summary = ""      # 上次检查的结果摘要
        self._poll_at = ""           # 上次检查时间（本地 ISO）
        # qBittorrent 任务进度缓存（hash → {progress, state…}），展示时叠加到记录上
        self._torrents: dict[str, dict] = {}
        self._torrent_worker: Optional[_TorrentStatusWorker] = None
        # 注入的 qB 客户端（QmlApp 注入）
        self._qb = None
        # 下载器预览
        self._preview_items: list[dict] = []
        self._preview_running = False
        self._preview_hint = ""
        self._preview_worker: Optional[_PreviewWorker] = None
        # 界面最新一次预览请求：(订阅 id, 必须包含, 必须不包含)；
        # worker 在跑时合并到这里，见 requestPreview
        self._preview_want: Optional[tuple[int, str, str]] = None
        # 正在跑（或刚跑完）的 worker 的参数，_on_preview 用它判断结果是否过时
        self._preview_key: Optional[tuple[int, str, str]] = None
        # 因下完而请求过扫描的 download_history.id；一条记录对应一集，新集会有新 id
        self._scan_triggered: set[int] = set()
        # 后台定时器（30 秒）：不依赖订阅页的 5 秒定时器也能发现下完并补扫
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(30 * 1000)
        self._scan_timer.timeout.connect(self._auto_refresh_torrents)
        # 「扫描是否正在进行」查询回调（QmlApp 注入）；未注入按不忙处理
        self._scan_busy = None
        # 本会话已断定扫不成的 download_history.id；只做会话级，不写 scanned_at
        self._scan_skipped: set[int] = set()
        # 解析不出条目的记录数 {source_id: 条数}
        self._unresolved: dict[int, int] = {}
        # 启动补偿结束后的回调（QmlApp 注入，用于触发集标题补全）
        self._compensation_hook = None

    def set_scan_busy_hook(self, hook) -> None:
        """注入「扫描是否正在进行」的查询函数（QmlApp 调用）。"""
        self._scan_busy = hook

    def set_compensation_hook(self, hook) -> None:
        """注入启动补偿结束后的回调（QmlApp 调用，用于触发集标题补全）。"""
        self._compensation_hook = hook

    def set_api(self, api) -> None:
        """注入 Bangumi 客户端（QmlApp 在配置重建时调用）。"""
        self._api = api

    def set_qb(self, qb) -> None:
        """注入 qBittorrent 客户端；只用于查进度，下发由 RssService 自己持有。"""
        self._qb = qb

    def startScanWatch(self) -> None:
        """启动「下完自动扫描」：先补扫历史记录，再挂 30 秒定时器。

        补偿一趟不依赖 qBittorrent（靠库里 done 状态判断）；定时器在未配置 qB 时只补扫不连网。
        """
        # 延后执行，避免和窗口首帧抢资源
        QTimer.singleShot(START_SCAN_DELAY_MS, self.scanPendingOnStart)
        self._scan_timer.start()
        log.info("「下载完自动扫描」已启动（每 %s 秒检查一次%s）",
                 self._scan_timer.interval() // 1000,
                 "" if self._qb is not None
                 else "；未配置 qBittorrent，只补扫已完成的记录")

    def stopScanWatch(self) -> None:
        """停止后台轮询（退出时调用）。"""
        self._scan_timer.stop()

    def _subject_label(self, subject_id) -> str:
        """本地条目 id → 展示名（取不到返回空串）。"""
        sid = int(subject_id or 0)
        if not sid:
            return ""
        try:
            s = self._db.get_subject(sid)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取条目 %s 失败: %s", sid, e)
            return ""
        if s is None:
            return ""
        return s.name_cn or s.name or ""

    # ---------- 订阅源 ----------
    @Property("QVariantList", notify=sourcesChanged)
    def sources(self) -> list[dict]:
        """订阅源列表（含绑定条目名与下载统计）。"""
        if self._sources_dirty:
            self._sources_cache = self._load_sources()
            self._sources_dirty = False
        return self._sources_cache

    def _load_sources(self) -> list[dict]:
        """组装订阅源列表。"""
        try:
            rows = self._db.list_rss_sources()
        except Exception as e:
            log.exception("读取订阅源失败: %s", e)
            return []

        out: list[dict] = []
        for s in rows:
            # 绑定条目展示名：优先 local_subject_id，缺失时用 bangumi_id 兜底反查
            subject_name = ""
            local_id = int(s.local_subject_id or 0)
            try:
                if not local_id and s.bangumi_id:
                    local_id = self._db.find_subject_by_bangumi_id(s.bangumi_id) or 0
                if local_id:
                    subj = self._db.get_subject(local_id)
                    subject_name = (subj.name_cn or subj.name) if subj else ""
                    if subj is None:
                        local_id = 0    # 条目已被删：按未绑定处理
            except Exception as e:
                log.warning("读取订阅 #%s 的绑定条目失败: %s", s.id, e)

            # 下载统计（各状态计数）
            try:
                stats = self._db.count_downloads_by_status(s.id)
            except Exception:
                stats = {}

            out.append({
                "id": s.id,
                "name": s.name or "",
                "url": s.url or "",
                "bangumiId": int(s.bangumi_id or 0),
                "enabled": bool(s.enabled),
                "rule": s.rule or RULE_NEW_ONLY,
                # 用共用的 RULE_LABELS，避免文案漂移
                "ruleLabel": RULE_LABELS.get(s.rule or RULE_NEW_ONLY,
                                             RULE_LABELS[RULE_NEW_ONLY]),
                "lastPollAt": s.last_poll_at or "",
                "lastError": s.last_error or "",
                "createdAt": s.created_at or "",
                "localSubjectId": local_id,
                "subjectName": subject_name,
                # 标题过滤与保存目标
                "mustInclude": s.must_include or "",
                "mustExclude": s.must_exclude or "",
                "saveSubjectId": int(s.save_subject_id or 0),
                "saveSubjectName": self._subject_label(s.save_subject_id),
                # 是否已保存过下载器（未保存 → 检查时只记录不下发）
                "downloaderSaved": bool(s.downloader_saved),
                "downloadCount": sum(stats.values()),
                # 兼容 done / completed 两种历史状态值
                "completedCount": int(stats.get("done", 0))
                                  + int(stats.get("completed", 0)),
                "failedCount": int(stats.get("failed", 0)),
            })
        return out

    @Slot()
    def reload(self) -> None:
        """标记缓存失效并通知界面。"""
        self._sources_dirty = True
        self._downloads_dirty = True
        self.sourcesChanged.emit()
        self.downloadsChanged.emit()

    # ---------- 轮询状态（订阅页顶部）----------
    @Property(bool, notify=pollStateChanged)
    def pollRunning(self) -> bool:
        """是否正在检查。"""
        return self._poll_running

    @Property(str, notify=pollStateChanged)
    def pollStatus(self) -> str:
        """顶部状态文本：检查中显示进度，闲时显示上次结果与时间。"""
        if self._poll_running:
            return self._poll_progress or "正在检查订阅…"
        if not self._poll_at:
            return "尚未检查过"
        parts = ["上次检查 " + self._poll_at]
        if self._poll_summary:
            parts.append(self._poll_summary)
        return " · ".join(parts)

    @Slot()
    def requestPoll(self) -> None:
        """界面点「立即检查」：先强刷一次 qB 进度，再请求检查全部启用订阅。"""
        if self._poll_running:
            self.message.emit("正在检查，请稍候…")
            return
        self.refreshTorrents()
        self.pollRequested.emit(0)          # 0 = 全部启用订阅

    @Slot(int)
    def requestPush(self, record_id: int) -> None:
        """界面点某条记录的「下发」→ 转给 QmlApp 做实际推送。"""
        if record_id <= 0:
            return
        self.pushRequested.emit(int(record_id))

    # ---- 由 QmlApp 连接（RssService 的信号 → 这里）----
    @Slot(str)
    def setProgress(self, text: str) -> None:
        """轮询进度文本（RssService.progress）；首次收到即置 running 为真。"""
        if not self._poll_running:
            self._poll_running = True
        self._poll_progress = text or ""
        self.pollStateChanged.emit()

    @Slot(object)
    def onPollFinished(self, summary) -> None:
        """轮询结束：记录时间与结果摘要，并刷新下载记录列表。"""
        from datetime import datetime
        self._poll_running = False
        self._poll_progress = ""
        self._poll_at = datetime.now().astimezone().isoformat(
            timespec="seconds")[:19].replace("T", " ")
        try:
            new = int(getattr(summary, "new_entries", 0) or 0)
            pushed = int(getattr(summary, "pushed", 0) or 0)
            pend = int(getattr(summary, "pending", 0) or 0)
            filt = int(getattr(summary, "filtered", 0) or 0)
            errs = list(getattr(summary, "errors", []) or [])
            total = int(getattr(summary, "total_entries", 0) or 0)
        except Exception:            # pragma: no cover - 防御性
            new = pushed = pend = filt = total = 0
            errs = []

        if total == 0:
            self._poll_summary = "没有可检查的订阅源"
        elif new == 0:
            self._poll_summary = f"无新内容（共 {total} 条）"
        else:
            seg = [f"新 {new} 条"]
            if pushed:
                seg.append(f"已下发 {pushed}")
            if pend:
                seg.append(f"待确认 {pend}")
            # 过滤数量单独说一句，让用户知道规则生效了
            if filt:
                seg.append(f"规则过滤 {filt} 条")
            self._poll_summary = "，".join(seg)

        # 有错误时带出第一条，避免用户只看到"新 0 条"
        if errs:
            self._poll_summary += f"；{errs[0]}"

        self._sources_dirty = True
        self._downloads_dirty = True
        self.pollStateChanged.emit()
        self.sourcesChanged.emit()
        self.downloadsChanged.emit()
        if new or errs or filt:
            self.message.emit(self._poll_summary)

    @Slot(int, bool, str)
    def onPushResult(self, record_id: int, ok: bool, msg: str) -> None:
        """「下发」的结果（QmlApp 调 rss_service.push_pending 之后回传）。"""
        self._downloads_dirty = True
        self.downloadsChanged.emit()
        if ok:
            self.message.emit(msg or "已下发")
        else:
            self.failed.emit(msg or "下发失败")

    @Slot(str, str, str, result=int)
    def addSource(self, name: str, url: str, rule: str = RULE_NEW_ONLY) -> int:
        """新增订阅源（只建基本字段），返回新 ID（失败返回 0）。"""
        name = (name or "").strip()
        url = (url or "").strip()
        if not url:
            self.failed.emit("订阅地址不能为空")
            return 0
        if not (url.startswith("http://") or url.startswith("https://")):
            self.failed.emit("订阅地址需以 http:// 或 https:// 开头")
            return 0
        if rule not in RULES:
            rule = RULE_NEW_ONLY
        # 名称留空时用域名兜底，避免列表里出现空白项
        if not name:
            name = url.split("//", 1)[-1].split("/", 1)[0]

        try:
            sid = self._db.add_rss_source(name=name, url=url, rule=rule)
        except Exception as e:
            log.exception("新增订阅源失败: %s", e)
            self.failed.emit(f"新增失败：{e}")
            return 0

        log.info("新增订阅源 #%s：%s", sid, url)
        self.reload()
        self.message.emit(f"已添加订阅「{name}」")
        return sid

    @Slot(int, str, str, str, bool, result=bool)
    def updateSource(
        self,
        source_id: int,
        name: str,
        url: str,
        rule: str,
        enabled: bool,
    ) -> bool:
        """更新订阅源（名称 / 地址 / 规则 / 启用状态）。"""
        url = (url or "").strip()
        if not url:
            self.failed.emit("订阅地址不能为空")
            return False
        if rule not in RULES:
            rule = RULE_NEW_ONLY
        vals = {
            "name": (name or "").strip(),
            "url": url,
            "rule": rule,
            "enabled": 1 if enabled else 0,
        }
        if not enabled:
            vals["last_error"] = ""
        try:
            self._db.update_rss_source(source_id, **vals)
        except Exception as e:
            log.exception("更新订阅源 %s 失败: %s", source_id, e)
            self.failed.emit(f"保存失败：{e}")
            return False
        self.reload()
        self.message.emit("订阅已保存")
        return True

    @Slot(int, str, str, int, result=bool)
    def setDownloader(self, source_id: int, must_include: str,
                      must_exclude: str, save_subject_id: int = 0) -> bool:
        """「下载器」弹窗保存：标题过滤 + 保存到指定条目目录。

        save_subject_id=0 表示用 qBittorrent 全局保存路径；指定的条目必须存在。
        """
        vals = {
            "must_include": (must_include or "").strip(),
            "must_exclude": (must_exclude or "").strip(),
            # 保存过 = 启用下载
            "downloader_saved": 1,
        }
        sid = int(save_subject_id or 0)
        if sid:
            try:
                subj = self._db.get_subject(sid)
            except Exception as e:
                log.exception("读取条目 %s 失败: %s", sid, e)
                self.failed.emit("读取条目失败，请重试")
                return False
            if subj is None:
                self.failed.emit("指定的条目不存在，请重新选择")
                return False
            vals["save_subject_id"] = sid
        else:
            vals["save_subject_id"] = None
        try:
            self._db.update_rss_source(source_id, **vals)
        except Exception as e:
            log.exception("保存下载器设置失败 #%s: %s", source_id, e)
            self.failed.emit(f"保存失败：{e}")
            return False
        log.info("订阅 #%s 下载器设置已保存：包含=%r 排除=%r 保存到=%s",
                 source_id, vals["must_include"], vals["must_exclude"],
                 sid or "默认")
        self.reload()

        # 保存后立即按新规则检查；停用的订阅不触发抓取。
        src = self._find_source(source_id)
        if src is not None and not src.enabled:
            self.message.emit("下载器设置已保存（订阅已停用，未检查）")
        elif self._poll_running:
            self.message.emit("下载器设置已保存；当前正在检查，稍后自动生效")
        else:
            self.message.emit("下载器设置已保存，正在按新规则检查…")
            self.pollRequested.emit(int(source_id))
        return True

    # ---------- 下载器预览 ----------
    @Slot(int)
    def logDownloaderOpened(self, source_id: int) -> None:
        """「下载器」弹窗打开时记一行日志（订阅、绑定条目、已存过滤词）。"""
        try:
            src = next((s for s in self._db.list_rss_sources()
                        if s.id == int(source_id)), None)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("记录下载器打开日志失败（读订阅 #%s）：%s",
                        source_id, e)
            return
        if src is None:
            log.warning("打开下载器：订阅 #%s 不存在", source_id)
            return

        bound = int(getattr(src, "local_subject_id", 0) or 0)
        try:
            subj = self._db.get_subject(bound) if bound else None
        except Exception:               # pragma: no cover - 防御性
            subj = None
        bound_desc = ((subj.name_cn or subj.name or "") if subj else "") or "未绑定"

        save_id = int(getattr(src, "save_subject_id", 0) or 0)
        save_desc = "未指定（用 qBittorrent 全局路径）"
        if save_id:
            try:
                s2 = self._db.get_subject(save_id)
                save_desc = (s2.name_cn or s2.name or "") if s2 else f"#{save_id}（已不存在）"
            except Exception:           # pragma: no cover - 防御性
                save_desc = f"#{save_id}"

        log.info(
            "打开「下载器」：订阅 #%s %s（%s）｜绑定条目：%s｜保存位置：%s"
            "｜必须包含=%r 必须不包含=%r",
            src.id, src.name or "(无名)", src.url or "(无地址)",
            bound_desc, save_desc,
            getattr(src, "must_include", "") or "",
            getattr(src, "must_exclude", "") or "",
        )

    @Property("QVariantList", notify=previewChanged)
    def previewItems(self) -> list[dict]:
        """预览结果（「下载器」右侧列表）。"""
        return self._preview_items

    @Property(bool, notify=previewChanged)
    def previewRunning(self) -> bool:
        """是否正在抓取预览（界面据此显示"加载中"并防连点）。"""
        return self._preview_running

    @Property(str, notify=previewChanged)
    def previewSummary(self) -> str:
        """预览的汇总文案（"将下载 3 集 / 跳过 9 集"）。"""
        if self._preview_running:
            return "正在抓取订阅源…"
        if not self._preview_items:
            return self._preview_hint
        n_down = sum(1 for x in self._preview_items if x.get("action") == "download")
        n_skip = sum(1 for x in self._preview_items if x.get("action") == "skip")
        n_filt = sum(1 for x in self._preview_items
                     if x.get("action") == "filtered")
        seg = [f"将下载 {n_down} 集"]
        if n_skip:
            seg.append(f"跳过 {n_skip}")
        if n_filt:
            seg.append(f"被过滤 {n_filt}")
        return "，".join(seg)

    @Property("QVariantList", notify=unresolvedChanged)
    def unresolvedDownloads(self) -> list[dict]:
        """哪些订阅有找不到对应条目的下载记录（订阅页据此提示重新绑定）。

        返回 [{sourceId, count}]，条数多的在前。
        """
        return [{"sourceId": sid, "count": n}
                for sid, n in sorted(self._unresolved.items(),
                                     key=lambda kv: (-kv[1], kv[0]))
                if n > 0]

    @Slot(int, str, str)
    def requestPreview(self, source_id: int, must_include: str,
                       must_exclude: str) -> None:
        """抓一次订阅源并判新，把会下载哪些集回传给界面。

        同一时刻只跑一个 worker；期间的请求合并到 `_preview_want`，
        当前结束后由 `_finish_preview` 补跑。
        """
        self._preview_want = (int(source_id), must_include or "",
                              must_exclude or "")
        self._start_preview()

    def _start_preview(self) -> None:
        """按 `_preview_want` 起一次抓取；worker 在跑则留给 `_finish_preview` 补跑。"""
        w = self._preview_worker
        if w is not None and w.isRunning():
            log.debug("预览请求排队（上一次仍在抓取）：%s", self._preview_want)
            return
        want = self._preview_want
        if want is None:
            return
        source_id, must_include, must_exclude = want
        # 记录本轮参数，_on_preview 用它判断结果是否过时
        self._preview_key = want
        try:
            src = next((s for s in self._db.list_rss_sources()
                        if s.id == source_id), None)
        except Exception as e:
            log.exception("预览读取订阅失败: %s", e)
            src = None
        if src is None:
            self._preview_hint = "订阅不存在"
            self._preview_items = []
            self.previewChanged.emit()
            return
        if not src.enabled:
            self._preview_hint = "订阅已停用，未抓取"
            self._preview_items = []
            self._preview_running = False
            self.previewChanged.emit()
            log.info("预览跳过已停用的订阅：#%s", source_id)
            return
        if not (src.url or "").strip():
            self._preview_hint = "该订阅还没有填地址"
            self._preview_items = []
            self.previewChanged.emit()
            return

        self._preview_running = True
        self._preview_hint = ""
        self.previewChanged.emit()
        log.info("预览抓取开始：订阅 #%s 必须包含=%r 必须不包含=%r",
                 source_id, must_include, must_exclude)
        w = _PreviewWorker(self._db, self._config, src,
                           must_include, must_exclude)
        w.done.connect(self._on_preview)
        # 引用留到 finished 才摘（不能挂在 done 上，见 utils/qt_thread.py）
        w.finished.connect(lambda: self._finish_preview(w))
        self._preview_worker = w
        w.start()

    def _finish_preview(self, worker: "_PreviewWorker") -> None:
        """线程结束后摘引用；期间过滤词变过就补跑一次。

        补跑必须挂 `finished` 而非 `done`：done 时旧线程仍在跑，覆盖引用会触发 qFatal。
        """
        retire_worker(self, "_preview_worker", worker)
        if (self._preview_want is not None
                and self._preview_want != self._preview_key):
            log.info("预览：抓取期间过滤词又改过，补跑一次 %s", self._preview_want)
            self._start_preview()

    def _on_preview(self, source_id: int, items: list, error: str) -> None:
        """处理预览结果；已过时的结果直接丢弃。"""
        # 不在这里摘 _preview_worker：done 时线程还在跑
        self._preview_running = False
        # 结果不是当前过滤词的就不发布，补跑由 _finish_preview 触发
        if self._preview_want is None or self._preview_key != self._preview_want:
            log.info("预览结果已过时（期间过滤词改过 / 弹窗已关），丢弃：%s",
                     self._preview_key)
            self.previewChanged.emit()      # running 状态要跟着变
            return
        if error:
            self._preview_items = []
            self._preview_hint = f"抓取失败：{error}"
        else:
            self._preview_items = items or []
            self._preview_hint = "订阅源里没有条目" if not items else ""
        self.previewChanged.emit()

    @Slot()
    def clearPreview(self) -> None:
        """关下载器弹窗时清空预览，并作废待补跑的那次请求。"""
        self._preview_items = []
        self._preview_hint = ""
        self._preview_running = False
        self._preview_want = None
        self._preview_key = None
        self.previewChanged.emit()

    @Slot(int, bool)
    def setEnabled(self, source_id: int, enabled: bool) -> None:
        """切换启用状态并清空旧错误（停用后不再抓取或显示旧失败）。"""
        try:
            # 清空 last_error：停用后不该继续展示上次抓取的失败，重新启用时也从干净状态开始。
            self._db.update_rss_source(
                source_id, enabled=1 if enabled else 0, last_error="")
        except Exception as e:
            log.exception("切换订阅状态失败: %s", e)
            self.failed.emit(f"切换失败：{e}")
            return
        self.reload()

    @Slot(int, int)
    def linkSubject(self, source_id: int, subject_id: int) -> None:
        """把订阅绑定到本地条目（subject_id 为本地 subjects.id；0 = 解绑）。

        若 save_subject_id 等于旧绑定条目则跟随变更（解绑则清空），
        并清掉解析不出条目的旧判定以便立即补扫。
        """
        try:
            # 保存位置跟随绑定：save_subject_id 等于旧绑定条目时跟着改，
            # 用户显式选的其他条目不动
            old = self._find_source(source_id)
            old_bound = int(getattr(old, "local_subject_id", 0) or 0)
            old_save = int(getattr(old, "save_subject_id", 0) or 0)
            follow = {}
            if old_bound and old_save == old_bound:
                follow["save_subject_id"] = int(subject_id) or None
                log.info("订阅 #%s 的保存位置跟随绑定条目变更：#%s → %s",
                         source_id, old_save, follow["save_subject_id"] or "未指定")

            if subject_id <= 0:
                self._db.update_rss_source(source_id,
                                           local_subject_id=None,
                                           bangumi_id=None,
                                           **follow)
                self.message.emit("已解除绑定")
            else:
                subj = self._db.get_subject(subject_id)
                if subj is None:
                    self.failed.emit("条目不存在")
                    return
                # bangumi_id 可空：未匹配条目照样能绑
                self._db.update_rss_source(
                    source_id,
                    local_subject_id=subj.id,
                    bangumi_id=subj.bangumi_id or None,
                    **follow
                )
                self.message.emit(
                    f"已绑定到「{subj.name_cn or subj.name}」")
            # 绑定变化后旧判定作废，清掉闸门让下一轮立即重试
            self._scan_skipped.clear()
            self._clear_unresolved(source_id)
        except Exception as e:
            log.exception("绑定订阅 %s 失败: %s", source_id, e)
            self.failed.emit(f"绑定失败：{e}")
            return
        self.reload()

    @Slot(int, result=bool)
    def removeSource(self, source_id: int) -> bool:
        """删除订阅源（连带删除其下载记录，外键 CASCADE）。"""
        # 先取名字再删，删完就只剩 ID 了
        name = self._source_name(source_id)
        try:
            # schema 已声明 ON DELETE CASCADE
            self._db.delete_rss_source(source_id)
        except Exception as e:
            log.exception("删除订阅源 %s 失败: %s", source_id, e)
            self.failed.emit(f"删除失败：{e}")
            return False
        log.info("已删除订阅源 #%s「%s」", source_id, name)
        self.reload()
        self.message.emit(f"订阅「{name}」已删除")
        return True

    def _find_source(self, source_id: int):
        """按 id 取订阅源（查不到 / 读失败返回 None）；订阅量小，现查全表。"""
        try:
            return next((s for s in self._db.list_rss_sources()
                         if s.id == int(source_id)), None)
        except Exception as e:              # pragma: no cover - 防御性
            log.warning("读取订阅 #%s 失败: %s", source_id, e)
            return None

    def _source_name(self, source_id: int) -> str:
        """订阅源显示名；查不到退回 `#id`。"""
        try:
            src = next((s for s in self._db.list_rss_sources()
                        if s.id == int(source_id)), None)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取订阅 #%s 名称失败: %s", source_id, e)
            return f"#{source_id}"
        if src is None:
            return f"#{source_id}"
        return (getattr(src, "name", "") or "").strip() or f"#{source_id}"

    # ---------- 下载记录 ----------
    _downloads_dirty = True
    _downloads_cache: list[dict] = []

    @Property("QVariantList", notify=downloadsChanged)
    def downloads(self) -> list[dict]:
        """全部下载记录（按集序号倒序）。"""
        if self._downloads_dirty:
            self._downloads_cache = self._load_downloads()
            self._downloads_dirty = False
        return self._downloads_cache

    def _load_downloads(self) -> list[dict]:
        """组装下载记录列表（叠加 qBittorrent 真实进度）。"""
        out: list[dict] = []
        try:
            rows = self._db.list_downloads()
        except Exception as e:
            log.exception("读取下载记录失败: %s", e)
            return out
        for r in rows:
            status = r.status or "pending"
            # 数据库存的是 done，STATUS_LABELS 里有 completed；都兼容
            label = STATUS_LABELS.get(status, "")
            if not label:
                label = "已完成" if status == "done" else status

            # 进度匹配先 hash 再按标题：下发时拿不到 hash（torrent_hash 恒为 NULL），
            # 只能按集号 + 标题重合度匹配。
            info = None
            th = (r.torrent_hash or "").strip().lower()
            if th:
                info = self._torrents.get(th)
            if info is None and self._torrents:
                info = _match_torrent(r.torrent_title or "", self._torrents,
                                      int(r.subject_id or 0))

            progress = 0.0
            state_label = ""
            if info is not None:
                progress = float(info.get("progress") or 0.0)
                state_label = _QB_STATE_LABELS.get(
                    str(info.get("state") or "").lower(),
                    str(info.get("state") or ""))
                # 有真实进度时以它为准（数据库 pushed 不代表下完）
                if progress >= 1.0:
                    label = "已完成"
                    state_label = ""

            out.append({
                "id": r.id,
                "sourceId": r.source_id,
                "subjectId": int(r.subject_id or 0),
                "epIndex": float(r.ep_index or 0),
                "torrentTitle": r.torrent_title or "",
                "status": status,
                "statusLabel": label,
                # 真实下载进度 0~1（-1 = 拿不到，QML 侧据此不画进度条）
                "progress": progress if info is not None else -1.0,
                "stateLabel": state_label,
                "canPush": (status == "pending"
                            and int(r.ep_index or 0) >= 0
                            and info is None),
                "lastError": r.last_error or "",
                "createdAt": r.created_at or "",
            })
        return out

    @Slot()
    def scanPendingOnStart(self) -> None:
        """启动补偿：不依赖 qBittorrent，补扫「已确认下完但未扫描」的记录。

        软件关闭期间下完的集不会有 qB 轮询触发扫描，只能靠这一趟；
        完成后调用 `_notify_compensation`。
        """
        log.info("启动补偿：检查「已确认下完但未扫描」的记录")
        # 没事可干也要记一行，避免看起来像功能坏了
        try:
            pending = [r for r in self._db.list_downloads()
                       if not r.scanned_at and r.status == "done"]
        except Exception:               # pragma: no cover - 防御性
            pending = []
        if not pending:
            log.info("启动补偿：没有需要补扫的记录（下完的都扫过了）")
            self._notify_compensation()
            return
        log.info("启动补偿：发现 %s 条「已确认下完但未扫描」的记录，开始补扫",
                 len(pending))
        self._maybe_scan_completed({})
        # 放在后面：补扫可能刚发起扫描，回调须等这趟结束
        self._notify_compensation()

    def _notify_compensation(self) -> None:
        """通知「启动补偿这一趟结束了」（回调由 QmlApp 注入，容错处理）。"""
        if self._compensation_hook is None:
            return
        try:
            self._compensation_hook()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("启动补偿后的回调失败：%s", e)

    @Slot()
    def _auto_refresh_torrents(self) -> None:
        """后台 30 秒定时器入口：先用缓存补扫，没有在途任务就不碰 qBittorrent。

        手动路径（订阅页 / 下载面板）仍直接调 `refreshTorrents`。
        """
        # 先用上次拿到的任务列表补扫，不发请求：有些记录只需重试扫描
        self._maybe_scan_completed(self._torrents)

        # 先判 _qb 再判在途任务：未配 qB 时也要进来重试补扫
        if self._qb is None:
            return
        if not self._has_inflight_downloads():
            return
        self.refreshTorrents()

    def _has_inflight_downloads(self) -> bool:
        """有没有已交给 qBittorrent、但结论未落定的记录（pushed/downloading 且未扫描）。"""
        try:
            records = self._db.list_downloads()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取下载记录失败（仍去查 qBittorrent）：%s", e)
            return True
        return any(r.status in ("pushed", "downloading") and not r.scanned_at
                   for r in records)

    @Slot()
    def refreshTorrents(self) -> None:
        """异步拉一次 qBittorrent 任务列表；同一时刻只跑一个 worker。"""
        w = self._torrent_worker
        if w is not None and w.isRunning():
            return
        w = _TorrentStatusWorker(self._qb)
        w.done.connect(self._on_torrents)
        # 引用留到 finished 才摘（见 utils/qt_thread.py）
        w.finished.connect(lambda: retire_worker(self, "_torrent_worker", w))
        self._torrent_worker = w
        w.start()

    # 进度变化判定精度（百分点）：progress 是浮点，精确比较会让"变化才通知"失效。
    _PROGRESS_EPS = 0.01

    def _on_torrents(self, torrents: dict, error: str) -> None:
        """更新任务缓存，有实质变化才通知界面。"""
        # 这里不摘 _torrent_worker：done 时线程还在跑，收尾交给 retire_worker
        new = torrents or {}
        # 只在实质变化时通知 QML（进度差 ≥ 1 个百分点、状态或任务数变化），避免每 5 秒重建列表
        changed = len(new) != len(self._torrents)
        if not changed:
            for h, info in new.items():
                old = self._torrents.get(h)
                if old is None:
                    changed = True
                    break
                if old.get("state") != info.get("state"):
                    changed = True
                    break
                try:
                    if abs(float(old.get("progress") or 0.0)
                           - float(info.get("progress") or 0.0)) >= self._PROGRESS_EPS:
                        changed = True
                        break
                except (TypeError, ValueError):
                    changed = True
                    break
        self._torrents = new
        # 扫描判定放在"是否有变化"之前，重复触发由 _scan_triggered 兜住
        self._maybe_scan_completed(new)
        if not changed:
            return
        self._downloads_dirty = True
        self.downloadsChanged.emit()

    def _maybe_scan_completed(self, torrents: dict) -> None:
        """发现下完的任务 → 请求扫描对应条目。

        有 qB 任务时以 progress≥1 且非 moving 为准；否则仅认库里已落成 done 的记录。
        去重依赖库里的 scanned_at 与内存中的 _scan_triggered / _scan_skipped。
        """
        # 没有 qB 任务列表也要继续：启动补偿拿空列表进来
        try:
            records = self._db.list_downloads()
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取下载记录失败（跳过自动扫描）：%s", e)
            return
        if not records:
            return

        # 订阅表按需取一次，避免逐条查库
        sources = None
        # 本轮已发过扫描的条目，同一条目只发一次
        seen_sids: set[int] = set()

        for rec in records:
            # 已扫过或本会话已处理则跳过（scanned_at 写库异步，需内存闸门）
            if (rec.scanned_at or rec.id in self._scan_triggered
                    or rec.id in self._scan_skipped):
                continue

            # 判断是否下完：有 qB 任务按真实进度，否则只认库里 done
            info = _match_torrent(rec.torrent_title or "", torrents,
                                  int(rec.subject_id or 0))
            if info is not None:
                try:
                    progress = float(info.get("progress") or 0.0)
                except (TypeError, ValueError):
                    continue
                # progress=1 但 state=moving 时文件还在移动，扫描会读到不完整目录
                if progress < 1.0:
                    continue
                if str(info.get("state") or "").lower() == "moving":
                    continue
                finished = True
            else:
                # 无 qB 任务时只认库里 done，避免扫到一半就标成已处理
                finished = (rec.status == "done")
            if not finished:
                continue

            # 确认下完就落库成 done：它是"不用再盯"的持久结论，也是下次启动补偿的依据。
            # 只在变化时写库，本方法每 5 秒调用一次。
            if rec.status != "done":
                try:
                    self._db.update_download_status(int(rec.id), "done")
                except Exception as e:      # pragma: no cover - 防御性
                    log.warning("标记下载记录 #%s 已完成失败：%s", rec.id, e)

            if sources is None:
                try:
                    sources = {s.id: s for s in self._db.list_rss_sources()}
                except Exception as e:      # pragma: no cover - 防御性
                    log.warning("读取订阅源失败（本轮暂不重解析陈旧指向）：%s", e)
                    return
            src = sources.get(int(rec.source_id or 0))

            try:
                sid = self._resolve_subject_id(rec, src)
            except Exception as e:          # pragma: no cover - 防御性
                # 读库失败是暂时的：不记 _scan_skipped，下一轮再来
                log.warning("重解析记录 #%s 的条目失败（本轮跳过）：%s",
                            rec.id, e)
                continue

            if not sid:
                if not _ever_bound(rec, src):
                    # 订阅从未绑定过条目：照旧标记为已处理
                    self._scan_triggered.add(int(rec.id))
                    self._mark_scanned(int(rec.id))
                    continue
                # 曾绑定但解析不出：只记会话级跳过，不写 scanned_at，留给重新绑定后补扫
                self._scan_skipped.add(int(rec.id))
                self._note_unresolved(int(rec.source_id or 0))
                log.warning(
                    "下载 #%s 已完成，但解析不出对应条目（subject_id=%s，"
                    "订阅 #%s 的绑定条目可能已被删除）—— 本轮跳过；"
                    "重新绑定该订阅后会自动补扫：%s",
                    rec.id, rec.subject_id, rec.source_id,
                    (rec.torrent_title or "")[:60])
                continue

            if sid != int(rec.subject_id or 0):
                # 指向已变：顺手修正记录
                try:
                    if self._db.set_download_records_subject([int(rec.id)], sid):
                        log.info("修正下载记录 #%s 的条目指向：%s → %s",
                                 rec.id, rec.subject_id, sid)
                except Exception as e:      # pragma: no cover - 防御性
                    log.warning("修正记录 #%s 的条目指向失败：%s", rec.id, e)

            if sid in seen_sids:
                # 该条目的扫描本轮已发过，直接记账
                self._scan_triggered.add(int(rec.id))
                self._mark_scanned(int(rec.id))
                continue

            gate = self._scan_subject_ok(sid)
            if gate == _SCAN_BUSY:
                # 扫描器正忙：用 debug 避免刷屏，下一轮重试
                log.debug("扫描器忙，推迟「下载完自动扫描」记录 #%s → subject_id=%s",
                          rec.id, sid)
                continue
            if gate == _SCAN_GONE:
                # 条目在两次读库之间被删，永久跳过
                self._scan_skipped.add(int(rec.id))
                self._note_unresolved(int(rec.source_id or 0))
                log.warning("「下载完自动扫描」：条目 #%s 已不存在，跳过记录 #%s",
                            sid, rec.id)
                continue

            seen_sids.add(sid)
            self._scan_triggered.add(int(rec.id))
            log.info("下载已完成，请求扫描条目以入媒体库：记录 #%s → subject_id=%s（%s）",
                     rec.id, sid, (rec.torrent_title or "")[:60])
            self.scanRequested.emit(sid)
            self._mark_scanned(int(rec.id))

    def _scan_subject_ok(self, subject_id: int) -> str:
        """这次能否发起扫描（_SCAN_OK / _SCAN_BUSY / _SCAN_GONE）。

        三态用于区分暂时失败（重试）与永久失败（跳过），标记 scanned_at 前必须先判。
        """
        if self._scan_busy is not None and self._scan_busy():
            return _SCAN_BUSY
        try:
            if self._db.get_subject(int(subject_id)) is None:
                return _SCAN_GONE
        except Exception as e:          # pragma: no cover - 防御性
            # 读库失败是暂时的，不能当成条目不存在
            log.warning("读取条目 %s 失败（本轮跳过自动扫描）：%s", subject_id, e)
            return _SCAN_BUSY
        return _SCAN_OK

    def _resolve_subject_id(self, rec, source) -> int:
        """把下载记录解析成当前还活着的本地条目 id（0 = 解析不出）。

        逐级验活：记录 subject_id → 订阅 local_subject_id → save_subject_id →
        bangumi_id 反查 → 目录匹配。读库异常向上抛，由调用方区分暂时与永久。
        """
        sid = int(rec.subject_id or 0)
        if sid and self._db.get_subject(sid) is not None:
            return sid
        if source is None:
            return 0
        for cand in (getattr(source, "local_subject_id", None),
                     getattr(source, "save_subject_id", None)):
            cid = int(cand or 0)
            if cid and self._db.get_subject(cid) is not None:
                return cid
        bgm = int(getattr(source, "bangumi_id", 0) or 0)
        if bgm:
            lid = self._db.find_subject_by_bangumi_id(bgm)
            if lid and self._db.get_subject(int(lid)) is not None:
                return int(lid)
        return self._match_subject_by_folder(rec, source)

    def _match_subject_by_folder(self, rec, source) -> int:
        """末级兜底：按目录认下载记录属于哪个条目（0 = 认不出）。

        先按本地已有同集（集号 + 发布名相似度）反查；再按订阅名推算目录并
        要求 find_subject_by_folder 唯一命中，命中多个放弃。
        """
        title = rec.torrent_title or ""
        ep = _ep_of(title)
        if ep > 0 and title:
            try:
                rows = self._db.list_episodes_by_index(ep)
            except Exception as e:      # pragma: no cover - 防御性
                log.warning("按本地已有集反查条目失败（记录 #%s）：%s", rec.id, e)
                rows = []
            # 集号相同还需发布名相似（对称口径 _release_similar）
            owner, best = 0, 0.0
            for subj_id, path in rows:
                score = _release_similar(title, Path(path).name)
                if score > best:
                    owner, best = int(subj_id), score
            if owner and best >= _FOLDER_MATCH_MIN:
                log.info("记录 #%s 按「本地已有同一集」归属到条目 #%s"
                         "（发布名相似度 %.2f）", rec.id, owner, best)
                return owner
            log.debug("记录 #%s 的同集候选里没有够像的（最高 %.2f），改用目录推算",
                      rec.id, best)

        folder = self._guess_folder_of_source(source)
        if not folder:
            return 0
        try:
            subj = self._db.find_subject_by_folder(folder)
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("按目录 %s 反查条目失败：%s", folder, e)
            return 0
        if subj is None:
            return 0
        # 目录不唯一则放弃，避免把集归到别的条目
        same = self._db.count_subjects_by_folder(folder)
        if same > 1:
            log.warning("订阅名推算出的目录 %s 对应 %s 个条目，不敢认（记录 #%s）",
                        folder, same, rec.id)
            return 0
        log.info("记录 #%s 按目录 %s 归属到条目 #%s", rec.id, folder, subj.id)
        return int(subj.id)

    def _guess_folder_of_source(self, source) -> str:
        """按订阅名推算保存目录（不存在或算不出返回空串）。"""
        if source is None or not self._config:
            return ""
        try:
            from app.core.rss_matcher import (
                _safe_dir_name, _season_dir_name, _split_series_season,
            )

            raw = _safe_dir_name(source.name or "")
            if not raw:
                return ""
            roots = [p.strip() for p in
                     (self._config.get("general", "library_path", "") or "").split(";")
                     if p.strip()]
            if not roots:
                return ""
            root = Path(roots[0])
            series, season = _split_series_season(raw)
            series = _safe_dir_name(series)
            if series:
                if not season:
                    season = _season_dir_name(raw, series)
                target = root / series / _safe_dir_name(season)
            else:
                target = root / raw
            return str(target) if target.is_dir() else ""
        except Exception as e:          # pragma: no cover - 防御性
            log.debug("按订阅名推算目录失败：%s", e)
            return ""

    def _note_unresolved(self, source_id: int) -> None:
        """记一笔"这条记录解析不出条目"，供订阅页提示用户重新绑定。"""
        self._unresolved[int(source_id or 0)] = \
            self._unresolved.get(int(source_id or 0), 0) + 1
        self.unresolvedChanged.emit()

    def _clear_unresolved(self, source_id: int) -> None:
        """绑定变化后作废该订阅的"解析不出"计数（下一轮自然会重试）。"""
        sid = int(source_id or 0)
        if self._unresolved.pop(sid, None) is not None:
            self.unresolvedChanged.emit()

    def _mark_scanned(self, record_id: int) -> None:
        """把"已扫过"写进下载记录（失败只记日志，不影响扫描本身）。"""
        try:
            self._db.mark_download_scanned(int(record_id))
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("标记下载记录 #%s 已扫描失败：%s", record_id, e)



    @Slot(int, int, result="QVariantMap")
    def savePathPreview(self, source_id: int, subject_id: int) -> dict:
        """算一遍「会下到哪」但不建目录；subject_id=0 用订阅自身绑定的条目。"""
        try:
            src = next((s for s in self._db.list_rss_sources()
                        if s.id == int(source_id)), None)
            if src is None:
                return {"path": "", "note": "", "exists": False}
            if subject_id > 0:
                # 用户改选了别的条目：临时用它算，不落库
                src = _with_save_subject(src, int(subject_id))
            matcher = RssMatcher(self._db, None, self._config)
            path, note, exists = matcher.plan_save_path(src)
            return {"path": path, "note": note, "exists": bool(exists)}
        except Exception as e:          # pragma: no cover - 防御性
            log.exception("推算保存路径失败 source=%s subject=%s: %s",
                          source_id, subject_id, e)
            return {"path": "", "note": "", "exists": False}

    @Slot(int, result="QVariantMap")
    def downloadStats(self, source_id: int) -> dict:
        """单个订阅的下载统计（失败/完成计数）。"""
        try:
            stats = self._db.count_downloads_by_status(source_id)
        except Exception as e:
            log.exception("统计下载失败: %s", e)
            return {}
        return {k: int(v) for k, v in stats.items()}

    # ---------- 提示 ----------
    @Slot(result="QVariantList")
    def ruleOptions(self) -> list[dict]:
        """判新规则选项（QML 的下拉框用）。"""
        return [
            {"value": RULE_NEW_ONLY, "label": "只下新集（本地没有的）"},
            {"value": RULE_ALL, "label": "全部下载"},
        ]

    # ---------- 从订阅源新建条目（「全部下载」场景）----------
    @Slot(str, result=bool)
    def suggestSubjectName(self, url: str) -> bool:
        """抓一次订阅源推断动漫名，经 `titleSuggested` 回传；返回是否已开始。"""
        url = (url or "").strip()
        if not url:
            log.warning("「获取名称」失败：订阅地址为空")
            self.failed.emit("请先填写订阅地址")
            return False
        if not (url.startswith("http://") or url.startswith("https://")):
            hint = ""
            if "%" in url and "://" not in url:
                hint = "（看起来是地址被截断了：只有百分号编码部分、缺 https:// 开头）"
            log.warning("「获取名称」失败：地址不以 http(s):// 开头 —— %s%s",
                        url[:120], hint)
            self.failed.emit("订阅地址需以 http:// 或 https:// 开头" + hint)
            return False
        w = self._title_worker
        if w is not None and w.isRunning():
            log.info("「获取名称」忽略本次请求（上一次仍在抓取）：%s", url)
            self.message.emit("正在获取，请稍候…")
            return False

        proxy = self._config.get("bangumi", "proxy", "") if self._config else ""
        ua = self._config.get("bangumi", "user_agent",
                              "AnimeMarker/1.0") if self._config else "AnimeMarker/1.0"
        log.info("「获取名称」开始：%s", url)
        # 作废上一次预匹配，避免新地址没匹配时绑到上一部
        self._suggest_name = ""
        self._suggest_keywords = []
        self._suggest_subject = None
        # Bangumi 关闭时不做预匹配，获取名称本身不依赖 Bangumi
        can_match = self._can_match()
        api = self._api if can_match else None
        skip_reason = "" if can_match else "Bangumi 已关闭"
        score = self._config.getint("scanner", "accept_score", 60) if self._config else 60
        gap = self._config.getint("scanner", "accept_gap", 20) if self._config else 20
        # source_id 传 0：订阅还没入库
        w = _FeedTitleWorker(0, url, proxy=proxy, user_agent=ua,
                             api=api, accept_score=score, accept_gap=gap,
                             match_skip_reason=skip_reason)
        w.done.connect(self._on_title_suggested)
        # 引用留到 finished 才摘（见 utils/qt_thread.py）
        w.finished.connect(lambda: retire_worker(self, "_title_worker", w))
        self._title_worker = w
        w.start()
        self.message.emit("正在获取订阅源标题…")
        return True

    def _on_title_suggested(self, source_id: int, name: str, error: str,
                            url: str = "", keywords: Optional[list] = None,
                            preview: Optional[dict] = None) -> None:
        """「获取名称」收尾；`url` 是本次实际抓取的地址。

        不在这里摘 `_title_worker`：done 时线程还在跑，收尾交给 retire_worker。
        """
        if error:
            log.warning("「获取名称」失败：%s —— %s", url or "(未知地址)", error)
            self.failed.emit(error)
            return
        if not name:
            # 抓到了但清洗后为空：不算错误，但必须记日志区分于抓取失败
            log.warning("「获取名称」抓取成功但未能推断出名字"
                        "（标题清洗后为空）：%s", url or "(未知地址)")
            self.message.emit("没能从订阅源推断出名称，请手动填写")
            return
        log.info("「获取名称」成功：%s → 候选 %s", url or "(未知地址)",
                 list(keywords or [name]))
        self._on_title_ready(int(source_id), name, list(keywords or []),
                             dict(preview or {}))

    def _on_title_ready(self, source_id: int, name: str, keywords: list,
                        preview: dict) -> None:
        """缓存名字与预匹配结果并通知界面。

        匹配成功时输入框填 Bangumi 中文名；结果供 `createSubjectFromSource` 复用。
        """
        subj = preview.get("subject") or None
        display = name
        if subj is not None:
            display = (subj.get("name_cn") or subj.get("name") or name).strip() or name

        # 输入框里的名字排最前，其余候选跟着
        cands = [c for c in keywords if c and c != display]
        if display:
            cands.insert(0, display)

        self._suggest_name = display
        self._suggest_keywords = cands
        self._suggest_subject = subj

        self.titleSuggested.emit(int(source_id), display)

        # 状态栏也带原名：弹窗未打开时这是唯一能看出认成哪部的地方
        msg = f"已获取名称：{display}"
        if subj is not None:
            origin = (subj.get("name") or "").strip()
            if origin and origin != display:
                msg += f"（原名：{origin}）"
        self.message.emit(msg)
        self.matchPreviewed.emit(subj is not None,
                                 self._preview_text(preview, display))

    @staticmethod
    def _preview_parts(subj: dict, display: str) -> list[str]:
        """预匹配回显细节：原名 / 别名个数 / 集数。"""
        parts: list[str] = []
        origin = (subj.get("name") or "").strip()
        if origin and origin != display:
            parts.append(f"原名：{origin}")
        count = len(extract_aliases(subj))
        if count:
            parts.append(f"别名 {count} 个")
        eps = subj.get("total_episodes") or subj.get("eps_count") or 0
        if eps:
            parts.append(f"{int(eps)} 集")
        return parts

    def _preview_text(self, preview: dict, display: str) -> str:
        """预匹配结果的一句话回显（弹窗里那行小字）。"""
        subj = preview.get("subject") or None
        if subj is not None:
            tail = "、".join(self._preview_parts(subj, display))
            return (f"匹配到「{display}」" + (f"（{tail}）" if tail else "")
                    + "；点「新建并绑定」就会用它")
        if preview.get("skipped"):
            reason = preview.get("skip_reason") or "Bangumi 已关闭"
            return f"{reason}，跳过预匹配（不影响新建条目）"
        if preview.get("network_failed"):
            return (f"预匹配失败：{preview.get('network_error') or '网络不通'}"
                    "；名字已填入，可手动改")
        reason = preview.get("reason") or ""
        return ("没能匹配到 Bangumi 条目"
                + (f"（{reason}）" if reason else "")
                + "，将按本地条目新建")

    @Slot(int, str, bool, result=bool)
    def createSubjectFromSource(self, source_id: int, name: str,
                                match: bool = True) -> bool:
        """用给定名字新建本地条目并绑定到该订阅。

        仅当名字与「获取」时一致才复用预匹配结果；返回 True 表示已开始（异步）。
        """
        name = (name or "").strip()
        if not name:
            self.failed.emit("条目名不能为空")
            return False
        if source_id <= 0:
            self.failed.emit("请先保存订阅源，再新建条目")
            return False
        can_match = bool(self._api is not None and self._can_match())
        do_match = bool(match) and can_match
        if match and not can_match:
            # 说清楚为什么不匹配
            reason = ("Bangumi 已关闭" if not self._can_match()
                      else "Bangumi 客户端未就绪")
            self.message.emit(f"{reason}，跳过 Bangumi 匹配，仅新建本地条目")

        score = self._config.getint("scanner", "accept_score", 60) if self._config else 60
        gap = self._config.getint("scanner", "accept_gap", 20) if self._config else 20
        # 用户改过名字就重新搜，避免改了名仍绑到原来那一部
        reuse = bool(name) and name == self._suggest_name
        confirmed = self._suggest_subject if (do_match and reuse) else None
        keywords = list(self._suggest_keywords) if reuse else []
        if confirmed is not None:
            log.info("「新建并绑定」沿用「获取」时的预匹配（不再搜第二次）：%s", name)
        w = _CreateSubjectWorker(self._db, self._api, source_id, name,
                                 do_match=do_match,
                                 accept_score=score, accept_gap=gap,
                                 keywords=keywords, pre_matched=confirmed)
        self._create_workers.append(w)
        # 先接「行已落库」：立刻绑定 + 刷新缓存，不等封面下载
        w.inserted.connect(self._on_subject_inserted)
        w.done.connect(self._on_subject_created)
        w.finished.connect(lambda: self._drop_create_worker(w))
        w.start()
        # 只用一次，避免下次复用上一部的预匹配
        self._suggest_name = ""
        self._suggest_keywords = []
        self._suggest_subject = None
        return True

    def _can_match(self) -> bool:
        """能否走 Bangumi 匹配（总开关开启即可，公开接口不需要 Token）。"""
        if self._config is None:
            return False
        return self._config.getbool("bangumi", "enabled", True)

    def _drop_create_worker(self, w: "_CreateSubjectWorker") -> None:
        """线程结束后移除引用并回收。"""
        try:
            self._create_workers.remove(w)
        except ValueError:
            pass
        w.deleteLater()

    def _on_subject_inserted(self, source_id: int, subject_id: int) -> None:
        """条目行刚落库：立刻绑定并通知媒体库刷新（不等封面等网络请求）。"""
        self.linkSubject(int(source_id), int(subject_id))
        subj = self._db.get_subject(int(subject_id))
        label = ((subj.name_cn or subj.name) if subj else "") or ""
        # 媒体库缓存也要立刻失效，下载器弹窗按 id 回填名字
        self.subjectCreated.emit(int(subject_id), label)

    def _on_subject_created(self, source_id: int, subject_id: int,
                            error: str) -> None:
        """处理新建结果：必要时补绑、提示并刷新列表。"""
        if error:
            self.failed.emit(error)
            return
        # 通常已在 _on_subject_inserted 绑定；这里只在未绑上时补一次
        cur = self._find_source(int(source_id))
        if int(getattr(cur, "local_subject_id", 0) or 0) != int(subject_id):
            self.linkSubject(int(source_id), int(subject_id))
        subj = self._db.get_subject(int(subject_id))
        label = (subj.name_cn or subj.name) if subj else ""
        if subj is not None and not subj.bangumi_id:
            self.message.emit(f"已新建并绑定条目「{label}」（未匹配 Bangumi）")
        else:
            self.message.emit(f"已新建并绑定条目「{label}」"
                              + self._created_detail(subj, label))

        # 通知订阅列表与媒体库刷新
        self.reload()
        self.subjectCreated.emit(int(subject_id), label)

    @staticmethod
    def _created_detail(subj, label: str) -> str:
        """新建成功后的补充说明（原名 / 别名个数 / 集数）。"""
        if subj is None or not subj.bangumi_id:
            return ""
        aliases = Database.aliases_from_text(getattr(subj, "aliases", "") or "")
        parts: list[str] = []
        name = (subj.name or "").strip()
        if name and name != (label or "").strip():
            parts.append(f"原名：{name}")
        if aliases:
            parts.append(f"别名 {len(aliases)} 个")
        if subj.total_eps:
            parts.append(f"{int(subj.total_eps)} 集")
        return f"（{'，'.join(parts)}）" if parts else ""

    def waitWorkers(self, ms: int = 3000) -> None:
        """退出时等待进行中的网络线程（QmlApp.shutdown 调用）。"""
        for w in [self._title_worker, self._torrent_worker,
                  self._preview_worker, *self._create_workers]:
            if w is not None and w.isRunning():
                log.info("等待订阅相关线程结束…")
                w.wait(ms)
