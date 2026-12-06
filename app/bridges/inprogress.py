"""Bangumi 收藏列表桥接。

职责：从 Bangumi 拉取「当前用户 · **全部收藏状态**」收藏，写入
`inprogress_cache`，然后通知 `LibraryBridge` 刷新（QML 侧读 `library.inProgress`）。

> 一次拉全部状态（**不传 `type`**，见 `BangumiClient.get_user_collections`），
> 但消费方口径各不相同：
> **在看页只读「在看」**（`library.inProgress` → `collect_type=3`），
> **动态页的候选是全部状态**（逐集记录主要产生于追番期间，但看过/搁置的
> 条目同样可能有逐集标记）。

> **命名说明**：表名、Property 名都还叫 `inprogress*`，
> 但**语义已改为「看过」**。之所以不改名，是因为要动 `inprogress_cache` 表、
> `library.inProgress`、`InProgressPage` 一整条链路，收益仅是"名字更好看"，
> 而风险是漏改某处导致静默失效。这里用注释显式记录，避免后人误判。

设计要点：
1. **网络走 QThread**：拉取可能耗时数秒（分页 + 代理），不能阻塞 UI。
2. **离线降级**：拉到数据就整体替换缓存；失败则保留旧缓存，
   只把错误通过 `failed` 信号告诉状态栏 —— 断网时页面仍有内容可看。
3. **用户名解析**：优先用 Token 调 `/v0/me` 拿 `username`
   （注意**不是昵称**，详见 `resolveUsername()` 的说明）。
4. **本地关联**：只按 `bangumi_id` 查本地条目，不做模糊匹配 ——
   关联结果用于「跳详情」按钮，宁可没有也不要指错。
5. **集级记录增量同步**：一部的逐集记录只在"没同步过 / 收藏变过 /
   在看 / 超期"时才重新请求，判据集中在 `sync_candidates()`（纯函数）。
   详见该函数与 `_EpisodeWorker` 的说明。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Optional

import requests
from requests.adapters import HTTPAdapter
from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from app.core.bangumi_api import (
    COLLECT_TYPE_DOING, COLLECT_TYPE_DONE, COLLECT_TYPE_DROPPED,
    COLLECT_TYPE_ON_HOLD, COLLECT_TYPE_WISH, BangumiAuthError, BangumiClient,
    BangumiError, BangumiNotFound,
)
from app.core.config import Config
from app.core.database import Database, EpSyncState
from app.utils.qt_thread import NamedThread

log = logging.getLogger(__name__)

# 收藏分页上限。 —— 触顶会在尾部静默
# 截断（`iter_user_collections` 会记 warning）。避免异常账号把内存打爆。
MAX_ITEMS = 2000

# 收藏状态的中文名（只用于日志）。枚举取值见 bangumi_api 的 COLLECT_TYPE_*。
_COLLECT_TYPE_NAMES = {
    COLLECT_TYPE_WISH: "想看",
    COLLECT_TYPE_DONE: "看过",
    COLLECT_TYPE_DOING: "在看",
    COLLECT_TYPE_ON_HOLD: "搁置",
    COLLECT_TYPE_DROPPED: "抛弃",
}

#: 自动补传的网络失败退避档位（最后一档封顶）。
#:
#: 与「集标题补全」（`bridges/refill.py` 的 `RETRY_DELAYS_MS`）同一口径 ——
#: 都是"软件一直开着、稍后代理恢复也能自愈"，成功一批就归零。
AUTO_UPLOAD_RETRY_MS = (2 * 60_000, 5 * 60_000, 10 * 60_000,
                        20 * 60_000, 30 * 60_000)
#: 上一批上传还在跑时，自动补传推迟多久再看一次
AUTO_UPLOAD_BUSY_MS = 30_000


def _collection_time(item: dict) -> str:
    """取条目的「Bangumi 收藏修改时间」（ISO 串），缺失时回落到缓存写入时间。

    两个键的来历见 `Database.replace_inprogress_cache`：
    `collection_updated_at` 逐条不同（真正决定"最近看的是哪几部"），
    `updated_at` 是本次拉取时刻（整批相同，只能当兜底）。

    **只用于排序与时间兜底，绝不可用于同步水位比较** —— 兜底值每次都变，
    会让该部每次刷新都重拉。水位比较用 `sync_key()`。
    """
    return item.get("collection_updated_at") or item.get("updated_at") or ""


def _iso_from_epoch(ts) -> str:
    """Unix 秒 → 本地时区 ISO 串；非法值返回空串。

    注意：集级接口 `/v0/users/-/collections/{sid}/episodes` 的 `updated_at`
    与收藏列表接口的 **ISO 串不同**，它是 **Unix 秒整数**。
    """
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).astimezone().isoformat(
            timespec="seconds")
    except (ValueError, OSError, OverflowError, TypeError):
        return ""


# ---- 集级记录的增量同步判定（纯函数，无 DB、无网络）----
#
# 这两个函数是整个增量逻辑的**唯一判据**，刻意写成模块级纯函数：
# 它们能脱离网络和数据库直接验（见 技术文档 的验证章节），
# 也是"某部为什么每次刷新都重拉"这类问题的第一现场。

def _field(item, name: str, default=None):
    """兼容两种行形态取值：缓存行是 dataclass（`InProgressItem`），
    拉取阶段的候选项是 dict（`_FetchWorker` 产出的）。

    纯函数要能被两边复用，又要在测试里能直接喂 dict，所以这里统一入口。
    """
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def sync_key(item) -> tuple[str, int]:
    """水位比较键：**(原始 collection_updated_at, ep_status)**。

    用 `item` 里的原始字段，**不要走 `_collection_time()`** —— 那个函数在
    字段缺失时会回落到"本次拉取时刻"，那个值每次都变，会让该部被判成
    "收藏变了"从而每次刷新都重拉。
    """
    return (_field(item, "collection_updated_at") or "",
            int(_field(item, "ep_status") or 0))


# 超期兜底的期限（天）。见 `sync_candidates` 的说明。
RESYNC_AFTER_DAYS = 30


def sync_candidates(
    collections: list[dict],
    state: dict[int, EpSyncState],
    now: Optional[datetime] = None,
) -> list[tuple[dict, str]]:
    """挑出**需要重新拉取集级记录**的条目，返回 `[(条目, 原因)]`。

    判定规则（合取的第一项 + 后面任一成立）：

        无水位行                         → "首次"
        水位.collection_updated_at 变了   → "收藏时间变"
        水位.ep_status 变了               → "ep_status 变"
        当前是「在看」                    → "在看"
        水位.synced_at 超过 30 天          → "超期"

    设计取舍：

    1. **「在看」永远重拉**：增量依赖"标了集 → 收藏行会变"这个假设。
       在看番通常只有十几部，全部重拉的成本可忽略，换来"最新动态一定不漏"。
       这是整套设计里**唯一的兜底假设**。
    2. **故意没有"该部在 watched_episodes 里一行都没有 → 重拉"这条**：
       对"请求成功但确实没有逐集标记"的条目（只标了整部状态、剧场版）
       它会**每次刷新都重拉**，形成死循环。正确做法是"成功就写水位"
       （含 0 行，那是终态答案），失败不写 → 下次自然重试。
    3. **没有用 `ep_status > 0` 当门槛**： `ep_status` 与逐集记录条数
       **不是一回事**，它只省十几个请求，却引入一个不可证伪的假设。
    4. **30 天超期兜底**：覆盖"看过/搁置的番事后补标了几集、而 Bangumi
       没动整部收藏行"这种漏网情形。150 部摊到每天约 5 个请求。
    """
    now = now or datetime.now().astimezone()
    out: list[tuple[dict, str]] = []
    for item in collections:
        bid = int(_field(item, "bangumi_id") or 0)
        if not bid or not _field(item, "name"):
            # 没有 bangumi_id 的残行无法请求，跳过（日志由调用方汇总）
            continue
        cur = sync_key(item)
        st = state.get(bid)
        if st is None:
            out.append((item, "首次"))
            continue
        if st.collection_updated_at != cur[0]:
            out.append((item, "收藏时间变"))
            continue
        if int(st.ep_status or 0) != cur[1]:
            out.append((item, "ep_status 变"))
            continue
        if int(_field(item, "collect_type") or 0) == COLLECT_TYPE_DOING:
            out.append((item, "在看"))
            continue
        synced_at = _parse_iso(st.synced_at)
        if synced_at is None:
            out.append((item, "超期"))      # 水位时间不可解析 → 当作超期
            continue
        if (now - synced_at).days >= RESYNC_AFTER_DAYS:
            out.append((item, "超期"))
    return out


def _parse_iso(value: str) -> Optional[datetime]:
    """ISO 串 → datetime（带时区）；空值/非法返回 None。

    项目里的时间串一律是 `_now()` / `isoformat()` 写出的带偏移格式，
    但老库里可能有裸格式，故 `fromisoformat` 失败时补一次"按本地时区解释"。
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


