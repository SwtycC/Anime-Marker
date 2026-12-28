"""Bangumi 收藏列表桥接：拉取收藏、增量同步集级观看记录、补传本地看过记录。

拉取一次全部收藏状态（不传 `type`）：在看页只读「在看」，动态页用全部状态。
表名/属性名沿用 `inprogress*`（历史命名）。网络操作全走后台线程，失败保留旧缓存。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Optional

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

# 收藏分页上限；触顶会在尾部静默截断（iter_user_collections 会记 warning）。
MAX_ITEMS = 2000

# 收藏状态的中文名（只用于日志）。枚举取值见 bangumi_api 的 COLLECT_TYPE_*。
_COLLECT_TYPE_NAMES = {
    COLLECT_TYPE_WISH: "想看",
    COLLECT_TYPE_DONE: "看过",
    COLLECT_TYPE_DOING: "在看",
    COLLECT_TYPE_ON_HOLD: "搁置",
    COLLECT_TYPE_DROPPED: "抛弃",
}

#: 自动补传的网络失败退避档位（封顶），成功一批就归零。
AUTO_UPLOAD_RETRY_MS = (2 * 60_000, 5 * 60_000, 10 * 60_000,
                        20 * 60_000, 30 * 60_000)
#: 上一批上传还在跑时，自动补传推迟多久再看一次
AUTO_UPLOAD_BUSY_MS = 30_000


def _collection_time(item: dict) -> str:
    """取收藏修改时间（ISO）；缺失时回落缓存写入时间，水位比较须用 sync_key。"""
    return item.get("collection_updated_at") or item.get("updated_at") or ""


def _iso_from_epoch(ts) -> str:
    """把 Unix 秒转成本地时区 ISO 串；空值或非法返回空串，集级接口的 updated_at 即 Unix 秒。"""
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).astimezone().isoformat(
            timespec="seconds")
    except (ValueError, OSError, OverflowError, TypeError):
        return ""


# 增量同步的判定（纯函数，无 DB、无网络）

def _field(item, name: str, default=None):
    """兼容 dict 与 dataclass 两种行形态取值。"""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def sync_key(item) -> tuple[str, int]:
    """返回水位比较键；须用原始字段，不能走 _collection_time（缺失时每次值都不同）。"""
    return (_field(item, "collection_updated_at") or "",
            int(_field(item, "ep_status") or 0))


RESYNC_AFTER_DAYS = 30


def sync_candidates(
    collections: list[dict],
    state: dict[int, EpSyncState],
    now: Optional[datetime] = None,
) -> list[tuple[dict, str]]:
    """挑出需重拉集级记录的条目，返回 (条目, 原因) 列表：无水位/收藏时间变/ep_status 变/在看/超 30 天，成功但 0 条不算。"""
    now = now or datetime.now().astimezone()
    out: list[tuple[dict, str]] = []
    for item in collections:
        bid = int(_field(item, "bangumi_id") or 0)
        if not bid or not _field(item, "name"):
            # 缺 bangumi_id 的残行无法请求，跳过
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
    """把 ISO 串解析为带时区 datetime；空值或非法返回 None，裸串按本地时区。"""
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
    """后台拉取全部收藏状态（动画）；在看与看过都要，动态页需要追番期间的记录。"""

    finished_items = Signal(object, str)   # (list[dict], error_message)

    def __init__(
        self,
        api: BangumiClient,
        username: str,
        max_items: int = MAX_ITEMS,
    ) -> None:
        """初始化收藏拉取线程。"""
        super().__init__()
        self.api = api
        self.username = username
        self.max_items = max_items

    def run(self) -> None:
        """解析 username 并拉取全部收藏状态，结果经 finished_items 发出。"""
        try:
            # 优先用 Token 解析 username（不是昵称），配置值仅作兜底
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
                    log.warning(
                        "未能用 Token 解析 username，改用配置值：%r（原因见上一条日志）",
                        username)

            if not username:
                self.finished_items.emit(
                    [], "无法确定 Bangumi 用户名，请检查 Token 是否有效")
                return

            # 一次拉全部状态（不传 type）：少一半请求，也不漏搁置/抛弃
            raw = self.api.iter_user_collections(
                username,
                collect_type=None,
                max_items=self.max_items,
            )
            items = [self._to_cache_item(r) for r in raw]
            # 按状态分组记日志，便于发现某种状态整体丢失
            dist: dict[int, int] = {}
            for it in items:
                dist[int(it.get("collect_type") or 0)] = \
                    dist.get(int(it.get("collect_type") or 0), 0) + 1
            log.info("已拉取收藏 %s 条，按状态分布：%s", len(items),
                     " ".join(f"{_COLLECT_TYPE_NAMES.get(k, k)}={v}"
                              for k, v in sorted(dist.items())))

            self.finished_items.emit(items, "")
        except BangumiAuthError as e:
            # e 已是给用户看的文案，直接透传
            log.warning("拉取收藏列表失败（Token 已过期或无效）: %s", e)
            self.finished_items.emit([], str(e))
        except BangumiError as e:
            # 404 在这里几乎总是"用户名填成了昵称"，给出可操作的提示
            msg = str(e)
            if "404" in msg:
                log.warning("拉取收藏列表 404（通常是 username 填成了昵称）: %s", e)
                self.finished_items.emit(
                    [], "用户不存在：请检查用户 ID（填 username 而非昵称）")
                return
            log.warning("拉取收藏列表失败: %s", e)
            self.finished_items.emit([], msg)
        except Exception:
            log.exception("拉取收藏列表异常")
            self.finished_items.emit([], "拉取失败（详见日志）")

    @staticmethod
    def _to_cache_item(raw: dict) -> dict:
        """把 collection 条目转成 replace_inprogress_cache 入参；type 缺失按「看过」兜底并告警。"""
        subject = raw.get("subject") or {}
        images = subject.get("images") or {}
        cover = images.get("large") or images.get("common") or images.get("medium") or ""

        eps = subject.get("eps") or subject.get("total_episodes") or 0
        ep_status = raw.get("ep_status") or 0

        raw_type = raw.get("type")
        if raw_type is None:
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
            "collection_updated_at": raw.get("updated_at") or "",
        }


class _EpisodeWorker(NamedThread):
    """并发拉取集级观看记录并分批回传；只做网络与解析，写库留给主线程（SQLite 仅主线程访问）。"""

    finished_eps = Signal(object, str)    # (汇总 dict, error)
    synced = Signal(object)               # (list[单部结果 dict]，每批一次)
    progress = Signal(int, int)           # (已完成部数, 总部数)

    # 每批提交的部数：只决定进度上报与落库粒度（10 部 ≈ 1 秒一批）
    BATCH = 10

    # 兜底上限，防止异常账号把请求数与内存打爆
    MAX_SUBJECTS = 500

    def __init__(
        self,
        api: BangumiClient,
        subjects: list[dict],   # [{bangumi_id, title, local_id, collection_time,
                                #   collection_updated_at, ep_status}]
        workers: int = 8,
    ) -> None:
        """初始化集级同步线程。"""
        super().__init__()
        self.api = api
        self.subjects = subjects[:self.MAX_SUBJECTS]
        self.workers = max(1, min(workers, 16))
        # 实际请求了几部（供上层在状态栏里说明）
        self.fetched_subjects = 0

    def run(self) -> None:
        """并发拉取集级记录并汇总结果，经 finished_eps 发出。"""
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
                # 线程 Session 无重试，偶发失败补跑一轮（只补一次）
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
            msg = f"{summary['failed']} 部拉取失败（下次重试）"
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
        """按批并发拉取并每批发一次 `synced`，返回全部单部结果。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Session 非线程安全：每线程独立一个，只复制认证头与代理，不带重试
        local = threading.local()

        def session_for_thread():
            """返回当前线程专属的 Session（复制认证头与代理，不带重试）。"""
            import requests
            from requests.adapters import HTTPAdapter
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
        """拉取单部逐集记录，异常转成 ok=False；no_time>0 且 rows 为空表示缺时间戳整批丢弃。"""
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
            log.warning("拉取 %s 集级记录失败: %s", bid, e)
            out["error"] = str(e)
            return out

        out["raw_count"] = len(raw)
        # 单集时间戳缺失时退回收藏级时间（兜底口径，不是水位口径）
        collection_time = s.get("collection_time") or ""
        rows: list[dict] = []
        no_time = 0
        for r in raw:
            # 只保留「看过」（type=2）；整部没标过单集时全部过滤掉是正常终态
            if (r.get("type") or 0) != 2:
                continue
            ep = r.get("episode") or {}
            watched_at = _iso_from_epoch(r.get("updated_at")) or collection_time
            if not watched_at:
                # 该保留的记录因缺时间被丢弃（真故障）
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
        out["dropped"] = len(raw) - len(rows)
        # 判据只看缺时间戳的丢弃数，否则"整部没标过单集"会被误判为故障反复重拉
        out["no_time"] = no_time
        out["ok"] = True
        return out

    @staticmethod
    def _summary(final: dict[int, dict]) -> dict:
        """汇总每部结果为计数；skipped 仅指因缺时间戳被整批丢弃（不写库、不记水位）。"""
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
        """用指定 Session 分页拉取某条目的逐集收藏（每线程独立连接池）。"""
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
    """逐条补传本地看过记录：每条目先 GET 核对远端再 PATCH，遇 401/403 整批中止。"""

    progress = Signal(int, int)               # (已处理, 总数)
    # (成功数, 失败数, uploaded, already, already_times, failed, 中止原因, 首个失败原因)；
    # 中止原因为空 = 正常跑完，非空 = Token 被拒整批中止。
    finished_upload = Signal(int, int, object, object, object, object, str, str)

    def __init__(
        self,
        api: BangumiClient,
        tasks: list[tuple[int, list[dict]]],
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化补传线程。"""
        super().__init__(parent)
        self.api = api
        self.tasks = tasks      # [(bangumi_id, [{bangumi_ep_id, ep_index}, ...]), ...]

    def run(self) -> None:
        """逐集核对远端并补传，结果经 finished_upload 发出。"""
        ok = fail = 0
        done = 0
        total = sum(len(eps) for _, eps in self.tasks)
        uploaded: dict[int, list[int]] = {}
        already: dict[int, list[int]] = {}
        #: 远端已是 type=2 的原始标记时间（写回用，避免显示成刚刚看过）
        already_times: dict[int, dict[int, str]] = {}
        failed: dict[int, list[int]] = {}
        aborted = ""            # 非空 = Token 被拒，整批中止（见类说明）
        fail_reason = ""        # 首个失败原因，供状态栏提示
        for bid, eps in self.tasks:
            if aborted:
                break

            # 先 GET 核对远端：上次 PATCH 可能已生效但响应超时，重复会多一条动态；
            # episode_type=None 不做筛选，否则待传的 SP 会被漏掉。
            try:
                remote = self.api.get_subject_episode_collections(
                    int(bid), episode_type=None)
            except BangumiNotFound:
                remote = []
            except BangumiAuthError as e:
                # Token 已失效：后续条目也会 401，整批收工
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
                                          already_times, failed, aborted,
                                          fail_reason)
                return
            except Exception as e:
                # 无法确认远端状态：整条目跳过，避免盲发重复标记
                if not fail_reason:
                    fail_reason = str(e)
                ids = [int(x["bangumi_ep_id"]) for x in eps]
                fail += len(ids)
                failed.setdefault(int(bid), []).extend(ids)
                done += len(ids)
                log.warning("补传前核对远端失败，跳过条目 %s 的 %s 集"
                            "（无法确认是否已标过，避免重复；下次会重试）: %s",
                            bid, len(ids), e)
                self.progress.emit(done, total)
                continue

            remote_watched = {
                int((r.get("episode") or {}).get("id") or 0):
                    _iso_from_epoch(r.get("updated_at"))
                for r in remote if int(r.get("type") or 0) == 2}

            # 已处理过的集（成功/失败/已标过），401 中止时用它算剩余未尝试
            attempted: set[int] = set()
            for ep in eps:
                eid = int(ep["bangumi_ep_id"])
                if eid in remote_watched:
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
                    # 剩余未尝试的集也计入失败名单，日志点名时不漏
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
                                              already_times, failed, aborted,
                                              fail_reason)
                    return
                except Exception as e:
                    if not fail_reason:
                        fail_reason = str(e)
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
                                  already_times, failed, "", fail_reason)


class _ResolveUserWorker(NamedThread):
    """后台解析 Token 对应的 username（设置页「检测」按钮），避免阻塞 UI。"""

    # (ok, username, nickname, message)
    done = Signal(bool, str, str, str)

    def __init__(self, api: BangumiClient, parent=None) -> None:
        """初始化用户名解析线程。"""
        super().__init__(parent)
        self._api = api

    def run(self) -> None:
        """解析 Token 对应用户名，结果经 done 发出。"""
        try:
            me = self._api.get_me()
        except Exception as e:
            log.warning("检测用户名失败: %s", e)
            self.done.emit(False, "", "", f"请求失败：{e}")
            return
        if not me:
            # 具体原因已由 get_me 记日志，这里给统一文案
            self.done.emit(False, "", "",
                           "无法获取用户信息（Token 无效，或网络不通/需配置代理）")
            return
        username = (me.get("username") or "").strip()
        nickname = me.get("nickname") or ""
        if not username:
            self.done.emit(False, "", nickname, "Token 对应账号没有 username")
            return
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
    message = Signal(str)         # 中间进度文案（状态栏）
    notice = Signal(str)          # 手动触发的结论文案（顶部提示框）
    uploadFailed = Signal(str)    # 自动补传失败提示（状态栏，含失败原因）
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
        """初始化桥接并创建自动补传计时器。"""
        super().__init__(parent)
        self._db = db
        self._config = config
        self._api = api
        self._running = False
        self._worker: Optional[_FetchWorker] = None
        self._ep_worker: Optional[_EpisodeWorker] = None
        self._upload_worker: Optional[_UploadWorker] = None
        # 持有引用防 GC（见 resolveUsername）
        self._resolve_worker: Optional[_ResolveUserWorker] = None
        # 待传集的本地行（bangumi_ep_id → 行），上传成功后写回用
        self._upload_meta: dict[int, dict] = {}
        # 当前这轮拉取 / 补传是否手动触发：自动触发的静默，只写日志
        self._manual = True
        self._upload_manual = True
        # 自动补传计时器：失败后按退避重查，触发点见 kickAutoUpload
        self._auto_upload_timer = QTimer(self)
        self._auto_upload_timer.setSingleShot(True)
        self._auto_upload_timer.timeout.connect(self._auto_upload_tick)
        #: 连续网络失败的档位（成功一批归零）
        self._auto_retry_index = 0
        # 界面刷新节流（最多 1 次/秒，见 _schedule_ui_refresh）
        self._ui_refresh_pending = False
        # 以下 hook 由 QmlApp 注入
        self._done_hook = None
        self._upload_done_hook = None
        self._ep_done_hook = None

    # ---------- 配置 ----------
    def set_api(self, api: BangumiClient) -> None:
        """注入 Bangumi 客户端。"""
        self._api = api

    def set_done_hook(self, hook) -> None:
        """设置拉取成功后的回调（须为 library.reloadAfterCollectSync，不能是 reloadInProgress）。"""
        self._done_hook = hook

    def set_episode_done_hook(self, hook) -> None:
        """设置集级记录拉完后的回调（通常是 library.reloadWatchedEpisodes）。"""
        self._ep_done_hook = hook

    def set_upload_done_hook(self, hook) -> None:
        """设置补传成功后的回调（参数为涉及的本地条目 id 列表），供上层重跑自动完结判定。"""
        self._upload_done_hook = hook

    # ---------- 状态 ----------
    @Property(bool, notify=runningChanged)
    def running(self) -> bool:
        """是否正在拉取收藏或集级记录。"""
        return self._running

    def _set_running(self, value: bool) -> None:
        """更新运行状态并发出变更通知。"""
        if self._running != value:
            self._running = value
            self.runningChanged.emit()

    def _notify(self, text: str) -> None:
        """按触发来源决定是否发出进度提示；自动触发静默。"""
        if self._manual:
            self.message.emit(text)

    def _notice(self, text: str) -> None:
        """手动触发时同时发出状态栏与顶部提示框文案；自动触发静默。

        Args:
            text: 结论文案。
        """
        if self._manual:
            self.message.emit(text)
            self.notice.emit(text)

    def _fail(self, text: str) -> None:
        """按触发来源决定是否发出拉取失败提示；自动触发静默。"""
        if self._manual:
            self.failed.emit(text)

    def _notify_upload(self, text: str) -> None:
        """按触发来源决定是否发出补传提示；自动补传静默。"""
        if self._upload_manual:
            self.message.emit(text)

    # ---------- 拉取 ----------
    @Slot()
    def refresh(self) -> None:
        """手动刷新：拉取收藏列表并写入缓存；重复调用会被忽略。"""
        self._refresh(manual=True)

    @Slot()
    def refreshAuto(self) -> None:
        """后台自动刷新（播放结束 / 扫描完成）：静默，只写日志。"""
        self._refresh(manual=False)

    def _refresh(self, manual: bool) -> None:
        """拉取收藏列表并写入缓存；重复调用会被忽略。

        Args:
            manual: 是否用户手动触发；False 时不发界面提示。
        """
        if self._running:
            log.info("收藏列表拉取中，忽略本次请求")
            return
        self._manual = manual
        if not getattr(self._api, "enabled", True):
            log.info("Bangumi 已关闭，跳过收藏列表拉取")
            self._notice("Bangumi 已关闭")
            return
        if not getattr(self._api, "has_token", False):
            log.info("未配置 Bangumi Token，跳过收藏列表拉取")
            self._notice("未配置 Bangumi Token")
            return

        username = (self._config.get("bangumi", "username", "") or "").strip()
        self._set_running(True)
        self.started.emit()
        self._notify("正在拉取收藏…")

        self._worker = _FetchWorker(self._api, username, MAX_ITEMS)
        self._worker.finished_items.connect(self._on_finished)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _on_finished(self, items: list, error: str) -> None:
        """处理收藏拉取结果并写缓存，随后发起集级同步。"""
        self._set_running(False)

        if error:
            # 离线降级：保留旧缓存，只报错
            log.warning("收藏列表拉取失败，保留旧缓存: %s", error)
            self._fail(error)
            return

        if not items:
            log.info("收藏列表为空")
            self._db.replace_inprogress_cache([])
            self._refresh_library()
            self.finished.emit(0)
            self._notice("没有「看过」的动漫")
            return

        try:
            # 拉满上限可能是被截断：名单外条目不能当成"已取消收藏"
            self._db.replace_inprogress_cache(items,
                                              truncated=len(items) >= MAX_ITEMS)
        except Exception as e:
            log.exception("写入在看缓存失败: %s", e)
            self._fail(f"写入失败：{e}")
            return

        done_n = sum(1 for it in items
                     if int(it.get("collect_type") or COLLECT_TYPE_DONE)
                     == COLLECT_TYPE_DONE)
        doing_n = len(items) - done_n
        log.info("收藏列表已更新：%s 条（看过 %s / 在看 %s）",
                 len(items), done_n, doing_n)
        self._refresh_library()
        self.finished.emit(done_n)        # 对外沿用"看过条数"口径
        self._notice(
            f"收藏已更新（看过 {done_n} · 在看 {doing_n}）")

        self._start_episode_fetch(items)

    def _start_episode_fetch(self, collections: list) -> None:
        """增量同步最近 N 部集级记录（N<=0 跳过）；候选取最新并过滤后再按上限截断。"""
        try:
            n = self._config.getint("bangumi", "ep_timeline_count", 30)
        except Exception:
            n = 30
        if n <= 0:
            log.info("集级时间线已关闭（ep_timeline_count=0），跳过同步")
            self._notice("集级时间线已关闭")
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
            self._notice("集记录已是最新")
            return

        # 一次建映射，避免循环里逐部查库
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
                # 单集时间戳的兜底用收藏时间（不用本次拉取时刻）
                "collection_time": _collection_time(c),
                # 水位口径（见 sync_key）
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
        self._notify(f"正在同步集记录（{len(subjects)} 部）…")
        self._set_running(True)

        self._ep_worker = _EpisodeWorker(self._api, subjects)
        self._ep_worker.progress.connect(self._on_ep_progress)
        self._ep_worker.synced.connect(self._on_ep_synced)
        self._ep_worker.finished_eps.connect(self._on_ep_finished)
        self._ep_worker.finished.connect(self._ep_worker.deleteLater)
        self._ep_worker.start()

    def _on_ep_progress(self, done: int, total: int) -> None:
        """按部数上报进度，供状态栏显示。"""
        # 只在整数百分比变化时报一次，避免刷屏
        if total and (done == total or done % max(1, total // 10) == 0):
            self._notify(f"同步中… {done}/{total}")

    @Slot(object)
    def _on_ep_synced(self, batch: list) -> None:
        """落库一批单部结果并节流刷新界面；ok=False 或缺时间整批丢弃的不写库、不记水位。"""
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
                    # 0 条是正常终态：落库并记水位，避免每轮重拉
                    no_marks += 1
                self._db.replace_subject_watched_episodes(
                    int(r["bangumi_id"]),
                    r.get("rows") or [],
                    r.get("collection_updated_at") or "",
                    int(r.get("ep_status") or 0),
                )
                written += 1
            except Exception:
                log.exception("写入条目 %s 的集级记录失败", r.get("bangumi_id"))
        if written:
            self._schedule_ui_refresh()
        if no_marks:
            log.info("本批 %s 部没有逐集标记（已记账，后续不再重复请求）", no_marks)

    def _schedule_ui_refresh(self) -> None:
        """把"写库完成 → 通知界面"节流到最多 1 次/秒，避免 QML 反复重建列表。"""
        if self._ui_refresh_pending:
            return
        self._ui_refresh_pending = True
        QTimer.singleShot(1000, self._flush_ui_refresh)

    def _flush_ui_refresh(self) -> None:
        """执行挂起的界面刷新并复位节流标记。"""
        self._ui_refresh_pending = False
        self._refresh_ep_view()

    def _refresh_ep_view(self) -> None:
        """回调上层重取集级观看记录。"""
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
            self._fail(error)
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
        self._notice("集记录已同步（" + "，".join(parts) + "）")

    def _refresh_library(self) -> None:
        """回调上层刷新收藏缓存。"""
        if self._done_hook is not None:
            try:
                self._done_hook()
            except Exception:
                log.exception("刷新收藏数据缓存失败")

    # ---------- 补传：本地看过 → Bangumi ----------

    @staticmethod
    def _short_title(title: str, limit: int = 24) -> str:
        """日志用短标题：截断并去掉换行。"""
        t = (title or "").replace("\n", " ").replace("\r", " ").strip()
        return t if len(t) <= limit else t[:limit] + "…"

    def _upload_target_desc(self, tasks: list) -> str:
        """把本次要补传的动漫拼成一行（超过 5 部只列前 5 个），供日志/状态栏使用。"""
        parts: list[str] = []
        for _bid, eps in tasks:
            # 同一个 task 的集来自同一条目，取第一集的 subject_id 即可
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
        """本地条目名（中文名优先），查不到退回 `#id`。"""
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
        """补传勾选的集（幂等），请求在 _UploadWorker 线程执行；返回 ok/pending/subjects/message 字典。"""
        # worker 可能已被 deleteLater 销毁，isRunning() 会抛 RuntimeError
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

        if not getattr(self._api, "enabled", True):
            return {"ok": False, "pending": 0, "subjects": 0,
                    "message": "Bangumi 已关闭"}

        # 没配 Token 时 PATCH 必然 401，直接说清该做什么
        if not getattr(self._api, "has_token", False):
            return {"ok": False, "pending": 0, "subjects": 0,
                    "message": "未配置 Bangumi Token"}

        try:
            tasks, meta, unmatched, blocked = self._collect_upload_tasks(ids)
        except Exception as e:
            log.exception("准备补传失败: %s", e)
            return {"ok": False, "pending": 0, "subjects": 0,
                    "message": f"准备补传失败：{e}"}
        self._upload_meta = meta

        if not tasks:
            msg = "没有需要补传的集"
            if unmatched:
                msg += f"（{unmatched} 集未匹配）"
            return {"ok": True, "pending": 0, "subjects": 0, "message": msg}

        total = sum(len(eps) for _, eps in tasks)
        self._upload_manual = True
        self._upload_worker = _UploadWorker(self._api, tasks)
        self._upload_worker.progress.connect(self._on_upload_progress)
        self._upload_worker.finished_upload.connect(self._on_upload_finished)
        self._upload_worker.finished.connect(self._upload_worker.deleteLater)
        self._upload_worker.start()
        # 日志点名具体动漫，便于发现传错/漏传
        log.info("开始补传：勾选 %s 集 / 实际待传 %s 集 → %s"
                 "（%s 集所在条目未匹配 Bangumi，已跳过）",
                 len(ids), total, self._upload_target_desc(tasks), unmatched)
        msg = f"开始补传 {total} 集（{len(tasks)} 部）…"
        if blocked:
            msg += f"（{blocked} 集缺集号）"
        return {"ok": True, "pending": total, "subjects": len(tasks),
                "message": msg}

    # ---------- 自动补传 ----------
    @Slot()
    def kickAutoUpload(self) -> None:
        """外部触发一次自动补传检查（启动/播放结束/配置保存/补全完成），失败按退避重试，401 不重试。"""
        # 立刻跑：外部触发说明"环境可能刚变好"，已排的退避作废
        self._auto_upload_timer.stop()
        self._auto_upload_tick()

    def _auto_upload_tick(self) -> None:
        """自动补传的一次检查（计时器到点 / 被 kick 时执行）。"""
        if not getattr(self._api, "enabled", True):
            return
        if not self._config.getbool("bangumi", "auto_upload", True):
            return
        if not getattr(self._api, "has_token", False):
            return
        # worker 可能已被 deleteLater 销毁，isRunning() 会抛 RuntimeError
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
            self.uploadFailed.emit(f"自动上传失败：准备待传清单失败：{e}")
            return
        if not tasks:
            self._auto_retry_index = 0
            # 用 info：让"什么都没做"也可见
            log.info("自动补传：没有需要补传的集")
            return

        self._upload_meta = meta
        total = sum(len(eps) for _, eps in tasks)
        self._upload_manual = False
        self._upload_worker = _UploadWorker(self._api, tasks)
        self._upload_worker.progress.connect(self._on_upload_progress)
        self._upload_worker.finished_upload.connect(self._on_upload_finished)
        self._upload_worker.finished.connect(self._upload_worker.deleteLater)
        self._upload_worker.start()
        # 自动补传只写日志，不弹提示（提示只属于用户手动发起的操作）
        log.info("开始自动补传：%s 集 → %s（%s 集未匹配 Bangumi，%s 集缺集号，已跳过）",
                 total, self._upload_target_desc(tasks), unmatched, blocked)

    def _collect_upload_tasks(
        self, selected: Optional[set[int]]
    ) -> tuple[list[tuple[int, list[dict]]], dict[int, dict], int, int]:
        """组装 _UploadWorker 的 tasks：selected=None 取全部待传，返回 (tasks, meta, 未匹配集数, 缺集号集数)。"""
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
        """按 20% 分档上报补传进度。"""
        if total and (done == total or done % max(1, total // 5) == 0):
            self._notify_upload(f"补传中… {done}/{total}")

    def _notify_auto_upload_failed(self, fail: int, fail_names: list[str],
                                   reason: str, next_step: str) -> None:
        """自动补传失败时发出状态栏提示（原因在前，保留记录与重试说明在后）。"""
        reason = " ".join(str(reason or "未知原因").split())
        names = "、".join(fail_names)
        detail = f"{fail} 集" + (f" · {names}" if names else "")
        self.uploadFailed.emit(
            f"自动上传失败：{reason}（{detail}；本地记录已保留，{next_step}）")

    def _on_upload_finished(self, ok: int, fail: int,
                            uploaded: dict | None = None,
                            already: dict | None = None,
                            already_times: dict | None = None,
                            failed: dict | None = None,
                            aborted: str = "",
                            fail_reason: str = "") -> None:
        """补传结束：写回本地、清水位、回调自动完结并按失败排重试。

        Args:
            uploaded: PATCH 成功的 {bangumi_id: [eid]}，watched_at 取上传时刻。
            already: 远端已是 type=2 的 {bangumi_id: [eid]}，watched_at 取远端时间。
            aborted: 非空表示 Token 被拒、整批中止。
            fail_reason: 首个失败原因（可为空串）。
        """
        n_already = sum(len(v) for v in (already or {}).values())

        # ---- 1. 先把上传成功的集写回本地（动态页立刻显示 bgm 标记）----
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        # already 用远端原始时间，否则会被显示成刚刚看过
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

        # 不改 inprogress_cache.ep_status：那是「本季第几集」，混用累计 ep_index
        # 会显示成「95 / 24 集」；在看页进度已取 max(缓存, 本地)，刷新即可。
        touched = set((uploaded or {}).keys()) | set((already or {}).keys())

        # 点名具体动漫，方便用户在小窗里找到失败项并对照成功项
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

        # ---- 2. 清掉这些条目的水位，让集级记录重新同步一次 ----
        try:
            for bid in touched:
                self._db.clear_ep_sync_state_for(int(bid))
            if touched:
                self._refresh_ep_view()
                # 在看页也要刷：待上传计数与已看进度都变了
                self._refresh_library()
        except Exception as e:
            log.warning("补传后刷新集级记录失败（不影响补传）: %s", e)

        # ---- 3. 补齐最后几集后，让「自动完结」回头再判一次 ----
        # 判定本身只在 ProgressMonitor.maybe_complete_subject 一处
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
            # Token 被拒：不能劝用户"再点一次"，也不排重试（等配置保存再触发）
            self._auto_retry_index = 0
            tail = f"（已成功 {ok}）" if ok else ""
            self._notify_upload(f"补传中止：{aborted}{tail}")
            if not self._upload_manual:
                log.warning("自动补传中止：%s%s", aborted, tail)
                # Token 失效时手动上传也会被拒，只能引导去设置页换 Token
                self.uploadFailed.emit(
                    f"自动上传失败：{aborted}（本地记录已保留，"
                    "换好 Token 并保存后会自动重试）")
            return
        auto_on = self._config.getbool("bangumi", "auto_upload", True)
        if fail:
            # 失败的不清掉待上传状态，小窗里再点一次即只补它们
            who = f"（{'、'.join(fail_names)}）" if fail_names else ""
            tail = "（将自动重试）" if auto_on else "（可再点一次）"
            skipped = f"，跳过 {n_already} 条" if n_already else ""
            self._notify_upload(
                f"补传完成：成功 {ok}，失败 {fail}{skipped}{who}{tail}")
            if not self._upload_manual:
                log.warning("自动补传未完成：成功 %s 条，失败 %s 条", ok, fail)
        else:
            who = f"（{'、'.join(ok_names)}）" if ok_names else ""
            if n_already and not ok:
                # 全部都是"远端已标过"：这轮没有新写入，不要报成"已同步"
                self._notify_upload(
                    f"无需补传：{n_already} 条已在 Bangumi")
            elif n_already:
                self._notify_upload(
                    f"补传完成：新增 {ok}，跳过 {n_already} 条{who}")
            else:
                self._notify_upload(f"补传完成：已同步 {ok} 条{who}")
            if not self._upload_manual:
                log.info("自动补传完成：新增 %s 条，已在 Bangumi %s 条",
                         ok, n_already)

        # ---- 4. 有失败 → 按退避自己再来一次（401 已在上方 return）----
        if fail and auto_on:
            delay = AUTO_UPLOAD_RETRY_MS[
                min(self._auto_retry_index, len(AUTO_UPLOAD_RETRY_MS) - 1)]
            self._auto_retry_index += 1
            log.info("自动补传：%s 集未传成功，%s 秒后按退避重试",
                     fail, delay // 1000)
            if not self._upload_manual:
                self._notify_auto_upload_failed(
                    fail, fail_names, fail_reason, f"{delay // 1000} 秒后自动重试")
            self._schedule_auto_upload(delay)
        else:
            self._auto_retry_index = 0
            if fail and not self._upload_manual:
                self._notify_auto_upload_failed(
                    fail, fail_names, fail_reason, "可在「动态」页手动上传")

    @Slot(str)
    def resolveUsername(self, token: str = "") -> None:
        """用 Token 后台解析账号 username（结果经 usernameResolved 发出）；token 非空时优先用它探测。"""
        token = (token or "").strip()
        if not getattr(self._api, "enabled", True):
            self.usernameResolved.emit(False, "", "", "Bangumi 已关闭")
            return
        # BangumiClient 不保存原始 token/proxy，这里从配置读；
        # 输入框里的 token 优先（用户可能改了还没保存）
        saved_token = self._config.get("bangumi", "token", "")
        proxy = self._config.get("bangumi", "proxy", "")
        base = getattr(self._api, "api_base", "https://api.bgm.tv")
        probe = BangumiClient(
            token=token or saved_token,
            api_base=base,
            proxy=proxy,
            enabled=True,
            # 探测场景短超时 + 不重试，见 fast_probe
            timeout=6.0,
            fast_probe=True,
        )
        worker = _ResolveUserWorker(probe, self)
        worker.done.connect(self.usernameResolved.emit)
        # 持有引用防 GC（与 _FetchWorker 同样的处理）
        self._resolve_worker = worker
        worker.start()

    # ---------- 配置变更 ----------
    @Slot()
    def applyEpisodeCount(self) -> None:
        """配置保存后按新 ep_timeline_count 重算显示；只管显示条数，不触发拉取也不裁剪数据。"""
        try:
            n = self._config.getint("bangumi", "ep_timeline_count", 30)
        except Exception:
            n = 30
        log.info("动态页显示条数改为 %s 条（同步范围不受影响，数据保留）", n)
        self._refresh_ep_view()
        if n <= 0:
            self.message.emit("集级时间线已关闭")

    @Slot(result=bool)
    def epSyncNeeded(self) -> bool:
        """是否从未同步过集级记录（有收藏缓存但没有任何水位）。"""
        try:
            if self._db.count_ep_sync_state() > 0:
                return False
            return bool(self._db.load_inprogress_cache())
        except Exception as e:
            log.exception("判断是否需要首次同步失败: %s", e)
            return False

    @Slot()
    def resyncAll(self) -> None:
        """清空同步水位并全量重拉，作为重建完整观看记录的手动入口。"""
        if self._running:
            log.info("正在拉取，忽略重建请求")
            self.message.emit("正在同步中…")
            return
        try:
            self._db.clear_ep_sync_state()
            log.info("已清空集级记录同步水位，下次刷新将全量重拉")
        except Exception as e:
            log.exception("清空同步水位失败: %s", e)
            self.message.emit(f"重建失败：{e}")
            return
        self.message.emit("已重置，开始全量同步…")
        self.refresh()

    # ---------- 清理 ----------
    @Slot()
    def cancel(self) -> None:
        """退出时等待未完成的拉取线程自然结束（对象已销毁时忽略 RuntimeError）。"""
        # 先停计时器：退出过程中它到点会去查即将关闭的数据库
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
