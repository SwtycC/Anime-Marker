"""手动匹配桥接：自动匹配失败或结果错误时，搜索 Bangumi 并手动指定条目。

结果取前 20 条并按同一套打分规则排序，被否决的候选保留但置灰；
选中后写 `match_state='manual'` 并重拉集数回填 `bangumi_ep_id`（不动本地文件）。
搜索走 QThread，结果经 `searchFinished` 回传。
"""

from __future__ import annotations

import logging
from typing import Optional

from PySide6.QtCore import QObject, Signal, Slot

from app.core.bangumi_api import (
    BangumiClient,
    BangumiError,
    extract_air_date,
    extract_aliases,
    extract_rank,
    extract_score,
)
from app.core.database import Database
from app.core.matcher import SCORE_IRRELEVANT, SubjectMatcher
from app.utils import bgm_log
from app.utils.qt_thread import NamedThread

log = logging.getLogger(__name__)

# 搜索结果上限
SEARCH_LIMIT = 20

# 自动匹配的最低分（用于给候选分档着色）
ACCEPT_SCORE = 60


class _SearchWorker(NamedThread):
    """后台搜索，避免阻塞 UI。"""

    finished_results = Signal(object)   # list[dict]

    def __init__(
        self,
        api: BangumiClient,
        keyword: str,
        ep_count: int,
        subject_name: str = "",
    ) -> None:
        """初始化搜索任务。"""
        super().__init__()
        self.api = api
        self.keyword = keyword
        self.ep_count = ep_count
        self.subject_name = subject_name

    def run(self) -> None:
        """搜索、打分并发出结果。"""
        # 让 Bangumi 请求日志带上「哪个动漫」
        bgm_log.set_current_name(self.subject_name)
        matcher = SubjectMatcher(self.api)
        try:
            results = self.api.search_subjects(self.keyword, limit=SEARCH_LIMIT)
        except BangumiError as e:
            log.warning("手动匹配搜索失败: %s", e)
            self.finished_results.emit([])
            return
        except Exception:
            log.exception("手动匹配搜索异常")
            self.finished_results.emit([])
            return

        scored: list[dict] = []
        for subj in results:
            # 先绑定 ID ↔ 名称，后续拉集数若失败可定位到条目
            bgm_log.bind_subject(
                subj.get("id"), subj.get("name_cn") or subj.get("name"))
            score, reason = matcher.score_with_reason(
                subj, self.keyword, self.ep_count)
            scored.append(self._to_dict(subj, score, reason))

        # 按分数降序；同分保持原顺序（Bangumi 相关度仍有参考价值）
        scored.sort(key=lambda d: d["score"], reverse=True)
        self.finished_results.emit(scored)

    @staticmethod
    def _to_dict(subj: dict, score: int, reason: str) -> dict:
        """把 Bangumi 搜索结果转为 QML 候选 dict。"""
        name = subj.get("name") or ""
        name_cn = subj.get("name_cn") or ""
        images = subj.get("images") or {}
        date = subj.get("date") or ""
        return {
            "bangumiId": subj.get("id") or 0,
            "name": name,
            "nameCn": name_cn,
            "title": name_cn or name,
            # 别名：用户常用俗称搜；只取前 4 个，避免候选行被截断
            "aliases": " / ".join(extract_aliases(subj)[:4]),
            "year": date[:4] if date else "",
            "totalEps": int(subj.get("total_episodes")
                            or subj.get("eps_count") or 0),
            "coverUrl": images.get("large") or images.get("common") or "",
            "score": score,
            "reason": reason,
            # 被否决 / 低分候选由前端灰度显示
            "rejected": score <= SCORE_IRRELEVANT,
            "lowScore": 0 < score < ACCEPT_SCORE,
        }