class _FetchWorker(NamedThread):
    """后台拉取收藏列表（**动画 · 看过 + 在看**，见 run() 里的说明）。

    两类都拉的原因：动态页的逐集记录主要产生于追番期间，只收「看过」
    会把最新记录全过滤掉。收藏页则只读「看过」（type=2）。
    """

    finished_items = Signal(object, str)   # (list[dict], error_message)

    def __init__(
        self,
        api: BangumiClient,
        username: str,
        max_items: int = MAX_ITEMS,
    ) -> None:
        super().__init__()
        self.api = api
        self.username = username
        self.max_items = max_items

    def run(self) -> None:
        try:
            # ---- 解析 username（不是昵称！）----
            #
            # 策略是：**只要 Token 可用就优先自动解析**，配置里那一栏
            # 仅作兜底（Token 无效时的离线场景）。这样用户填了昵称也不会出错。
            username = ""
            me = self.api.get_me()
            if me:
                username = (me.get("username") or "").strip()
                if username:
                    log.info("已从 Token 解析 username：%s（昵称 %s）",
                             username, me.get("nickname") or "-")

            if not username:
                # Token 解析失败 → 用配置里的值兜底
                username = (self.username or "").strip()
                if username:
                    # 失败原因见上一条日志（`get_me` 会分类：401/403 才是 Token 问题，
                    # 5xx / 连接失败与 Token 无关）。这里不重复猜测原因 ——
                    # 「填 username 而非昵称」那条提醒已经由 404 分支负责。
                    log.warning(
                        "未能用 Token 解析 username，改用配置值：%r（原因见上一条日志）",
                        username)

            if not username:
                self.finished_items.emit(
                    [], "无法确定 Bangumi 用户名，请检查 Token 是否有效")
                return

            # **一次拉全部收藏状态**（subject_type=2 动画 + 不传 type）。
            #
            # 为什么不再分开拉「看过」+「在看」：`collect_type=None` 时
            # 请求里没有 `type` 参数，官方 API 的语义就是"全部状态"
            # （想看/在看/看过/搁置/抛弃），一次分页拿全 —— 比原来两次
            # 调用少一半请求，而且不会再漏掉搁置/抛弃的条目（它们同样可能
            # 有逐集标记，动态页要用）。
            #
            # 两个消费方口径不同，都靠 `collect_type` 列区分：
            # 在看页只读 3（见 LibraryBridge._load_inprogress），
            # 动态页的候选是全部（再按 sync_candidates 决定拉哪几部）。
            raw = self.api.iter_user_collections(
                username,
                collect_type=None,
                max_items=self.max_items,
            )
            items = [self._to_cache_item(r) for r in raw]
            # 按状态分组记一条日志 —— 这是"覆盖全部状态"唯一可观测的证据，
            # 出问题时（比如某种状态全丢了）一眼能看出来
            dist: dict[int, int] = {}
            for it in items:
                dist[int(it.get("collect_type") or 0)] = \
                    dist.get(int(it.get("collect_type") or 0), 0) + 1
            log.info("已拉取收藏 %s 条，按状态分布：%s", len(items),
                     " ".join(f"{_COLLECT_TYPE_NAMES.get(k, k)}={v}"
                              for k, v in sorted(dist.items())))

            self.finished_items.emit(items, "")
        except BangumiAuthError as e:
            # `e` 里已经是给用户看的那句（「Token 已过期或无效（请到设置页…）」），
            # 直接用它 —— 前面再缀一句「Token 权限不足」只会变成
            # 「Token 权限不足：Token 已过期…」这种叠词（读接口在 Token 过期时同样 401）
            log.warning("拉取收藏列表失败（Token 已过期或无效）: %s", e)
            self.finished_items.emit([], str(e))
        except BangumiError as e:
            # 404 在这里几乎总是"用户名填成了昵称"，给出可操作的提示
            msg = str(e)
            if "404" in msg:
                log.warning("拉取收藏列表 404（通常是 username 填成了昵称）: %s", e)
                self.finished_items.emit(
                    [], "用户不存在：请确认「用户 ID」填的是 username（数字 ID）"
                        "而非昵称，或清空该栏让程序自动从 Token 解析")
                return
            log.warning("拉取收藏列表失败: %s", e)
            self.finished_items.emit([], msg)
        except Exception:
            log.exception("拉取收藏列表异常")
            self.finished_items.emit([], "拉取失败（详见日志）")

    @staticmethod
    def _to_cache_item(raw: dict) -> dict:
        """把 Bangumi collection 条目转成 `replace_inprogress_cache` 的入参。

        **`collect_type` 只能来自响应里的 `type` 字段**。以前这里有个
        「调用方请求的那一类」兜底（请求看过就按看过算），现在一次请求
        拿全部状态，没有"请求的那一类"可退了 —— 缺字段时只能按
        COLLECT_TYPE_DONE 兜底**并记一条 warning**（会把在看误标成看过，
        直接影响在看页的过滤，所以必须留痕）。

        Bangumi 的返回结构（/v0/users/{u}/collections）：
            { "subject_id": 123, "subject": { "name": ..., "name_cn": ...,
              "images": {...}, "eps": 12 }, "type": 2, "ep_status": 11,
              "updated_at": "2026-09-11T09:35:04+08:00" }
        注意**没有** total_eps 顶层字段，集数在 `subject.eps`。

        `updated_at` 是**该收藏的最后修改时间**（ISO 串，逐条不同），
        必须原样带到 `collection_updated_at` 列 —— 它既决定"最近看的是
        哪几部"的排序，也是**增量同步的水位依据**（见 sync_key）。
        """
        subject = raw.get("subject") or {}
        images = subject.get("images") or {}
        # 封面优先 large，其次 common（与旧版一致）
        cover = images.get("large") or images.get("common") or images.get("medium") or ""

        # 总集数：subject.eps → total_episodes，**取不到就是 0（未知）**。
        eps = subject.get("eps") or subject.get("total_episodes") or 0
        ep_status = raw.get("ep_status") or 0

        raw_type = raw.get("type")
        if raw_type is None:
            # 见 docstring：一次拉全部状态后这里没有正确的兜底值
            log.warning("收藏条目 %s（%s）缺少 type 字段，按「看过」处理",
                        raw.get("subject_id"), subject.get("name_cn")
                        or subject.get("name"))

        return {
            "bangumi_id": raw.get("subject_id") or subject.get("id") or 0,
            "name": subject.get("name") or "",
            "name_cn": subject.get("name_cn") or "",
            "cover_url": cover,
            "ep_status": ep_status,
            "total_eps": eps,
            "collect_type": int(raw_type if raw_type is not None
                                else COLLECT_TYPE_DONE),
            # 收藏的最后修改时间（ISO 串）——排序与**增量水位**的依据
            "collection_updated_at": raw.get("updated_at") or "",
        }


class _EpisodeWorker(NamedThread):
    """并发拉取集级观看记录（F20）—— **全量同步 + 按批回传**。

    为什么需要并发：集级接口是**每部动漫一次请求**
    （`/v0/users/-/collections/{sid}/episodes`），串行拉 160 部要几十秒。
    线程池 8 并发。

    **为什么不再"凑够即停"**：`ep_timeline_count` 只管"动态页显示多少条"，
    而动态页要的是**完整历史** —— 早停会让排在后面的上百部（尤其是"看过"
    的番，它们按收藏时间排序时排在最近追的番后面）永远拉不到。

    **为什么按批发信号**：首次全量约 20 秒，只在结束时发一次会让动态页
    20 秒白屏。每批（BATCH 部）发一次 `synced`，主线程收一批写一批。

    **worker 不碰数据库**：只负责网络与解析，结果交给主线程写库 ——
    保持这条边界可以让 SQLite 始终只在主线程被访问，`Database._cursor()`
    的全局锁也就不必被跨线程争用。

    为什么不复用主 `_FetchWorker`：它负责"拉收藏列表"，这是"再拉每部的
    集级明细"，是两阶段任务。拆开还有一个好处 —— 第一阶段失败（列表拿不到）
    时不必进入第二阶段，省掉必然失败的请求。
    """

    finished_eps = Signal(object, str)    # (汇总 dict, error)
    synced = Signal(object)               # (list[单部结果 dict]，每批一次)
    progress = Signal(int, int)           # (已完成部数, 总部数)

    # 每批提交的部数 —— **只决定进度上报与落库的粒度**，不再影响"拉几部"
    # （以前由目标条数反推是为了早停；现在全量拉，批次与屏幕上的条数无关）。
    # 10 部 ≈ 1 秒一批，进度够细腻，写库也不会一次写太多。
    BATCH = 10

    # 兜底上限：防御异常账号（收藏上千部）把请求数与内存打爆。
    # 正常个人账号远低于此值。
    MAX_SUBJECTS = 500

    def __init__(
        self,
        api: BangumiClient,
        subjects: list[dict],   # [{bangumi_id, title, local_id, collection_time,
                                #   collection_updated_at, ep_status}]
        workers: int = 8,
    ) -> None:
        super().__init__()
        self.api = api
        self.subjects = subjects[:self.MAX_SUBJECTS]
        self.workers = max(1, min(workers, 16))
        # 实际请求了几部（供上层在状态栏里说明）
        self.fetched_subjects = 0

    def run(self) -> None:
        planned = len(self.subjects)
        final: dict[int, dict] = {}       # bangumi_id → 该部**最终**的结果
        if not self.subjects:
            self.finished_eps.emit(self._summary(final), "")
            return

        try:
            results = self._sync_batches(self.subjects, planned)
            final.update({r["bangumi_id"]: r for r in results})

            failed = [r for r in results if not r["ok"]]
            if failed:
                # 线程本地 Session 是 max_retries=0（项目惯例：整批失败由外层
                # 统一处理，不逐条重试），160 个请求下偶发失败几乎必然。
                # 补跑一轮能明显改善首次全量的完整率 —— 只补一次，不递归。
                retry_ids = {r["bangumi_id"] for r in failed}
                retry = [s for s in self.subjects
                         if int(s["bangumi_id"]) in retry_ids]
                log.info("集级同步：%s 部失败，补跑一轮", len(retry))
                results2 = self._sync_batches(retry, planned)
                final.update({r["bangumi_id"]: r for r in results2})
        except Exception:
            log.exception("集级观看记录同步异常")
            self.finished_eps.emit(self._summary(final),
                                   "同步集级记录失败（详见日志）")
            return

        summary = self._summary(final)
        msg = ""
        if summary["failed"] and not summary["synced"]:
            msg = "全部条目的集级记录都拉取失败（可能是网络或 Token 权限）"
        elif summary["failed"]:
            msg = (f"{summary['failed']} 部拉取失败（其余成功，"
                   "下次刷新会自动重试）")
        if summary["skipped"]:
            log.warning("有 %s 部返回了原始记录但没有任何可用的逐集记录"
                        "（未写库、未记水位，下次会重试）", summary["skipped"])
        if self.fetched_subjects >= self.MAX_SUBJECTS and planned >= self.MAX_SUBJECTS:
            log.warning("本次同步达到上限 %s 部，剩余条目下次刷新继续",
                        self.MAX_SUBJECTS)
        log.info("集级记录同步完成：成功 %s 部 / %s 条，跳过 %s 部，失败 %s 部",
                 summary["synced"], summary["rows"],
                 summary["skipped"], summary["failed"])
        self.finished_eps.emit(summary, msg)

    def _sync_batches(self, subjects: list[dict], planned: int) -> list[dict]:
        """按批并发拉取，**每批发一次 `synced`**，返回全部单部结果。

        分批提交而不是把所有部一次丢进线程池：这样每批结束就能落库一次，
        动态页在首次全量的 20 秒里能持续长出记录，而不是最后一起出现。
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # ---- 每个线程一个独立 Session ----
        #
        # `requests.Session` **不是线程安全的**。
        # 多线程共享同一个 Session 时，内部连接池会成为瓶颈。
        # 原因是共享 Session 的 `HTTPAdapter` 在多线程下会争用同一批连接，
        # 叠加本项目配置的 3 次重试与指数退避，耗时被放大 20 倍以上。
        #
        # 这里为每个线程建一个"精简版" Session：只复制认证与代理配置，
        # **不带重试适配器**（请求失败由上层统一重试/计数，不逐条重试）。
        local = threading.local()

        def session_for_thread():
            s = getattr(local, "session", None)
            if s is None:
                s = requests.Session()
                s.headers.update(dict(self.api.session.headers))
                if self.api.session.proxies:
                    s.proxies = dict(self.api.session.proxies)
                s.mount("https://", HTTPAdapter(max_retries=0))
                s.mount("http://", HTTPAdapter(max_retries=0))
                local.session = s
            return s

        results: list[dict] = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for start in range(0, len(subjects), self.BATCH):
                batch = subjects[start:start + self.BATCH]
                futures = [pool.submit(self._fetch_one, session_for_thread, s)
                           for s in batch]
                batch_out: list[dict] = []
                for fut in as_completed(futures):
                    try:
                        batch_out.append(fut.result())
                    except Exception:
                        # `_fetch_one` 内部已把异常转成 ok=False，能到这里
                        # 说明是它自己出的意外（bug），记全栈别吞
                        log.exception("集级记录任务异常（不应发生）")
                self.fetched_subjects += len(batch)
                results.extend(batch_out)
                self.synced.emit(batch_out)
                self.progress.emit(min(self.fetched_subjects, planned), planned)
        return results

    def _fetch_one(self, session_for_thread, s: dict) -> dict:
        """拉取**单部**的逐集记录，返回结果字典（异常也转成 ok=False）。

        返回结构（`synced` 信号与主线程写库共用）：

            { "bangumi_id", "ok", "rows", "raw_count", "dropped",
              "collection_updated_at", "ep_status", "error" }

        `raw_count` 与 `rows` 的差别是**关键的护栏**：`raw_count > 0` 而
        `rows == 0` 说明服务端返回了记录、但过滤后一条不剩（历史上出现过
        "`updated_at` 恒为 0 → 整批被丢弃 → 动态页一片空白"的故障）。
        调用方据此**不写库、不记水位**，下次重试（见 `_on_ep_synced`）。

        `collection_updated_at` / `ep_status` 原样回传给写库方，**不要在
        写库时再从收藏缓存里查一次** —— 那会让"判断要不要同步"与"写水位"
        两个口径有机会漂移。
        """
        bid = int(s.get("bangumi_id") or 0)
        out = {
            "bangumi_id": bid,
            "ok": False,
            "rows": [],
            "raw_count": 0,
            "dropped": 0,
            "collection_updated_at": s.get("collection_updated_at") or "",
            "ep_status": int(s.get("ep_status") or 0),
            "error": "",
        }
        try:
            raw = self._fetch_with_session(session_for_thread(), bid)
        except Exception as e:
            # 单个条目失败不影响整体（网络抖动很常见）
            log.warning("拉取 %s 集级记录失败: %s", bid, e)
            out["error"] = str(e)
            return out

        out["raw_count"] = len(raw)
        # 兜底时间：优先用单集自己的时间戳，缺失时退回该动漫收藏级的
        # 时间（同一部动漫的每集时间都相同，视觉上仍按动漫聚拢）。
        # `collection_time` 由上层用 `_collection_time()` 算好传入 ——
        # 注意那是**排序/兜底**口径，不是水位口径（见 sync_key）。
        collection_time = s.get("collection_time") or ""
        rows: list[dict] = []
        no_time = 0
        for r in raw:
            # 只保留"看过"（type=2）。type 枚举与收藏一致。
            # 注意：**整部只标了在看/想看、从没标过单集**时，这里会把所有行
            # 都过滤掉 —— 那是**正常的终态**（这部就是没有逐集记录），
            # 不是故障，调用方据此照常记水位（见 _on_ep_synced 的判据）。
            if (r.get("type") or 0) != 2:
                continue
            ep = r.get("episode") or {}
            watched_at = _iso_from_epoch(r.get("updated_at")) or collection_time
            if not watched_at:
                # 这一种才是**真故障**：该保留的记录因为拿不到时间被丢掉了
                # （历史上 `updated_at` 恒为 0 时整批被弃 → 页面一片空白）
                no_time += 1
                continue
            rows.append({
                "bangumi_ep_id": int(ep.get("id") or 0),
                "bangumi_id": bid,
                "subject_id": int(s.get("local_id") or 0),
                "subject_name": s.get("title") or "",
                "ep_index": float(ep.get("sort") or ep.get("ep") or 0),
                "ep_name": ep.get("name_cn") or ep.get("name") or "",
                "watched_at": watched_at,
            })
        out["rows"] = rows
        out["dropped"] = len(raw) - len(rows)   # 总丢弃数（含 type≠2 的，仅供诊断）
        # **判据用的计数**：只统计"本该保留、却因时间戳缺失被丢"的那些。
        # 早先用 `raw_count > 0 而 rows == 0` 当判据 ✗，把"整部没标过单集"
        # 也当成故障 → 那批条目**每次刷新都被重拉**。
        out["no_time"] = no_time
        out["ok"] = True
        return out

    @staticmethod
    def _summary(final: dict[int, dict]) -> dict:
        """把"每部的最终结果"汇总成计数（供状态栏文案与日志）。

        三类口径：
        - `synced`  —— 成功且可写库（含"成功但没有记录"的终态）
        - `no_marks`—— 成功、但这部**确实没有逐集标记**（0 条；正常终态 ✓）
        - `skipped` —— **真故障**：记录因缺少时间戳被整批丢弃（不写库、不记水位）
        - `failed`  —— 请求失败（不写库、不记水位）
        """
        summary = {"synced": 0, "rows": 0, "no_marks": 0, "skipped": 0,
                   "failed": 0}
        for r in final.values():
            if not r["ok"]:
                summary["failed"] += 1
            elif r.get("no_time") and not r["rows"]:
                summary["skipped"] += 1
            else:
                summary["synced"] += 1
                summary["rows"] += len(r["rows"])
                if not r["rows"]:
                    summary["no_marks"] += 1
        return summary

    def _fetch_with_session(self, session, subject_id: int) -> list[dict]:
        """用指定 Session 拉某条目的逐集收藏（线程安全版）。

        与 `BangumiClient.get_subject_episode_collections` 的逻辑一致，
        但用调用方提供的 Session —— 这样每个线程各用各的连接池。
        分页循环保留（集数 >100 时仍能拿全）。

        采用"单集时间戳 → 动漫收藏级 updated_at"两级兜底（见 run()）：
        有真实值就用真实值（同一部的各集能落到不同时刻，更准），
        拿不到才退回收藏级时间。**兜底分支不能删** —— 它是那份"一片空白"
        故障的护栏，而服务端行为已经变过一次，不保证不会再变。
        """
        out: list[dict] = []
        offset = 0
        limit = 500
        while len(out) < limit:
            page_size = min(limit - len(out), 100)
            resp = session.get(
                f"{self.api.api_base}/v0/users/-/collections/{subject_id}/episodes",
                params={"episode_type": 0, "limit": page_size, "offset": offset},
                timeout=self.api.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                break
            page = data.get("data", [])
            if not page:
                break
            out.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return out[:limit]


class _UploadWorker(NamedThread):
    """把「本地看过、Bangumi 还没标」的集逐条补传（F21）。

    - **为什么走线程**：一次可能几十条 POST，串行要几秒到几十秒，放 UI 线程会卡界面。
    - **为什么串行而不是并发**：`requests.Session` **不是线程安全的**，
      并发 POST 要像 `_EpisodeWorker` 那样给每个线程各建一个 Session；这里
      量小（一个条目几十集），串行的成本可以接受，不值得再引入那套复杂度。
    - **逐条独立 try**：单条失败不影响其余；失败的会留在"待上传"里，
      用户再点一次即只补失败的（幂等由调用方的差集筛选保证）。
    - **每条目先核对远端再 PATCH**：待传判据只看本地 `watched_episodes`，
      而这张表只在**客户端确认成功**后才写。上一次 PATCH 如果已生效、
      但响应读超时，本地就会误以为没传过 —— 再 PATCH 一次会在 Bangumi
      动态里多出一条"看过 ep.N"。所以每个条目先 GET 逐集收藏，
      已经是 `type=2` 的集直接当成功（不 PATCH）；GET 不到则**本轮不写**
      （无法确认远端状态时宁可等下次，也不盲发）。
    - **唯一的例外是「Token 被拒」**：401/403 说明服务器不认这个 Token，
      剩下的每一条都会一模一样地失败 —— 继续打下去只是白等（一部番几十集
      就是几十次请求），所以见到就**立即收工**，把原因交给界面说清楚。
    """

    progress = Signal(int, int)               # (已处理, 总数)
    # (成功 PATCH 数, 失败数,
    #  {bangumi_id: [成功上传的 bangumi_ep_id, ...]},
    #  {bangumi_id: [远端已是 type=2、跳过的 bangumi_ep_id, ...]},
    #  {bangumi_id: {bangumi_ep_id: 远端 updated_at ISO}},
    #  {bangumi_id: [失败的 bangumi_ep_id, ...]},
    #  中止原因)
    # 结果随信号一起送，免得回调里去读可能已被 deleteLater 销毁的 worker ✗
    # 中止原因为空串 = 正常跑完（失败是逐条的网络抖动，可重试）；
    # 非空 = **Token 被拒，整批中止**，重试没有意义（见 run()）。
    #
    # 失败清单也一并送（而不是回调里拿 uploaded 反推）：
    # **中止时剩下的那些集根本没被尝试**（`return` 掉了），
    # 反推不出它们属于哪一部 —— 而那恰恰是最需要点名的时候。
    finished_upload = Signal(int, int, object, object, object, object, str)

    def __init__(
        self,
        api: BangumiClient,
        tasks: list[tuple[int, list[dict]]],
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.api = api
        # [(bangumi_id, [{bangumi_ep_id, ep_index}, ...]), ...]
        self.tasks = tasks

    def run(self) -> None:
        ok = fail = 0
        done = 0
        total = sum(len(eps) for _, eps in self.tasks)
        uploaded: dict[int, list[int]] = {}
        already: dict[int, list[int]] = {}
        #: 远端已是 type=2 的集的原始标记时间（信号里要交给主线程写回，
        #: 用"核对时刻"会把它显示成刚刚看过 —— 见 _on_upload_finished）
        already_times: dict[int, dict[int, str]] = {}
        failed: dict[int, list[int]] = {}
        aborted = ""            # 非空 = Token 被拒，整批中止（见类说明）
        for bid, eps in self.tasks:
            if aborted:
                break

            # ---- 0. 先核对远端：这一集是不是已经在 Bangumi 上标过 ----
            #
            # 必须在发 PATCH **之前**做。上一次 PATCH 可能是"服务端已生效、
            # 但响应读超时"，本地 `watched_episodes` 没写成，这集就一直
            # 留在待传清单里；此时再 PATCH 一次，Bangumi 动态里会多出一条
            # 相同的"看过 ep.N"（状态幂等，时间线不幂等）。
            #
            # `episode_type=None` = 不做类型筛选：待传清单里可能有 SP，
            # 只查正片会漏掉它们。
            try:
                remote = self.api.get_subject_episode_collections(
                    int(bid), episode_type=None)
            except BangumiNotFound:
                # 该条目在 Bangumi 侧没有收藏记录 → 不可能有已标过的集
                remote = []
            except BangumiAuthError as e:
                # Token 已失效：后续条目也会 401，整批收工（与 PATCH 的 401 同策）
                aborted = str(e)
                ids = [int(x["bangumi_ep_id"]) for x in eps]
                fail += len(ids)
                failed.setdefault(int(bid), []).extend(ids)
                done += len(ids)
                log.warning("补传中止（Token 已过期或无效）：条目 %s 核对远端 401，"
                            "剩余 %s 条未尝试（本地记录都还在，换好 Token 再点一次即可）",
                            bid, total - done)
                self.progress.emit(total, total)   # 让进度条走完，别停在半路
                self.finished_upload.emit(ok, fail, uploaded, already,
                                          already_times, failed, aborted)
                return
            except Exception as e:
                # **无法确认远端状态 → 本轮整条目不发 PATCH**。
                # 盲发正是重复标记的来源；失败会触发外层退避，下次再核对。
                ids = [int(x["bangumi_ep_id"]) for x in eps]
                fail += len(ids)
                failed.setdefault(int(bid), []).extend(ids)
                done += len(ids)
                log.warning("补传前核对远端失败，跳过条目 %s 的 %s 集"
                            "（无法确认是否已标过，避免重复；下次会重试）: %s",
                            bid, len(ids), e)
                self.progress.emit(done, total)
                continue

            # bangumi_ep_id → 远端标记时间（ISO；拿不到空串，回退核对时刻）
            remote_watched = {
                int((r.get("episode") or {}).get("id") or 0):
                    _iso_from_epoch(r.get("updated_at"))
                for r in remote if int(r.get("type") or 0) == 2}

            # 本条目里已经处理过的集（成功 / 失败 / 远端已标过）。
            # 401 中止时用它算"剩余未尝试"，**不能**只排除当前这一集 ——
            # 前面的集可能已经成功、也可能已被跳过，重复算进失败名单会让
            # 计数和界面提示都错。
            attempted: set[int] = set()
            for ep in eps:
                eid = int(ep["bangumi_ep_id"])
                if eid in remote_watched:
                    # 远端已经是"看过"：只补本地记录，不发 PATCH
                    already.setdefault(int(bid), []).append(eid)
                    attempted.add(eid)
                    when = remote_watched.get(eid)
                    if when:
                        already_times.setdefault(int(bid), {})[eid] = when
                    log.info("补传跳过：条目 %s 第 %s 集已在 Bangumi（type=2），"
                             "不重复标记", bid, ep.get("ep_index"))
                    done += 1
                    self.progress.emit(done, total)
                    continue
                try:
                    self.api.mark_episode_watched(bid, eid)
                    ok += 1
                    uploaded.setdefault(int(bid), []).append(eid)
                    attempted.add(eid)
                except BangumiAuthError as e:
                    # 服务器不认 Token：剩下的每一条都会同样失败，别再打了
                    fail += 1
                    failed.setdefault(int(bid), []).append(eid)
                    attempted.add(eid)
                    # 本条目**剩余未尝试**的集也算进"失败"名单：它们同样没传上去，
                    # 日志点名时不该漏掉（否则用户以为就那一集有问题）
                    rest = [int(x["bangumi_ep_id"]) for x in eps
                            if int(x["bangumi_ep_id"]) not in attempted]
                    if rest:
                        failed.setdefault(int(bid), []).extend(rest)
                    aborted = str(e)
                    log.warning("补传中止（Token 已过期或无效）：条目 %s 第 %s 集 401，"
                                "剩余 %s 条未尝试（本地记录都还在，换好 Token 再点一次即可）",
                                bid, ep.get("ep_index"), total - done - 1)
                    self.progress.emit(total, total)   # 让进度条走完，别停在半路
                    self.finished_upload.emit(ok, fail, uploaded, already,
                                              already_times, failed, aborted)
                    return
                except Exception as e:
                    fail += 1
                    failed.setdefault(int(bid), []).append(eid)
                    attempted.add(eid)
                    log.warning("补传条目 %s 第 %s 集失败（本地记录已保留，可重试）: %s",
                                bid, ep.get("ep_index"), e)
                done += 1
                self.progress.emit(done, total)
        n_already = sum(len(v) for v in already.values())
        log.info("补传完成：成功 %s 条，已在 Bangumi %s 条（跳过），失败 %s 条"
                 "（涉及 %s 个条目）",
                 ok, n_already, fail, len(uploaded) + len(already) + len(failed))
        self.finished_upload.emit(ok, fail, uploaded, already,
                                  already_times, failed, "")


class _ResolveUserWorker(NamedThread):
    """后台解析 Token 对应的 username（设置页「检测」按钮）。

    独立成 QThread 的理由见 `InProgressBridge.resolveUsername` 的说明：
    同步调用会把网络超时压在 UI 线程上，导致界面卡死。
    """

    # (ok, username, nickname, message)
    done = Signal(bool, str, str, str)

    def __init__(self, api: BangumiClient, parent=None) -> None:
        super().__init__(parent)
        self._api = api

    def run(self) -> None:
        try:
            me = self._api.get_me()
        except Exception as e:
            log.warning("检测用户名失败: %s", e)
            self.done.emit(False, "", "", f"请求失败：{e}")
            return
        if not me:
            # get_me 内部已按 401/403 与网络失败分类记了日志；
            # 这里给出面向用户的统一文案（Timeout 场景下文案会略偏，
            # 但日志里有准确原因）
            self.done.emit(False, "", "",
                           "无法获取用户信息（Token 无效，或网络不通/需配置代理）")
            return
        username = (me.get("username") or "").strip()
        nickname = me.get("nickname") or ""
        if not username:
            self.done.emit(False, "", nickname, "Token 对应账号没有 username")
            return
        # 明确对比 username 与昵称，消除"该填哪个"的困惑
        msg = f"解析成功：用户 ID = {username}"
        if nickname and nickname != username:
            msg += f"（{nickname} 是昵称，不能填在这里）"
        self.done.emit(True, username, nickname, msg)


class InProgressBridge(QObject):
    """Bangumi「看过」收藏数据源（负责拉取与落库，展示交给 LibraryBridge）。"""

    # 状态通知
    runningChanged = Signal()
    started = Signal()
    finished = Signal(int)        # 拉到的条数
    failed = Signal(str)          # 错误文案
    message = Signal(str)         # 中间进度文案
    # Token → username 解析完成：ok, username, nickname, message
    # （设置页「检测」按钮用，异步回传，见 resolveUsername）
    usernameResolved = Signal(bool, str, str, str)

    def __init__(
        self,
        db: Database,
        config: Config,
        api: BangumiClient,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._config = config
        self._api = api
        self._running = False
        self._worker: Optional[_FetchWorker] = None
        self._ep_worker: Optional[_EpisodeWorker] = None
        self._upload_worker: Optional[_UploadWorker] = None
        # 持有「检测用户名」worker 的引用，防止被 GC（见 resolveUsername）
        self._resolve_worker: Optional[_ResolveUserWorker] = None
        # 待传集的本地行（bangumi_ep_id → 行），上传成功后写回用
        self._upload_meta: dict[int, dict] = {}
        # ---- 自动补传 ----
        #
        # **为什么要它**：`bangumi.auto_upload` 只管"看完那一刻传一次"。
        # 那次失败（没开代理）之后本地记录还在，但**没有任何事件会再来
        # 触发一次上传** —— 用户只能自己到动态页点「上传」。
        # 这里用一个单次计时器按退避回来看（触发点见 kickAutoUpload）。
        self._auto_upload_timer = QTimer(self)
        self._auto_upload_timer.setSingleShot(True)
        self._auto_upload_timer.timeout.connect(self._auto_upload_tick)
        #: 连续网络失败的档位（一批没有任何失败就归零）
        self._auto_retry_index = 0
        # 界面刷新节流：首次全量会写十几批，合并到最多 1 次/秒
        # （见 _schedule_ui_refresh）
        self._ui_refresh_pending = False
        # 拉取成功后由 QmlApp 接上，用来刷新 QML 的 library.inProgress
        self._done_hook = None
        # 补传成功后由 QmlApp 接上（通常是 PlayerBridge.recheckAutoComplete）
        self._upload_done_hook = None
        # 集级记录拉完后额外通知（让动态页重算）
        self._ep_done_hook = None

    # ---------- 配置 ----------
    def set_api(self, api: BangumiClient) -> None:
        self._api = api

    def set_done_hook(self, hook) -> None:
        """设置拉取成功后的回调（通常是 library.reloadAfterCollectSync）。

        **不要传 `reloadInProgress`**：那个槽只作用于「在看」列表、
        故意不发收藏状态通知；整批同步回填了 `subjects.collect_type`，
        必须走会补发 `collectTypeChanged` 的版本，否则海报墙筛选不更新。
        """
        self._done_hook = hook

    def set_episode_done_hook(self, hook) -> None:
        """设置集级记录拉完后的回调（通常是 library.reloadWatchedEpisodes）。"""
        self._ep_done_hook = hook

    def set_upload_done_hook(self, hook) -> None:
        """设置「补传成功」后的回调，参数是本次补传涉及的**本地条目 id 列表**。

        用途：这次补上传的几集里可能就有那部番的**最后几集** —— 补完之后
        「整部看过」才第一次成立，而「自动完结」（`ProgressMonitor.
        maybe_complete_subject`）那道闸（还有集没上传就不改「看过」）需要有个人
        在**这一刻**回来再问一次。否则它再也不会被触发：触发点是"看完一集"，
        而这集早就看完了，条目会一直卡在「在看」✗。

        回调整批传而不是逐条调：判定只是两条 SQL，一次传完省得每部各发一次。
        """
        self._upload_done_hook = hook

    # ---------- 状态 ----------
    @Property(bool, notify=runningChanged)
    def running(self) -> bool:
        return self._running

    def _set_running(self, value: bool) -> None:
        if self._running != value:
            self._running = value
            self.runningChanged.emit()

    # ---------- 拉取 ----------
    @Slot()
    def refresh(self) -> None:
        """拉取「动画 · 看过」并写入缓存。重复调用会被忽略。"""
        if self._running:
            log.info("收藏列表拉取中，忽略本次请求")
            return

        username = (self._config.get("bangumi", "username", "") or "").strip()
        self._set_running(True)
        self.started.emit()
        self.message.emit("正在拉取 Bangumi 看过列表…")

        self._worker = _FetchWorker(self._api, username, MAX_ITEMS)
        self._worker.finished_items.connect(self._on_finished)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _on_finished(self, items: list, error: str) -> None:
        self._set_running(False)

        if error:
            # 离线降级：保留旧缓存，只报错
            log.warning("收藏列表拉取失败，保留旧缓存: %s", error)
            self.failed.emit(error)
            return

        if not items:
            log.info("收藏列表为空")
            self._db.replace_inprogress_cache([])
            self._refresh_library()
            self.finished.emit(0)
            self.message.emit("Bangumi 上没有「看过」的动漫")
            return

        try:
            # 拉满上限就可能是被截断的（`iter_user_collections(max_items=...)`）：
            # 那种情况下"名单外的条目"只是没拉到，不能当成"已取消收藏"，
            # 所以要把这个信号传下去（见 replace_inprogress_cache 第 ② 步）。
            # 恰好等于上限时按截断处理 —— 只是少清一次旧状态，方向安全。
            self._db.replace_inprogress_cache(items,
                                              truncated=len(items) >= MAX_ITEMS)
        except Exception as e:
            log.exception("写入在看缓存失败: %s", e)
            self.failed.emit(f"写入缓存失败：{e}")
            return

        # 两个状态分别计数：收藏页只显示「看过」，动态页两类都用，
        # 报清楚才看得出"在看的那几部也进来了"
        done_n = sum(1 for it in items
                     if int(it.get("collect_type") or COLLECT_TYPE_DONE)
                     == COLLECT_TYPE_DONE)
        doing_n = len(items) - done_n
        log.info("收藏列表已更新：%s 条（看过 %s / 在看 %s）",
                 len(items), done_n, doing_n)
        self._refresh_library()
        self.finished.emit(done_n)        # 对外沿用"看过条数"口径
        self.message.emit(
            f"Bangumi 收藏已更新（看过 {done_n} 部 · 在看 {doing_n} 部）")

        # ---- 第二阶段：拉「最近 N 部」的集级观看记录 ----
        self._start_episode_fetch(items)

    def _start_episode_fetch(self, collections: list) -> None:
        """**增量**同步集级观看记录（F20）。

        `ep_timeline_count` **只管显示**（首屏条数 + 加载更多的页大小），
        与拉取无关；`<= 0` 时跳过同步（用户关闭了集级记录，见 applyEpisodeCount）。

        排序：仍按收藏修改时间倒序，这样**分批落库时最新的记录先出现**，
        用户在首次全量的十几秒里能立刻看到最近的内容。
        截断（MAX_SUBJECTS）**必须在过滤之后**，否则排在尾部、需要同步的
        条目会被永久饿死（每次刷新都从头截同一批）。
        """
        try:
            n = self._config.getint("bangumi", "ep_timeline_count", 30)
        except Exception:
            n = 30
        if n <= 0:
            log.info("集级时间线已关闭（ep_timeline_count=0），跳过同步")
            self.message.emit("集级时间线已关闭")
            return

        ordered = sorted(collections, key=_collection_time, reverse=True)
        try:
            state = self._db.load_ep_sync_state()
        except Exception as e:
            log.exception("读取同步水位失败: %s", e)
            state = {}

        cands = sync_candidates(ordered, state)
        if not cands:
            log.info("集级记录已是最新，无需同步（候选 %s 部）", len(collections))
            self.message.emit("集级观看记录已是最新")
            return

        # 本地关联：一次建映射，别在循环里逐部查库（160 次 SELECT）
        try:
            local_map = {s.bangumi_id: s.id for s in self._db.list_subjects()
                         if s.bangumi_id}
        except Exception as e:
            log.exception("读取本地条目失败（本地关联将为空）: %s", e)
            local_map = {}

        subjects = [
            {
                "bangumi_id": int(_field(c, "bangumi_id") or 0),
                "title": _field(c, "name_cn") or _field(c, "name") or "",
                "local_id": local_map.get(int(_field(c, "bangumi_id") or 0), 0),
                # 单集时间戳的兜底：集级接口的 `updated_at`
                # 用收藏时间而不是"本次拉取时刻"：同一部的每集
                # 拿到同一个时间（视觉上仍按动漫聚拢），且那是用户真的看完
                # 那部的日子。
                "collection_time": _collection_time(c),
                # 水位口径的原始值（**不是** collection_time，见 sync_key）
                "collection_updated_at": _field(c, "collection_updated_at") or "",
                "ep_status": int(_field(c, "ep_status") or 0),
            }
            for c, _reason in cands
            if _field(c, "bangumi_id")
        ]
        if not subjects:
            log.info("没有可用于同步集级记录的条目")
            return

        planned = len(subjects)
        trimmed = planned > _EpisodeWorker.MAX_SUBJECTS
        subjects = subjects[:_EpisodeWorker.MAX_SUBJECTS]
        dist: dict[str, int] = {}
        for _c, reason in cands:
            dist[reason] = dist.get(reason, 0) + 1
        log.info("开始同步集级记录：需同步 %s 部（%s）%s",
                 planned,
                 " ".join(f"{k} {v}" for k, v in sorted(dist.items())),
                 f"，本次先做 {len(subjects)} 部" if trimmed else "")
        self.message.emit(f"正在同步集级记录（{len(subjects)} 部）…")
        self._set_running(True)

        self._ep_worker = _EpisodeWorker(self._api, subjects)
        self._ep_worker.progress.connect(self._on_ep_progress)
        self._ep_worker.synced.connect(self._on_ep_synced)
        self._ep_worker.finished_eps.connect(self._on_ep_finished)
        self._ep_worker.finished.connect(self._ep_worker.deleteLater)
        self._ep_worker.start()

    def _on_ep_progress(self, done: int, total: int) -> None:
        """进度是**部数**。全量同步的每一步都是"又搞定了一部"，
        报部数才对得上用户的直观感受（旧版报条数是因为当时按条数早停）。"""
        # 只在整数百分比变化时报一次，避免刷屏
        if total and (done == total or done % max(1, total // 10) == 0):
            self.message.emit(f"正在同步集级记录… {done}/{total} 部")

    @Slot(object)
    def _on_ep_synced(self, batch: list) -> None:
        """收到**一批**单部结果就落库（不必等全部拉完）。

        这里是与旧版最大的行为差别：旧版整表覆盖写在最后一次性完成，
        首次全量的十几秒里动态页一直是旧的。现在每批 10 部就写一次。

        三条分支（护栏的实现在这里，不在 worker）：
        - `ok=False`              → 不写、不记水位，下次刷新自动重试
        - `no_time>0 且 rows==0`  → **真故障**：该保留的记录因拿不到时间戳被
                                    整批丢弃（历史故障：`updated_at` 恒为 0）。
                                    **不写、不记水位**，下次重试。
        - 其余（含"成功且确实 0 条"）→ 写库 + 记水位，那是终态。
          其中"0 条"绝大多数是**整部只标了在看/想看、从没标过单集** ✗ ——
          它们本来就是 0 条，那是终态答案、必须记水位，否则每轮刷新都会
          重新请求它们。
        """
        written = 0
        no_marks = 0        # "成功但确实 0 条"的部数（正常终态，不是跳过）
        for r in batch or []:
            try:
                if not r.get("ok"):
                    continue
                if r.get("no_time") and not r.get("rows"):
                    log.warning(
                        "条目 %s 有 %s 条记录因缺少时间戳被整批丢弃，"
                        "本次不写库、不记水位（下次重试）",
                        r.get("bangumi_id"), r.get("no_time"))
                    continue
                if r.get("ok") and not r.get("rows"):
                    # 0 条不是故障：整部没标过单集就是这样。落库（0 行）+
                    # 记水位，让它成为终态，别每轮重拉。
                    no_marks += 1
                self._db.replace_subject_watched_episodes(
                    int(r["bangumi_id"]),
                    r.get("rows") or [],
                    r.get("collection_updated_at") or "",
                    int(r.get("ep_status") or 0),
                )
                written += 1
            except Exception:
                # 一部写库失败不该中断其余条目；也不该杀掉槽函数
                log.exception("写入条目 %s 的集级记录失败", r.get("bangumi_id"))
        if written:
            self._schedule_ui_refresh()
        if no_marks:
            # 不是异常：整部只标了在看/想看、没标过单集，0 条就是终态答案。
            # 记一行 INFO 便于回答"为什么这部没有逐集记录"。
            log.info("本批 %s 部没有逐集标记（已记账，后续不再重复请求）", no_marks)

    def _schedule_ui_refresh(self) -> None:
        """把"写库完成 → 通知界面"合并到最多 1 次/秒。

        首次全量会写十几批，每批都 `reloadWatchedEpisodes()` 会让 QML 反复
        重建列表；节流后用户看到的仍是"持续长出新记录"，只是不抖。
        """
        if self._ui_refresh_pending:
            return
        self._ui_refresh_pending = True
        QTimer.singleShot(1000, self._flush_ui_refresh)

    def _flush_ui_refresh(self) -> None:
        self._ui_refresh_pending = False
        self._refresh_ep_view()

    def _refresh_ep_view(self) -> None:
        if self._ep_done_hook is not None:
            try:
                self._ep_done_hook()
            except Exception:
                log.exception("刷新集级观看记录失败")

    def _on_ep_finished(self, summary: dict, error: str) -> None:
        """同步收尾。数据已在 `_on_ep_synced` 里逐批落库，这里只做汇总与提示。"""
        self._set_running(False)

        summary = summary or {}
        synced = int(summary.get("synced") or 0)
        rows = int(summary.get("rows") or 0)
        failed = int(summary.get("failed") or 0)
        skipped = int(summary.get("skipped") or 0)

        if summary and not synced and failed:
            # 全军覆没才算失败（此时一条都没写进去）
            log.warning("集级记录同步失败: %s", error)
            self.failed.emit(error)
            return

        # 结束时强制刷一次，保证节流窗口内最后那批也上屏
        self._ui_refresh_pending = False
        self._refresh_ep_view()

        log.info("集级记录同步收尾：成功 %s 部 / %s 条，跳过 %s 部，失败 %s 部",
                 synced, rows, skipped, failed)
        parts = [f"成功 {synced} 部 / {rows} 条"]
        if skipped:
            parts.append(f"跳过 {skipped} 部")
        if failed:
            parts.append(f"失败 {failed} 部")
        self.message.emit("集级观看记录已同步（" + "，".join(parts) + "）")

    def _refresh_library(self) -> None:
        if self._done_hook is not None:
            try:
                self._done_hook()
            except Exception:
                log.exception("刷新收藏数据缓存失败")

    # ---------- 补传：本地看过 → Bangumi（F21）----------

    @staticmethod
    def _short_title(title: str, limit: int = 24) -> str:
        """日志用短标题：截断 + 去掉换行，避免一行日志被撑爆。

        只影响日志，不进界面，所以不需要 `Theme` 那套尺寸口径。
        """
        t = (title or "").replace("\n", " ").replace("\r", " ").strip()
        return t if len(t) <= limit else t[:limit] + "…"

    def _upload_target_desc(self, tasks: list) -> str:
        """把「本次要补传哪些动漫」拼成一行，供日志/状态栏使用。

        条数多时只列前几个再收尾 —— 日志是给人扫一眼的，
        列 20 部反而把关键信息（有没有那一部）淹掉。
        """
        parts: list[str] = []
        for _bid, eps in tasks:
            # 同一个 task 里的集都来自同一个本地条目，取第一集的
            # `subject_id` 就够（`_upload_meta` 是 uploadEpisodes() 按集填的）
            sid = 0
            for e in eps or []:
                meta = self._upload_meta.get(int(e["bangumi_ep_id"])) or {}
                if meta.get("subject_id"):
                    sid = int(meta["subject_id"])
                    break
            name = self._subject_display_name(sid)
            parts.append(f"{name}（{len(eps)} 集）")
        if len(parts) > 5:
            head = "、".join(parts[:5])
            return f"{head} 等 {len(parts)} 部"
        return "、".join(parts)

    def _upload_subject_names(self, by_bangumi: dict | None) -> list[str]:
        """`{bangumi_id: [ep_id, ...]}` → 去重后的动漫名列表（按首次出现排序）。"""
        names: list[str] = []
        seen: set[str] = set()
        for ep_ids in (by_bangumi or {}).values():
            for eid in (ep_ids or []):
                meta = self._upload_meta.get(int(eid)) or {}
                sid = int(meta.get("subject_id") or 0)
                if sid <= 0:
                    continue
                name = self._subject_display_name(sid)
                if name not in seen:
                    seen.add(name)
                    names.append(name)
        return names

    def _subject_display_name(self, subject_id: int) -> str:
        """本地条目名（中文名优先），查不到就退回 `#id`。

        **必须按 subject_id 回查库**：`_upload_meta` 里虽然也带了
        `subject_name`，但那个名字是**补传开始时**取的 —— 它是
        `uploadEpisodes()` 里同一处循环填进去的，两者同源。
        这里仍回查是为了让日志口径只有一个来源（`get_subject`），
        改动条目的显示名规则时不用同步改两处。
        """
        if subject_id <= 0:
            return "未知条目"
        try:
            subj = self._db.get_subject(int(subject_id))
        except Exception:
            subj = None
        if subj is None:
            return f"#{subject_id}"
        return self._short_title(subj.name_cn or subj.name or f"#{subject_id}")

    @Slot("QVariantList", result="QVariantMap")
    def uploadEpisodes(self, episode_ids: list) -> dict:
        """把**勾选的那几集**补传到 Bangumi（**幂等**）。

        与"按条目上传"的区别：粒度是**集** —— 小窗是一行一集，用户可能只勾
        其中几集（比如某部只想先传一集试试 ✗）。

        **幂等**：待传清单仍由 `Database.pending_uploads()` 给出（判据只定义在
        那一处 ✓），再按传入的 `episode_id` 过滤。于是：
          - 某集在别处已经传过（不再待传）→ 这里自动排除 ✓，重复点不会重复 POST ✓
          - 上次失败的那些仍在待传清单里 → 再点一次就只补它们 ✓
        真正执行时 `_UploadWorker` 还会**先 GET 核对远端**：网页端手动标过、
        或上次 PATCH 已生效但响应超时的集，都不会再发一次（见类说明）。

        真正的 POST 在 `_UploadWorker` 线程里跑（条数多时要几秒），所以这里
        立刻返回统计、结果由 `message` 信号稍后报告。返回：
            {"ok", "pending", "blocked", "subjects", "message"}
        """
        # 连点两次时，上一个 worker 可能已经跑完并被 deleteLater 销毁 ——
        # 此时 `isRunning()` 会抛 RuntimeError（C++ 对象已删），按"没在跑"处理。
        try:
            if self._upload_worker is not None and self._upload_worker.isRunning():
                return {"ok": False, "pending": 0, "subjects": 0,
                        "message": "上一批补传还在进行中…"}
        except RuntimeError:
            pass

        ids = {int(i) for i in (episode_ids or []) if i}
        if not ids:
            return {"ok": False, "pending": 0, "subjects": 0,
                    "message": "没有勾选要上传的集"}

        # 压根没配 Token 的话，PATCH 必然 401 —— 那种情况说"Token 已过期"
        # 不对（他从没填过），直接讲清楚该做什么
        if not getattr(self._api, "has_token", False):
            return {"ok": False, "pending": 0, "subjects": 0,
                    "message": "尚未配置 Bangumi Token，无法补传（请到设置页填写）"}

        try:
            # 只取勾选的集；判据仍由 _collect_upload_tasks →
            # Database.pending_uploads() 给出（与界面计数、自动补传同源）
            tasks, meta, unmatched, blocked = self._collect_upload_tasks(ids)
        except Exception as e:
            log.exception("准备补传失败: %s", e)
            return {"ok": False, "pending": 0, "subjects": 0,
                    "message": f"准备补传失败：{e}"}
        self._upload_meta = meta

        if not tasks:
            msg = "勾选的集都不需要上传了（可能刚刚已经同步过）"
            if unmatched:
                msg += f"；{unmatched} 集所在条目未匹配 Bangumi"
            return {"ok": True, "pending": 0, "subjects": 0, "message": msg}

        total = sum(len(eps) for _, eps in tasks)
        self._upload_worker = _UploadWorker(self._api, tasks)
        self._upload_worker.progress.connect(self._on_upload_progress)
        self._upload_worker.finished_upload.connect(self._on_upload_finished)
        self._upload_worker.finished.connect(self._upload_worker.deleteLater)
        self._upload_worker.start()
        # 日志要点名**具体是哪几部动漫**——只报 "N 集 / M 个条目"
        # 时，出问题（传错条目、漏了某部）完全看不出来。
        log.info("开始补传：勾选 %s 集 / 实际待传 %s 集 → %s"
                 "（%s 集所在条目未匹配 Bangumi，已跳过）",
                 len(ids), total, self._upload_target_desc(tasks), unmatched)
        msg = f"开始补传 {total} 集（{len(tasks)} 部）…"
        if blocked:
            msg += f"；另有 {blocked} 集缺 Bangumi 集号，无法补传"
        return {"ok": True, "pending": total, "subjects": len(tasks),
                "message": msg}

    # ---------- 自动补传 ----------
    @Slot()
    def kickAutoUpload(self) -> None:
        """外部触发一次「自动补传」检查（启动 / 播放结束 / 配置保存后）。

        **补什么**：`Database.pending_uploads()` 的**全部**结果 —— 就是
        「上传本地观看记录」小窗里会列出来的那些集（本地看过、有集号、
        本地未确认同步）。与手动上传共用同一判据，所以重复触发也不会重复
        POST：传成功的会从待传清单里消失；执行前 `_UploadWorker` 还会
        核对远端，已标过的集不再发 PATCH（见其类说明）。

        **什么时候不补**：
          - `bangumi.auto_upload` 关着（用户明确只要手动）；
          - 没配 Token（PATCH 必然 401，等「配置保存」再来）；
          - 上一批上传还在跑（推迟 30 秒再看，见 `_auto_upload_tick`）。

        触发点由 QmlApp 接（都是"刚刚失败 / 刚刚恢复"的时刻）：
          · 启动补偿那趟结束（`QmlApp._on_startup_compensation`）；
          · 集标题补全刚补到集号（`refill_bridge.finished`）——
            没有 `bangumi_ep_id` 的集根本进不了待传清单，补完才可能上传；
          · 每次播放结束（`QmlApp._on_playback_stopped`）；
          · 配置保存后（换代理 / Token 最可能让上传恢复的时刻）。
        一批里有失败时由 `_on_upload_finished` 按 2/5/10/20/30 分钟退避
        自己再来；401 不重试（Token 不改，重试多少次都是同一个结果）。
        """
        # 立刻跑：外部触发说明"环境可能刚变好"，已排的退避作废
        self._auto_upload_timer.stop()
        self._auto_upload_tick()

    def _auto_upload_tick(self) -> None:
        """自动补传的一次检查（计时器到点 / 被 kick 时执行）。"""
        if not self._config.getbool("bangumi", "auto_upload", True):
            return
        if not getattr(self._api, "has_token", False):
            return
        # 连点两次时，上一个 worker 可能已经跑完并被 deleteLater 销毁 ——
        # 此时 `isRunning()` 会抛 RuntimeError（C++ 对象已删），按"没在跑"处理。
        try:
            if self._upload_worker is not None and self._upload_worker.isRunning():
                self._schedule_auto_upload(AUTO_UPLOAD_BUSY_MS)
                return
        except RuntimeError:
            pass
        try:
            tasks, meta, unmatched, blocked = self._collect_upload_tasks(None)
        except Exception as e:
            log.exception("自动补传：准备待传清单失败: %s", e)
            return
        if not tasks:
            self._auto_retry_index = 0
            # 用 info 而不是 debug：自动行为"什么都没做"也要能一眼看到，
            # 否则用户会怀疑它根本没跑（与 refill 的日志口径一致）。
            log.info("自动补传：没有需要补传的集")
            return

        self._upload_meta = meta
        total = sum(len(eps) for _, eps in tasks)
        self._upload_worker = _UploadWorker(self._api, tasks)
        self._upload_worker.progress.connect(self._on_upload_progress)
        self._upload_worker.finished_upload.connect(self._on_upload_finished)
        self._upload_worker.finished.connect(self._upload_worker.deleteLater)
        self._upload_worker.start()
        log.info("开始自动补传：%s 集 → %s（%s 集所在条目未匹配 Bangumi，已跳过）",
                 total, self._upload_target_desc(tasks), unmatched)
        msg = f"自动补传 {total} 集（{len(tasks)} 部）…"
        if blocked:
            msg += f"；另有 {blocked} 集缺 Bangumi 集号，无法补传"
        self.message.emit(msg)

    def _collect_upload_tasks(
        self, selected: Optional[set[int]]
    ) -> tuple[list[tuple[int, list[dict]]], dict[int, dict], int, int]:
        """把待传清单组装成 `_UploadWorker` 的 tasks。

        `selected=None` 表示**全部待传**（自动补传）；传集合则只取勾选的集
        （手动上传，见 `uploadEpisodes`）。

        **判据只走 `Database.pending_uploads()`**：界面上显示的条数、手动
        上传的筛选、自动补传的范围三者同源 —— 否则会出现"显示 3 条却只
        传了 1 条"这类对不上的现象。

        返回 `(tasks, meta, 未匹配条目的集数, 缺集号无法补传的集数)`。
        `meta` 是 `bangumi_ep_id → 写回本地的行`（见 `_on_upload_finished`）。
        """
        pend = self._db.pending_uploads()
        blocked = sum(self._db.blocked_upload_counts().values())
        tasks: list[tuple[int, list[dict]]] = []
        meta: dict[int, dict] = {}
        unmatched = 0
        for sid, eps in pend.items():
            sel = eps if selected is None else [
                e for e in eps if int(e.get("episode_id") or 0) in selected]
            if not sel:
                continue
            try:
                subj = self._db.get_subject(int(sid))
            except Exception:
                subj = None
            if subj is None or not subj.bangumi_id:
                # 本地条目没匹配到 Bangumi → 没有可提交的目标，跳过
                unmatched += len(sel)
                continue
            tasks.append((int(subj.bangumi_id), sel))
            for e in sel:
                meta[int(e["bangumi_ep_id"])] = {
                    "bangumi_ep_id": int(e["bangumi_ep_id"]),
                    "subject_id": int(sid),
                    "bangumi_id": int(subj.bangumi_id),
                    "subject_name": subj.name_cn or subj.name or "",
                    "ep_index": e.get("ep_index") or 0,
                    "ep_name": e.get("ep_title") or "",
                }
        return tasks, meta, unmatched, blocked

    def _schedule_auto_upload(self, delay_ms: int) -> None:
        """排一次自动补传检查；已排更早的就不往后推（与 refill 同一策略）。"""
        delay = max(0, int(delay_ms))
        if not self._auto_upload_timer.isActive():
            self._auto_upload_timer.start(delay)
            return
        left = self._auto_upload_timer.remainingTime()
        if left < 0 or left > delay:
            self._auto_upload_timer.start(delay)

    def _on_upload_progress(self, done: int, total: int) -> None:
        # 只在整数分档时报一次，别刷屏
        if total and (done == total or done % max(1, total // 5) == 0):
            self.message.emit(f"补传中… {done}/{total} 条")

    def _on_upload_finished(self, ok: int, fail: int,
                            uploaded: dict | None = None,
                            already: dict | None = None,
                            already_times: dict | None = None,
                            failed: dict | None = None,
                            aborted: str = "") -> None:
        """补传结束：**先写回本地**，再让那些条目的集级记录重新同步一次。

        `uploaded` = 本轮真正 PATCH 成功的集；`already` = 上传前核对发现
        **远端已经是 type=2、跳过了 PATCH** 的集。两者都要写回
        `watched_episodes` —— 后者的本地记录本来就是因为"上次响应丢了"
        才缺失的，不写回就会一直留在待传清单里。

        **为什么必须写回**：补传成功后本地 `watched_episodes` 还没有这一集 ——
        动态页那行要等下一次集级同步才会多出 `bgm` 标记 ✗，用户刚点完「上传」
        却看不到变化，会以为没生效。这里直接 upsert（`watched_at` 取**上传
        时刻**，与 Bangumi 网页一致；`already` 的取**远端原始 updated_at**），
        界面立刻就是对的 ✓；
        下一次同步会拉到同一集并覆盖，值一致 ✓


        否则刚传上去的集要等下一次增量同步才会在动态页显示成 `bgm`
        （见 sync_candidates）—— 用户点了上传却看不到变化，会以为没生效。
        `touched` 由信号一起带过来：**不去读可能已被 deleteLater 销毁的 worker** ✗
        """
        n_already = sum(len(v) for v in (already or {}).values())

        # ---- 1. 先把上传成功的集写回本地（动态页立刻显示 bgm 标记）----
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        # uploaded 的 watched_at = 上传时刻（与 Bangumi 网页一致）；
        # already 的用**远端原始 updated_at**（随信号带回），没有才回退 now ——
        # 否则"核对到其实早就标过"的集会被显示成刚刚看过。
        rows: list[dict] = []
        for ep_ids in (uploaded or {}).values():
            for eid in ep_ids:
                meta = self._upload_meta.get(int(eid))
                if meta:
                    rows.append(dict(meta, watched_at=now))
        written = {int(r["bangumi_ep_id"]) for r in rows}
        for bid, ep_ids in (already or {}).items():
            times = (already_times or {}).get(int(bid)) or {}
            for eid in ep_ids:
                meta = self._upload_meta.get(int(eid))
                if not meta or int(eid) in written:
                    continue
                rows.append(dict(meta,
                                 watched_at=times.get(int(eid)) or now))
                written.add(int(eid))
        if rows:
            try:
                self._db.upsert_watched_episodes(rows)
                log.info("已把 %s 条补传结果写回本地（动态页立刻可见）%s",
                         len(rows),
                         f"，其中 {n_already} 条远端已标过（跳过重复 PATCH）"
                         if n_already else "")
            except Exception as e:
                log.warning("写回本地失败（不影响上传，下次同步会补上）: %s", e)

        # ---- 1b. **不要**去改 `inprogress_cache.ep_status`----
        #
        # 曾经在这里把刚补传的集号写进缓存那一列，想让「在看」页的"已看 N 集"
        # 立刻涨上去。**是错的**：那一列的语义是 Bangumi 的 `ep_status`
        # = **本季第几集**（1~total_eps），而 `_upload_meta["ep_index"]` 是扫描
        # 写入的**全系列累计集号** —— 史莱姆第四季本地是 `[S4][01_73]`…
        # `[21_93]`、`total_eps` 却只有 24，补传第 95 集就把 95 写进了那一列，
        # 页面显示成 **"95 / 24 集"**。
        # `LibraryBridge._load_inprogress` 那道"本地集号 > 本季集数就不采信"的
        # 闸门只守**本地那一侧**（它读 `episodes` 表）；缓存这一侧的值被当成
        # 服务端真值原样上屏，拦不住 ✗ —— 两种编号必须分开放，别混进同一列。
        #
        # 而且它**本来就不需要**：在看页的进度取 `max(缓存 ep_status, 本地
        # max_watched_ep_index)`，而补传的那些集在上传**之前**就已经是本地
        # `watched=1`（否则根本进不了待传清单）—— 那个数早就是对的，
        # 缺的只是下面那一次刷新。真正要修的是"页面不重算"，不是"数据不对"。
        #
        # 顺带一提，它还会刷新 `updated_at`，把 `inprogress_cache_age()` 的 TTL
        # 一起往后推 —— **推迟**下一次从 Bangumi 拉全量的自我纠正，越帮越乱。
        touched = set((uploaded or {}).keys()) | set((already or {}).keys())

        # ---- 1c. 点名具体动漫----
        # 上传失败的条目**尤其**要点名：日志里只有 "成功 3 / 失败 2"
        # 时，用户根本不知道该重传哪一部。成功的一并列出，
        # 是为了对照确认"我勾的那几部是不是都传上去了"。
        ok_names = self._upload_subject_names(uploaded)
        if ok_names:
            log.info("补传成功 %s 条，涉及动漫：%s", ok, "、".join(ok_names))
        already_names = self._upload_subject_names(already)
        if already_names:
            log.info("补传跳过 %s 条（远端已是 type=2），涉及动漫：%s",
                     n_already, "、".join(already_names))
        fail_names = self._upload_subject_names(failed)
        if fail_names:
            log.info("补传失败 %s 条，涉及动漫：%s", fail, "、".join(fail_names))

        # ---- 2. 再让这些条目的集级记录重新同步一次（水位数对不上，拉一次校正）----
        try:
            for bid in touched:
                self._db.clear_ep_sync_state_for(int(bid))
            if touched:
                # 动态页：集级记录变了
                self._refresh_ep_view()
                # **在看页也要刷**—— 这一页有两处会因为补传而变：
                #   · "待上传 N 集"：`pending_uploads()` 的**现查结果**，刚传上去的
                #     那几集已经从清单里消失了
                #   · "已看 N 集"：取 `max(缓存, 本地已看最大集号)`（见上面 1b）
                # 但界面读的是缓存 Property，没人发信号就不会重算。
                self._refresh_library()
        except Exception as e:
            log.warning("补传后刷新集级记录失败（不影响补传）: %s", e)

        # ---- 3. 补齐了最后几集的话，让「自动完结」回头再看一眼 ----
        #
        # 看完最后一集那一刻，这一集还是"本地看过、Bangumi 未标"，
        # `ProgressMonitor.maybe_complete_subject` 会**故意不完结**（见那里的
        # 闸门）；补传成功就是它放行的时刻。这里只把这个时刻告诉上层，
        # 判定本身仍只在那一处（口径唯一）。
        try:
            sids: set[int] = set()
            for group in (uploaded, already):
                for ep_ids in (group or {}).values():
                    for eid in (ep_ids or []):
                        sid = (self._upload_meta.get(int(eid)) or {}).get("subject_id")
                        if sid:
                            sids.add(int(sid))
            if sids and self._upload_done_hook is not None:
                self._upload_done_hook(sorted(sids))
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("补传后回查「自动完结」失败（不影响补传）: %s", e)
        if aborted:
            # Token 被拒：**不能说"可再点一次"** —— 换 Token 之前点多少次
            # 都是同一个结果
            # 成功的那些照常写回本地（上面已经写了），这里只把"为什么停下"
            # 说清楚。可操作的部分放最前 —— 状态栏是单行、右端会被截断。
            # 自动补传**不排重试**：Token 不改，重试一万次也是 401；
            # 等「配置保存」把 kickAutoUpload 叫醒（与 refill 同一口径）。
            self._auto_retry_index = 0
            tail = f"（已成功 {ok} 条）" if ok else ""
            self.message.emit(f"补传中止：{aborted}{tail}")
            return
        auto_on = self._config.getbool("bangumi", "auto_upload", True)
        if fail:
            # 失败的不清掉"待上传"状态 —— 小窗里再点一次即只补它们。
            # **点名失败的动漫**：只报条数时用户不知道自己去小窗里该找哪一部。
            who = f"（{'、'.join(fail_names)}）" if fail_names else ""
            # 自动上传开着时由下面的退避自动重试，别再劝用户手点
            tail = "（将自动重试）" if auto_on else "（可再点一次只补失败的）"
            skipped = f"，已在 Bangumi {n_already} 条（跳过）" if n_already else ""
            self.message.emit(
                f"补传完成：成功 {ok} 条{skipped}，失败 {fail} 条{who}{tail}")
        else:
            who = f"（{'、'.join(ok_names)}）" if ok_names else ""
            if n_already and not ok:
                # 全部都是"远端已标过"：这轮没有新写入，不要报成"已同步"
                self.message.emit(
                    f"补传完成：{n_already} 条已在 Bangumi，无需重复上传")
            elif n_already:
                self.message.emit(
                    f"补传完成：新增 {ok} 条，{n_already} 条已在 Bangumi（跳过）{who}")
            else:
                self.message.emit(f"补传完成：{ok} 条已同步到 Bangumi{who}")

        # ---- 4. 有失败 → 按退避自己再来一次 ----
        #
        # 只处理"网络 / 单条失败"：401 已在上面 return 掉（Token 不改，
        # 重试没有意义）。成功一批就归零，否则下次又从最长档开始等。
        if fail and auto_on:
            delay = AUTO_UPLOAD_RETRY_MS[
                min(self._auto_retry_index, len(AUTO_UPLOAD_RETRY_MS) - 1)]
            self._auto_retry_index += 1
            log.info("自动补传：%s 集未传成功，%s 秒后按退避重试",
                     fail, delay // 1000)
            self._schedule_auto_upload(delay)
        else:
            self._auto_retry_index = 0

    @Slot(str)
    def resolveUsername(self, token: str = "") -> None:
        """用指定 Token 解析当前账号的 username（设置页「检测」按钮）。

        **异步**：
        QML 调用带 result 的 Slot 是**同步**的，`get_me()` 的 15s 超时
        全部压在 UI 线程上 —— 窗口不重绘、按钮不响应，看起来就是崩溃。
        现在改为「发起后台请求 + 结果用信号回传」，界面全程可交互。

        参数 `token`：要用于探测的 Token。传空串则用桥接层持有的 `api`
        （即已保存的配置）。传值时会**临时构造一个客户端**，不污染主 `api`，
        也不写盘 —— 用户可以放心地点「检测」而不会误改保存的配置。

        结果经 `usernameResolved(ok, username, nickname, message)` 发出。
        """
        token = (token or "").strip()
        # 探测用的客户端：Token 优先用输入框里的（用户可能改了还没保存），
        # 其次用配置里已保存的。
        #
        # 注意 `BangumiClient` **不保存**原始的 token / proxy（只把它们写进
        # session 的 header 与 proxies），所以这里从配置读，而不是从
        # `self._api` 上取属性 —— 那些属性并不存在。
        saved_token = self._config.get("bangumi", "token", "")
        proxy = self._config.get("bangumi", "proxy", "")
        base = getattr(self._api, "api_base", "https://api.bgm.tv")
        probe = BangumiClient(
            token=token or saved_token,
            api_base=base,
            proxy=proxy,
            # 探测场景：**短超时 + 不重试**。
            # 默认策略下连接超时要重试 4 次（10s × 4 ≈ 40 秒才给结论），
            # 用户点一下「检测」会以为程序卡死。见 fast_probe 的说明。
            timeout=6.0,
            fast_probe=True,
        )
        worker = _ResolveUserWorker(probe, self)
        worker.done.connect(self.usernameResolved.emit)
        # 持有引用防 GC（与 _FetchWorker 同样的处理）
        self._resolve_worker = worker
        worker.start()

    # ---------- 配置变更 ----------

    # ---------- 配置变更 ----------
    @Slot()
    def applyEpisodeCount(self) -> None:
        """配置保存后调用：`ep_timeline_count` 变了，通知界面重算显示。

        **这里既不拉取、也不裁剪数据表** —— 与旧版最大的差别：

        - **不拉取**：该配置现在只管"动态页显示多少条"，与"要同步哪几部"
          彻底解耦（同步范围由 `sync_candidates()` 决定）。
        - **不裁剪**：表里要保留**完整历史**。调小显示条数只是少显示几条，
          而不是把数据删掉 —— 删了再调大又得重新联网拉一遍。
          （被截掉的条数会由 QML 的「加载更多」提示体现。）

        QML 侧 `epLimit()` 每次都现读这个值并重新 slice，所以这里只要
        通知界面重算即可。
        """
        try:
            n = self._config.getint("bangumi", "ep_timeline_count", 30)
        except Exception:
            n = 30
        log.info("动态页显示条数改为 %s 条（同步范围不受影响，数据保留）", n)
        self._refresh_ep_view()
        if n <= 0:
            self.message.emit("集级时间线已关闭（下次刷新起不再同步）")

    @Slot(result=bool)
    def epSyncNeeded(self) -> bool:
        """是否从未同步过集级记录（供动态页决定要不要提示"首次同步"）。

        "有收藏缓存但一条水位都没有"= 首次运行这套增量逻辑。
        """
        try:
            if self._db.count_ep_sync_state() > 0:
                return False
            return bool(self._db.load_inprogress_cache())
        except Exception as e:
            log.exception("判断是否需要首次同步失败: %s", e)
            return False

    @Slot()
    def resyncAll(self) -> None:
        """清空同步水位并重跑一次（"重建完整观看记录"的手动入口）。

        什么时候需要：怀疑某部记录缺了、或从旧版本升级上来想强制重建。
        清水位会让所有条目被判成"首次"，因此下一次刷新会全量重拉一遍
        （与首次安装同量级，约十几秒）。
        """
        if self._running:
            log.info("正在拉取，忽略重建请求")
            self.message.emit("正在同步中，请稍后再试")
            return
        try:
            self._db.clear_ep_sync_state()
            log.info("已清空集级记录同步水位，下次刷新将全量重拉")
        except Exception as e:
            log.exception("清空同步水位失败: %s", e)
            self.message.emit(f"重建失败：{e}")
            return
        self.message.emit("已重置同步记录，开始全量重新同步…")
        self.refresh()

    # ---------- 清理 ----------
    @Slot()
    def cancel(self) -> None:
        """退出时等待未完成的拉取（不强杀线程，只等它自然结束）。

        **为什么每个都要 try 住 RuntimeError**：两个 worker 都连了
        `finished → deleteLater`，线程结束后 C++ 对象已被销毁，此时再访问
        `isRunning()` 会抛 `RuntimeError: Internal C++ object ... already deleted`。
        线程既然已经结束，本来也无需等待 —— 忽略即可。
        早期版本没接住这个异常，退出时必打一条"等待拉取结束失败"的
        误导性警告（看着像线程没退干净，其实早就结束了）。
        """
        # 先停自动补传的计时器：否则退出过程中它若到点，会去查一个
        # 即将/已经关闭的数据库（`QmlApp.shutdown` 先 cancel 再关库）。
        self._auto_upload_timer.stop()
        for w, label in ((self._worker, "收藏列表"), (self._ep_worker, "集级记录"),
                         (self._upload_worker, "补传")):
            if w is None:
                continue
            try:
                if w.isRunning():
                    log.info("等待%s拉取线程结束…", label)
                    w.wait(3000)
            except RuntimeError:
                # C++ 对象已随 deleteLater 销毁 = 线程早已结束
                pass