class MatchBridge(QObject):
    """手动匹配控制器。"""

    searchStarted = Signal()
    searchFinished = Signal(object)      # list[dict]
    # 应用成功：(subject_id 本地主键, name_cn 新名称)
    applied = Signal(int, str)
    failed = Signal(str)

    def __init__(
        self,
        db: Database,
        api: BangumiClient,
        parent: Optional[QObject] = None,
    ) -> None:
        """初始化桥接层。"""
        super().__init__(parent)
        self._db = db
        self._api = api
        self._worker: Optional[_SearchWorker] = None
        # 当前正在处理的本地条目
        self._subject_id = 0
        self._folder_path = ""

    def set_api(self, api: BangumiClient) -> None:
        """注入 Bangumi 客户端。"""
        self._api = api

    # ---------- 搜索 ----------
    @Slot(int, result=str)
    def defaultKeyword(self, subject_id: int) -> str:
        """默认关键词：本地条目名，`/` 换成空格。"""
        subj = self._db.get_subject(subject_id)
        if subj is None:
            return ""
        return (subj.name_cn or subj.name or "").replace("/", " ")

    @Slot(int, str)
    def search(self, subject_id: int, keyword: str) -> None:
        """按关键词搜索候选（异步）。"""
        if not getattr(self._api, "enabled", True):
            log.info("Bangumi 已关闭，拒绝手动匹配搜索")
            self.failed.emit("Bangumi 已关闭（请先在设置页启用）")
            return
        keyword = (keyword or "").strip()
        if not keyword:
            self.failed.emit("请输入关键词")
            return
        if self._worker is not None and self._worker.isRunning():
            log.info("上一次搜索尚未结束，忽略本次请求")
            return

        subj = self._db.get_subject(subject_id)
        if subj is None:
            self.failed.emit("条目不存在")
            return

        self._subject_id = subject_id
        self._folder_path = subj.folder_path or ""
        ep_count = len(self._db.list_episodes(subject_id))

        self.searchStarted.emit()
        self._worker = _SearchWorker(
            self._api, keyword, ep_count, subj.name_cn or subj.name or "")
        self._worker.finished_results.connect(self._on_results)
        self._worker.start()

    def _on_results(self, results: list) -> None:
        """转发搜索结果给 QML。"""
        log.info("手动匹配搜索完成：%s 条候选", len(results))
        self.searchFinished.emit(results)

    # ---------- 应用 ----------
    @Slot(int, result=bool)
    def apply(self, bangumi_id: int) -> bool:
        """把选中的 Bangumi 条目写入本地记录；成功后重拉集数回填 bangumi_ep_id。"""
        if not getattr(self._api, "enabled", True):
            log.info("Bangumi 已关闭，拒绝应用手动匹配")
            self.failed.emit("Bangumi 已关闭（请先在设置页启用）")
            return False
        if not bangumi_id:
            self.failed.emit("未选择条目")
            return False
        if not self._subject_id:
            self.failed.emit("请先执行搜索")
            return False

        try:
            subj = self._api.get_subject(bangumi_id)
        except BangumiError as e:
            log.warning("拉取条目详情失败 bangumi_id=%s: %s", bangumi_id, e)
            self.failed.emit(f"拉取条目详情失败：{e}")
            return False

        name = subj.get("name") or ""
        name_cn = subj.get("name_cn") or name
        images = subj.get("images") or {}
        cover_url = images.get("large") or images.get("common") or ""
        total_eps = int(subj.get("total_episodes") or subj.get("eps_count") or 0)

        # 封面下载失败不阻塞匹配
        cover_path = ""
        if cover_url:
            try:
                from app.utils.cover_cache import download as download_cover
                cover_path = str(download_cover(
                    bangumi_id, cover_url, self._api.session,
                    label=name_cn or name))
            except Exception as e:
                log.warning("封面下载失败: %s", e)

        try:
            self._db.set_manual_match(
                subject_id=self._subject_id,
                bangumi_id=bangumi_id,
                name=name,
                name_cn=name_cn,
                cover_url=cover_url,
                cover_path=cover_path,
                total_eps=total_eps,
                # 别名：get_subject 的 infobox 直接给出
                aliases=self._db.aliases_from_subject(subj),
                # 动画制作公司：先 infobox，缺失时补 /persons
                studio=self._api.studio_for(subj, bangumi_id),
                # 评分 / 首播日期 / 排名：get_subject 响应里已有
                score=extract_score(subj),
                air_date=extract_air_date(subj),
                rank=extract_rank(subj),
            )
        except Exception as e:
            log.exception("写入手动匹配失败 subject_id=%s", self._subject_id)
            self.failed.emit(f"写入失败：{e}")
            return False

        # 顺路存接口前 10 个 tag；失败不阻塞匹配
        try:
            self._db.replace_subject_tags(
                self._subject_id, self._db.tags_from_subject(subj))
        except Exception as e:
            log.warning("写入条目标签失败 subject_id=%s: %s", self._subject_id, e)

        # 重拉集数并回填 bangumi_ep_id（本地文件不动）
        self._refill_episodes(bangumi_id, name_cn or name)

        log.info("手动匹配完成：subject_id=%s -> bgm=%s（%s）",
                 self._subject_id, bangumi_id, name_cn)
        self.applied.emit(self._subject_id, name_cn)
        return True

    def _refill_episodes(self, bangumi_id: int, label: str) -> None:
        """重拉 Bangumi 集数，回填本地集标题与 bangumi_ep_id。"""
        bgm_log.bind_subject(bangumi_id, label)
        try:
            bgm_eps = self._api.get_episodes(bangumi_id)
        except BangumiError as e:
            log.warning("拉取集数失败（不影响手动匹配）: %s", e)
            return
        # 键统一转 float：本地 ep_index 是 float，接口 sort 可能是 int / 字符串
        ep_map: dict[float, dict] = {}
        for e in bgm_eps:
            try:
                ep_map.setdefault(float(e.get("sort") or e.get("ep")), e)
            except (TypeError, ValueError):
                continue
        try:
            for ep in self._db.list_episodes(self._subject_id):
                bgm = ep_map.get(ep.ep_index)
                if bgm:
                    self._db.update_episode_title(
                        ep.id,
                        bgm.get("name_cn") or bgm.get("name") or ep.title,
                        bgm.get("id"),
                    )
        except Exception as e:
            log.exception("回填集数失败 subject_id=%s", self._subject_id)
